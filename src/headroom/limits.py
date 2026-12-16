"""Read the 5-hour and weekly limits from a limit file: Claude Code's ~/.claude/statusline-last.json, or Codex's
~/.pi/agent/codex-limit-last.json, which pi/codex-limit-file.js writes in the same rate_limits shape (D-081).

statusline.js saves its file with a plain write, so a read can land mid-write. Anything that is not a valid
reading keeps the last good one. Each file's readings go in their own table (D-083).
"""

import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import duckdb

from headroom import store
from headroom.paths import is_link_entry

WINDOWS = ("five_hour", "seven_day")


class LimitReading(NamedTuple):
    updated_at: datetime  # when the limit file was last written, so the stamp shows the data's age (D-030)
    used_percentage: float
    resets_at: datetime


class LimitTracker:
    """Holds the last good reading per window and records a snapshot when a value changes."""

    def __init__(self, con: duckdb.DuckDBPyConnection, path: Path, table: str = "limit_snapshot", folders: int = 1):
        self._con = con
        self._path = path
        self._table = table  # limit_snapshot for Claude, codex_limit_snapshot for Codex (D-083)
        # The folders above the file that must not be links, outermost first: ~/.claude, or ~/.pi and ~/.pi/agent.
        self._folders = tuple(reversed(path.parents[:folders]))
        # "found", "missing", "refused" (a link, or not a plain file) or "unreadable" (there, but cannot be
        # inspected or read). Story 003 shows "statusline-last.json not found" only for "missing" (D-031).
        self.file_state = "missing"
        # After a restart, the last stored readings stand until a good file is read.
        self._last = {window: _stored(con, window, table) for window in WINDOWS}

    def refresh(self) -> dict[str, LimitReading | None]:
        """The latest good reading per window. A passed reset time is still returned (D-026)."""
        snapshot = self._read()
        if snapshot is None:
            return dict(self._last)
        written, limits = snapshot
        for window in WINDOWS:
            fresh = _reading(limits, window, written)
            if fresh is None:
                continue
            last = self._last[window]
            if last is None or last[1:] != fresh[1:]:
                store.add_limit_reading(
                    self._con, written, window, fresh.used_percentage, fresh.resets_at, self._table
                )
            elif fresh.updated_at != last.updated_at:
                # Same values written again: store the newer time, so a restart shows it too (D-030).
                store.touch_limit_reading(self._con, window, written, self._table)
            self._last[window] = fresh
        return dict(self._last)

    def last(self) -> dict[str, LimitReading | None]:
        """The last good reading per window, as refresh returned it, without reading the file."""
        return dict(self._last)

    def _read(self) -> tuple[datetime, object] | None:
        """The file time and rate_limits from one whole version of the file, or None. Sets file_state."""
        if not self._inspect():
            return None
        try:
            before = self._path.stat()
            text = self._path.read_text(encoding="utf-8")
            after = self._path.stat()
        except FileNotFoundError:
            self.file_state = "missing"
            return None
        except (OSError, ValueError):  # a plain file, but not readable right now
            self.file_state = "unreadable"
            return None
        self.file_state = "found"
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            return None  # rewritten while being read; the next refresh gets one whole version
        try:
            return datetime.fromtimestamp(before.st_mtime, UTC), json.loads(text)["rate_limits"]
        # Very deep nesting raises RecursionError. A file time datetime cannot hold raises OverflowError, OSError
        # or ValueError; like a bad reset time, it keeps the last good reading, and the file stays "found".
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError, OSError):
            return None

    def _inspect(self) -> bool:
        """Check the folders (~/.claude, or ~/.pi then ~/.pi/agent), then the file, with one lstat each. True when
        the file can be read; otherwise sets file_state. Folders go first, so a linked folder is refused even when
        the file is absent, and nothing below it is looked up. Only confirmed links (or a non-file at the file's
        path) are refused; an inspection error is unreadable."""
        for path in (*self._folders, self._path):
            try:
                entry = path.lstat()
            except FileNotFoundError:
                self.file_state = "missing"
                return False
            except OSError:  # there, but cannot even be inspected
                self.file_state = "unreadable"
                return False
            if is_link_entry(entry) or (path == self._path and not stat.S_ISREG(entry.st_mode)):
                self.file_state = "refused"
                return False
        return True


def _stored(con: duckdb.DuckDBPyConnection, window: str, table: str) -> LimitReading | None:
    found = store.latest_limit_reading(con, window, table)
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
        resets_at = datetime.fromtimestamp(resets, UTC)  # Unix seconds, as Claude Code and the companion write it
    except (OverflowError, OSError, ValueError):
        return None
    return LimitReading(written, float(used), resets_at)
