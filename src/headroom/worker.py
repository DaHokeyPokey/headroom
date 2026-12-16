"""The background refresh: archive, read, store, and limit steps on a timer, off the UI thread."""

import hashlib
import json
import logging
import os
import threading
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from headroom import store
from headroom.archive import Stopped, archive_sessions
from headroom.limits import LimitReading, LimitTracker
from headroom.paths import is_link, is_link_entry
from headroom.sessions import READ_RULES, project_key, project_name, read_pi_rows, read_token_rows, recorded_cwd

log = logging.getLogger(__name__)

REFRESH_MS = 60_000
WEEK = timedelta(days=7)
PI_FOLDER = "pi"  # Pi's sessions are archived here, so no archived Claude Code file moves (AID-015)
CLOSE_CHOICES = ("hide", "quit")  # what closing the window does once the owner has answered (D-079)


class Refresh(NamedTuple):
    """One refresh's results for the pages: counts, paths, and readings, never conversation text."""

    refreshed_at: datetime | None  # UTC; the token cards' last-updated time (D-030), None before a good token read
    totals: tuple[int, int, int, int, int]  # as store.token_totals
    by_slice: tuple[datetime, list]  # (anchor, rows): store.tokens_by_slice from that anchor, always read together
    by_day: list  # as store.tokens_by_day; the Projects tab filters it in memory (AID-028)
    by_project: list  # as store.tokens_by_project
    limits: dict[str, LimitReading | None]
    limit_file_state: str  # LimitTracker.file_state
    codex_limits: dict[str, LimitReading | None]  # Codex's, from Pi's codex-limit-last.json (D-070)
    codex_file_state: str  # the Codex LimitTracker's file_state
    format_problems: int  # lines across the archive that failed the format check (D-022)
    archive_error: str | None = None  # the error type when the archive part failed; tokens are then the last good
    copy_failures: int = 0  # Claude Code and Pi folders or files not listed or copied, summed from archive_sessions
    in_progress: bool = False  # sent before the copy and read: new limit readings, the rest as last finished (AID-062)
    projects: list | tuple = ()  # as store.project_paths, read with the tokens; also projects without tokens (AID-066)


