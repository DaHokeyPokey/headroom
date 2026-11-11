"""Where the app reads session files and keeps its own data (D-018)."""

import os
import stat
from pathlib import Path


def is_link(path: Path) -> bool:
    """True for symlinks, junctions, and other reparse points, or when it cannot tell. False when missing."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    reparse = getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    return stat.S_ISLNK(st.st_mode) or bool(reparse)


def claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def app_data_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "usageapp"


def archive_dir() -> Path:
    return app_data_dir() / "archive"
