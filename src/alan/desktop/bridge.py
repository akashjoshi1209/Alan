"""Bridge between GUI and Alan core."""
from __future__ import annotations

import traceback
from typing import Any, Optional

from PySide6.QtCore import QObject, QThread, Signal


class AlanWorker(QThread):
    """Worker thread for running Alan operations."""
    token_received = Signal(str)
    finished = Signal(str)  # full reply
    error = Signal(str)
    approval_needed = Signal(object)
    
    def __init__(self, alan, prompt: str, stream: bool = True):
        super().__init__()
        self.alan = alan
        self.prompt = prompt
        self.stream = stream
        self._reply = ""
    
    def run(self):
        try:
            if self.stream:
                gen = self.alan.stream(self.prompt)
                try:
                    for chunk in gen:
                        self._reply += chunk
                        self.token_received.emit(chunk)
                finally:
                    # Capability replies are returned as a plain iterator, which
                    # has no close(). Only close streams that support it.
                    closer = getattr(gen, "close", None)
                    if callable(closer):
                        closer()
                self.finished.emit(self._reply)
            else:
                reply = self.alan.ask(self.prompt)
                self._reply = reply
                self.token_received.emit(reply)
                self.finished.emit(reply)
        except Exception as e:
            self.error.emit(f"{type(e).__name__}: {e}\n{traceback.format_exc()}")


class AlanBridge(QObject):
    """Bridge for Alan operations."""
    def __init__(self, alan):
        super().__init__()
        self.alan = alan
        self._worker: Optional[AlanWorker] = None
    
    def stream(self, prompt: str):
        if self._worker and self._worker.isRunning():
            return None
        self._worker = AlanWorker(self.alan, prompt, stream=True)
        return self._worker
    
    def ask(self, prompt: str):
        if self._worker and self._worker.isRunning():
            return None
        self._worker = AlanWorker(self.alan, prompt, stream=False)
        return self._worker
    
    def is_busy(self):
        return self._worker is not None and self._worker.isRunning()