class RefreshWorker(QObject):
    """Move it to a QThread and start it from that thread's started signal. Every tick then runs on that one thread,
    one at a time, so archive runs never overlap (CSC-005)."""

    refreshed = Signal(object)  # a Refresh: each refresh sends one in progress, then the finished one (AID-062)
    failed = Signal(str)  # the error type only: an error message could quote file contents
    close_choice_loaded = Signal(str)  # a CLOSE_CHOICES value, or "" when not answered yet (AID-048)
    tracked_projects_loaded = Signal(object)  # a list of the tracked projects' keys, empty when none (AID-063)

    def __init__(
        self, source: Path, pi_source: Path, archive: Path, db_path: Path, status_path: Path, codex_path: Path,
        interval_ms: int = REFRESH_MS,
    ):
        super().__init__()
        self._source = source
        self._pi_source = pi_source
        self._archive = archive
        self._db_path = db_path
        self._status_path = status_path
        self._codex_path = codex_path
        self._settings = db_path.with_name("settings.json")  # the close choice, in the app folder (AID-048)
        # settings.json's valid settings, loaded at the start and kept as saved (AID-063). None when the file was there
        # but could not be read, so a save reads it again first (AID-065).
        self._saved: dict | None = {}
        self._interval_ms = interval_ms
        self._timer: QTimer | None = None
        self._con = None
        self._limits: LimitTracker | None = None
        self._codex_limits: LimitTracker | None = None
        self._seen: dict[Path, tuple[int, int, str | None]] = {}  # archived file -> (modified ns, size, digest)
        self._problems: dict[Path, int] = {}  # archived file -> format problems when last read
        self._cwds: dict[Path, str | None] = {}  # archived Claude Code file -> recorded cwd when last read (AID-037)
        self._rebuild = False  # set when files were read under other READ_RULES; cleared once a rebuild commits
        self._legacy_rows = False  # token rows with no checkpoints; they wait for the archive, then are rebuilt
        # The last good token read: (time, totals, by slice, by day, by project, project paths).
        self._tokens: tuple | None = None
        self._finished: Refresh | None = None  # the last refresh that ended without an error or a stop
        # Set from the UI thread as the app quits, so a refresh in progress ends between files (AID-056).
        self.stopping = threading.Event()

    @Slot()
    def start(self) -> None:
        """Send the saved settings, then refresh now and on every tick."""
        try:
            self._saved = _load_settings(self._settings)
        except OSError as exc:  # nothing applies this run, but nothing is lost: a save reads the file again (AID-065)
            log.warning("No close choice or tracked projects: settings.json can't be read: %s", type(exc).__name__)
            self._saved = None
        loaded = self._saved or {}
        self.close_choice_loaded.emit(loaded.get("on_close", ""))
        self.tracked_projects_loaded.emit(list(loaded.get("tracked_projects", [])))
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

    @Slot(str)
    def save_close_choice(self, choice: str) -> None:
        """Save the owner's close choice. Queued from the window, so it runs on this thread, and before a stop sent
        after it (AID-048). A failure is logged and leaves settings.json as it was, so the next start loads the last
        saved choice, or the next close asks when none was saved."""
        try:
            self._save_setting("on_close", choice)
        except OSError as exc:
            log.warning("The close choice was not saved: %s", type(exc).__name__)

    @Slot(object)
    def save_tracked_projects(self, keys: list[str]) -> None:
        """Save the project keys the owner tracks, queued from the window as the close choice is (AID-063). A failure
        is logged and leaves settings.json as it was."""
        try:
            self._save_setting("tracked_projects", list(keys))
        except OSError as exc:
            log.warning("The tracked projects were not saved: %s", type(exc).__name__)

    def _save_setting(self, key: str, value) -> None:
        """Write settings.json whole, with this setting and the others as last loaded or saved, so saving one never
        drops another (AID-063). They count as saved only once the write succeeds, so a later save never writes a
        value whose own save failed (PR #31 review R3). A file the start could not read is read again first, and
        while it still can't be, the OSError leaves it as it is (AID-065)."""
        saved = self._saved if self._saved is not None else _load_settings(self._settings)
        candidate = {**saved, key: value}
        _save_settings(self._settings, candidate)
        self._saved = candidate

    @Slot()
    def run_cycle(self) -> None:
        try:
            result = self._cycle()
        except Stopped:  # rolled back as a failure is, but nothing to show: the app is quitting (AID-056)
            log.info("Refresh stopped early: Headroom is quitting")
            return
        except Exception as exc:  # one failed refresh must not stop the next
            log.error("Refresh failed: %s", type(exc).__name__)
            self.failed.emit(type(exc).__name__)
            return
        self.refreshed.emit(result)

    def _open(self) -> None:
        """Open the database, limit trackers, and saved file state on the worker's thread. Nothing is kept unless
        all of it succeeds, so a failure is retried in full on the next tick."""
        con = store.connect(self._db_path)
        try:
            limits = LimitTracker(con, self._status_path)
            # ~/.pi is checked too, as for Pi's sessions: nothing below a linked ~/.pi is read (PR #13 review 2).
            codex_limits = LimitTracker(con, self._codex_path, table="codex_limit_snapshot", folders=2)
            saved = store.read_files(con)
            # A database from before archived_file (D-048) has rows but no checkpoints to show what the archive held,
            # so a missing or linked archive would look empty and the rebuild would drop rows (PR #3 review 5).
            legacy_rows = not saved and any(store.token_totals(con))
        except Exception:
            con.close()
            raise
        self._con, self._limits, self._codex_limits, self._legacy_rows = con, limits, codex_limits, legacy_rows
        # Rules can change how a response is keyed, and an upsert never removes the old row, so files read under
        # other rules mean the token rows are rebuilt from the archive (D-049), by the first refresh that commits.
        # So do no checkpoints: a database from before archived_file (D-048) can hold rows the archive no longer
        # gives. On a new database the rebuild clears an empty table (PR #3 review 4).
        self._rebuild = not saved or any(rules != READ_RULES for _, _, _, rules, _ in saved.values())
        # What earlier runs read, so a restart reads only new or changed files (D-048).
        for rel, (mtime_ns, size, problems, _, digest) in saved.items():
            self._seen[self._archive / rel] = (mtime_ns, size, digest)
            self._problems[self._archive / rel] = problems

    def _cycle(self) -> Refresh:
        if self._con is None:
            self._open()
        # First, so the limit cards fill while a long copy or rebuild runs (AID-062). Each read is guarded, so a failing
        # one stops neither the other nor the copy: Claude Code deletes its old session files. The weekly reset anchors
        # the token slices (AID-022); this anchor is for the send below.
        limits, limit_error = _read_limits(self._limits)
        codex_limits, codex_error = _read_limits(self._codex_limits)
        anchor = _week_end(limits["seven_day"], datetime.now(UTC))
        readings = {
            "limits": limits, "limit_file_state": self._limits.file_state,
            "codex_limits": codex_limits, "codex_file_state": self._codex_limits.file_state,
        }
        # Tokens and the banner's counts stay as the last finished refresh had them, so nothing flickers meanwhile.
        last = self._finished or self._result(anchor, readings, None, 0)
        self.refreshed.emit(last._replace(**readings, in_progress=True))
        archive_error, copy_failures = None, 0
        try:
            if self._legacy_rows:  # checked before copying, which would make a new archive in place of a missing one
                _require_archive(self._archive)
            # Set before the scan, so a failed scan still shows that the copy was incomplete (PR #3 review 5).
            _, copy_failures = archive_sessions(self._source, self._archive, self.stopping)
            copy_failures += self._archive_pi()
            self._read_archive()
        except Stopped:
            raise
        except Exception as exc:  # limits have their own file, so an archive failure must not stop them (review 4)
            log.error("Archive refresh failed: %s", type(exc).__name__)
            archive_error = type(exc).__name__
        if limit_error or codex_error:  # reported once the copy is done, as when the limits were read after it
            raise limit_error or codex_error
        # Taken again after the copy and read, which can take minutes, so the week moves on past a reset passed
        # meanwhile and holds the lines just read (PR #30 review R1). The weekly reading is still the one read first.
        now = datetime.now(UTC)
        anchor = _week_end(limits["seven_day"], now)
        if archive_error is None:
            try:
                con = self._con
                self._tokens = (
                    now,
                    store.token_totals(con),
                    (anchor, store.tokens_by_slice(con, anchor)),
                    store.tokens_by_day(con),
                    store.tokens_by_project(con),
                    store.project_paths(con),
                )
            except Exception as exc:  # as above: the last good token read stays
                log.error("Archive refresh failed: %s", type(exc).__name__)
                archive_error = type(exc).__name__
        self._finished = self._result(anchor, readings, archive_error, copy_failures)
        return self._finished

    def _result(self, anchor: datetime, readings: dict, archive_error: str | None, copy_failures: int) -> Refresh:
        """A Refresh with these limit readings and the last good token read, or no tokens before one commits."""
        no_tokens = (None, (0, 0, 0, 0, 0), (anchor, []), [], [], [])
        refreshed_at, totals, by_slice, by_day, by_project, projects = self._tokens or no_tokens
        return Refresh(
            refreshed_at=refreshed_at,
            totals=totals,
            by_slice=by_slice,
            by_day=by_day,
            by_project=by_project,
            **readings,
            format_problems=sum(self._problems.values()),
            archive_error=archive_error,
            copy_failures=copy_failures,
            projects=projects,
        )

    def _archive_pi(self) -> int:
        """Copy Pi's sessions into archive/pi, as archive_sessions. Returns the failures."""
        # ~/.pi, then agent, then sessions, so nothing below a link or a failed lookup is looked at (PR #13 review 1).
        # Only a missing folder means Pi is not installed (AID-018); a broken link is there, so it is refused.
        for folder in (self._pi_source.parent.parent, self._pi_source.parent, self._pi_source):
            try:
                if is_link_entry(folder.lstat()):
                    log.warning("Archive skipped: %s is a link", folder.name)
                    return 1
            except FileNotFoundError:
                return 0
            except OSError as exc:
                log.warning("Could not inspect %s: %s", folder.name, type(exc).__name__)
                return 1
        # archive_sessions checks only archive/pi and archive above its target, so the app folder is checked here
        # (AID-017).
        if is_link(self._archive.parent):
            log.warning("Archive skipped: %s is a link", self._archive.parent.name)
            return 1
        return archive_sessions(self._pi_source, self._archive / PI_FOLDER, self.stopping)[1]

    def _read_archive(self) -> None:
        """Read new or changed archived files into the database, or raise."""
        files = [(path, _version(path)) for path in self._until_stopped(_archived_files(self._archive))]
        # The archive never deletes, so a file read before and missing now means the scan missed it or the archive
        # lost it. A rebuild would drop its rows, and any refresh would show the archive as whole, so it fails (D-051).
        scanned = {path for path, _ in files}
        missing = sum(path not in scanned for path in self._seen)
        if missing:
            log.warning("Refresh stopped: %d archived file(s) read before are missing from the scan", missing)
            raise OSError("archived files missing from the scan")
        changed = [(path, version) for path, version in files if self._seen.get(path, (None, None))[:2] != version]
        # An upsert adds or replaces rows but never removes one, so a file rewritten rather than appended to could
        # leave rows for responses it no longer holds. Files can share a response's rows, so all are rebuilt (D-049).
        rewritten = any(
            path in self._seen and not _appended(path, version, self._seen[path])
            for path, version in self._until_stopped(changed)
        )
        # Windows paths match their checkpoints in any letter case, but a folder renamed only in case would group its
        # files and name its fallback project two ways (D-076), so it rebuilds under the new name (PR #18 review 1).
        spelled = {str(path) for path in self._seen}
        respelled = any(path in self._seen and str(path) not in spelled for path, _ in files)
        if self._rebuild:
            log.warning("Files were read under other rules or none are recorded, so token rows are rebuilt")
        elif rewritten:
            log.warning("An archived file was rewritten, so token rows are rebuilt from the archive")
        elif respelled:
            log.warning("An archived folder or file was renamed in letter case only, so token rows are rebuilt")
        rebuild = self._rebuild or rewritten or respelled
        # A file with no recorded cwd counts under what its folder's files record (D-076), so the same projects come
        # from one refresh or several: a change that moves rows already stored for such a file rebuilds (AID-037).
        if not rebuild:
            cwds = self._earlier_cwds(changed)
            later = {**cwds, **self._recorded_cwds(changed)}
            after = _projects(self._archive, later)
            if any(after[path] != project for path, project in _projects(self._archive, cwds).items()):
                log.warning("A file without a recorded cwd changed project, so token rows are rebuilt")
                rebuild = True
        if rebuild:
            changed = files
            later = self._recorded_cwds(files)
        projects = _projects(self._archive, later)
        # Oldest change first, so each project's label is its path as recorded last (D-077, AID-036). Only the files
        # read are sorted, so an idle refresh sorts nothing.
        changed = sorted(changed, key=lambda file: (file[1][0], file[0]))
        seen, problems = ({}, {}) if rebuild else (dict(self._seen), dict(self._problems))
        if self.stopping.is_set():  # the last file's lookup may have been the one in hand
            raise Stopped
        # One transaction for the clear and every file's rows and checkpoint, so a failure leaves the database and
        # this cache as they were, and the next refresh starts from the same point (D-050).
        self._con.begin()
        try:
            if rebuild:
                store.clear_token_rows(self._con)
            # A stop is rolled back below, so no checkpoint or partial row is kept.
            for path, version in self._until_stopped(changed):
                rel = path.relative_to(self._archive)
                pi = _pi_folder(rel.parts[0])
                parsed = read_pi_rows(path) if pi else read_token_rows(self._archive, path)
                rows = parsed.rows
                if not pi and parsed.cwd is None:
                    rows = [row._replace(project=projects[path]) for row in rows]
                store.add_token_rows(self._con, rows)
                store.save_project_cwd(self._con, parsed.cwd)
                # A row from a last line with no newline vanishes if text is appended without one, so such a file
                # gets no digest and its next change rebuilds (D-050). Cut-off last lines give no row and are fine.
                digest = None if parsed.open_row else _digest(path, version[1])
                # Its rows, digest, and append check each opened the file, so a change since the scan means they may
                # describe different bytes. Nothing is saved, and the next refresh reads it again (D-051).
                # shortcut: a rewrite keeping both size and modified time is not seen, as by every check here.
                if _version(path) != version:
                    log.warning("%s changed while it was read, so the refresh is tried again", rel.as_posix())
                    raise OSError("an archived file changed while it was read")
                store.save_read_file(self._con, rel.as_posix(), *version, parsed.problems, READ_RULES, digest)
                seen[path] = (*version, digest)
                problems[path] = parsed.problems
            self._con.commit()
        except Exception:
            self._con.rollback()
            raise
        self._seen, self._problems, self._rebuild, self._legacy_rows = seen, problems, False, False
        self._cwds = later if rebuild else {**self._cwds, **later}
        log.info("Read %d archived session file(s)", len(changed))

    def _recorded_cwds(self, files: list[tuple[Path, tuple[int, int]]]) -> dict[Path, str | None]:
        """Each Claude Code file's recorded cwd, in the bytes the scan found."""
        return {
            path: recorded_cwd(self._archive, path, version[1])
            for path, version in self._until_stopped(files)
            if not _pi_folder(path.relative_to(self._archive).parts[0])
        }

    def _earlier_cwds(self, changed: list[tuple[Path, tuple[int, int]]]) -> dict[Path, str | None]:
        """The recorded cwd, as last read, of every file read before in the Claude Code folders the changed files are
        in: kept from earlier refreshes, or after a restart read from the archive up to the size read then."""
        folders = {path.relative_to(self._archive).parts[0] for path, _ in changed}
        folders = {folder for folder in folders if not _pi_folder(folder)}
        return {
            path: self._cwds[path] if path in self._cwds else recorded_cwd(self._archive, path, size)
            for path, (_, size, _) in self._until_stopped(self._seen.items())
            if folders and path.relative_to(self._archive).parts[0] in folders
        }

    def _until_stopped(self, files: Iterable) -> Iterator:
        """files, one at a time, raising Stopped before the next once the app is quitting (AID-056). The file in hand
        finishes first, so no read is cut off partway."""
        for file in files:
            if self.stopping.is_set():
                raise Stopped
            yield file


