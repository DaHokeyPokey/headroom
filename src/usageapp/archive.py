"""Copy Claude Code session files into the local archive. Never deletes from it.

The archive can hold the only copy of a session after Claude Code removes it,
so every copy goes through a temporary file and an atomic replace.
"""

import logging
import os
import shutil
import stat
import threading
from pathlib import Path

from usageapp.paths import is_link, is_link_entry

log = logging.getLogger(__name__)

# Each archived file has one fixed temp name, so runs in this process never overlap.
# A second app copy is stopped by the single-instance lock file (D-023).
_run_lock = threading.Lock()


def archive_sessions(source: Path, archive: Path) -> int:
    """Copy new or changed *.jsonl files from source into archive. Returns the number copied."""
    with _run_lock:
        # Never read through a linked projects or .claude folder, or write through a linked archive or app folder.
        for root in (source, source.parent, archive, archive.parent):
            if is_link(root):
                log.warning("Archive skipped: %s is a link", root.name)
                return 0
        copied = 0
        for dirpath, dirnames, filenames in os.walk(source, onerror=_log_walk_error):
            here = Path(dirpath)
            # os.walk follows junctions on Windows, so linked folders are pruned here.
            dirnames[:] = [d for d in dirnames if not is_link(here / d)]
            for name in filenames:
                src = here / name
                if not name.endswith(".jsonl") or is_link(src):
                    continue
                try:
                    if _copy_if_changed(src, archive, src.relative_to(source)):
                        copied += 1
                except OSError as exc:
                    # File names only: never log session contents.
                    log.warning("Could not archive %s: %s", name, type(exc).__name__)
        log.info("Archived %d session file(s)", copied)
        return copied


def _log_walk_error(exc: OSError) -> None:
    log.warning("Could not list %s: %s", Path(exc.filename or "").name, type(exc).__name__)


def _copy_if_changed(src: Path, archive: Path, rel: Path) -> bool:
    dest = archive / rel
    # A junction inside the archive could send transcripts, which may hold secrets, outside it,
    # so the folders are checked before anything at the destination is read.
    if any(is_link(archive.joinpath(*rel.parts[:i])) for i in range(1, len(rel.parts))):
        log.warning("Could not archive %s: an archive folder is a link", src.name)
        return False
    src_stat = src.stat()
    dest_stat = _archived(dest)
    if dest_stat and not stat.S_ISREG(dest_stat.st_mode):
        log.warning("Could not archive %s: the archived entry is not a file", src.name)
        return False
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
