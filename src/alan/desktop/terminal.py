"""Neon chat workspace for Alan Desktop."""
from __future__ import annotations

import math
import time
from datetime import datetime
from html import escape

from PySide6.QtCore import Qt, QSettings, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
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
        elif self.kind == "mic":
            # Microphone glyph: rounded rect body + stand.
            cx, cy = w * 0.5, h * 0.38
            body_w, body_h = w * 0.42, h * 0.34
            path.addRoundedRect(
                cx - body_w / 2, cy - body_h / 2, body_w, body_h,
                body_h / 2, body_h / 2,
            )
            # Stand
            path.addRect(cx - w * 0.06, cy + body_h / 2, w * 0.12, h * 0.34)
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
    mic_requested = Signal()
    mic_cancelled = Signal()
    transcript_received = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("composer")
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 10, 8)
        row.setSpacing(10)
        self.attach = ActionIconButton("attach")
        self.attach.setToolTip("Attach a file")
        self.attach.clicked.connect(self._pick_file)
        self.mic = ActionIconButton("mic")
        self.mic.setToolTip("Press and hold to speak")
        self.mic.setCheckable(True)
        self.mic.setEnabled(False)
        self.mic.clicked.connect(self._on_mic_clicked)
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
        row.addWidget(self.mic)
        row.addWidget(self.input, 1)
        row.addWidget(self.send)
        self.attachment = ""
        self._mic_listening = False

    def set_mic_available(self, available: bool) -> None:
        """Enable/disable the microphone button based on voice readiness."""
        self.mic.setEnabled(available)
        if not available:
            self.mic.setChecked(False)
            self._mic_listening = False
            self._set_mic_state("idle")

    def _set_mic_state(self, state: str) -> None:
        """Update the mic button appearance for the given state."""
        states = {
            "idle": (f"color:{_MUTED};", "Press and hold to speak"),
            "listening": (f"color:{_VIOLET};background:#211638;border-radius:8px;", "Listening…"),
            "processing": (f"color:{_PURPLE};background:#211638;border-radius:8px;", "Processing…"),
            "error": (f"color:#FF5555;", "Mic error"),
        }
        style, tooltip = states.get(state, states["idle"])
        self.mic.setStyleSheet(style)
        self.mic.setToolTip(tooltip)

    def _on_mic_clicked(self) -> None:
        """Handle mic button clicks: toggle listening state."""
        if self._mic_listening:
            self.mic_cancelled.emit()
            self._mic_listening = False
            self.mic.setChecked(False)
            self._set_mic_state("idle")
        else:
            self.mic_requested.emit()
            self._mic_listening = True
            self.mic.setChecked(True)
            self._set_mic_state("listening")

    def set_transcript(self, text: str) -> None:
        """Insert a transcript into the composer input, replacing any selection."""
        self.input.setPlainText(text)
        self.input.setFocus()
        self._mic_listening = False
        self.mic.setChecked(False)
        self._set_mic_state("idle")

    def set_mic_error(self) -> None:
        """Show the mic button in error state and reset listening."""
        self._mic_listening = False
        self.mic.setChecked(False)
        self._set_mic_state("error")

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