def _pi_folder(folder: str) -> bool:
    """True for the archive's Pi folder in any letter case: Windows matches a folder renamed only in case to its
    checkpoints, and the scan gives the new spelling (PR #18 review 2)."""
    return folder.lower() == PI_FOLDER


def _projects(archive: Path, cwds: dict[Path, str | None]) -> dict[Path, str]:
    """Each Claude Code file's project: its recorded cwd's key, or for a file without one, the key that every file
    in its archive folder that records one agrees on, else the folder's name (D-076). cwds holds whole folders."""
    agreed: dict[str, set[str]] = {}
    for path, cwd in cwds.items():
        keys = agreed.setdefault(path.relative_to(archive).parts[0], set())
        if cwd is not None:
            keys.add(project_key(cwd))
    projects = {}
    for path, cwd in cwds.items():
        folder = path.relative_to(archive).parts[0]
        if cwd is not None:
            projects[path] = project_key(cwd)
        elif len(agreed[folder]) == 1:
            [projects[path]] = agreed[folder]
        else:
            projects[path] = project_name(folder)
    return projects


def _week_end(weekly: LimitReading | None, now: datetime) -> datetime:
    """The end of the current weekly window: the weekly reset, moved on by whole weeks while it is not after now
    (D-026 keeps showing a passed reading), or now before any weekly reading (AID-022)."""
    if weekly is None:
        return now
    end = weekly.resets_at
    while end <= now:
        end += WEEK
    return end


