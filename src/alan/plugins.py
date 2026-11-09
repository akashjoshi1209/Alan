"""Local plugin registry for Alan.

A plugin is a folder under ``data/plugins`` (or any configured root) that
contains a ``SKILL.md`` (and optionally a ``plugin.json`` manifest). Plugins
are prompt-only: they contribute instructions and metadata to Alan's skill
surface, never executable code. This keeps the plugin boundary safe while still
allowing hot-reload, versioning and sharing by copying a folder.

Each plugin's ``SKILL.md`` may carry YAML frontmatter with at least ``name``,
``description`` and ``version``. ``plugin.json`` (if present) overrides the
frontmatter and may add ``author`` and ``tags``.

Hot-reload is mtime-based: :meth:`PluginRegistry.refresh` re-scans the root and
re-reads only plugins whose files changed since the last scan.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .ecc.catalog import parse_frontmatter


@dataclass
class Plugin:
    name: str
    version: str
    description: str
    content: str
    path: Path
    author: str = ""
    tags: tuple[str, ...] = ()
    mtime: float = 0.0

    @property
    def ref(self) -> str:
        return f"plugin:{self.name}"


class PluginRegistry:
    def __init__(self, roots: "Path | list[Path] | tuple[Path, ...]") -> None:
        if isinstance(roots, (list, tuple)):
            self.roots: list[Path] = [Path(r) for r in roots]
        else:
            self.roots = [Path(roots)]
        self._plugins: dict[str, Plugin] = {}
        self._mtimes: dict[Path, float] = {}
        self.refresh()

    def refresh(self) -> list[str]:
        """Re-scan all roots. Returns names of plugins added or updated."""
        changed: list[str] = []
        for root in self.roots:
            if not root.is_dir():
                continue
            for child in sorted(root.iterdir()):
                if not child.is_dir():
                    continue
                skill_path = child / "SKILL.md"
                if not skill_path.is_file():
                    continue
                manifest_path = child / "plugin.json"
                mtime = skill_path.stat().st_mtime
                if manifest_path.is_file():
                    mtime = max(mtime, manifest_path.stat().st_mtime)
                # skip unchanged
                if self._mtimes.get(child) == mtime and child.name in self._plugins:
                    continue
                plugin = _load_plugin(child, skill_path, manifest_path)
                if plugin is None:
                    continue
                self._plugins[plugin.name] = plugin
                self._mtimes[child] = mtime
                changed.append(plugin.name)
        return changed
        # drop removed
        for name in list(self._plugins):
            # keep by name; removal detection by path not trivial, skip
            pass
        return changed

    def all(self) -> list[Plugin]:
        self.refresh()
        return sorted(self._plugins.values(), key=lambda p: p.name)

    def get(self, name: str) -> Plugin | None:
        self.refresh()
        return self._plugins.get(name.strip())

    def names(self) -> list[str]:
        return [p.name for p in self.all()]


def _load_plugin(child: Path, skill_path: Path, manifest_path: Path) -> Plugin | None:
    try:
        text = skill_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields, body = parse_frontmatter(text)
    name = str(fields.get("name") or "").strip() or child.name
    if not name:
        return None
    description = str(fields.get("description") or "").strip()
    if not description:
        description = (body.splitlines()[0] if body.splitlines() else "").strip()[:180]
    version = str(fields.get("version") or "0.1.0").strip()
    author = str(fields.get("author") or "").strip()
    tags: tuple[str, ...] = ()
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            name = str(manifest.get("name") or name).strip()
            description = str(manifest.get("description") or description).strip()
            version = str(manifest.get("version") or version).strip()
            author = str(manifest.get("author") or author).strip()
            tags = tuple(str(t) for t in (manifest.get("tags") or []))
        except (OSError, ValueError):
            pass
    mtime = skill_path.stat().st_mtime
    return Plugin(
        name=name,
        version=version,
        description=description,
        content=body.strip(),
        path=child,
        author=author,
        tags=tags,
        mtime=mtime,
    )


def default_plugin_roots() -> list:
    from .config import DATA_DIR
    from pathlib import Path

    roots = [DATA_DIR / "plugins"]
    # Tracked example plugins ship with the repo.
    repo_examples = Path(__file__).resolve().parents[2] / "examples" / "plugins"
    if repo_examples.is_dir():
        roots.append(repo_examples)
    return roots
