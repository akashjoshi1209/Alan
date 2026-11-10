"""GUI confirmation dialog replacing console prompt (tkinter)."""
import queue as _queue
import threading
import tkinter as tk

from tkinter import ttk
from alan.interfaces.types import PermissionRequest


def _ask_dialog(request: PermissionRequest, parent=None) -> bool:
    """Build the permission dialog on the Tk main thread and wait for it."""
    result = [False]

    def on_yes():
        result[0] = True
        dialog.destroy()

    def on_no():
        result[0] = False
        dialog.destroy()
        
        dialog = tk.Toplevel(self.parent) if self.parent else tk.Tk()
        dialog.title("Alan - Approval needed")
        dialog.geometry("480x320")
        dialog.configure(bg="#0d1117")
        dialog.transient(self.parent)
        dialog.grab_set()
        dialog.resizable(False, False)
        
        # Header
        header = tk.Frame(dialog, bg="#161b22", height=48)
        header.pack(fill="x")
        header.pack_propagate(False)
        
        title = tk.Label(
            header,
            text="Approval Required",
            bg="#161b22",
            fg="#e6edf3",
            font=("Segoe UI", 12, "bold")
        )
        title.pack(side="left", padx=16, pady=12)
        
        # Content
        content = tk.Frame(dialog, bg="#0d1117")
        content.pack(fill="both", expand=True, padx=16, pady=16)
        
        # Capability
        cap_label = tk.Label(
            content,
            text=f"{request.capability} (risk={request.risk})",
            bg="#0d1117",
            fg="#ffaa00",
            font=("Consolas", 9, "bold")
        )
        cap_label.pack(anchor="w", pady=(0, 8))
        
        # Reason
        safe = request.redacted()
        if safe.get("reason"):
            reason = tk.Label(
                content,
                text=safe["reason"],
                bg="#0d1117",
                fg="#c9d1d9",
                font=("Segoe UI", 10),
                wraplength=448,
                justify="left"
            )
            reason.pack(anchor="w", pady=(0, 12))
        
        # Arguments
        if safe.get("arguments"):
            args_label = tk.Label(
                content,
                text="Arguments:",
                bg="#0d1117",
                fg="#8b949e",
                font=("Segoe UI", 9, "bold")
            )
            args_label.pack(anchor="w", pady=(0, 4))
            
            args_frame = tk.Frame(content, bg="#161b22")
            args_frame.pack(fill="both", expand=True, pady=(0, 12))
            
            args_text = tk.Text(
                args_frame,
                bg="#161b22",
                fg="#e6edf3",
                font=("Consolas", 9),
                wrap="word",
                relief="flat",
                borderwidth=0,
                padx=12,
                pady=8
            )
            lines = []
            for key, value in sorted(safe["arguments"].items()):
                lines.append(f"{key}: {value!r}")
            args_text.insert("1.0", "\n".join(lines))
            args_text.config(state="disabled")
            args_text.pack(fill="both", expand=True)
        
        # Buttons
        btn_frame = tk.Frame(dialog, bg="#0d1117")
        btn_frame.pack(fill="x", padx=16, pady=16)
        
        reject_btn = tk.Button(
            btn_frame,
            text="Reject",
            command=on_no,
            bg="#30363d",
            fg="#e6edf3",
            activebackground="#484f58",
            activeforeground="#e6edf3",
            relief="flat",
            borderwidth=0,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=24,
            pady=8
        )
        reject_btn.pack(side="right", padx=(8, 0))
        
        allow_btn = tk.Button(
            btn_frame,
            text="Allow",
            command=on_yes,
            bg="#238636",
            fg="#ffffff",
            activebackground="#2ea043",
            activeforeground="#ffffff",
            relief="flat",
            borderwidth=0,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=24,
            pady=8
        )
        allow_btn.pack(side="right")
        allow_btn.focus_set()
        
        dialog.bind('<Return>', lambda e: on_yes())
        dialog.bind('<Escape>', lambda e: on_no())
        
        dialog.wait_window()
        return result[0]


class GuiConfirmer:
    """Confirmer for use from the Tk main thread itself."""

    def __init__(self, parent=None):
        self.parent = parent

    def confirm(self, request: PermissionRequest) -> bool:
        return _ask_dialog(request, self.parent)


class MarshalConfirmer:
    """Confirmer that may be called from a chat worker thread.

    Tk widgets may only be touched on the loop's thread, so ``confirm()``
    serializes the request into a queue that a small poller drains on the
    main loop (``root.after``), shows the dialog there, and hands the answer
    back through a threading event. No answer after ``timeout`` expires
    denied: silence is not consent.
    """

    POLL_MS = 80

    def __init__(self, root: tk.Misc, timeout: float = 600.0):
        self.root = root
        self.timeout = timeout
        self._queue: _queue.Queue = _queue.Queue()
        self._pump()

    def _pump(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except _queue.Empty:
                break
            try:
                item["approved"] = _ask_dialog(item["request"], self.root)
            except Exception:  # noqa: BLE001 - no dialog still means no approval
                item["approved"] = False
            finally:
                item["event"].set()
        self.root.after(self.POLL_MS, self._pump)

    def confirm(self, request: PermissionRequest) -> bool:
        item = {
            "request": request,
            "event": threading.Event(),
            "approved": False,
        }
        self._queue.put(item)
        item["event"].wait(self.timeout)
        return item["approved"]
