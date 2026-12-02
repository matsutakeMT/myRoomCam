import logging
import os

from .bot import CameraBot
from .config import config_path, load_config, load_env


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(levelname)s %(name)s: %(message)s",  # 時刻は journald が付ける
    )
    cfg = load_config(config_path())
    env = load_env()
    for d in (cfg.capture.buffer_dir, cfg.archive.outbox_dir):
        d.mkdir(parents=True, exist_ok=True)
    CameraBot(cfg, env).run(env.token, log_handler=None)


if __name__ == "__main__":
    main()
