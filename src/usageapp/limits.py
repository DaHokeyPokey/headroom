"""Read the 5-hour and weekly limits from Claude Code's statusline-last.json.

statusline.js saves that file with a plain write, so a read can land mid-write.
Anything that is not a valid reading keeps the last good one.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import duckdb

from usageapp import store
from usageapp.paths import is_link

WINDOWS = ("five_hour", "seven_day")


class LimitReading(NamedTuple):
    updated_at: datetime  # when Claude Code last wrote the status file, so the stamp shows the data's age (D-030)
    used_percentage: float
    resets_at: datetime


class LimitTracker:
    """Holds the last good reading per window and records a snapshot when a value changes."""

    def __init__(self, con: duckdb.DuckDBPyConnection, path: Path):
        self._con = con
        self._path = path
        self.file_found = False  # Story 003 shows "statusline-last.json not found" when this is False (D-031)
        # After a restart, the last stored readings stand until a good file is read.
        self._last = {window: _stored(con, window) for window in WINDOWS}

    def refresh(self) -> dict[str, LimitReading | None]:
        """The latest good reading per window. A passed reset time is still returned (D-026)."""
        # A linked status file or .claude folder is refused, so it counts as not found.
        if is_link(self._path) or is_link(self._path.parent):
            self.file_found = False
            return dict(self._last)
        self.file_found = self._path.is_file()
        try:
            written = datetime.fromtimestamp(self._path.stat().st_mtime, UTC)
            limits = json.loads(self._path.read_text(encoding="utf-8"))["rate_limits"]
        except (OSError, ValueError, KeyError, TypeError):
            return dict(self._last)
        for window in WINDOWS:
            fresh = _reading(limits, window, written)
            if fresh is None:
                continue
            last = self._last[window]
            if last is None or last[1:] != fresh[1:]:
                store.add_limit_reading(self._con, written, window, fresh.used_percentage, fresh.resets_at)
            self._last[window] = fresh
        return dict(self._last)


def _stored(con: duckdb.DuckDBPyConnection, window: str) -> LimitReading | None:
    found = store.latest_limit_reading(con, window)
    return LimitReading(*found) if found else None


def _reading(limits: object, window: str, written: datetime) -> LimitReading | None:
    """A valid reading for one window, or None. The file is untrusted input."""
    entry = limits.get(window) if isinstance(limits, dict) else None
    if not isinstance(entry, dict):
        return None
    used, resets = entry.get("used_percentage"), entry.get("resets_at")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    if type(resets) not in (int, float) or resets <= 0:
        return None
    try:
        resets_at = datetime.fromtimestamp(resets, UTC)  # Unix seconds, as Claude Code writes it
    except (OverflowError, OSError, ValueError):
        return None
    return LimitReading(written, float(used), resets_at)
