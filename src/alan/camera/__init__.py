"""Camera management for Alan's visual perception.

Detects Windows camera devices, identifies the Iriun Webcam, captures frames,
and manages camera lifecycle as a thread-safe singleton so multiple components
never open the same camera device simultaneously.
"""

from .manager import CameraManager, CameraDevice, Frame

__all__ = ["CameraManager", "CameraDevice", "Frame"]
