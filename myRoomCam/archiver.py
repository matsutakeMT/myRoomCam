"""1時間ごとのmp4化 → NASへ転送 → 日ごとに結合 → 保存期間の適用.

ローカル:
  buffer/<cam>/<YYYY-MM-DD>/<HH>/*.jpg     撮影したJPEG(.encoded があればmp4化済み)
  outbox/<cam>/<cam>_<YYYY-MM-DD>_<HH>.mp4  NAS未送信の1時間分mp4
NAS:
  <nas_root>/<cam>/_hourly/<cam>_<YYYY-MM-DD>_<HH>.mp4   当日分(結合待ち)
  <nas_root>/<cam>/<YYYY-MM>/<cam>_<YYYY-MM-DD>.mp4      1日分(確定)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable

from .config import Config
from .media import FFmpegError, concat_videos, encode_images

log = logging.getLogger(__name__)

Notify = Callable[[str], Awaitable[None]]

HOURLY_RE = re.compile(r"^(?P<cam>[a-z0-9_-]+)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<hour>\d{2})\.mp4$")
DAILY_RE = re.compile(r"^(?P<cam>[a-z0-9_-]+)_(?P<date>\d{4}-\d{2}-\d{2})(?:_part\d+)?\.mp4$")
ENCODED_MARK = ".encoded"


class Archiver:
    def __init__(self, cfg: Config, notify: Notify):
        self.cfg = cfg
        self.notify = notify
        self.buffer = cfg.capture.buffer_dir
        self.outbox = cfg.archive.outbox_dir
        self.nas = cfg.archive.nas_root
        self.nas_ok: bool | None = None  # None = 未確認
        self.nas_error = ""
        self.free_percent: float | None = None
        self._low_space = False

    # ---- メインループ --------------------------------------------------
    async def run_forever(self):
        while True:
            try:
                await self.tick(datetime.now())
            except Exception:
                log.exception("archiver tick failed")
            await asyncio.sleep(self.cfg.archive.check_interval_sec)

    async def tick(self, now: datetime):
        await self.encode_finished_hours(now)
        if await self.check_nas():
            try:
                await self.upload_outbox()
                await self.merge_days(now)
                await asyncio.to_thread(self.apply_retention, now)
                await self.check_free_space()
            except OSError as e:
                await self._set_nas(False, str(e))
        await asyncio.to_thread(self.cleanup_buffer, now)

    # ---- 1時間ごとのmp4化 ----------------------------------------------
    def _hour_dirs(self):
        """(cam_id, date_str, hour_str, path) を列挙."""
        for cam in self.cfg.cameras:
            cam_dir = self.buffer / cam.id
            if not cam_dir.is_dir():
                continue
            for d in sorted(cam_dir.iterdir()):
                if not d.is_dir():
                    continue
                for h in sorted(d.iterdir()):
                    if h.is_dir():
                        yield cam.id, d.name, h.name, h

    @staticmethod
    def _hour_start(date_str: str, hour_str: str) -> datetime:
        return datetime.strptime(f"{date_str} {hour_str}", "%Y-%m-%d %H")

    async def encode_finished_hours(self, now: datetime):
        grace = timedelta(seconds=self.cfg.capture.interval_sec * 2)
        for cam_id, d, h, path in list(self._hour_dirs()):
            if (path / ENCODED_MARK).exists():
                continue
            if self._hour_start(d, h) + timedelta(hours=1) + grace > now:
                continue  # まだ撮影中の時間帯
            frames = sorted(path.glob("*.jpg"))
            if frames:
                out = self.outbox / cam_id / f"{cam_id}_{d}_{h}.mp4"
                try:
                    await encode_images(frames, out, self.cfg.archive.video_fps,
                                        crf=self.cfg.archive.crf, preset=self.cfg.archive.preset)
                    log.info("[%s] encoded %s %s:00 (%d frames)", cam_id, d, h, len(frames))
                except FFmpegError as e:
                    log.error("[%s] mp4化に失敗 %s %s: %s", cam_id, d, h, e)
                    continue
            (path / ENCODED_MARK).touch()

    # ---- NAS ------------------------------------------------------------
    def _probe_nas(self) -> None:
        self.nas.mkdir(parents=True, exist_ok=True)
        probe = self.nas / ".camerabot_probe"
        probe.write_bytes(b"ok")
        probe.unlink()

    async def check_nas(self) -> bool:
        try:
            await asyncio.wait_for(asyncio.to_thread(self._probe_nas), timeout=20)
        except asyncio.TimeoutError:
            await self._set_nas(False, "応答がありません(タイムアウト)")
            return False
        except OSError as e:
            await self._set_nas(False, str(e))
            return False
        await self._set_nas(True)
        return True

    async def _set_nas(self, ok: bool, err: str = ""):
        prev = self.nas_ok
        self.nas_ok, self.nas_error = ok, err
        if ok and prev is False:
            await self.notify(f"✅ NASへの書き込みが復帰しました(未送信 {self.pending_count()} 件を送信します)")
        elif not ok and prev is not False:
            await self.notify(f"⚠️ NAS({self.nas})に書き込めません: {err}\nローカルに保存を続けます。")

    def pending_count(self) -> int:
        return sum(1 for _ in self.outbox.glob("*/*.mp4")) if self.outbox.exists() else 0

    async def upload_outbox(self):
        if not self.outbox.exists():
            return
        for f in sorted(self.outbox.glob("*/*.mp4")):
            m = HOURLY_RE.match(f.name)
            if not m:
                continue
            dest = self.nas / m["cam"] / "_hourly" / f.name
            await asyncio.to_thread(_copy_then_remove, f, dest)
            log.info("uploaded %s", dest)

    # ---- 日ごとに結合 ---------------------------------------------------
    def _local_pending(self, cam_id: str, date_str: str) -> bool:
        """その日の分でまだmp4化/送信されていないものがローカルに残っているか."""
        day_dir = self.buffer / cam_id / date_str
        if day_dir.is_dir():
            for h in day_dir.iterdir():
                if h.is_dir() and not (h / ENCODED_MARK).exists():
                    return True
        return any((self.outbox / cam_id).glob(f"{cam_id}_{date_str}_*.mp4"))

    async def merge_days(self, now: datetime):
        today = now.date()
        merge_ready = now.time() >= self.cfg.archive.merge_after
        for cam in self.cfg.cameras:
            hourly_dir = self.nas / cam.id / "_hourly"
            if not hourly_dir.is_dir():
                continue
            by_date: dict[str, list[Path]] = {}
            for f in hourly_dir.iterdir():
                m = HOURLY_RE.match(f.name)
                if m and m["cam"] == cam.id:
                    by_date.setdefault(m["date"], []).append(f)
            for date_str, files in sorted(by_date.items()):
                d = date.fromisoformat(date_str)
                if d >= today or (d == today - timedelta(days=1) and not merge_ready):
                    continue
                if self._local_pending(cam.id, date_str):
                    continue
                files.sort()
                out = self._daily_path(cam.id, d)
                try:
                    await concat_videos(files, out)
                except FFmpegError as e:
                    log.error("[%s] %s の結合に失敗: %s", cam.id, date_str, e)
                    await self.notify(f"⚠️ {cam.name}({cam.id}) の {date_str} 分の結合に失敗しました: {e}")
                    continue
                for f in files:
                    f.unlink()
                log.info("[%s] merged %s (%d files) -> %s", cam.id, date_str, len(files), out)

    def _daily_path(self, cam_id: str, d: date) -> Path:
        base = self.nas / cam_id / f"{d:%Y-%m}"
        out = base / f"{cam_id}_{d:%Y-%m-%d}.mp4"
        n = 2
        while out.exists():  # NAS停止などで後から届いた分は別ファイルにする
            out = base / f"{cam_id}_{d:%Y-%m-%d}_part{n}.mp4"
            n += 1
        return out

    # ---- 保存期間・容量 --------------------------------------------------
    def apply_retention(self, now: datetime):
        days = self.cfg.archive.retention_days
        if days <= 0:
            return
        limit = now.date() - timedelta(days=days)
        for cam in self.cfg.cameras:
            cam_dir = self.nas / cam.id
            if not cam_dir.is_dir():
                continue
            for month_dir in cam_dir.iterdir():
                if not month_dir.is_dir() or month_dir.name == "_hourly":
                    continue
                for f in month_dir.iterdir():
                    m = DAILY_RE.match(f.name)
                    if m and date.fromisoformat(m["date"]) < limit:
                        f.unlink()
                        log.info("retention: removed %s", f)
                if not any(month_dir.iterdir()):
                    month_dir.rmdir()

    async def check_free_space(self):
        usage = await asyncio.to_thread(shutil.disk_usage, self.nas)
        self.free_percent = usage.free / usage.total * 100
        low = self.free_percent < self.cfg.archive.nas_min_free_percent
        if low and not self._low_space:
            await self.notify(f"⚠️ NASの空き容量が少なくなっています: 残り {self.free_percent:.1f}%"
                              f"({usage.free / 1e9:.1f}GB)")
        elif not low and self._low_space:
            await self.notify(f"✅ NASの空き容量が回復しました: 残り {self.free_percent:.1f}%")
        self._low_space = low

    # ---- ローカルJPEGの掃除 ----------------------------------------------
    def cleanup_buffer(self, now: datetime):
        keep = timedelta(hours=self.cfg.capture.local_keep_hours)
        for _cam, d, h, path in list(self._hour_dirs()):
            if not (path / ENCODED_MARK).exists():
                continue
            if self._hour_start(d, h) + timedelta(hours=1) + keep < now:
                shutil.rmtree(path, ignore_errors=True)
        for cam in self.cfg.cameras:
            cam_dir = self.buffer / cam.id
            if cam_dir.is_dir():
                for d in cam_dir.iterdir():
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()


def _copy_then_remove(src: Path, dest: Path):
    """NASへコピー(途中で切れても壊れたファイルを残さない)してからローカルを消す."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
    src.unlink()
