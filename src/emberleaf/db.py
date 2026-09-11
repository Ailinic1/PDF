"""Tiny SQLite-backed store for per-file view state, settings and recent files."""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .config import db_path

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_state (
    content_hash TEXT PRIMARY KEY,
    path         TEXT NOT NULL,
    page         INTEGER NOT NULL DEFAULT 0,
    zoom         REAL    NOT NULL DEFAULT 1.0,
    fit_mode     TEXT    NOT NULL DEFAULT 'none',
    updated_at   REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS file_state_path ON file_state(path);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recent (
    path      TEXT PRIMARY KEY,
    opened_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class ViewState:
    """Where the user left off in a document."""

    page: int = 0
    zoom: float = 1.0
    fit_mode: str = "none"


class StateStore:
    """All Emberleaf persistence lives in one small SQLite file."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else db_path()
        self._conn = sqlite3.connect(str(self.path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        # WAL keeps the (tiny) writes from ever blocking the UI thread noticeably.
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:  # pragma: no cover - exotic filesystems
            log.debug("WAL unavailable for %s", self.path)
        self._conn.commit()

    # -- view state ---------------------------------------------------------

    def get_state(self, content_hash: str, path: str | Path | None = None) -> ViewState | None:
        """Look up state by content hash first, then fall back to the path.

        The hash lookup survives renames; the path lookup survives edits that change
        the bytes (such as saving annotations from another viewer).
        """
        row = self._conn.execute(
            "SELECT page, zoom, fit_mode FROM file_state WHERE content_hash = ?",
            (content_hash,),
        ).fetchone()
        if row is None and path is not None:
            row = self._conn.execute(
                "SELECT page, zoom, fit_mode FROM file_state WHERE path = ?"
                " ORDER BY updated_at DESC LIMIT 1",
                (str(Path(path).resolve()),),
            ).fetchone()
        if row is None:
            return None
        return ViewState(page=int(row["page"]), zoom=float(row["zoom"]), fit_mode=row["fit_mode"])

    def save_state(
        self, content_hash: str, path: str | Path, state: ViewState
    ) -> None:
        self._conn.execute(
            "INSERT INTO file_state(content_hash, path, page, zoom, fit_mode, updated_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(content_hash) DO UPDATE SET"
            " path=excluded.path, page=excluded.page, zoom=excluded.zoom,"
            " fit_mode=excluded.fit_mode, updated_at=excluded.updated_at",
            (
                content_hash,
                str(Path(path).resolve()),
                int(state.page),
                float(state.zoom),
                state.fit_mode,
                time.time(),
            ),
        )
        self._conn.commit()

    # -- settings -----------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings(key, value) VALUES(?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self._conn.commit()

    # -- recent files -------------------------------------------------------

    def add_recent(self, path: str | Path, limit: int = 12) -> None:
        self._conn.execute(
            "INSERT INTO recent(path, opened_at) VALUES(?,?)"
            " ON CONFLICT(path) DO UPDATE SET opened_at=excluded.opened_at",
            (str(Path(path).resolve()), time.time()),
        )
        self._conn.execute(
            "DELETE FROM recent WHERE path NOT IN"
            " (SELECT path FROM recent ORDER BY opened_at DESC LIMIT ?)",
            (limit,),
        )
        self._conn.commit()

    def recent_files(self, limit: int = 12) -> list[str]:
        rows = self._conn.execute(
            "SELECT path FROM recent ORDER BY opened_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [row["path"] for row in rows]

    def close(self) -> None:
        self._conn.close()
