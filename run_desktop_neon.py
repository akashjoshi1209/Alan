#!/usr/bin/env python
"""Launch Alan Desktop (neon web UI)."""
import os
import sys
from pathlib import Path

src = Path(__file__).parent / "src"
if str(src) not in sys.path:
    sys.path.insert(0, str(src))

from PySide6.QtGui import QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication

from alan.desktop.window_neon import AlanNeonWindow


def main():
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

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