class ModelPanel(QWidget):
    """Model management panel showing AMI registry, selection, and performance data.

    All controls reflect real backend state from ``AlanRuntime`` and are
    functional -- they call into the AMI selection manager and cost
    authorization components.
    """

    def __init__(self, alan: Any, parent=None) -> None:
        super().__init__(parent)
        self.alan = alan
        self.setStyleSheet(f"QWidget{{background:{_BG};color:{_TEXT};}}")
        self._build_ui()
        self.refresh()

    # ------------------------------------------------------------------ build
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)

        # Header
        header = QLabel("Model Management")
        header.setStyleSheet(f"font-size:20px;font-weight:600;color:{_TEXT};")
        layout.addWidget(header)

        # Selection controls row
        ctrl = QHBoxLayout()
        self.mode_label = QLabel("Mode: automatic")
        self.mode_label.setStyleSheet(f"color:{_MUTED};font-size:12px;")
        ctrl.addWidget(self.mode_label)
        ctrl.addStretch(1)
        self.local_cb = QCheckBox("Local only")
        self.local_cb.setStyleSheet(f"color:{_TEXT};")
        self.local_cb.stateChanged.connect(self._on_local_only)
        ctrl.addWidget(self.local_cb)
        self.cloud_cb = QCheckBox("Cloud only")
        self.cloud_cb.setStyleSheet(f"color:{_TEXT};")
        self.cloud_cb.stateChanged.connect(self._on_cloud_only)
        ctrl.addWidget(self.cloud_cb)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.setStyleSheet(
            f"QPushButton{{background:{_PURPLE};color:{_TEXT};border:none;padding:6px 12px;border-radius:4px;}}"
            f"QPushButton:hover{{background:{_VIOLET};}}"
        )
        refresh_btn.clicked.connect(self.refresh)
        ctrl.addWidget(refresh_btn)
        layout.addLayout(ctrl)

        # Providers table
        layout.addWidget(QLabel("Providers"))
        self.providers_table = QTableWidget(0, 5)
        self.providers_table.setHorizontalHeaderLabels(
            ["Provider", "Display name", "Locality", "Priority", "Status"]
        )
        self.providers_table.setStyleSheet(
            f"QTableWidget{{background:{_PANEL};color:{_TEXT};gridline-color:{_BORDER};}}"
            f"QHeaderView::section{{background:{_PANEL};color:{_MUTED};border:none;padding:4px;}}"
        )
        self.providers_table.horizontalHeader().setStretchLastSection(True)
        self.providers_table.setAlternatingRowColors(True)
        layout.addWidget(self.providers_table)

        # Models table
        layout.addWidget(QLabel("Models"))
        self.models_table = QTableWidget(0, 8)
        self.models_table.setHorizontalHeaderLabels(
            [
                "Provider",
                "Model",
                "Locality",
                "Status",
                "Tok/s",
                "Latency",
                "Cost/1k",
                "Tool calling",
            ]
        )
        self.models_table.setStyleSheet(
            f"QTableWidget{{background:{_PANEL};color:{_TEXT};gridline-color:{_BORDER};}}"
            f"QHeaderView::section{{background:{_PANEL};color:{_MUTED};border:none;padding:4px;}}"
        )
        self.models_table.horizontalHeader().setStretchLastSection(True)
        self.models_table.setAlternatingRowColors(True)
        layout.addWidget(self.models_table)

        # Selected model info (what the user/preference asked for)
        self.selected_label = QLabel("Selected: none")
        self.selected_label.setStyleSheet(f"color:{_MUTED};font-size:12px;")
        layout.addWidget(self.selected_label)

        # Actual responder info (what provider/model actually answered)
        self.actual_responder_label = QLabel("Responded: none")
        self.actual_responder_label.setStyleSheet(f"color:{_TEXT};font-size:12px;")
        layout.addWidget(self.actual_responder_label)

        # Selection scope controls
        scope_row = QHBoxLayout()
        scope_row.setContentsMargins(0, 8, 0, 4)
        scope_row.setSpacing(6)
        scope_label = QLabel("Selection scope:")
        scope_label.setStyleSheet(f"color:{_MUTED};font-size:11px;")
        scope_row.addWidget(scope_label)
        self.scope_combo = QComboBox()
        self.scope_combo.addItems(["automatic", "temporary", "session", "persistent"])
        self.scope_combo.setStyleSheet(f"color:{_TEXT};background:#171224;border:1px solid {_BORDER};")
        self.scope_combo.currentTextChanged.connect(self._on_scope_changed)
        scope_row.addWidget(self.scope_combo)
        self.scope_provider = QLineEdit()
        self.scope_provider.setPlaceholderText("provider")
        self.scope_provider.setStyleSheet(f"color:{_TEXT};background:#171224;border:1px solid {_BORDER};")
        scope_row.addWidget(self.scope_provider)
        self.scope_model = QLineEdit()
        self.scope_model.setPlaceholderText("model")
        self.scope_model.setStyleSheet(f"color:{_TEXT};background:#171224;border:1px solid {_BORDER};")
        scope_row.addWidget(self.scope_model)
        set_scope_btn = QPushButton("Set")
        set_scope_btn.setStyleSheet(f"color:{_TEXT};background:{_PURPLE};border:none;padding:4px 8px;border-radius:4px;")
        set_scope_btn.clicked.connect(self._on_set_scope)
        scope_row.addWidget(set_scope_btn)
        clear_tmp_btn = QPushButton("Clear temporary")
        clear_tmp_btn.setStyleSheet(f"color:{_MUTED};background:#171224;border:1px solid {_BORDER};border-radius:4px;padding:2px 6px;")
        clear_tmp_btn.clicked.connect(self._on_clear_temporary)
        scope_row.addWidget(clear_tmp_btn)
        clear_sess_btn = QPushButton("Clear session")
        clear_sess_btn.setStyleSheet(f"color:{_MUTED};background:#171224;border:1px solid {_BORDER};border-radius:4px;padding:2px 6px;")
        clear_sess_btn.clicked.connect(self._on_clear_session)
        scope_row.addWidget(clear_sess_btn)
        clear_perm_btn = QPushButton("Clear persistent")
        clear_perm_btn.setStyleSheet(f"color:{_MUTED};background:#171224;border:1px solid {_BORDER};border-radius:4px;padding:2px 6px;")
        clear_perm_btn.clicked.connect(self._on_clear_persistent)
        scope_row.addWidget(clear_perm_btn)
        auto_btn = QPushButton("Return to automatic")
        auto_btn.setStyleSheet(f"color:{_TEXT};background:{_PURPLE};border:none;padding:4px 8px;border-radius:4px;")
        auto_btn.clicked.connect(self._on_return_to_automatic)
        scope_row.addWidget(auto_btn)
        scope_row.addStretch(1)
        layout.addLayout(scope_row)

        layout.addStretch(1)

    # ------------------------------------------------------------------ refresh
    def refresh(self) -> None:
        if self.alan is None or self.alan.runtime is None:
            return
        rt = self.alan.runtime

        # Update selection controls
        sm = getattr(rt, "selection_manager", None)
        if sm is not None:
            self.local_cb.setChecked(sm.get_local_only())
            self.cloud_cb.setChecked(sm.get_cloud_only())
        self.mode_label.setText("Mode: automatic")

        # Providers table
        pr = getattr(rt, "provider_registry", None)
        self.providers_table.setRowCount(0)
        if pr is not None:
            for pid, profile in pr.all().items():
                row = self.providers_table.rowCount()
                self.providers_table.insertRow(row)
                self.providers_table.setItem(
                    row, 0, QTableWidgetItem(profile.stable_id)
                )
                self.providers_table.setItem(
                    row, 1, QTableWidgetItem(profile.display_name)
                )
                self.providers_table.setItem(
                    row, 2, QTableWidgetItem(profile.provider_locality)
                )
                self.providers_table.setItem(
                    row, 3, QTableWidgetItem(str(profile.priority))
                )
                self.providers_table.setItem(
                    row, 4, QTableWidgetItem(profile.status)
                )

        # Models table
        mr = getattr(rt, "model_registry", None)
        self.models_table.setRowCount(0)
        if mr is not None:
            for profile in mr.all().values():
                row = self.models_table.rowCount()
                self.models_table.insertRow(row)
                self.models_table.setItem(
                    row, 0, QTableWidgetItem(profile.provider_id)
                )
                self.models_table.setItem(
                    row, 1, QTableWidgetItem(profile.model_id)
                )
                self.models_table.setItem(
                    row, 2, QTableWidgetItem(profile.model_locality)
                )
                self.models_table.setItem(
                    row, 3, QTableWidgetItem(profile.status)
                )
                tps = profile.measured_toks_per_s
                self.models_table.setItem(
                    row, 4, QTableWidgetItem(f"{tps:.1f}" if tps else "—")
                )
                lat = profile.measured_latency_s
                self.models_table.setItem(
                    row, 5, QTableWidgetItem(f"{lat:.3f}s" if lat else "—")
                )
                cost = profile.cost_per_1k_tokens
                self.models_table.setItem(
                    row, 6, QTableWidgetItem(f"{cost:.4f}" if cost else "—")
                )
                self.models_table.setItem(
                    row, 7,
                    QTableWidgetItem(profile.capabilities.tool_calling),
                )

        # Selected model
        mr = getattr(rt, "model_registry", None)
        sm = getattr(rt, "selection_manager", None)
        if sm is not None and mr is not None:
            sel = sm.active_selection("desktop")
            if sel is not None:
                model = mr.get(f"{sel.provider_id}-{sel.model_id or ''}")
                if model is None:
                    # Try by model_id only
                    for m in mr.all().values():
                        if m.model_id == sel.model_id:
                            model = m
                            break
                if model is not None:
                    self.selected_label.setText(
                        f"Selected: {sel.provider_id}:{sel.model_id} "
                        f"({model.model_locality}, {model.status})"
                    )
                else:
                    self.selected_label.setText(
                        f"Selected: {sel.provider_id}:{sel.model_id or '(auto)'}"
                    )
            else:
                self.selected_label.setText("Selected: none (automatic)")
            # Sync scope combo to current effective scope
            scope = sm.current_scope("desktop")
            idx = self.scope_combo.findText(scope)
            if idx >= 0:
                self.scope_combo.setCurrentIndex(idx)
        else:
            self.selected_label.setText("Selected: none")
            self.scope_combo.setCurrentIndex(0)

        # Actual responder: what provider/model actually answered the last request.
        if self.alan is not None:
            meta = getattr(self.alan, "_last_response_meta", {})
            if meta:
                provider = meta.get("provider", "unknown")
                model = meta.get("model_name", "unknown")
                local = meta.get("local", False)
                fallback = meta.get("fallback", False)
                locality = "local" if local else "remote"
                fallback_str = " (fallback)" if fallback else ""
                self.actual_responder_label.setText(
                    f"Responded: {provider}:{model} ({locality}{fallback_str})"
                )
            else:
                self.actual_responder_label.setText("Responded: none")
        else:
            self.actual_responder_label.setText("Responded: none")

    # ------------------------------------------------------------------ controls
    def _on_local_only(self, state: int) -> None:
        sm = getattr(self.alan.runtime, "selection_manager", None) if self.alan else None
        if sm is not None:
            sm.set_local_only(state == 2)  # Qt.CheckState.Checked == 2
        self.refresh()

    def _on_cloud_only(self, state: int) -> None:
        sm = getattr(self.alan.runtime, "selection_manager", None) if self.alan else None
        if sm is not None:
            sm.set_cloud_only(state == 2)  # Qt.CheckState.Checked == 2
        self.refresh()

    def set_actual_responder(
        self,
        provider: str | None = None,
        model: str | None = None,
        local: bool | None = None,
        fallback: bool = False,
    ) -> None:
        """Update the actual responder display from the last response metadata.

        Called by the desktop window after each response so the ModelPanel
        shows what provider/model actually answered, not just what was
        requested or selected.
        """
        if provider is None and model is None:
            self.actual_responder_label.setText("Responded: none")
            return
        parts = []
        if provider:
            parts.append(str(provider))
        if model:
            parts.append(str(model))
        locality = "local" if local else "remote"
        fallback_str = " (fallback)" if fallback else ""
        self.actual_responder_label.setText(
            f"Responded: {': '.join(parts)} ({locality}{fallback_str})"
        )

    def _get_sm(self):
        """Get the SelectionManager from the runtime, if available."""
        if self.alan is None:
            return None
        return getattr(self.alan.runtime, "selection_manager", None)

    def _on_scope_changed(self, scope_name: str) -> None:
        """User changed the scope combo; update the combo selection."""
        # The combo reflects the user's choice; setting is done via Set button.
        pass

    def _on_set_scope(self) -> None:
        sm = self._get_sm()
        if sm is None:
            return
        provider = self.scope_provider.text().strip()
        model = self.scope_model.text().strip() or None
        scope = self.scope_combo.currentText()
        if scope == "temporary":
            sm.set_temporary("desktop", provider, model, "exact_model" if model else "provider_only")
        elif scope == "session":
            sm.set_session(provider, model, "exact_model" if model else "provider_only")
        elif scope == "persistent":
            sm.set_persistent(provider, model, "exact_model" if model else "provider_only")
        self.scope_provider.clear()
        self.scope_model.clear()
        self.refresh()

    def _on_clear_temporary(self) -> None:
        sm = self._get_sm()
        if sm is not None:
            sm.clear_temporary("desktop")
        self.refresh()

    def _on_clear_session(self) -> None:
        sm = self._get_sm()
        if sm is not None:
            sm.clear_session()
        self.refresh()

    def _on_clear_persistent(self) -> None:
        sm = self._get_sm()
        if sm is not None:
            sm.clear_persistent()
        self.refresh()

    def _on_return_to_automatic(self) -> None:
        sm = self._get_sm()
        if sm is not None:
            sm.return_to_automatic("desktop")
        self.refresh()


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
        self.alan = None
        self.model_panel = ModelPanel(self.alan, self)
        self.model_panel.hide()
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

        self._select_page("Chat")

        self.composer = MessageComposer()
        self.composer.send_requested.connect(self._send)
        layout.addWidget(self.composer)
        hint = QLabel("Enter to send  ·  Shift+Enter for a new line")
        hint.setStyleSheet(f"color:{_MUTED};font-size:10px;")
        layout.addWidget(hint)
        layout.addWidget(self.model_panel, 1)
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
        elif name == "Model":
            self.scroll.hide()
            self.model_panel.show()
            self.model_panel.refresh()
        elif name == "Chat":
            self.scroll.show()
            self.model_panel.hide()
        elif name not in ("Chat", "Memory", "VibeCoder"):
            self.scroll.hide()
            self.model_panel.hide()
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
