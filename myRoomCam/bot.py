"""Discord Bot 本体(/snap, /timelapse, /status)と各スレッドの起動."""

import asyncio
import io
import logging
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord import app_commands

from .archiver import Archiver
from .camera import CameraWorker
from .config import CameraConfig, Config, EnvConfig
from .media import FFmpegError, encode_images
from .overlay import Overlay
from .recorder import Recorder

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()


def collect_recent_frames(buffer_dir: Path, cam_id: str, since: datetime) -> list[Path]:
    """since 以降に保存されたJPEGを時刻順に返す(ファイル名の時刻で判定)."""
    frames = []
    for day in (since.date(), datetime.now().date()):
        day_dir = buffer_dir / cam_id / f"{day:%Y-%m-%d}"
        if not day_dir.is_dir():
            continue
        for f in day_dir.glob("*/*.jpg"):
            try:
                ts = datetime.strptime(f.stem[len(cam_id) + 1:], "%Y%m%d_%H%M%S")
            except ValueError:
                continue
            if ts >= since:
                frames.append((ts, f))
    return [f for _, f in sorted(set(frames))]


class CameraBot(discord.Client):
    def __init__(self, cfg: Config, env: EnvConfig):
        super().__init__(intents=discord.Intents.default())  # 特権インテント不要
        self.cfg = cfg
        self.env = env
        self.tree = app_commands.CommandTree(self)
        self.overlay = Overlay(cfg.capture.font_path, cfg.capture.font_size)
        self.workers: dict[str, CameraWorker] = {}
        self.archiver = Archiver(cfg, self.notify_admin)
        self.recorder: Recorder | None = None
        self._encode_lock = asyncio.Semaphore(1)
        self._bg_tasks: set[asyncio.Task] = set()
        register_commands(self)

    # ---- 起動 ----------------------------------------------------------
    async def setup_hook(self):
        loop = asyncio.get_running_loop()

        def on_state(cam: CameraConfig, online: bool, msg: str):
            text = (f"✅ カメラ「{cam.name}」({cam.id}) が{msg}" if online
                    else f"⚠️ カメラ「{cam.name}」({cam.id}): {msg}")
            asyncio.run_coroutine_threadsafe(self.notify_admin(text), loop)

        for cam in self.cfg.cameras:
            w = CameraWorker(cam, self.cfg.capture.offline_after_sec, on_state)
            self.workers[cam.id] = w
            w.start()
        self.recorder = Recorder(self.cfg.capture, list(self.workers.values()), self.overlay)
        self.recorder.start()
        self._spawn(self.archiver.run_forever())

        if self.env.guild_id:
            guild = discord.Object(id=self.env.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()  # グローバル登録は反映に時間がかかることがある

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)

    async def on_ready(self):
        log.info("logged in as %s", self.user)
        if not getattr(self, "_announced", False):
            self._announced = True
            names = ", ".join(f"{c.name}({c.id})" for c in self.cfg.cameras)
            await self.notify_admin(f"🟢 camerabot を起動しました。カメラ: {names}")

    # ---- チャンネル ----------------------------------------------------
    async def _channel(self, channel_id: int) -> discord.abc.Messageable:
        ch = self.get_channel(channel_id)
        if ch is None:
            ch = await self.fetch_channel(channel_id)
        return ch

    async def notify_admin(self, text: str):
        try:
            await self.wait_until_ready()
            ch = await self._channel(self.env.admin_channel_id)
            await ch.send(text, allowed_mentions=NO_MENTIONS)
        except Exception:
            log.exception("管理用チャンネルへの通知に失敗: %s", text)

    async def snap_channel(self) -> discord.abc.Messageable:
        return await self._channel(self.env.snap_channel_id)

    # ---- タイムラプス --------------------------------------------------
    async def build_timelapse(self, cam_id: str, minutes: int) -> tuple[bytes, int] | None:
        since = datetime.now() - timedelta(minutes=minutes)
        frames = await asyncio.to_thread(collect_recent_frames, self.cfg.capture.buffer_dir, cam_id, since)
        if len(frames) < 2:
            return None
        tl = self.cfg.timelapse
        limit = self.env.upload_limit_bytes
        duration = len(frames) / tl.fps
        async with self._encode_lock:
            with tempfile.TemporaryDirectory(prefix="camerabot-tl-") as td:
                out = Path(td) / "timelapse.mp4"
                for factor in (0.85, 0.6, 0.4):  # 上限を超えたらビットレートを下げて再挑戦
                    kbps = max(100, min(tl.max_kbps, int(limit * factor * 8 / duration / 1000)))
                    await encode_images(frames, out, tl.fps, width=tl.width, kbps=kbps)
                    data = out.read_bytes()
                    if len(data) <= limit:
                        return data, len(frames)
                    log.info("timelapse %d bytes > limit, retry", len(data))
        raise FFmpegError("アップロード上限に収まりませんでした")


