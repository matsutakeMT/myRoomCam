"""カメラごとの常時キャプチャスレッド.

カメラは開きっぱなしにして最新フレームだけをメモリに保持する
(開き直すたびにオート露出が安定せず暗い/白飛び画像になるのを防ぐため)。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Callable

import cv2
import numpy as np

from .config import CameraConfig

log = logging.getLogger(__name__)

# (camera_config, online, message) を受け取るコールバック(別スレッドから呼ばれる)
StateCallback = Callable[[CameraConfig, bool, str], None]


class CameraWorker(threading.Thread):
    def __init__(self, cfg: CameraConfig, offline_after: float, on_state_change: StateCallback):
        super().__init__(daemon=True, name=f"cam-{cfg.id}")
        self.cfg = cfg
        self.offline_after = offline_after
        self.on_state_change = on_state_change
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._frame: np.ndarray | None = None
        self._frame_wall: datetime | None = None
        self._frame_mono = 0.0
        self._started_mono = time.monotonic()
        self.online = False
        self._notified_offline = False
        self.last_error = ""

    # ---- 外部API -------------------------------------------------------
    def latest(self, max_age: float | None = None) -> tuple[np.ndarray, datetime] | None:
        """最新フレーム(コピー)と取得時刻。古すぎる/未取得なら None。"""
        max_age = self.offline_after if max_age is None else max_age
        with self._lock:
            if self._frame is None or time.monotonic() - self._frame_mono > max_age:
                return None
            return self._frame.copy(), self._frame_wall

    def last_frame_time(self) -> datetime | None:
        with self._lock:
            return self._frame_wall

    def stop(self):
        self._stop_ev.set()

    # ---- 内部 ----------------------------------------------------------
    def _open(self) -> cv2.VideoCapture | None:
        cap = cv2.VideoCapture(self.cfg.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            self.last_error = f"デバイス {self.cfg.device} を開けません"
            return None
        # FOURCC は解像度より先に設定する
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg.height)
        cap.set(cv2.CAP_PROP_FPS, self.cfg.fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        fourcc = int(cap.get(cv2.CAP_PROP_FOURCC))
        log.info(
            "[%s] opened %s: %dx%d @%.1ffps fourcc=%s",
            self.cfg.id, self.cfg.device,
            cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT),
            cap.get(cv2.CAP_PROP_FPS), fourcc.to_bytes(4, "little").decode(errors="replace"),
        )
        return cap

    def _update_state(self, got_frame: bool):
        now = time.monotonic()
        if got_frame:
            if not self.online:
                self.online = True
                if self._notified_offline:
                    self._notified_offline = False
                    self._emit(True, "復帰しました")
            return
        # 起動直後も含め、最後のフレームから offline_after 秒経ったら切断扱い
        ref = self._frame_mono or self._started_mono
        if now - ref > self.offline_after and (self.online or not self._notified_offline):
            self.online = False
            self._notified_offline = True
            self._emit(False, self.last_error or f"{self.offline_after:.0f}秒以上映像を取得できません")

    def _emit(self, online: bool, msg: str):
        log.warning("[%s] %s: %s", self.cfg.id, "online" if online else "offline", msg)
        try:
            self.on_state_change(self.cfg, online, msg)
        except Exception:  # 通知失敗でキャプチャを止めない
            log.exception("state callback failed")

    def run(self):
        backoff = 1.0
        while not self._stop_ev.is_set():
            cap = self._open()
            if cap is None:
                self._update_state(False)
                self._stop_ev.wait(backoff)
                backoff = min(backoff * 2, 30)
                continue
            backoff = 1.0
            self.last_error = ""
            try:
                while not self._stop_ev.is_set():
                    ok, frame = cap.read()
                    if ok and frame is not None:
                        with self._lock:
                            self._frame = frame
                            self._frame_wall = datetime.now()
                            self._frame_mono = time.monotonic()
                        self._update_state(True)
                    else:
                        self.last_error = "フレームの読み取りに失敗しています(切断の可能性)"
                        self._update_state(False)
                        if time.monotonic() - self._frame_mono > self.offline_after:
                            break  # 開き直す
                        self._stop_ev.wait(0.2)
            finally:
                cap.release()
