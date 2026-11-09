"""Main entry point for Alan Desktop."""
import os
import sys
from pathlib import Path

from PySide6.QtGui import QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication

from .window import AlanDesktopWindow


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Alan")
    app.setOrganizationName("Alan")
    app.setApplicationDisplayName("Alan")
    # Register the stock Windows UI font explicitly for minimal Qt
    # installations where the system font database is not populated.
    windows_font = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if windows_font.is_file():
        QFontDatabase.addApplicationFont(str(windows_font))
        app.setFont(QFont("Arial", 10))
    
    # Set icon
    icon_path = Path(__file__).parent / "resources" / "alan.ico"
    if not icon_path.exists():
        icon_path = Path(__file__).parent / "resources" / "alan.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    
    window = AlanDesktopWindow()
    if icon_path.exists():
        window.setWindowIcon(QIcon(str(icon_path)))
    window.show()
    
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
