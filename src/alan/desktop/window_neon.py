"""Neon web UI window for Alan Desktop."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMainWindow, QSystemTrayIcon, QMenu
from PySide6.QtWebEngineWidgets import QWebEngineView

from alan.assistant import Alan
from alan.core.events import Events
from .approvals import ApprovalBridge
from .neon_server import start_server


class AlanNeonWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Alan")
        self.setMinimumSize(1024, 640)
        self.resize(1648, 928)

        icon_path = Path(__file__).parent / "resources" / "alan.ico"
        if not icon_path.exists():
            icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.alan = None
        self.httpd = None
        self.port = 8765

        self.view = QWebEngineView()
        self.setCentralWidget(self.view)

        self.init_alan()
        self.httpd, self.port = start_server(self.alan, self.port)
        self.view.load(QUrl(f"http://127.0.0.1:{self.port}/"))

        # System tray + notifications
        self.tray = QSystemTrayIcon(self)
        icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            self.tray.setIcon(QIcon(str(icon_path)))
        self.tray.setToolTip("Alan")
        menu = QMenu()
        show_act = menu.addAction("Show")
        show_act.triggered.connect(self.show)
        quit_act = menu.addAction("Quit")
        quit_act.triggered.connect(self.close)
        self.tray.setContextMenu(menu)
        self.tray.show()

        def notify(title, message):
            try:
                self.tray.showMessage(title, message, QSystemTrayIcon.Information, 5000)
            except Exception:
                pass

        import alan.desktop.neon_server as ns
        ns.NOTIFY_CALLBACK = notify

        # Subscribe to scheduler events
        if self.alan is not None:
            try:
                bus = self.alan.runtime.bus
                def on_finished(event):
                    try:
                        fields = getattr(event, "fields", {}) or {}
                        task_id = fields.get("task_id", "")
                        summary = fields.get("summary", "")
                        ok = fields.get("ok", True)
                        title = "Alan - Task complete" if ok else "Alan - Task failed"
                        msg = f"{task_id}: {summary}" if summary else f"Task {task_id} finished."
                        notify(title, msg)
                    except Exception:
                        pass
                bus.subscribe("task.finished", on_finished)
                bus.subscribe("task.failed", on_finished)
            except Exception:
                pass
            try:
                self.alan.start_scheduler()
            except Exception:
                pass
            try:
                self.alan.start_telegram()
            except Exception:
                pass

    def init_alan(self):
        # Chat runs in the HTTP server's worker threads, so the confirmer must
        # also be thread-safe: ApprovalBridge blocks the worker while this
        # Qt window's web UI shows the request and answers Approve/Reject.
        # A Qt dialog raised from a server thread is not safe, which is why
        # the old neon desktop could not ask at all.
        self.approvals = ApprovalBridge()
        import alan.desktop.neon_server as ns
        ns.APPROVAL_BRIDGE = self.approvals
        try:
            self.alan = Alan(confirmer=self.approvals.confirm)
        except Exception as e:
            print(f"[ERROR] Failed to initialize Alan: {e}")

    def closeEvent(self, event):
        if self.alan:
            try:
                self.alan.stop_scheduler()
                self.alan.stop_telegram()
            except Exception:
                pass
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
        event.accept()
