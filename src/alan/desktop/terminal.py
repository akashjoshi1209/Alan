"""Neon chat workspace for Alan Desktop."""
from __future__ import annotations

import math
import time
from datetime import datetime
from html import escape

from PySide6.QtCore import Qt, QSettings, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .credentials import looks_like_api_key


_BG = "#080A12"
_PANEL = "#0D101B"
_PURPLE = "#8B3DFF"
_VIOLET = "#BB86FF"
_TEXT = "#F4F2FF"
_MUTED = "#A6A9C5"
_BORDER = "#30264F"


class ActionIconButton(QPushButton):
    """Paperclip/send glyphs drawn locally without an icon dependency."""

    def __init__(self, kind: str, parent=None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(42, 38)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(_TEXT), 2, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        w, h = self.width(), self.height()
        path = QPainterPath()
        if self.kind == "attach":
            path.moveTo(w * 0.62, h * 0.27)
            path.cubicTo(w * 0.83, h * 0.25, w * 0.83, h * 0.47, w * 0.65, h * 0.66)
            path.lineTo(w * 0.43, h * 0.84)
            path.cubicTo(w * 0.19, h * 0.86, w * 0.18, h * 0.62, w * 0.36, h * 0.45)
            path.lineTo(w * 0.59, h * 0.25)
            path.cubicTo(w * 0.73, h * 0.14, w * 0.84, h * 0.32, w * 0.70, h * 0.46)
            path.lineTo(w * 0.45, h * 0.68)
        else:
            path.moveTo(w * 0.18, h * 0.49)
            path.lineTo(w * 0.82, h * 0.17)
            path.lineTo(w * 0.62, h * 0.84)
            path.lineTo(w * 0.48, h * 0.57)
            path.closeSubpath()
            path.moveTo(w * 0.48, h * 0.57)
            path.lineTo(w * 0.82, h * 0.17)
        painter.drawPath(path)


class EnergyCore(QWidget):
    """Single lightweight animated energy core."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.state = "idle"
        self.reduced_motion = False
        self.started = time.monotonic()
        self.setFixedSize(112, 112)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)
        self.timer.start(140)

    def set_state(self, state: str) -> None:
        self.state = state
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = self.rect().center()
        cx, cy = center.x(), center.y()
        elapsed = time.monotonic() - self.started
        motion = 0.0 if self.reduced_motion else elapsed
        pulse = 1.0 if self.reduced_motion else 0.90 + 0.10 * math.sin(motion * 2.0)
        if self.state == "thinking" and not self.reduced_motion:
            pulse = 0.76 + 0.24 * math.sin(motion * 5.0)
        radius = 37 * pulse
        glow = QRadialGradient(center, 52)
        glow.setColorAt(0, QColor(187, 134, 255, 230))
        glow.setColorAt(0.28, QColor(139, 61, 255, 150))
        glow.setColorAt(0.68, QColor(92, 48, 204, 34))
        glow.setColorAt(1, QColor(92, 48, 204, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(cx - 52, cy - 52, 104, 104)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(_VIOLET), 1.5))
        painter.drawEllipse(cx - radius, cy - radius, radius * 2, radius * 2)
        painter.setPen(QPen(QColor(139, 61, 255, 190), 1))
        painter.drawEllipse(cx - 27, cy - 27, 54, 54)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(246, 232, 255, 235))
        painter.drawEllipse(cx - 12, cy - 12, 24, 24)


class ArchitectureDiagram(QWidget):
    """Compact inline architecture map, painted to adapt to its bubble width."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(190)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        nodes = [
            ("User", 0, 0), ("Alan · Brain", 1, 0),
            ("VibeCoder · Execution", 2, 0),
            ("Memory · SQLite / ChromaDB", 0, 1),
            ("Models · Local / API", 1, 1),
            ("File System", 2, 1), ("Terminal", 0, 2),
            ("Web & APIs", 1, 2), ("Git / GitHub", 2, 2),
            ("Other Tools", 1, 3),
        ]
        box_w = max(110, min(190, (w - 30) // 3))
        box_h = 30
        points = []
        for label, column, row in nodes:
            px = 6 + column * (w - box_w - 12) // 2
            py = 6 + row * (h - box_h - 12) // 3
            points.append((px, py, label))
        painter.setPen(QPen(QColor(111, 91, 158), 1))
        edges = ((0, 1), (1, 2), (1, 3), (1, 4), (2, 5), (2, 6), (2, 7), (4, 8), (2, 9))
        for start, end in edges:
            x1, y1, _ = points[start]
            x2, y2, _ = points[end]
            sx, sy = x1 + box_w / 2, y1 + box_h / 2
            ex, ey = x2 + box_w / 2, y2 + box_h / 2
            dx, dy = ex - sx, ey - sy
            length = max(1.0, math.hypot(dx, dy))
            ux, uy = dx / length, dy / length
            start_edge = min(box_w / (2 * max(abs(ux), 0.001)), box_h / (2 * max(abs(uy), 0.001)))
            end_edge = start_edge
            ax, ay = sx + ux * start_edge, sy + uy * start_edge
            tx, ty = ex - ux * end_edge, ey - uy * end_edge
            painter.drawLine(round(ax), round(ay), round(tx), round(ty))
            angle = math.atan2(uy, ux)
            for offset in (-0.55, 0.55):
                painter.drawLine(
                    round(tx), round(ty),
                    round(tx - 7 * math.cos(angle + offset)),
                    round(ty - 7 * math.sin(angle + offset)),
                )
        for index, (x, y, label) in enumerate(points):
            painter.setBrush(QColor("#211638" if index == 1 else "#151927"))
            painter.setPen(QPen(QColor(_PURPLE if index == 1 else _BORDER), 1))
            painter.drawRoundedRect(x, y, box_w, box_h, 8, 8)
            painter.setPen(QColor(_TEXT))
            font = painter.font()
            font.setPointSize(8)
            painter.setFont(font)
            painter.drawText(x + 5, y + 1, box_w - 10, box_h - 2, Qt.AlignmentFlag.AlignCenter, label)


class MessageBubble(QWidget):
    """One selectable, timestamped conversation message."""

    def __init__(self, text: str, *, user: bool, architecture: bool = False, parent=None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 4, 0, 4)
        row.setSpacing(0)
        bubble = QWidget()
        bubble.setMaximumWidth(740)
        bubble.setMinimumWidth(620 if architecture else (420 if not user else 160))
        bubble.setStyleSheet(
            f"background:{'#191E30' if user else '#174BFF'};"
            f"border:1px solid {'#30264F' if user else '#526EFF'};"
            "border-radius:16px;"
        )
        content = QVBoxLayout(bubble)
        content.setContentsMargins(16, 11, 16, 10)
        content.setSpacing(8)
        label = QLabel(text)
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setStyleSheet(f"background:transparent;border:0;color:{_TEXT};font-size:13px;")
        content.addWidget(label)
        if architecture:
            diagram = ArchitectureDiagram()
            content.addWidget(diagram)
        stamp = QLabel(datetime.now().strftime("%H:%M"))
        stamp.setAlignment(Qt.AlignmentFlag.AlignRight)
        stamp.setStyleSheet("background:transparent;border:0;color:#D0D5F6;font-size:10px;")
        content.addWidget(stamp)
        if user:
            row.addWidget(bubble)
            row.addStretch(1)
        else:
            row.addStretch(1)
            row.addWidget(bubble)

    def append(self, text: str) -> None:
        label = self.findChild(QLabel)
        if label:
            label.setText(label.text() + text)

    def set_text(self, text: str) -> None:
        label = self.findChild(QLabel)
        if label:
            label.setText(text)

    def text(self) -> str:
        label = self.findChild(QLabel)
        return label.text() if label else ""


class MessageComposer(QWidget):
    send_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("composer")
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 10, 8)
        row.setSpacing(10)
        self.attach = ActionIconButton("attach")
        self.attach.setToolTip("Attach a file")
        self.attach.clicked.connect(self._pick_file)
        self.input = QPlainTextEdit()
        self.input.setObjectName("messageInput")
        self.input.setPlaceholderText("Message Alan...")
        self.input.setFixedHeight(48)
        self.input.installEventFilter(self)
        self.history: list[str] = []
        self.history_index = -1
        self.current_input = ""
        self.send = ActionIconButton("send")
        self.send.setObjectName("sendButton")
        self.send.setAccessibleName("Send message")
        self.send.clicked.connect(self._send)
        row.addWidget(self.attach)
        row.addWidget(self.input, 1)
        row.addWidget(self.send)
        self.attachment = ""

    def _pick_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Attach a file")
        if path:
            self.attachment = path
            self.attach.setToolTip(path)
            self.attach.setStyleSheet("color:#BB86FF;background:#211638;border-radius:8px;")

    def eventFilter(self, obj, event) -> bool:
        if obj is self.input and event.type() == event.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    return False
                self._send()
                return True
            if event.key() == Qt.Key.Key_Up and self.history:
                self._history_up()
                return True
            if event.key() == Qt.Key.Key_Down and self.history_index >= 0:
                self._history_down()
                return True
        return super().eventFilter(obj, event)

    def _history_up(self) -> None:
        if self.history_index == -1:
            self.current_input = self.input.toPlainText()
            self.history_index = len(self.history) - 1
        elif self.history_index > 0:
            self.history_index -= 1
        self.input.setPlainText(self.history[self.history_index])
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)

    def _history_down(self) -> None:
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            text = self.history[self.history_index]
        else:
            self.history_index = -1
            text = self.current_input
        self.input.setPlainText(text)
        self.input.moveCursor(self.input.textCursor().MoveOperation.End)

    def _send(self) -> None:
        text = self.input.toPlainText().strip()
        if not text:
            return
        if not looks_like_api_key(text) and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self.history_index = -1
        if self.attachment:
            text += f"\n[Attached file: {self.attachment}]"
        self.input.clear()
        self.attachment = ""
        self.attach.setStyleSheet("")
        self.attach.setToolTip("Attach a file")
        self.send_requested.emit(text)

    def clear_history(self) -> None:
        self.history.clear()
        self.history_index = -1
        self.current_input = ""
        self.input.clear()
        self.attachment = ""
        self.attach.setStyleSheet("")
        self.attach.setToolTip("Attach a file")


