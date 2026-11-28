"""The on-disk model catalogue and the ``alan models`` surface.

On the phone there is no app-store model browser: models are GGUF files served
by llama.cpp, and *this* module owns the only knowledge of where they live, how
one arrives, and which one the server should serve. A future APK would call the
same three functions; today the CLI is the manager.

Three rules are as important as the download itself:

* **Nothing half-arrives.** A pull streams to ``<name>.gguf.part`` and is
  renamed only after it completes -- and, when a ``sha256`` was given, only
  after it matches. A dropped connection leaves a ``.part``, never a file the
  server will try to load.
* **A checksum given is a checksum checked.** When the caller knows the digest
  it is verified before the rename; a mismatch deletes the partial and refuses.
  When the caller does not, the download still completes but the caller is told
  authenticity was not verified (see the CLI).
* **"Active" points at something real.** The active model is recorded in a
  one-line state file the bootstrap's ``llama-serve.sh`` reads; a pointer to a
  file that was deleted is ignored rather than honoured into a broken start.
"""

from __future__ import annotations

import hashlib
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..config import DATA_DIR, MODELS_DIR

#: The one file extension this manager recognises as a model. A server that
#: loads GGUF files should never be pointed at anything else.
SUFFIX = ".gguf"

#: One-line state file: the basename of the active model, and nothing else.
_STATE_NAME = "active.txt"


@dataclass(frozen=True)
class ModelEntry:
    """One GGUF on disk."""

    name: str
    path: Path
    size_bytes: int


def models_dir(override: Path | None = None) -> Path:
    """Where models live. ``override`` wins so tests never touch the real dir."""
    if override:
        return Path(override)
    return MODELS_DIR


def state_path(override: Path | None = None) -> Path:
    """The one-line file recording the active model's name."""
    if override:
        return Path(override)
    return DATA_DIR / "models" / _STATE_NAME


def list_local(models_dir_override: Path | None = None) -> list[ModelEntry]:
    """Every model on disk, sorted by name. One unreadable file is skipped."""
    root = models_dir(models_dir_override)
    if not root.is_dir():
        return []
    entries: list[ModelEntry] = []
    for path in sorted(root.glob(f"*{SUFFIX}")):
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            # A file that vanished or is locked is not a reason to fail the
            # whole listing: the other models are still there to choose from.
            continue
        entries.append(ModelEntry(name=path.name, path=path, size_bytes=size))
    return entries


def active(
    models_dir_override: Path | None = None,
    state_override: Path | None = None,
) -> str | None:
    """The active model's filename, or the first on disk, or ``None``.

    A pinned name that no longer exists on disk is *ignored* rather than
    honoured: returning a deleted file would make the next serve attempt fail
    for a reason the user cannot see. That is why the fallback is the first
    entry in ``list_local`` rather than an error.
    """
    root = models_dir(models_dir_override)
    state = state_path(state_override)
    try:
        pinned = state.read_text(encoding="utf-8").strip()
    except OSError:
        pinned = ""
    if pinned and (root / Path(pinned).name).is_file():
        return Path(pinned).name
    entries = list_local(root)
    if entries:
        return entries[0].name
    return None


def use(
    name: str,
    models_dir_override: Path | None = None,
    state_override: Path | None = None,
) -> Path:
    """Pin ``name`` as the active model and return its resolved path.

    Raises :class:`FileNotFoundError` naming what *is* available, so a typo in
    a model name produces a correction rather than a silent no-op -- the state
    file is never written for a model that does not exist.
    """
    root = models_dir(models_dir_override)
    path = root / Path(name).name
    if not path.is_file():
        available = ", ".join(e.name for e in list_local(root)) or "none"
        raise FileNotFoundError(
            f"{path.name!r} is not in {root} (available: {available})"
        )
    state = state_path(state_override)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(path.name + "\n", encoding="utf-8")
    return path


def _sha256(path: Path) -> str:
    """Streaming digest of a file, so a multi-GB model is never held in RAM."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1048576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def filename_from_url(url: str, name: str | None = None) -> str:
    """The destination filename for a download URL, with ``SUFFIX`` ensured.

    A caller-supplied ``name`` wins; otherwise the last path segment of the
    URL (query string stripped) is used. Either way the result always ends in
    ``.gguf`` so a server that globs for that extension can never pick up a
    stray file.
    """
    if name:
        candidate = Path(name).name
    else:
        candidate = Path(url.split("?")[0].rstrip("/")).name
    if not candidate:
        raise ValueError(f"could not derive a filename from {url!r}; pass name=")
    if not candidate.endswith(SUFFIX):
        candidate += SUFFIX
    return candidate


def pull(
    url: str,
    name: str | None = None,
    models_dir_override: Path | None = None,
    sha256: str | None = None,
    progress: Callable[[int, int | None], None] | None = None,
) -> Path:
    """Download a model to the models directory and return its path.

    Streams to ``<dest>.part`` and renames only on success, so a dropped
    connection never leaves a half-file the server would try to load. When
    ``sha256`` is given it is checked before the rename; a mismatch deletes
    the partial and raises. Any failure at all deletes the partial, because a
    leftover ``.part`` is never the right answer.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("model URL must be an http(s) URL with a host")

    root = models_dir(models_dir_override)
    root.mkdir(parents=True, exist_ok=True)
    filename = filename_from_url(url, name)
    dest = root / filename
    partial = dest.with_name(dest.name + ".part")

    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "alan-models"}
        )
        # Model downloads are restricted to HTTP(S) above.
        with urllib.request.urlopen(request, timeout=60) as response:  # nosec B310
            total = int(response.headers.get("Content-Length") or 0) or None
            written = 0
            with partial.open("wb") as out:
                while True:
                    chunk = response.read(262144)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
                    if progress is not None:
                        progress(written, total)

        if sha256 and _sha256(partial).lower() != sha256.strip().lower():
            raise ValueError(
                f"sha256 mismatch for {filename}; the download was discarded"
            )
        os.replace(partial, dest)
    except BaseException:
        # A dropped socket, a cancelled Ctrl-C, a checksum mismatch: every
        # failure leaves the same state -- no ``.part``, no half-file. The
        # caller gets the original exception, not a cleanup error.
        partial.unlink(missing_ok=True)
        raise
    return dest
