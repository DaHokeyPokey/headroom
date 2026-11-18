import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QLockFile, QMetaObject, Qt, QThread
from PySide6.QtWidgets import QApplication, QMessageBox

from usageapp.paths import app_data_dir, archive_dir, claude_projects_dir, is_link_entry
from usageapp.window import build_main_window
from usageapp.worker import RefreshWorker

DATA_FOLDER_ERROR = "usageapp did not start: it cannot write to its data folder."


def data_folder_problem(data: Path) -> str | None:
    """Why the app folder must not be used, or None. Checked before the lock, log, or database is created in it,
    with the archive copier's rule: never write through a linked app folder (D-033)."""
    for folder in (data, data.parent):
        try:
            entry = folder.lstat()
        except FileNotFoundError:
            continue
        except OSError:  # is_link counts this as a link, but it is an I/O problem (PR #3 review 4)
            return DATA_FOLDER_ERROR
        if is_link_entry(entry):
            return f"usageapp did not start: its data folder ({data}) or the folder above it is a link."
    return None


def take_lock(path: Path) -> QLockFile | None:
    """The single-instance lock (D-023), or None while another running copy holds it. Raises OSError when the
    lock cannot be created at all, so that is never reported as another copy."""
    lock = QLockFile(str(path))
    # Never stale by age, however long the app stays open; a crashed copy's lock is still taken over by its
    # process ID. shortcut: if a crashed copy's ID is reused by another python.exe, delete usageapp.lock by hand.
    lock.setStaleLockTime(0)
    if lock.tryLock(0):
        return lock
    if lock.error() == QLockFile.LockError.LockFailedError:
        return None
    raise OSError(f"could not create {path.name}: {lock.error().name}")


def setup_logging(path: Path) -> None:
    """A small rotating log in the app folder. Modules log counts and file names only, never session text."""
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def prepare_data_folder(data: Path) -> QLockFile | None:
    """Create the app folder, take the single-instance lock, and open the log (D-044). None while another copy
    holds the lock. Raises OSError when any step fails, after releasing a lock it took."""
    data.mkdir(parents=True, exist_ok=True)
    # Taken before any archive or database work, so a second copy never touches them (CSC-008).
    lock = take_lock(data / "usageapp.lock")
    if lock is not None:
        try:
            setup_logging(data / "usageapp.log")
        except OSError:
            lock.unlock()
            raise
    return lock


def main() -> int:
    app = QApplication(sys.argv)
    # Startup file steps run before the event loop starts, like reading style.qss below (D-029).
    data = app_data_dir()
    problem = data_folder_problem(data)
    if problem:
        QMessageBox.warning(None, "usageapp", problem)
        return 1
    try:
        lock = prepare_data_folder(data)
    except OSError:
        QMessageBox.warning(None, "usageapp", DATA_FOLDER_ERROR)
        return 1
    if lock is None:
        QMessageBox.information(None, "usageapp", "usageapp is already running.")
        return 1
    # Owner-approved exception to the off-UI-thread rule: read once, before the event loop starts.
    app.setStyleSheet(Path(__file__).with_name("style.qss").read_text(encoding="utf-8"))
    window = build_main_window()
    projects = claude_projects_dir()
    worker = RefreshWorker(projects, archive_dir(), data / "usage.duckdb", projects.parent / "statusline-last.json")
    # Queued to the window's UI thread, and connected before the first refresh can arrive.
    worker.refreshed.connect(window.show_refresh)
    worker.failed.connect(window.show_failure)
    thread = QThread()
    worker.moveToThread(thread)
    thread.started.connect(worker.start)
    thread.start()
    window.show()
    code = app.exec()
    # Close the database on the worker's thread, after any refresh in progress, then end the thread.
    QMetaObject.invokeMethod(worker, "stop", Qt.ConnectionType.BlockingQueuedConnection)
    thread.quit()
    thread.wait()
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
