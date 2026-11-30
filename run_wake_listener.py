#!/usr/bin/env python
"""Run the standalone closed-state wake phrase listener.

Started once at logon, this process listens only while Alan Desktop is not
running. A fresh ``Alan, wake up`` starts him through the same verified
launcher used by the Start Menu; closing Alan leaves him closed until another
wake phrase or a manual launch.
"""
from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from alan.config import LOG_DIR, load_settings
from alan.wake_listener import WakeListener, acquire_single_instance_lock

LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "alan-wake-listener.log"

_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s [%(name)s] %(message)s"
))
logging.getLogger("alan").addHandler(_file_handler)
logging.getLogger("alan").setLevel(logging.INFO)

logger = logging.getLogger("alan.wake_listener")


def main() -> int:
    settings = load_settings().voice
    if not settings.enabled:
        logger.info("[wake] voice input is disabled; listener exiting")
        return 0
    if not settings.hands_free_enabled:
        logger.info("[wake] hands-free wake is disabled; listener exiting")
        return 0
    if not acquire_single_instance_lock():
        logger.info("[wake] another listener already holds the singleton lock")
        return 0

    listener = WakeListener(settings=settings)
    try:
        listener.run()
    except KeyboardInterrupt:
        logger.info("[wake] interrupt received")
    finally:
        listener.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
