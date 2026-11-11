"""Where the app reads session files and keeps its own data (D-018)."""

import os
from pathlib import Path


def claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def app_data_dir() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "usageapp"


def archive_dir() -> Path:
    return app_data_dir() / "archive"
