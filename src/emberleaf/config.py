"""Filesystem locations and small helpers shared across Emberleaf."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

from . import APP_ID

_HASH_LIMIT = 8 * 1024 * 1024  # hash at most 8 MiB; plenty to identify a file cheaply


def config_dir() -> Path:
    """``~/.config/emberleaf`` (honouring ``XDG_CONFIG_HOME``), created on demand."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    path = Path(base).expanduser() / APP_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return config_dir() / "state.db"


def resource_dir() -> Path:
    """Directory holding ``icon.svg`` / ``icons/``, both in-tree and when frozen."""
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        return Path(bundled) / "resources"
    return Path(__file__).resolve().parents[2] / "resources"


def icon_path() -> Path | None:
    """Best available application icon: largest PNG, else the master SVG."""
    icons = resource_dir() / "icons"
    for size in (256, 512, 128, 64, 48, 32, 16):
        candidate = icons / f"{size}.png"
        if candidate.is_file():
            return candidate
    svg = resource_dir() / "icon.svg"
    return svg if svg.is_file() else None


def file_hash(path: str | os.PathLike[str]) -> str:
    """Content hash used to remember per-document state across renames/moves.

    Combines the file size with a SHA-256 of (at most) the first 8 MiB, which keeps
    opening large PDFs fast while still surviving a rename.
    """
    path = Path(path)
    digest = hashlib.sha256()
    size = path.stat().st_size
    digest.update(str(size).encode("ascii"))
    with path.open("rb") as handle:
        remaining = _HASH_LIMIT
        while remaining > 0:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()
