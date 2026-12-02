"""interval_sec ごと(壁時計に揃えて)に各カメラの最新フレームをJPEG保存する.

保存先: <buffer_dir>/<cam>/<YYYY-MM-DD>/<HH>/<cam>_<YYYYmmdd_HHMMSS>.jpg
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from .camera import CameraWorker
from .config import CaptureConfig
from .overlay import Overlay

log = logging.getLogger(__name__)


def frame_path(buffer_dir: Path, cam_id: str, ts: datetime) -> Path:
    return buffer_dir / cam_id / f"{ts:%Y-%m-%d}" / f"{ts:%H}" / f"{cam_id}_{ts:%Y%m%d_%H%M%S}.jpg"


def write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")  # *.jpg にマッチしない名前
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


class Recorder(threading.Thread):
    def __init__(self, cfg: CaptureConfig, workers: list[CameraWorker], overlay: Overlay):
        super().__init__(daemon=True, name="recorder")
        self.cfg = cfg
        self.workers = workers
        self.overlay = overlay
        self._stop_ev = threading.Event()

    def stop(self):
        self._stop_ev.set()

    def run(self):
        interval = self.cfg.interval_sec
        while not self._stop_ev.is_set():
            now = time.time()
            tick = (math.floor(now / interval) + 1) * interval
            if self._stop_ev.wait(tick - now):
                break
            ts = datetime.fromtimestamp(tick)
            for w in self.workers:
                try:
                    item = w.latest(max_age=interval * 2)
                    if item is None:
                        continue
                    frame, frame_ts = item
                    data = self.overlay.render_jpeg(
                        frame, Overlay.label(w.cfg.name, frame_ts), self.cfg.jpeg_quality
                    )
                    write_atomic(frame_path(self.cfg.buffer_dir, w.cfg.id, ts), data)
                except Exception:
                    log.exception("[%s] フレーム保存に失敗", w.cfg.id)
