"""ffmpeg 呼び出し(mp4化・日次結合・タイムラプス生成)."""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


class FFmpegError(RuntimeError):
    pass


async def run_ffmpeg(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise FFmpegError(err.decode(errors="replace").strip()[-1000:])


def _tmp_out(out: Path) -> Path:
    # 拡張子 .mp4 を残して ffmpeg にコンテナを推測させる
    return out.with_name(f".{out.stem}.part.mp4")


async def encode_images(frames: list[Path], out: Path, fps: int, *, crf: int | None = None,
                        preset: str = "veryfast", width: int | None = None,
                        kbps: int | None = None) -> None:
    """連番化したシンボリックリンク経由で JPEG 群を H.264 mp4 にする(順序は frames の順)."""
    if not frames:
        raise ValueError("frames is empty")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = _tmp_out(out)
    scale = f"scale={width}:-2" if width else "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    rate = ["-crf", str(crf if crf is not None else 23)]
    if kbps:
        rate = ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"]
    try:
        with tempfile.TemporaryDirectory(prefix="camerabot-") as td:
            for i, f in enumerate(frames):
                os.symlink(f.resolve(), Path(td) / f"{i:06d}.jpg")
            await run_ffmpeg(
                "-framerate", str(fps), "-i", str(Path(td) / "%06d.jpg"),
                "-vf", scale, "-c:v", "libx264", "-preset", preset, *rate,
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp_out),
            )
        os.replace(tmp_out, out)
    finally:
        if tmp_out.exists():
            tmp_out.unlink()


async def concat_videos(inputs: list[Path], out: Path) -> None:
    """同じ設定でエンコードした mp4 を再エンコードなしで連結する."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = _tmp_out(out)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as lf:
        for p in inputs:
            escaped = str(p.resolve()).replace("'", "'\\''")
            lf.write(f"file '{escaped}'\n")
        list_path = lf.name
    try:
        await run_ffmpeg("-f", "concat", "-safe", "0", "-i", list_path,
                         "-c", "copy", "-movflags", "+faststart", str(tmp_out))
        os.replace(tmp_out, out)
    finally:
        os.unlink(list_path)
        if tmp_out.exists():
            tmp_out.unlink()
