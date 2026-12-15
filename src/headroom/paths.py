"""Where the app reads session files and keeps its own data (D-018)."""

import os
import stat
from pathlib import Path


def is_link(path: Path) -> bool:
    """True for symlinks, junctions, and other reparse points, or when it cannot tell. False when missing.

    "Cannot tell" counts as a link, which is the safe answer where a link is refused or skipped. Code that
    already has lstat metadata should use is_link_entry, so a failed second lookup cannot change the answer.
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return is_link_entry(st)


def is_link_entry(st: os.stat_result) -> bool:
    """True when lstat metadata shows a symlink, junction, or other reparse point."""
    reparse = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(st.st_mode) or bool(reparse)


def claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def pi_sessions_dir() -> Path:
    """Pi Agent's session files. In ~/.pi the app reads only these and codex_limit_file, never auth.json (D-067)."""
    return Path.home() / ".pi" / "agent" / "sessions"


def codex_limit_file() -> Path:
    """Codex's limits, saved by the companion pi/codex-limit-file.js (D-070). Never auth.json."""
    return Path.home() / ".pi" / "agent" / "codex-limit-last.json"


def app_data_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "headroom"


def archive_dir() -> Path:
    return app_data_dir() / "archive"