def _read_limits(tracker: LimitTracker) -> tuple[dict[str, LimitReading | None], Exception | None]:
    """The tracker's readings and no error, or on a failure its last good readings and the error, so the refresh goes
    on to the copy (AID-062)."""
    try:
        return tracker.refresh(), None
    except Exception as exc:
        return tracker.last(), exc


def _version(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size


def _appended(path: Path, version: tuple[int, int], seen: tuple[int, int, str | None]) -> bool:
    """True when the file still starts with exactly the bytes read before: an append, not a rewrite. A file read
    before digests were kept (D-048) cannot be checked, so its first change counts as a rewrite."""
    _, old_size, digest = seen
    return digest is not None and version[1] >= old_size and _digest(path, old_size) == digest


def _digest(path: Path, size: int) -> str:
    """SHA-256 of the file's first size bytes."""
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        while size > 0 and (chunk := f.read(min(size, 1 << 20))):
            sha.update(chunk)
            size -= len(chunk)
    return sha.hexdigest()


def _archived_files(archive: Path) -> Iterator[Path]:
    """Every archived *.jsonl file, without following links, as the archive itself does (D-033). Only confirmed
    links are skipped: a folder or entry that cannot be listed or inspected fails the refresh, so neither a refresh
    nor a rebuild quietly misses files (D-050)."""
    # The copier's root rule: never through a linked archive or app folder.
    try:
        if _confirmed_link(archive.parent) or _confirmed_link(archive):
            return
    except FileNotFoundError:  # not created until the first copy
        return
    for dirpath, dirnames, filenames in os.walk(archive, onerror=_raise):
        here = Path(dirpath)
        # os.walk follows junctions on Windows, so linked folders are pruned here.
        dirnames[:] = [d for d in dirnames if not _confirmed_link(here / d)]
        for name in filenames:
            path = here / name
            if name.endswith(".jsonl") and not _confirmed_link(path):
                yield path


def _confirmed_link(path: Path) -> bool:
    """A symlink, junction, or other reparse point. Unlike paths.is_link, an entry that cannot be inspected raises
    instead of counting as a link."""
    return is_link_entry(path.lstat())


def _require_archive(archive: Path) -> None:
    """Raise unless the app and archive folders are there and are not links, so a scan sees what was archived."""
    try:
        present = all(not _confirmed_link(folder) and folder.is_dir() for folder in (archive.parent, archive))
    except FileNotFoundError:
        present = False
    if not present:
        log.warning("Token rows are kept until the archive folder is back")
        raise OSError("the archive folder is missing or is a link")


def _raise(exc: OSError) -> None:
    raise exc


def _load_settings(path: Path) -> dict:
    """settings.json's valid settings, each checked on its own. A missing or linked file, or one whose text is not
    valid settings, has none, so the close choice counts as not answered, and the next close asks again (AID-048),
    nothing is tracked (AID-063), and a save writes over it. Any other OSError means the file is there but can't be
    read now, so it is raised, and nothing is written over settings never seen (AID-065). Logs give the error type
    only, never the file's text."""
    try:
        if is_link_entry(path.lstat()):
            log.warning("No close choice or tracked projects: settings.json is a link, so it is not read")  # D-033
            return {}
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:  # no file is no problem: nothing was saved yet
        log.info("No saved close choice: FileNotFoundError")
        return {}
    # Very deep nesting raises RecursionError, which must not stop start() before its timer (PR #20 review R1).
    except (ValueError, RecursionError) as exc:
        log.info("No saved close choice: %s", type(exc).__name__)
        log.warning("No projects are tracked: settings.json is not valid settings: %s", type(exc).__name__)
        return {}
    settings = {}
    if saved.get("on_close") in CLOSE_CHOICES:
        settings["on_close"] = saved["on_close"]
    else:
        log.info("No saved close choice")
    tracked = saved.get("tracked_projects", [])  # missing in a file saved before tracking (D-086)
    if isinstance(tracked, list) and all(isinstance(key, str) for key in tracked):
        settings["tracked_projects"] = tracked
    else:
        log.warning("No projects are tracked: the saved tracked projects are not a list of project keys")
    return settings


def _save_settings(path: Path, settings: dict) -> None:
    """Write every setting through a temporary file and a replace, as the archive copies (D-033)."""
    if is_link(path.parent):
        raise OSError("the app folder is a link")
    # A leftover is removed first (unlink deletes a link itself, never its target), then the file is created
    # exclusively, so a link planted at the temp path is never followed. os.replace swaps a linked settings.json
    # itself, never its target.
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            json.dump(settings, f)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
