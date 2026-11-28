#!/usr/bin/env python
"""Launch Alan Desktop (neon web UI)."""

import logging
import logging.handlers
import os
import sys
from pathlib import Path

src = Path(__file__).parent / "src"
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from alan.config import LOG_DIR

# --- Application logging -------------------------------------------------
# Initialize before constructing the window so startup errors reach disk.
# Keeps a rotating file under data/logs/alan-desktop.log plus console output
# when a console is attached. Never logs secrets, keys, or full prompts.

LOG_DIR.mkdir(parents=True, exist_ok=True)
_log_file = LOG_DIR / "alan-desktop.log"

_file_handler = logging.handlers.RotatingFileHandler(
    _log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s [%(name)s] %(message)s"
))

_root = logging.getLogger("alan")
_root.setLevel(logging.INFO)
_root.addHandler(_file_handler)

_console = logging.StreamHandler(sys.stdout)
_console.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
_root.addHandler(_console)

logger = logging.getLogger("alan.desktop")

from PySide6.QtGui import QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication

from alan.desktop.window_neon import AlanNeonWindow


def main():
    logger.info("Alan desktop starting (pid=%s)", os.getpid())
    app = QApplication(sys.argv)
    app.setApplicationName("Alan")
    app.setOrganizationName("Alan")
    app.setApplicationDisplayName("Alan")
    windows_font = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if windows_font.is_file():
        QFontDatabase.addApplicationFont(str(windows_font))
        app.setFont(QFont("Arial", 10))

    icon_path = Path(__file__).parent / "src" / "alan" / "desktop" / "resources" / "alan.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    window = AlanNeonWindow()
    if icon_path.exists():
        window.setWindowIcon(QIcon(str(icon_path)))
    window.show()

    logger.info("Alan desktop window shown")
    sys.exit(app.exec())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - top-level: log and report
        logger.exception("Alan desktop startup failed: %s", exc)
        try:
            from PySide6.QtWidgets import QMessageBox
            msg = QMessageBox()
            msg.setIcon(QMessageBox.Critical)
            msg.setWindowTitle("Alan - Startup Failed")
            msg.setText("Alan could not start.")
            msg.setDetailedText(f"{type(exc).__name__}: {exc}")
            msg.exec()
        except Exception:  # pragma: no cover - Qt may not be available
            print(f"[FATAL] Alan desktop startup failed: {exc}")
        sys.exit(1)
