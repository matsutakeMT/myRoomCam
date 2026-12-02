"""設定ファイル(config.yaml)と環境変数の読み込み."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import time as dtime
from pathlib import Path

import yaml

try:  # 手動実行時のみ .env を読む(systemd では EnvironmentFile を使う)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

_CAM_ID_RE = re.compile(r"^[a-z0-9_-]+$")


@dataclass
class CameraConfig:
    id: str
    name: str
    device: str
    width: int = 1920
    height: int = 1080
    fps: int = 5


@dataclass
class CaptureConfig:
    interval_sec: int = 5
    buffer_dir: Path = Path("/var/lib/camerabot/buffer")
    local_keep_hours: int = 2
    jpeg_quality: int = 85
    font_path: str = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    font_size: int = 36
    offline_after_sec: int = 15


@dataclass
class ArchiveConfig:
    nas_root: Path = Path("/mnt/nas/camera")
    outbox_dir: Path = Path("/var/lib/camerabot/outbox")
    video_fps: int = 10
    crf: int = 23
    preset: str = "veryfast"
    retention_days: int = 0  # 0 = 無期限
    merge_after: dtime = dtime(0, 5)
    nas_min_free_percent: float = 10.0
    check_interval_sec: int = 60


@dataclass
class TimelapseConfig:
    max_minutes: int = 60
    fps: int = 10
    width: int = 1280
    max_kbps: int = 4000


@dataclass
class EnvConfig:
    token: str
    snap_channel_id: int
    admin_channel_id: int
    guild_id: int | None
    upload_limit_bytes: int


@dataclass
class Config:
    cameras: list[CameraConfig]
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    timelapse: TimelapseConfig = field(default_factory=TimelapseConfig)

    def camera(self, cam_id: str) -> CameraConfig:
        for c in self.cameras:
            if c.id == cam_id:
                return c
        raise KeyError(cam_id)


def _section(raw: dict, key: str, cls, path_keys=()):
    data = dict(raw.get(key) or {})
    for k in path_keys:
        if k in data:
            data[k] = Path(data[k])
    if "merge_after" in data:
        hh, mm = str(data["merge_after"]).split(":")
        data["merge_after"] = dtime(int(hh), int(mm))
    try:
        return cls(**data)
    except TypeError as e:
        raise ValueError(f"config.yaml の [{key}] に不明な項目があります: {e}") from e


def load_config(path: str | os.PathLike) -> Config:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    cams_raw = raw.get("cameras") or []
    if not cams_raw:
        raise ValueError("config.yaml に cameras が1台もありません")
    cameras = []
    seen = set()
    for c in cams_raw:
        cam = CameraConfig(**c)
        if not _CAM_ID_RE.match(cam.id):
            raise ValueError(f"カメラID '{cam.id}' は英小文字・数字・_ - のみ使えます")
        if cam.id in seen:
            raise ValueError(f"カメラID '{cam.id}' が重複しています")
        seen.add(cam.id)
        cameras.append(cam)
    if len(cameras) > 25:
        raise ValueError("Discordの選択肢の上限によりカメラは25台までです")

    return Config(
        cameras=cameras,
        capture=_section(raw, "capture", CaptureConfig, ("buffer_dir",)),
        archive=_section(raw, "archive", ArchiveConfig, ("nas_root", "outbox_dir")),
        timelapse=_section(raw, "timelapse", TimelapseConfig),
    )


def _req(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        raise RuntimeError(f"環境変数 {name} が設定されていません")
    return v


def load_env() -> EnvConfig:
    guild = os.environ.get("DISCORD_GUILD_ID")
    return EnvConfig(
        token=_req("DISCORD_TOKEN"),
        snap_channel_id=int(_req("SNAP_CHANNEL_ID")),
        admin_channel_id=int(_req("ADMIN_CHANNEL_ID")),
        guild_id=int(guild) if guild else None,
        upload_limit_bytes=int(float(os.environ.get("DISCORD_UPLOAD_LIMIT_MB", "10")) * 1024 * 1024),
    )


def config_path() -> str:
    return os.environ.get("CAMERABOT_CONFIG", "/etc/camerabot/config.yaml")