class TerminalWidget(QWidget):
    """Responsive Alan desktop chat, preserving the existing command signal."""

    command_entered = Signal(str)
    new_chat_requested = Signal()
    provider_keys_saved = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("chatRoot")
        self.setStyleSheet(f"""
            QWidget#chatRoot {{ background:{_BG}; color:{_TEXT}; }}
            QWidget#sidebar {{ background:{_PANEL}; border-right:1px solid {_BORDER}; }}
            QWidget#composer {{ background:#101321; border:1px solid {_BORDER}; border-radius:14px; }}
            QPlainTextEdit#messageInput {{ background:transparent; color:{_TEXT}; border:0; font-size:13px; }}
            QPushButton {{ color:{_MUTED}; background:transparent; border:0; padding:9px; }}
            QPushButton:hover {{ color:{_TEXT}; background:#211638; border-radius:8px; }}
            QPushButton#sendButton {{ color:white; background:{_PURPLE}; border-radius:10px; min-width:42px; font-size:18px; }}
            QScrollArea {{ background:transparent; border:0; }}
        """)
        self.history: list[str] = []
        self.history_index = -1
        self.current_input = ""
        self._messages: list[MessageBubble] = []
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(238)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(16, 18, 14, 16)
        side.setSpacing(8)
        brand = QLabel("ALAN")
        brand.setStyleSheet(f"font-size:20px;letter-spacing:5px;font-weight:700;color:{_TEXT};")
        side.addWidget(brand)
        self.new_chat_button = QPushButton("+  New chat")
        self.new_chat_button.setObjectName("newChatButton")
        self.new_chat_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_chat_button.setStyleSheet(
            f"text-align:left;padding:10px;border:1px solid {_BORDER};"
            f"border-radius:9px;color:{_TEXT};background:#171224;"
        )
        self.new_chat_button.clicked.connect(
            lambda _checked=False: self.new_chat_requested.emit()
        )
        side.addWidget(self.new_chat_button)
        self._section(side, "WORKSPACE")
        self.nav_buttons = {}
        for name in ("Chat", "Projects", "VibeCoder", "Agents", "Files", "Browser", "Tools"):
            self._nav(side, name)
        line = QWidget()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background:{_BORDER};")
        side.addWidget(line)
        self._section(side, "SYSTEM")
        for name in ("Model", "Memory", "Settings"):
            self._nav(side, name)
        side.addStretch(1)
        status = QLabel("●  System Status\n    All Systems Online  ›")
        status.setStyleSheet("background:#131A20;border:1px solid #214238;border-radius:12px;padding:12px;color:#70DEA2;font-size:11px;")
        side.addWidget(status)
        outer.addWidget(sidebar)

        main = QWidget()
        main.setMinimumWidth(0)
        layout = QVBoxLayout(main)
        layout.setContentsMargins(28, 16, 28, 20)
        layout.setSpacing(10)
        header = QHBoxLayout()
        self.weather = QLabel()
        self.weather.setTextFormat(Qt.TextFormat.RichText)
        self.weather.setMinimumWidth(180)
        self.weather.setStyleSheet(f"background:{_PANEL};border:1px solid {_BORDER};border-radius:12px;padding:10px;color:{_MUTED};font-size:11px;")
        self.energy = EnergyCore()
        brand_center = QVBoxLayout()
        brand_center.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wordmark = QLabel("A  L  A  N")
        wordmark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wordmark.setStyleSheet(f"font-size:23px;font-weight:600;letter-spacing:4px;color:{_TEXT};")
        brand_center.addWidget(wordmark)
        brand_center.addWidget(self.energy, 0, Qt.AlignmentFlag.AlignHCenter)
        header.addWidget(self.weather, 0, Qt.AlignmentFlag.AlignTop)
        header.addStretch(1)
        header.addLayout(brand_center)
        header.addStretch(1)
        spacer = QWidget()
        spacer.setMinimumWidth(180)
        header.addWidget(spacer)
        layout.addLayout(header)

        self.page_label = QLabel("CHAT")
        self.page_label.setStyleSheet(f"color:{_MUTED};font-size:10px;letter-spacing:2px;")
        layout.addWidget(self.page_label)
        self._select_page("Chat")
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setStyleSheet(f"background:{_BG};")
        self.scroll.setStyleSheet(f"QScrollArea {{ background:{_BG}; border:0; }}")
        self.message_host = QWidget()
        self.message_host.setStyleSheet(f"background:{_BG};")
        self.message_layout = QVBoxLayout(self.message_host)
        self.message_layout.setContentsMargins(4, 4, 4, 8)
        self.message_layout.setSpacing(4)
        self.message_layout.addStretch(1)
        self.scroll.setWidget(self.message_host)
        layout.addWidget(self.scroll, 1)

        self.composer = MessageComposer()
        self.composer.send_requested.connect(self._send)
        layout.addWidget(self.composer)
        hint = QLabel("Enter to send  ·  Shift+Enter for a new line")
        hint.setStyleSheet(f"color:{_MUTED};font-size:10px;")
        layout.addWidget(hint)
        outer.addWidget(main, 1)
        settings = QSettings("Alan", "AlanDesktop")
        self.energy.reduced_motion = settings.value("accessibility/reduced_motion", False, type=bool)
        self._clock = QTimer(self)
        self._clock.timeout.connect(self._update_clock)
        self._clock.start(1000)
        self._update_clock()

    @staticmethod
    def _section(layout, text: str) -> None:
        label = QLabel(text)
        label.setStyleSheet(f"color:{_MUTED};font-size:10px;font-weight:700;letter-spacing:1.6px;padding:10px 4px 4px;")
        layout.addWidget(label)

    def _nav(self, layout, name: str) -> None:
        button = QPushButton(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setStyleSheet(f"text-align:left;padding:10px;border-radius:9px;color:{_MUTED};")
        button.clicked.connect(lambda _checked=False, item=name: self._select_page(item))
        self.nav_buttons[name] = button
        layout.addWidget(button)

    def _select_page(self, name: str) -> None:
        for label, button in self.nav_buttons.items():
            active = label == name
            button.setStyleSheet(
                f"text-align:left;padding:10px;border-radius:9px;"
                f"color:{_TEXT if active else _MUTED};"
                f"background:{'qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #432078,stop:1 #22163A)' if active else 'transparent'};"
            )
        self.page_label.setText(name.upper())
        if name == "Settings":
            self._open_settings()
        elif name not in ("Chat", "Memory", "VibeCoder"):
            self.append_message(
                f"{name} workspace selected. This section is not connected yet.",
                user=False,
            )

    def _open_settings(self) -> None:
        settings = QSettings("Alan", "AlanDesktop")
        dialog = QDialog(self)
        dialog.setWindowTitle("Alan Settings")
        dialog.setStyleSheet(f"QDialog{{background:{_PANEL};color:{_TEXT};}} QLabel{{color:{_TEXT};}}")
        form = QFormLayout(dialog)
        location = QLineEdit(settings.value("weather/location", "Jalna, Maharashtra"))
        form.addRow("Weather location", location)
        reduced_motion = QCheckBox("Reduce motion")
        reduced_motion.setChecked(settings.value("accessibility/reduced_motion", False, type=bool))
        form.addRow("Accessibility", reduced_motion)
        from alan.config import API_KEY_ENV, get_api_key

        form.addRow(QLabel("Chat setup also accepts a provider name and key in one message."))
        provider_key_inputs = {}
        for name in API_KEY_ENV:
            field = QLineEdit()
            field.setEchoMode(QLineEdit.EchoMode.Password)
            field.setPlaceholderText(
                "Already configured; leave blank to keep"
                if get_api_key(name)
                else "Paste API key"
            )
            form.addRow(f"{name} API key", field)
            provider_key_inputs[name] = field
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            settings.setValue("weather/location", location.text().strip() or "Jalna, Maharashtra")
            settings.setValue("accessibility/reduced_motion", reduced_motion.isChecked())
            self.energy.reduced_motion = reduced_motion.isChecked()
            self._update_clock()
            provider_keys = {
                name: field.text()
                for name, field in provider_key_inputs.items()
                if field.text().strip()
            }
            if provider_keys:
                try:
                    from .credentials import save_provider_api_keys

                    if save_provider_api_keys(provider_keys):
                        self.provider_keys_saved.emit()
                except Exception as exc:
                    QMessageBox.warning(self, "Could not save API keys", str(exc))

    def _update_clock(self) -> None:
        location = QSettings("Alan", "AlanDesktop").value("weather/location", "Jalna, Maharashtra")
        now = datetime.now().astimezone()
        self.weather.setText(
            f"{now.strftime('%A, %d %B %Y')}<br>"
            f"<span style='font-size:20px;color:{_TEXT}'>{now.strftime('%H:%M:%S')}</span><br>"
            f"{escape(str(location))}  ·  Weather unavailable · --°C · H/L --"
        )

    def _send(self, text: str) -> None:
        if text.strip():
            self.command_entered.emit(text)

    def append_message(self, text: str, *, user: bool = False, architecture: bool = False) -> MessageBubble:
        bubble = MessageBubble(text, user=user, architecture=architecture, parent=self.message_host)
        self.message_layout.insertWidget(self.message_layout.count() - 1, bubble)
        self._messages.append(bubble)
        QTimer.singleShot(0, lambda: self.scroll.verticalScrollBar().setValue(
            self.scroll.verticalScrollBar().maximum()
        ))
        return bubble

    def append_text(self, text: str) -> None:
        clean = text.strip()
        if clean:
            self.append_message(clean, user=False)

    def clear(self) -> None:
        while self.message_layout.count() > 1:
            item = self.message_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
        self._messages.clear()
        self.composer.clear_history()

    def set_enabled(self, enabled: bool) -> None:
        self.composer.setEnabled(enabled)
        self.new_chat_button.setEnabled(enabled)
        if enabled:
            self.energy.set_state("responding")
            QTimer.singleShot(900, lambda: self.energy.set_state("idle"))
        else:
            self.energy.set_state("thinking")

    def focus_input(self) -> None:
        self.composer.input.setFocus()
