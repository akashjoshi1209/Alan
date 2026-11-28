"""Alan's visual perception engine.

Captures frames from the camera and sends them to a vision-capable model for
analysis. Supports on-demand vision (capture + analyze when asked) and
continuous awareness (periodic sampling with configurable interval).
"""

from .engine import VisionEngine, VisionObservation

__all__ = ["VisionEngine", "VisionObservation"]
