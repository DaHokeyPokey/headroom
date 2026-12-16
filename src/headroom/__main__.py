import contextlib
import ctypes
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QLockFile, QMetaObject, Qt, QThread
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from headroom.paths import (
    app_data_dir, archive_dir, claude_projects_dir, codex_limit_file, is_link_entry, pi_sessions_dir,
)
from headroom.window import build_main_window, fit_to_screen
from headroom.worker import RefreshWorker

DATA_FOLDER_ERROR = "Headroom did not start: it cannot write to its data folder."
OLD_APP_RUNNING = "Close usageapp before starting Headroom."

log = logging.getLogger(__name__)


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
            return f"Headroom did not start: its data folder ({data}) or the folder above it is a link."
    return None


def take_lock(path: Path) -> QLockFile | None:
    """The single-instance lock (D-023), or None while another running copy holds it. Raises OSError when the
    lock cannot be created at all, so that is never reported as another copy."""
    lock = QLockFile(str(path))
    # Never stale by age, however long the app stays open; a crashed copy's lock is still taken over by its
    # process ID. shortcut: if a crashed copy's ID is reused by another python.exe, delete headroom.lock by hand.
    lock.setStaleLockTime(0)
    if lock.tryLock(0):
        return lock
    if lock.error() == QLockFile.LockError.LockFailedError:
        return None
    raise OSError(f"could not create {path.name}: {lock.error().name}")


def old_app_running(lock: Path) -> bool:
    """True while a running v0.1.0 copy holds its lock file, or when it cannot tell. On Windows, QLockFile keeps a
    held lock file open without write sharing, so opening it for writing fails, while a stale one opens. Nothing
    is written, so the file and its folder stay as they are."""
    try:
        with open(lock, "r+b"):
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def move_old_data(old: Path, new: Path) -> str | None:
    """Move v0.1.0's app folder (usageapp) to the new name on the first start, before the lock is taken (D-063).
    Why the app must not start, or None. The move is one rename on the same volume, so nothing is copied or
    deleted, and a failed rename leaves both folders as they were. A linked old folder is never touched."""
    problem = data_folder_problem(old)
    if problem or not old.exists():
        return problem
    if old_app_running(old / "usageapp.lock"):
        return OLD_APP_RUNNING
    if new.exists():
        return None  # log_old_folder_left notes it once the log is open
    try:
        old.rename(new)
    except OSError:
        return (
            f"Headroom did not start: it could not move its data from {old} to {new}. "
            "Close any program that is using that folder, then start Headroom again."
        )
    with contextlib.suppress(OSError):  # no running copy held it, so it is stale; a left-over one does no harm
        (new / "usageapp.lock").unlink(missing_ok=True)
    for suffix in ("", ".1"):  # the log and its rotated copy
        with contextlib.suppress(OSError):  # the data has moved; a log left under its old name does no harm
            (new / f"usageapp.log{suffix}").rename(new / f"headroom.log{suffix}")
    return None


def log_old_folder_left(old: Path, new: Path) -> None:
    """Called once the log is open: v0.1.0's folder is still there only when move_old_data found both folders."""
    if old.exists():  # folder names only: the full path can hold the Windows user name
        log.warning(
            "Using %s and leaving %s as it is, because both folders exist",
            rf"%LOCALAPPDATA%\{new.name}",
            rf"%LOCALAPPDATA%\{old.name}",
        )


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
    lock = take_lock(data / "headroom.lock")
    if lock is not None:
        try:
            setup_logging(data / "headroom.log")
        except OSError:
            lock.unlock()
            raise
    return lock


def stop_worker(worker: RefreshWorker, thread: QThread) -> None:
    """Close the database on the worker's thread, then end the thread. A refresh in progress ends early, between
    files (AID-056). The stop is queued behind it and any close choice the window sent before the app quit, so that
    choice is saved first (AID-048)."""
    worker.stopping.set()
    QMetaObject.invokeMethod(worker, "stop", Qt.ConnectionType.BlockingQueuedConnection)
    thread.quit()
    thread.wait()


def main() -> int:
    # Before any window, so the taskbar groups the app under its own icon, not Python's.
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Headroom")
    app = QApplication(sys.argv)
    # Startup file steps run before the event loop starts, like reading style.qss below (D-029).
    app.setWindowIcon(QIcon(str(Path(__file__).with_name("headroom.ico"))))
    data = app_data_dir()
    old = data.with_name("usageapp")  # v0.1.0's app folder
    problem = data_folder_problem(data) or move_old_data(old, data)
    if problem:
        QMessageBox.warning(None, "Headroom", problem)
        return 1
    try:
        lock = prepare_data_folder(data)
    except OSError:
        QMessageBox.warning(None, "Headroom", DATA_FOLDER_ERROR)
        return 1
    if lock is None:
        QMessageBox.information(None, "Headroom", "Headroom is already running.")
        return 1
    log_old_folder_left(old, data)
    # Owner-approved exception to the off-UI-thread rule: read once, before the event loop starts.
    app.setStyleSheet(Path(__file__).with_name("style.qss").read_text(encoding="utf-8"))
    window = build_main_window()
    projects = claude_projects_dir()
    worker = RefreshWorker(
        projects, pi_sessions_dir(), archive_dir(), data / "usage.duckdb", projects.parent / "statusline-last.json",
        codex_limit_file(),
    )
    # Queued to the window's UI thread, and connected before the first refresh can arrive.
    worker.refreshed.connect(window.show_refresh)
    worker.failed.connect(window.show_failure)
    # The close choice and the tracked projects are loaded and saved on the worker's thread only (AID-048, AID-063).
    worker.close_choice_loaded.connect(window.show_close_choice)
    window.close_choice_chosen.connect(worker.save_close_choice)
    worker.tracked_projects_loaded.connect(window.show_tracked_projects)
    window.tracked_projects_chosen.connect(worker.save_tracked_projects)
    # The window can hide to the tray, and closing Settings must not end the app, so MainWindow quits it itself.
    app.setQuitOnLastWindowClosed(False)
    thread = QThread()
    worker.moveToThread(thread)
    thread.started.connect(worker.start)
    thread.start()
    window.show()
    fit_to_screen(window)  # its frame is known once it is shown (AID-050)
    code = app.exec()
    stop_worker(worker, thread)
    lock.unlock()
    return code


if __name__ == "__main__":
    sys.exit(main())
