"""Alan Desktop - terminal-style GUI for Alan."""
__version__ = "0.1.0"
try:
    from .main import main
    __all__ = ["main"]
except Exception:
    __all__ = []