def register_commands(bot: CameraBot):
    choices = [app_commands.Choice(name=c.name, value=c.id) for c in bot.cfg.cameras]
    max_min = bot.cfg.timelapse.max_minutes

    @bot.tree.command(name="snap", description="カメラの現在の映像を撮影して送信します")
    @app_commands.describe(camera="撮影するカメラ")
    @app_commands.choices(camera=choices)
    async def snap(interaction: discord.Interaction, camera: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True, thinking=True)
        cam = bot.cfg.camera(camera.value)
        item = bot.workers[cam.id].latest()
        if item is None:
            await interaction.followup.send(f"⚠️ カメラ「{cam.name}」から映像を取得できません。", ephemeral=True)
            return
        frame, ts = item
        data = await asyncio.to_thread(bot.overlay.render_jpeg, frame,
                                       Overlay.label(cam.name, ts), bot.cfg.capture.jpeg_quality)
        ch = await bot.snap_channel()
        msg = await ch.send(
            f"📷 **{cam.name}** {ts:%Y-%m-%d %H:%M:%S}(実行: {interaction.user.mention})",
            file=discord.File(io.BytesIO(data), filename=f"{cam.id}_{ts:%Y%m%d_%H%M%S}.jpg"),
            allowed_mentions=NO_MENTIONS,
        )
        await interaction.followup.send(f"送信しました: {msg.jump_url}", ephemeral=True)

    @bot.tree.command(name="timelapse", description=f"直近の映像をタイムラプスにして送信します(最大{max_min}分)")
    @app_commands.describe(camera="対象のカメラ", minutes=f"何分前からか(1〜{max_min}、既定 {max_min})")
    @app_commands.choices(camera=choices)
    async def timelapse(interaction: discord.Interaction, camera: app_commands.Choice[str],
                        minutes: app_commands.Range[int, 1, max_min] = max_min):
        await interaction.response.defer(ephemeral=True, thinking=True)
        cam = bot.cfg.camera(camera.value)
        try:
            result = await bot.build_timelapse(cam.id, minutes)
        except (FFmpegError, OSError) as e:
            log.exception("timelapse failed")
            await interaction.followup.send(f"⚠️ タイムラプスの作成に失敗しました: {e}", ephemeral=True)
            return
        if result is None:
            await interaction.followup.send(f"⚠️ 「{cam.name}」の直近{minutes}分の映像がありません。", ephemeral=True)
            return
        data, n = result
        end = datetime.now()
        start = end - timedelta(minutes=minutes)
        ch = await bot.snap_channel()
        msg = await ch.send(
            f"🎞️ **{cam.name}** {start:%m/%d %H:%M}〜{end:%H:%M} のタイムラプス"
            f"({n}枚, {bot.cfg.timelapse.fps}fps)(実行: {interaction.user.mention})",
            file=discord.File(io.BytesIO(data), filename=f"{cam.id}_{start:%Y%m%d_%H%M}_{minutes}min.mp4"),
            allowed_mentions=NO_MENTIONS,
        )
        await interaction.followup.send(f"送信しました: {msg.jump_url}", ephemeral=True)

    @bot.tree.command(name="status", description="カメラとNASの状態を表示します")
    async def status(interaction: discord.Interaction):
        lines = []
        for cam in bot.cfg.cameras:
            w = bot.workers[cam.id]
            last = w.last_frame_time()
            mark = "🟢" if w.online else "🔴"
            lines.append(f"{mark} {cam.name}({cam.id}) 最終取得: {last:%H:%M:%S}" if last
                         else f"{mark} {cam.name}({cam.id}) 未取得")
        a = bot.archiver
        nas = {True: "🟢 接続中", False: f"🔴 書き込み不可 ({a.nas_error})", None: "⚪ 未確認"}[a.nas_ok]
        lines.append(f"NAS: {nas}")
        if a.free_percent is not None:
            lines.append(f"NAS空き容量: {a.free_percent:.1f}%")
        lines.append(f"NAS未送信: {a.pending_count()} 件")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)
