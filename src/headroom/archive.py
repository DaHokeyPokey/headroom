"""Copy Claude Code and Pi Agent session files into the local archive. Never deletes from it.

The archive can hold the only copy of a session after its tool removes it,
so every copy goes through a temporary file and an atomic replace.
"""

import logging
import os
import shutil
import stat
import threading
from pathlib import Path

from headroom.paths import is_link, is_link_entry

log = logging.getLogger(__name__)

# Each archived file has one fixed temp name, so runs in this process never overlap.
# A second app copy is stopped by the single-instance lock file (D-023).
_run_lock = threading.Lock()


class Stopped(Exception):
    """The app is quitting, so the refresh ends between files (AID-056). Every copy made so far is whole."""


class _Refused(OSError):
    """A copy refused on purpose. Its message is a fixed reason, safe to log."""


def archive_sessions(source: Path, archive: Path, stop: threading.Event | None = None) -> tuple[int, int]:
    """Copy new or changed *.jsonl files from source into archive. Returns (copied, failed): failed counts folders
    that could not be listed and files that could not be copied, so the pages can say totals may be behind.
    A source folder or file gone since the listing has nothing to copy, so it does not count.
    Raises Stopped before the next file once stop is set."""
    with _run_lock:
        # Never read through a linked sessions folder or its parent, or write through a linked archive or its parent.
        for root in (source, source.parent, archive, archive.parent):
            if is_link(root):
                log.warning("Archive skipped: %s is a link", root.name)
                return 0, 1
        copied = failed = 0

        def walk_error(exc: OSError) -> None:
            nonlocal failed
            log.warning("Could not list %s: %s", Path(exc.filename or "").name, type(exc).__name__)
            if not isinstance(exc, FileNotFoundError):
                failed += 1

        def skipped(path: Path) -> bool:
            """True for a link or an entry gone since the listing. One that cannot be inspected is skipped too, but
            logged and counted: is_link's "cannot tell" answer would hide it (PR #3 review 5)."""
            nonlocal failed
            try:
                return is_link_entry(path.lstat())
            except FileNotFoundError:
                return True
            except OSError as exc:
                log.warning("Could not inspect %s: %s", path.name, type(exc).__name__)
                failed += 1
                return True

        for dirpath, dirnames, filenames in os.walk(source, onerror=walk_error):
            here = Path(dirpath)
            # os.walk follows junctions on Windows, so linked folders are pruned here.
            dirnames[:] = [d for d in dirnames if not skipped(here / d)]
            for name in filenames:
                if stop is not None and stop.is_set():
                    raise Stopped
                src = here / name
                if not name.endswith(".jsonl") or skipped(src):
                    continue
                try:
                    if _copy_if_changed(src, archive, src.relative_to(source)):
                        copied += 1
                except OSError as exc:
                    # File names and fixed reasons only: never log session contents.
                    reason = str(exc) if isinstance(exc, _Refused) else type(exc).__name__
                    log.warning("Could not archive %s: %s", name, reason)
                    # Only a source gone since the listing has nothing to copy, not a missing staging file or folder.
                    if not (isinstance(exc, FileNotFoundError) and not os.path.lexists(src)):
                        failed += 1
        log.info("Archived %d session file(s)", copied)
        return copied, failed


def _copy_if_changed(src: Path, archive: Path, rel: Path) -> bool:
    dest = archive / rel
    # A junction inside the archive could send transcripts, which may hold secrets, outside it,
    # so the folders are checked before anything at the destination is read.
    if any(is_link(archive.joinpath(*rel.parts[:i])) for i in range(1, len(rel.parts))):
        raise _Refused("an archive folder is a link")
    src_stat = src.stat()
    dest_stat = _archived(dest)
    if dest_stat and not stat.S_ISREG(dest_stat.st_mode):
        raise _Refused("the archived entry is not a file")
    if dest_stat:
        if (dest_stat.st_size, dest_stat.st_mtime_ns) == (src_stat.st_size, src_stat.st_mtime_ns):
            return False
        if src_stat.st_size < dest_stat.st_size:
            return _kept_longer(src)  # checked first too, so a smaller source is not copied on every run
    dest.parent.mkdir(parents=True, exist_ok=True)
    # A fixed temp name means a copy cut off by a crash is replaced by the next run. The leftover is
    # removed first (unlink deletes a link itself, never its target) and the file is then created
    # exclusively ("x"), so a link planted at the temp path is never followed.
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        # A plain byte copy: copy2 would also carry a read-only flag that blocks later replaces.
        with open(src, "rb") as fsrc, open(tmp, "xb") as fdst:
            shutil.copyfileobj(fsrc, fdst)
            fdst.flush()
            # On disk before the replace, so a power cut cannot leave a zero-filled copy that looks unchanged.
            os.fsync(fdst.fileno())
            staged = fdst.tell()
        # The source can shrink while it is being copied, so compare the staged copy right before replacing.
        current = _archived(dest)
        if current and staged < current.st_size:
            return _kept_longer(src)
        # The source's time from before the copy: an append during the copy changes it, so the next run copies again.
        os.utime(tmp, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _archived(dest: Path) -> os.stat_result | None:
    """The archived entry's metadata, read once without following links. None when there is no copy yet, or when
    the entry is a link: the real copy replaces it, because os.replace swaps the link itself, never its target.
    Any other metadata error stops the copy, so a longer archived copy is never mistaken for a missing one."""
    try:
        entry = dest.lstat()
    except FileNotFoundError:
        return None
    return None if is_link_entry(entry) else entry


def _kept_longer(src: Path) -> bool:
    # Archived lines are never thrown away, so a source that shrank keeps the longer copy.
    log.warning("Kept the longer archived copy of %s", src.name)
    return False
