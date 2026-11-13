"""The background refresh: archive, read, store, and limit steps on a timer, off the UI thread."""

import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from usageapp import store
from usageapp.archive import archive_sessions
from usageapp.limits import LimitReading, LimitTracker
from usageapp.paths import is_link
from usageapp.sessions import READ_RULES, read_token_rows

log = logging.getLogger(__name__)

REFRESH_MS = 60_000


class Refresh(NamedTuple):
    """One refresh's results for the pages: counts, paths, and readings, never conversation text."""

    refreshed_at: datetime  # UTC; the token cards' last-updated time (D-030)
    totals: tuple[int, int, int, int, int]  # as store.token_totals
    by_day: list  # as store.tokens_by_day
    by_project: list  # as store.tokens_by_project
    limits: dict[str, LimitReading | None]
    limit_file_state: str  # LimitTracker.file_state
    format_problems: int  # lines across the archive that failed the format check (D-022)


class RefreshWorker(QObject):
    """Move it to a QThread and start it from that thread's started signal. Every tick then runs on that one thread,
    one at a time, so archive runs never overlap (CSC-005)."""

    refreshed = Signal(object)  # a Refresh
    failed = Signal(str)  # the error type only: an error message could quote file contents

    def __init__(self, source: Path, archive: Path, db_path: Path, status_path: Path, interval_ms: int = REFRESH_MS):
        super().__init__()
        self._source = source
        self._archive = archive
        self._db_path = db_path
        self._status_path = status_path
        self._interval_ms = interval_ms
        self._timer: QTimer | None = None
        self._con = None
        self._limits: LimitTracker | None = None
        self._seen: dict[Path, tuple[int, int]] = {}  # archived file -> (modified time ns, size) when last read
        self._problems: dict[Path, int] = {}  # archived file -> format problems when last read

    @Slot()
    def start(self) -> None:
        """Refresh now, then on every tick."""
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.run_cycle)
        self._timer.start(self._interval_ms)
        self.run_cycle()

    @Slot()
    def stop(self) -> None:
        """Stop the timer and close the database. Call it on the worker's thread, before that thread quits."""
        if self._timer is not None:
            self._timer.stop()
        if self._con is not None:
            self._con.close()
            self._con = None

    @Slot()
    def run_cycle(self) -> None:
        try:
            result = self._cycle()
        except Exception as exc:  # one failed refresh must not stop the next
            log.error("Refresh failed: %s", type(exc).__name__)
            self.failed.emit(type(exc).__name__)
            return
        self.refreshed.emit(result)

    def _open(self) -> None:
        """Open the database, limit tracker, and saved file state on the worker's thread. Nothing is kept unless
        all of it succeeds, so a failure is retried in full on the next tick."""
        con = store.connect(self._db_path)
        try:
            limits = LimitTracker(con, self._status_path)
            # What earlier runs read under the same rules, so a restart reads only new or changed files (D-048).
            saved = store.read_files(con, READ_RULES)
        except Exception:
            con.close()
            raise
        self._con, self._limits = con, limits
        for rel, (mtime_ns, size, problems) in saved.items():
            self._seen[self._archive / rel] = (mtime_ns, size)
            self._problems[self._archive / rel] = problems

    def _cycle(self) -> Refresh:
        if self._con is None:
            self._open()
        archive_sessions(self._source, self._archive)
        read = 0
        for path in _archived_files(self._archive):
            st = path.stat()
            version = (st.st_mtime_ns, st.st_size)
            if self._seen.get(path) == version:
                continue
            parsed = read_token_rows(self._archive, path)
            store.add_token_rows(self._con, parsed.rows)
            rel = path.relative_to(self._archive)
            store.save_project_cwd(self._con, rel.parts[0], parsed.cwd)
            # Marked as read only once stored, so a failed refresh reads the file again.
            store.save_read_file(self._con, rel.as_posix(), *version, parsed.problems, READ_RULES)
            self._seen[path] = version
            self._problems[path] = parsed.problems
            read += 1
        log.info("Read %d archived session file(s)", read)
        limits = self._limits.refresh()
        return Refresh(
            refreshed_at=datetime.now(UTC),
            totals=store.token_totals(self._con),
            by_day=store.tokens_by_day(self._con),
            by_project=store.tokens_by_project(self._con),
            limits=limits,
            limit_file_state=self._limits.file_state,
            format_problems=sum(self._problems.values()),
        )


def _archived_files(archive: Path) -> Iterator[Path]:
    """Every archived *.jsonl file, without following links, as the archive itself does (D-033). A folder that
    cannot be listed fails the refresh, so the pages never show a refresh that missed files."""
    # The copier's root rule: never through a linked archive or app folder.
    if is_link(archive) or is_link(archive.parent) or not archive.is_dir():  # not created until the first copy
        return
    for dirpath, dirnames, filenames in os.walk(archive, onerror=_raise):
        here = Path(dirpath)
        # os.walk follows junctions on Windows, so linked folders are pruned here.
        dirnames[:] = [d for d in dirnames if not is_link(here / d)]
        for name in filenames:
            path = here / name
            if name.endswith(".jsonl") and not is_link(path):
                yield path


def _raise(exc: OSError) -> None:
    raise exc
