"""GUI confirmation dialog replacing console prompt."""
import threading

from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextEdit,
)

from alan.interfaces.types import PermissionRequest


class _PendingConfirmation:
    """Bucket handed across the worker/main thread boundary with a request."""

    def __init__(self, request: PermissionRequest):
        self.request = request
        self.approved = False
        self.event = threading.Event()


class ThreadSafeConfirmer(QObject):
    """Raise the permission dialog on the Qt main thread, always.

    ``confirm()`` is called wherever the tool call ran -- most often out of an
    :class:`~alan.desktop.bridge.AlanWorker` QThread -- but a dialog may only be
    created on the thread owning ``QApplication``. The default queued-signal
    connection moves the request to the main thread, shows the dialog there,
    and hands the boolean back through a threading event the worker blocks on.
    """

    requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.requested.connect(self._show_dialog)

    def confirm(self, request: PermissionRequest) -> bool:
        pending = _PendingConfirmation(request)
        self.requested.emit(pending)
        pending.event.wait()
        return pending.approved

    def _show_dialog(self, pending: _PendingConfirmation) -> None:
        try:
            dialog = PermissionDialog(pending.request, self.parent())
            pending.approved = dialog.exec() == QDialog.DialogCode.Accepted
        except Exception:  # noqa: BLE001 - no dialog still means no approval
            pending.approved = False
        finally:
            pending.event.set()


class GuiConfirmer:
    def __init__(self, parent=None):
        self.parent = parent

    def confirm(self, request: PermissionRequest) -> bool:
        dialog = PermissionDialog(request, self.parent)
        result = dialog.exec()
        return result == QDialog.DialogCode.Accepted


class PermissionDialog(QDialog):
    def __init__(self, request: PermissionRequest, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Alan - Approval needed")
        self.setModal(True)
        self.setMinimumWidth(500)
        
        layout = QVBoxLayout(self)
        
        # Title
        title = QLabel(f"<b>Approval needed:</b> {request.capability} (risk={request.risk})")
        title.setStyleSheet("color: #ffaa00;")
        layout.addWidget(title)
        
        # Reason
        safe = request.redacted()
        if safe.get("reason"):
            reason = QLabel(safe["reason"])
            reason.setWordWrap(True)
            reason.setStyleSheet("color: #cccccc;")
            layout.addWidget(reason)
        
        # Arguments
        if safe.get("arguments"):
            args_label = QLabel("<b>Arguments:</b>")
            args_label.setStyleSheet("color: #cccccc;")
            layout.addWidget(args_label)
            
            args_text = QTextEdit()
            args_text.setReadOnly(True)
            args_text.setMaximumHeight(150)
            lines = []
            for key, value in sorted(safe["arguments"].items()):
                lines.append(f"{key}: {value!r}")
            args_text.setPlainText("\n".join(lines))
            args_text.setStyleSheet("""
                QTextEdit {
                    background-color: #1e1e1e;
                    color: #dcdcdc;
                    border: 1px solid #333;
                    font-family: Consolas, 'Cascadia Mono', monospace;
                }
            """)
            layout.addWidget(args_text)
        
        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        reject_btn = QPushButton("Reject")
        reject_btn.clicked.connect(self.reject)
        reject_btn.setStyleSheet("""
            QPushButton {
                background-color: #333;
                color: #dcdcdc;
                border: 1px solid #555;
                padding: 6px 20px;
            }
            QPushButton:hover {
                background-color: #444;
            }
        """)
        btn_layout.addWidget(reject_btn)
        
        allow_btn = QPushButton("Allow")
        allow_btn.clicked.connect(self.accept)
        allow_btn.setDefault(True)
        allow_btn.setStyleSheet("""
            QPushButton {
                background-color: #2d5f2d;
                color: #ffffff;
                border: 1px solid #4a7c4a;
                padding: 6px 20px;
            }
            QPushButton:hover {
                background-color: #3d6f3d;
            }
        """)
        btn_layout.addWidget(allow_btn)
        
        layout.addLayout(btn_layout)
        
        self.setStyleSheet("""
            QDialog {
                background-color: #0f0f0f;
            }
            QLabel {
                color: #dcdcdc;
            }
        """)
