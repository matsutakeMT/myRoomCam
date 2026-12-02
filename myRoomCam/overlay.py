"""撮影時刻・カメラ名の焼き込み(日本語対応のため Pillow で描画)."""
from __future__ import annotations

import io
import logging
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)


class Overlay:
    def __init__(self, font_path: str, font_size: int):
        try:
            self.font = ImageFont.truetype(font_path, font_size)
        except OSError:
            log.warning("フォント %s を読み込めません。既定フォントを使います(日本語は表示されません)", font_path)
            self.font = ImageFont.load_default()

    @staticmethod
    def label(camera_name: str, ts: datetime) -> str:
        return f"{camera_name}  {ts:%Y-%m-%d %H:%M:%S}"

    def render_jpeg(self, frame_bgr: np.ndarray, text: str, quality: int = 85) -> bytes:
        img = Image.fromarray(np.ascontiguousarray(frame_bgr[:, :, ::-1]))  # BGR -> RGB
        draw = ImageDraw.Draw(img)
        x, y, pad = 16, 12, 8
        l, t, r, b = draw.textbbox((x, y), text, font=self.font)
        draw.rectangle((l - pad, t - pad, r + pad, b + pad), fill=(0, 0, 0))
        draw.text((x, y), text, font=self.font, fill=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue()
