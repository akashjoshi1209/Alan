"""AudioCoordinator — exclusive ownership of the shared audio environment.

Provides a single, thread-safe coordinator that serializes access to the
shared audio resource between two owners:

* ``mic`` — microphone capture (whisper STT)
* ``tts`` — text-to-speech playback (Piper / OmniVoice / Qwen3-TTS)

Only one owner may hold the resource at a time.  The coordinator is a
synchronization primitive only: it never owns or discards TTS queue entries,
never opens or closes audio devices, and never blocks while microphone capture
or TTS playback is actually running.  It is deliberately small so that it can
be dropped into any surface (neon desktop, Tk desktop, CLI) without changing
the audio architecture.

Ownership model
---------------
Ownership is tracked by *thread*, not by resource type.  A thread that calls
``reserve_mic()`` twice (reentrant/nested acquisition) gets the same token
back and must call ``release_mic()`` the same number of times.  A *different*
thread calling ``reserve_mic()`` while another thread holds the mic is treated
as a distinct owner and is rejected (or waits, if a positive timeout is given).

This prevents the bug where two independent microphone sessions both identify
as ``mic`` and both succeed merely because the owner type string matches.

Each successful ``reserve_*()`` call returns an opaque token string.  The same
token must be passed to the matching ``release_*()`` call.  Releasing with a
wrong token, or from a different thread, is a no-op and never clears another
thread's reservation.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from typing import Optional


class AudioCoordinator:
    """Serialize access to the shared audio resource between ``mic`` and ``tts``.

    Parameters
    ----------
    None.

    Notes
    -----
    All public methods are thread-safe.  The internal condition lock is held
    only for state checks and state mutations — never while microphone capture
    or TTS playback is actually running, so a long ``listen()`` call or a
    synchronous ``winsound.PlaySound()`` never blocks other surfaces.

    Ownership is tracked by thread identity plus an opaque token.  A thread
    that already owns the resource may call ``reserve_*()`` again
    (reentrant/nested acquisition) and receives the same token; the internal
    count is incremented.  The resource is fully released only when the count
    returns to zero through matching ``release_*()`` calls with the same token.

    Releasing with a mismatched token or from a different thread is a no-op:
    the other owner's reservation is never affected.
    """

    _MIC = "mic"
    _TTS = "tts"

    def __init__(self) -> None:
        self._cond = threading.Condition()
        # Which resource type currently owns the audio resource.
        self._owner_type: Optional[str] = None  # "mic" | "tts" | None
        # Thread ident of the current owner (for reentrancy checks).
        self._owner_thread: Optional[int] = None
        # Opaque token of the current acquisition.
        self._owner_token: Optional[str] = None
        # Reentrancy count for the current token.
        self._count: int = 0

    # -- public API ---------------------------------------------------------

    def reserve_mic(self, timeout: float = 0.0) -> Optional[str]:
        """Reserve the audio resource for microphone capture.

        Parameters
        ----------
        timeout:
            Seconds to wait if the resource is occupied.  ``0`` (default)
            rejects immediately when another owner holds it.  A positive
            value blocks until the resource is free or the timeout expires.

        Returns
        -------
        str or None
            An opaque token on success, or ``None`` when the reservation could
            not be acquired within ``timeout``.  The same token must be passed
            to ``release_mic()`` to release.
        """
        return self._reserve(self._MIC, timeout)

    def reserve_tts(self, timeout: float = 0.0) -> Optional[str]:
        """Reserve the audio resource for TTS playback.

        Parameters
        ----------
        timeout:
            Seconds to wait if the resource is occupied.  ``0`` (default)
            rejects immediately when another owner holds it.  A positive
            value blocks until the resource is free or the timeout expires.

        Returns
        -------
        str or None
            An opaque token on success, or ``None`` when the reservation could
            not be acquired within ``timeout``.  The same token must be passed
            to ``release_tts()`` to release.
        """
        return self._reserve(self._TTS, timeout)

    def release_mic(self, token: Optional[str]) -> bool:
        """Release one microphone reservation.

        Parameters
        ----------
        token:
            The token returned by a previous ``reserve_mic()`` call.

        Returns
        -------
        bool
            ``True`` when the reservation was released, ``False`` when the
            token does not match the current owner (wrong token, wrong thread,
            or already released).
        """
        return self._release(self._MIC, token)

    def release_tts(self, token: Optional[str]) -> bool:
        """Release one TTS reservation.

        Parameters
        ----------
        token:
            The token returned by a previous ``reserve_tts()`` call.

        Returns
        -------
        bool
            ``True`` when the reservation was released, ``False`` when the
            token does not match the current owner (wrong token, wrong thread,
            or already released).
        """
        return self._release(self._TTS, token)

    def is_reserved(self) -> bool:
        """Return ``True`` when either ``mic`` or ``tts`` holds the resource."""
        with self._cond:
            return self._owner_type is not None

    def who_is_reserved(self) -> Optional[str]:
        """Return ``"mic"``, ``"tts"``, or ``None`` when the resource is free."""
        with self._cond:
            return self._owner_type

    # -- context managers ---------------------------------------------------

    @contextmanager
    def mic_reserved(self, timeout: float = 0.0):
        """Context manager for microphone reservation.

        Acquires the mic reservation on entry and releases it on exit, even
        when an exception is raised inside the block.

        Example::

            with coordinator.mic_reserved():
                transcript = voice.listen(settings)

        Raises
        ------
        RuntimeError
            When the reservation cannot be acquired within ``timeout``.
        """
        token = self.reserve_mic(timeout)
        if token is None:
            raise RuntimeError(
                "could not acquire microphone reservation: audio resource is "
                f"occupied by {self.who_is_reserved()}"
            )
        try:
            yield token
        finally:
            self.release_mic(token)

    @contextmanager
    def tts_reserved(self, timeout: float = 0.0):
        """Context manager for TTS reservation.

        Acquires the TTS reservation on entry and releases it on exit, even
        when an exception is raised inside the block.

        Example::

            with coordinator.tts_reserved():
                speech_output.speak(reply)

        Raises
        ------
        RuntimeError
            When the reservation cannot be acquired within ``timeout``.
        """
        token = self.reserve_tts(timeout)
        if token is None:
            raise RuntimeError(
                "could not acquire TTS reservation: audio resource is "
                f"occupied by {self.who_is_reserved()}"
            )
        try:
            yield token
        finally:
            self.release_tts(token)

    # -- internal -----------------------------------------------------------

    def _reserve(self, owner_type: str, timeout: float) -> Optional[str]:
        """Internal: attempt to acquire the resource for *owner_type*.

        Returns an opaque token on success, ``None`` on failure.

        A thread that already owns the resource may re-acquire the *same*
        owner type (reentrant/nested acquisition).  A thread holding one
        type may not acquire the other type — ``mic`` and ``tts`` are
        mutually exclusive regardless of thread.
        """
        current_thread = threading.get_ident()

        with self._cond:
            # Same thread, same resource type: reentrant acquisition.
            if (
                self._owner_thread == current_thread
                and self._owner_type == owner_type
            ):
                self._count += 1
                return self._owner_token  # type: ignore[return-value]

            # Resource is occupied by any thread, any type:
            #   - Different thread, same type      → occupied (mutual exclusion)
            #   - Different thread, different type → occupied (mutual exclusion)
            #   - Same thread, different type      → occupied (no mic+tts overlap)
            if self._owner_type is not None:
                if timeout <= 0:
                    return None
                deadline = time.monotonic() + timeout
                remaining = timeout
                while self._owner_type is not None:
                    if remaining <= 0:
                        return None
                    self._cond.wait(timeout=remaining)
                    remaining = deadline - time.monotonic()

            # Resource is free: take it.
            token = uuid.uuid4().hex
            self._owner_type = owner_type
            self._owner_thread = current_thread
            self._owner_token = token
            self._count = 1
            return token

    def _release(self, owner_type: str, token: Optional[str]) -> bool:
        """Internal: release one reservation for *owner_type*.

        Returns ``True`` when the reservation was released, ``False`` when the
        token does not match the current owner (wrong token, wrong thread, or
        already released).
        """
        current_thread = threading.get_ident()

        with self._cond:
            if (
                self._owner_type != owner_type
                or self._owner_thread != current_thread
                or self._owner_token != token
                or self._count == 0
            ):
                return False
            self._count -= 1
            if self._count == 0:
                self._owner_type = None
                self._owner_thread = None
                self._owner_token = None
                # Notify all waiters so any thread blocked in _reserve can
                # re-check the predicate and acquire the now-free resource.
                self._cond.notify_all()
            return True
