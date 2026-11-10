"""Alan Desktop - terminal-style GUI for Alan."""
__version__ = "0.1.0"

# Lazily resolved entry points. Importing this package used to pull
# alan.desktop.main (and through it PySide6 window code) into every import of
# anything under alan.desktop -- including the neon window used by the desktop
# shortcut, which never touches main. Only the bare launchers do. Measured on
# this box this carried ~120 ms* plus a second Tk stack into every non-tk
# surface's startup. (*alan.desktop.main cumulative in one `python -X importtime
# python -c "import alan.desktop.window_neon"` run.)


def __getattr__(name):
    if name == "main":
        from .main import main
        return main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
