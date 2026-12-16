"""Background refresh tests. Temporary folders and made-up files only, never real sessions."""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QCoreApplication, QEventLoop, QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot

import duckdb

from headroom import archive as archive_module
from headroom import limits as limits_module
from headroom import worker as worker_module
from headroom.limits import LimitReading
from headroom.__main__ import (
    data_folder_problem, log_old_folder_left, move_old_data, prepare_data_folder, stop_worker, take_lock,
)
from headroom.paths import app_data_dir, is_link
from headroom.window import project_days, project_label
from headroom.worker import RefreshWorker
from tests.test_archive import make_dir_link
from tests.test_limits import CODEX, CODEX_GOOD, GOOD, WEEK_RESET, WRITTEN, file_time_fails, status
from tests.test_sessions import assistant, pi_header, pi_message

# Signals between threads and QLockFile's owner check need an application object.
APP = QCoreApplication.instance() or QCoreApplication([])

PROJECT = "D--made-up"  # the folder name Claude Code gives D:\made\up, the cwd in the made-up lines
KEY = "d:\\made\\up"  # that folder's project key: its path in one letter case (AID-035)
SECRET = "SECRET-CONTENT"  # conversation text; it must never reach a log or a signal
WEEK = timedelta(days=7)


def stamp(path: Path, seconds: int) -> None:
    """Give a file a made-up modified time, seconds after a fixed moment, so files change in a known order."""
    ns = (1_700_000_000 + seconds) * 10**9
    os.utime(path, ns=(ns, ns))


class StoppedClock(datetime):
    """The worker's clock, stopped at the made-up status file's time, so its weekly reset is still ahead."""

    @classmethod
    def now(cls, tz=None):
        return WRITTEN


def moving_clock(at: datetime) -> type[datetime]:
    """A clock for the worker that stays at `at` until a test sets its `current`, so a refresh can take minutes."""

    class Clock(datetime):
        current = at

        @classmethod
        def now(cls, tz=None):
            return cls.current

    return Clock


class Catcher(QObject):
    """Lives on the main thread, so a signal from the worker thread is delivered here through the event loop."""

    def __init__(self, loop: QEventLoop):
        super().__init__()
        self.loop = loop
        self.results = []
        self.thread_id = None

    @Slot(object)
    def got(self, result):
        if result.in_progress:  # the limit readings each refresh sends first (AID-062); this waits for the end
            return
        self.thread_id = threading.get_ident()
        self.results.append(result)
        self.loop.quit()


def finished(results: list):
    """A refreshed slot that keeps finished refreshes only. Each refresh first sends its limit readings marked in
    progress (AID-062); the tests of that send collect every refresh themselves."""
    return lambda result: None if result.in_progress else results.append(result)


class RefreshWorkerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.source = root / ".claude" / "projects"
        self.session = self.source / PROJECT / "sess-1.jsonl"
        self.session.parent.mkdir(parents=True)
        self.status_path = root / ".claude" / "statusline-last.json"
        self.pi_source = root / ".pi" / "agent" / "sessions"  # not made: no Pi sessions unless a test writes one
        self.pi_session = self.pi_source / "--D--made-up--" / "2026-11-11_pi-sess-1.jsonl"
        self.codex_path = root / ".pi" / "agent" / "codex-limit-last.json"  # not made unless a test writes it
        self.archive = root / "app" / "archive"
        self.worker = RefreshWorker(
            self.source, self.pi_source, self.archive, root / "app" / "usage.duckdb", self.status_path,
            self.codex_path,
        )
        self.addCleanup(self.worker.stop)  # closes the database before the folder is removed
        self.results, self.failures = [], []
        self.worker.refreshed.connect(finished(self.results))
        self.worker.failed.connect(lambda error: self.failures.append(error))

    def write_session(self, *lines):
        with open(self.session, "a", encoding="utf-8") as f:
            for line in lines:
                f.write((line if isinstance(line, str) else json.dumps(line)) + "\n")

    def write_pi(self, *lines):
        self.pi_session.parent.mkdir(parents=True, exist_ok=True)
        with open(self.pi_session, "a", encoding="utf-8") as f:
            for line in lines:
                f.write((line if isinstance(line, str) else json.dumps(line)) + "\n")

    def write_status(self):
        self.status_path.write_text(json.dumps(status()), encoding="utf-8")
        os.utime(self.status_path, (WRITTEN.timestamp(), WRITTEN.timestamp()))

    def write_codex(self, data=CODEX, path=None, written=WRITTEN):
        """A made-up codex-limit-last.json, as pi/codex-limit-file.js writes it."""
        path = path or self.codex_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        os.utime(path, (written.timestamp(), written.timestamp()))

    def test_a_codex_file_time_that_cannot_be_converted_keeps_codex_and_claude_and_tokens_still_advance(self):
        # PR #17 review F2: the error escaped the refresh, so Claude's readings and the token counts stopped too.
        self.write_session(assistant("msg_0", "req_0"))
        self.write_status()
        self.write_codex()
        self.worker.run_cycle()
        last_codex = CODEX_GOOD

        for n, error in enumerate((OSError, OverflowError, ValueError), start=1):
            with self.subTest(error=error.__name__):
                codex_time = WRITTEN + timedelta(minutes=n)
                claude_time = codex_time + timedelta(seconds=30)
                self.write_session(assistant(f"msg_{n}", f"req_{n}"))
                self.status_path.write_text(json.dumps(status(five=20 + n)), encoding="utf-8")
                os.utime(self.status_path, (claude_time.timestamp(), claude_time.timestamp()))
                self.write_codex({"rate_limits": {"five_hour": {"used_percentage": 50 + n, "resets_at": 1797300600}}},
                                 written=codex_time)

                with mock.patch.object(limits_module, "datetime", file_time_fails(error, codex_time)):
                    self.worker.run_cycle()

                self.assertEqual(self.failures, [])
                result = self.results[-1]
                self.assertEqual(result.codex_limits, last_codex)
                self.assertEqual(result.limits["five_hour"].updated_at, claude_time)
                self.assertEqual(result.limits["five_hour"].used_percentage, 20 + n)
                self.assertEqual(result.totals[-1], 100 * (n + 1))

                self.worker.run_cycle()  # the same file, now with a time that converts

                recovered = LimitReading(codex_time, 50.0 + n, CODEX_GOOD["five_hour"].resets_at)
                last_codex = {**last_codex, "five_hour": recovered}
                self.assertEqual(self.results[-1].codex_limits, last_codex)

    def test_a_refresh_carries_both_agents_readings(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.write_codex()

        self.worker.run_cycle()

        [result] = self.results
        self.assertEqual((result.limits, result.limit_file_state), (GOOD, "found"))
        self.assertEqual((result.codex_limits, result.codex_file_state), (CODEX_GOOD, "found"))
        self.assertEqual(self.stored("SELECT count(*) FROM codex_limit_snapshot"), [(2,)])

    def test_a_bad_codex_file_leaves_the_claude_readings_and_tokens_untouched(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        elsewhere = self.root / "elsewhere-agent"
        self.write_codex(path=elsewhere / "codex-limit-last.json")
        no_codex = {"five_hour": None, "seven_day": None}

        def missing(agent):
            pass

        def mid_write(agent):  # what a read sees while a plain write is part done
            self.write_codex('{"rate_limits": {"five_hour": {"used_perc', agent / "codex-limit-last.json")

        def invalid(agent):
            self.write_codex("[]", agent / "codex-limit-last.json")

        def no_rate_limits(agent):
            self.write_codex({"session_id": "made-up"}, agent / "codex-limit-last.json")

        def linked_file(agent):
            agent.mkdir(parents=True)
            try:
                os.symlink(elsewhere / "codex-limit-last.json", agent / "codex-limit-last.json")
            except OSError:
                self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        def linked_agent_folder(agent):
            agent.parent.mkdir(parents=True)
            make_dir_link(elsewhere, agent)

        cases = [
            (missing, "missing"), (mid_write, "found"), (invalid, "found"), (no_rate_limits, "found"),
            (linked_file, "refused"), (linked_agent_folder, "refused"),
        ]
        for index, (make, state) in enumerate(cases):
            with self.subTest(case=make.__name__):
                agent = self.root / f"home-{index}" / ".pi" / "agent"
                make(agent)
                worker = RefreshWorker(
                    self.source, self.pi_source, self.archive, self.root / f"db-{index}" / "usage.duckdb",
                    self.status_path, agent / "codex-limit-last.json",
                )
                self.addCleanup(worker.stop)
                results = []
                worker.refreshed.connect(finished(results))

                worker.run_cycle()

                [result] = results
                self.assertEqual((result.codex_limits, result.codex_file_state), (no_codex, state))
                self.assertEqual((result.limits, result.limit_file_state), (GOOD, "found"))
                self.assertEqual((result.archive_error, result.totals), (None, (10, 20, 30, 40, 100)))

    def archive_errors(self) -> list[str]:
        """The error types of refreshes whose archive part failed; their limits were still read (PR #3 review 4)."""
        return [result.archive_error for result in self.results if result.archive_error]

    def test_one_refresh_archives_reads_stores_and_reads_limits(self):
        self.write_session(assistant("msg_1", "req_1"), assistant("msg_2", "req_2"))
        self.write_status()

        with mock.patch.object(worker_module, "datetime", StoppedClock):  # so the reset is ahead (PR #15 review 1)
            self.worker.start()

        self.assertEqual(self.failures, [])
        [result] = self.results
        self.assertTrue((self.archive / PROJECT / "sess-1.jsonl").is_file())
        self.assertEqual(result.refreshed_at, WRITTEN)
        self.assertEqual(result.totals, (20, 40, 60, 80, 200))
        self.assertEqual(result.by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])
        # AID-022: slices count from the weekly reset, Nov 16 20:00 UTC. The lines' Nov 11 10:00 is 5 days 10 hours
        # before it, so in slice -6. WeekEndTest covers a reset that has passed.
        rows = [(-6, "claude-test", "unknown", "claude-code", KEY, "D:\\made\\up", 200)]
        self.assertEqual(result.by_slice, (GOOD["seven_day"].resets_at, rows))
        # AID-028: the Projects tab's rows, by the lines' local calendar day.
        day = datetime(2026, 11, 11, 10, tzinfo=UTC).astimezone().date()
        self.assertEqual(
            result.by_day, [(day, "claude-test", "unknown", "claude-code", KEY, "D:\\made\\up", 20, 40, 60, 80, 200)]
        )
        self.assertEqual(result.limits, GOOD)
        self.assertEqual(result.limit_file_state, "found")
        self.assertEqual(result.format_problems, 0)

    def test_only_changed_files_are_read_again(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.start()

        with mock.patch.object(worker_module, "read_token_rows", wraps=worker_module.read_token_rows) as read:
            self.worker.run_cycle()
            self.assertEqual(read.call_count, 0)

            self.write_session(assistant("msg_2", "req_2"), '{"not closed"')
            self.worker.run_cycle()
            self.assertEqual(read.call_count, 1)

            self.worker.run_cycle()
            self.assertEqual(read.call_count, 1)

        self.assertEqual(self.failures, [])
        self.assertEqual(self.results[-1].totals, (20, 40, 60, 80, 200))
        self.assertEqual(self.results[-1].format_problems, 1)  # counted once, not once per refresh

    def restart(self) -> tuple[RefreshWorker, list]:
        """Stop the worker and start a new one on the same folders and database, as an app restart does."""
        self.worker.stop()
        again = RefreshWorker(
            self.source, self.pi_source, self.archive, self.archive.parent / "usage.duckdb", self.status_path,
            self.codex_path,
        )
        self.addCleanup(again.stop)
        results = []
        again.refreshed.connect(finished(results))
        return again, results

    def test_a_restart_reads_only_new_or_changed_files(self):
        # D-048: what was read is kept in the database, so a restart does not read the whole archive again.
        self.write_session(assistant("msg_1", "req_1"), "not json")
        self.worker.start()
        again, results = self.restart()

        with mock.patch.object(worker_module, "read_token_rows", wraps=worker_module.read_token_rows) as read:
            again.start()
            self.assertEqual(read.call_count, 0)
            self.write_session(assistant("msg_2", "req_2"))
            again.run_cycle()
            self.assertEqual(read.call_count, 1)

        self.assertEqual(results[0].format_problems, 1)  # kept across the restart
        self.assertEqual(results[-1].totals, (20, 40, 60, 80, 200))

    def test_a_restart_reads_every_file_again_when_the_read_rules_change(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.start()
        again, results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):
            with mock.patch.object(worker_module, "read_token_rows", wraps=worker_module.read_token_rows) as read:
                again.start()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(results[0].totals, (10, 20, 30, 40, 100))

    def test_a_rewritten_file_rebuilds_the_token_rows(self):
        # PR #3 review, D-049: a rewrite, unlike an append, can drop responses, and an upsert would keep their rows.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.session.write_bytes(self.session.read_bytes().replace(b"msg_1", b"msg_9").replace(b"req_1", b"req_9"))
        later = self.session.stat().st_mtime_ns + 1_000_000_000
        os.utime(self.session, ns=(later, later))  # same size, so only the time shows the change
        self.worker.run_cycle()

        self.assertEqual(self.failures, [])
        self.assertEqual(self.results[-1].totals, (10, 20, 30, 40, 100))

    def test_an_appended_file_does_not_rebuild(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.write_session(assistant("msg_2", "req_2"))

        real = worker_module.store.clear_token_rows
        with mock.patch.object(worker_module.store, "clear_token_rows", wraps=real) as clear:
            self.worker.run_cycle()

        self.assertEqual(clear.call_count, 0)
        self.assertEqual(self.results[-1].totals, (20, 40, 60, 80, 200))

    def test_a_read_rules_change_rebuilds_the_token_rows(self):
        # PR #3 review, D-049: new rules can key a response differently; the old row must not stay beside the new one.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.start()
        again, results = self.restart()
        real = worker_module.read_token_rows

        def new_rules(archive, path):
            parsed = real(archive, path)
            return parsed._replace(rows=[row._replace(request_id="ref-1") for row in parsed.rows])

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):
            with mock.patch.object(worker_module, "read_token_rows", side_effect=new_rules):
                again.start()

        self.assertEqual(results[0].totals, (10, 20, 30, 40, 100))

    def test_a_zero_filled_line_counted_under_rules_5_is_read_again(self):
        # Issue #27, AID-057: rules 5 counted a line of NUL bytes a crash left as a format problem, and such a file
        # never changes, so only the READ_RULES bump clears the banner.
        self.write_pi(pi_header(), "\0" * 8666, pi_message())
        real = worker_module.read_pi_rows

        def rules_5(path):
            return real(path)._replace(problems=1)

        with mock.patch.object(worker_module, "READ_RULES", 5):
            with mock.patch.object(worker_module, "read_pi_rows", side_effect=rules_5):
                self.worker.start()
        again, results = self.restart()
        again.start()

        self.assertEqual(self.results[0].format_problems, 1)
        self.assertEqual((results[0].format_problems, results[0].totals), (0, (1, 2, 3, 4, 10)))

    def test_a_database_with_token_rows_and_no_checkpoints_is_rebuilt(self):
        # PR #3 review 4: a database from before archived_file (D-048) has token rows and no checkpoints, so nothing
        # marked its rows as stale and the first read added to them: 200 tokens where a clean read gives 100.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.worker.stop()
        con = worker_module.store.connect(self.archive.parent / "usage.duckdb")
        con.execute("DELETE FROM archived_file")
        con.close()
        self.session.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")  # same path
        again, results = self.restart()

        again.run_cycle()

        self.assertEqual(results[0].totals, (10, 20, 30, 40, 100))

    def test_a_database_with_token_rows_and_no_checkpoints_waits_for_its_archive(self):
        # PR #3 review 5: with no checkpoints, a moved archive looked empty, so the copy made a new archive holding only
        # the sessions still in Claude Code, and the rebuild dropped the older rows with no warning.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.worker.stop()
        con = worker_module.store.connect(self.archive.parent / "usage.duckdb")
        con.execute("DELETE FROM archived_file")
        con.close()
        moved = self.archive.with_name("moved")
        self.archive.rename(moved)
        self.session.unlink()  # Claude Code removed the old session and holds a newer one
        newer = self.session.with_name("sess-2.jsonl")
        newer.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")
        again, results = self.restart()

        again.run_cycle()
        self.assertFalse(self.archive.exists())  # no new archive stands in for the missing one
        make_dir_link(moved, self.archive)  # a linked archive is refused, so it cannot be read either
        again.run_cycle()
        self.archive.unlink()  # removes the link itself, never its target
        moved.rename(self.archive)
        again.run_cycle()

        self.assertEqual([result.archive_error for result in results], ["OSError", "OSError", None])
        self.assertEqual(results[-1].totals[-1], 200)  # the old row from the archive and the newer session

    def rewrite_session(self, old: bytes, new: bytes):
        """Change the session file in place, keeping its size, as a rewrite would."""
        self.session.write_bytes(self.session.read_bytes().replace(old, new))
        later = self.session.stat().st_mtime_ns + 1_000_000_000
        os.utime(self.session, ns=(later, later))

    def test_a_rebuild_that_fails_partway_leaves_the_database_as_it_was(self):
        # PR #3 review 2: the clear was committed before the files were read again.
        self.write_session(assistant("msg_1", "req_1"))
        other = self.session.with_name("sess-2.jsonl")
        other.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")
        self.worker.run_cycle()
        self.rewrite_session(b"msg_1", b"msg_9")  # a rewrite, so the next refresh rebuilds
        real = worker_module.read_token_rows

        def second_file_fails(archive, path):
            if path.name == "sess-2.jsonl":
                raise OSError("made-up read failure")
            return real(archive, path)

        with mock.patch.object(worker_module, "read_token_rows", side_effect=second_file_fails):
            self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(worker_module.store.token_totals(self.worker._con)[-1], 200)
        self.assertEqual(len(worker_module.store.read_files(self.worker._con)), 2)
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].totals, (20, 40, 60, 80, 200))  # msg_9 and msg_2, not msg_1

    def test_a_refresh_that_fails_after_a_label_was_replaced_keeps_the_earlier_labels_and_checkpoints(self):
        # PR #18 review 1 (T3): files are read oldest change first, so b replaces the label before c fails. The label,
        # rows, checkpoints, and what the worker keeps in memory all roll back, and the next refresh reads both.
        stamp(self.claude_file("a.jsonl", "D:\\made\\up", "msg_1", folder=PROJECT), 1)
        self.worker.run_cycle()
        con = self.worker._con

        def state():
            return (
                con.execute("SELECT * FROM project").fetchall(), worker_module.store.read_files(con),
                worker_module.store.token_totals(con), dict(self.worker._seen), dict(self.worker._cwds),
            )

        before = state()
        stamp(self.claude_file("b.jsonl", "D:\\Made\\Up", "msg_2", folder=PROJECT), 2)
        stamp(self.claude_file("c.jsonl", "D:\\MADE\\UP", "msg_3", folder=PROJECT), 3)
        real = worker_module.read_token_rows
        labels_at_failure = []

        def newest_file_fails(archive, path):
            if path.name == "c.jsonl":
                labels_at_failure.extend(con.execute("SELECT cwd FROM project").fetchall())
                raise OSError("made-up read failure")
            return real(archive, path)

        with mock.patch.object(worker_module, "read_token_rows", side_effect=newest_file_fails):
            self.worker.run_cycle()

        self.assertEqual(labels_at_failure, [("D:\\Made\\Up",)])  # it failed after b's path replaced a's
        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(state(), before)
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].archive_error, None)
        self.assertEqual(self.results[-1].by_project, [(KEY, "D:\\MADE\\UP", 30, 60, 90, 120, 300)])

    def test_rows_and_their_checkpoint_are_stored_together(self):
        # PR #3 review 2: rows stored without their checkpoint stayed after the appended text changed.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.write_session(assistant("msg_2", "req_2"))
        with mock.patch.object(worker_module.store, "save_read_file", side_effect=OSError("made-up write failure")):
            self.worker.run_cycle()
        self.rewrite_session(b"msg_2", b"msg_3")  # the appended record changes before the retry
        self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(self.results[-1].totals, (20, 40, 60, 80, 200))  # msg_1 and msg_3, not msg_2

    def test_an_entry_that_cannot_be_inspected_fails_the_refresh(self):
        # PR #3 review 2: "cannot tell" counted as a link, so a rebuild silently dropped that project's rows.
        self.write_session(assistant("msg_1", "req_1"))
        other = self.source / "D--other" / "sess-2.jsonl"
        other.parent.mkdir()
        other.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")
        self.worker.run_cycle()
        self.rewrite_session(b"msg_1", b"msg_9")  # a rewrite in one project triggers a rebuild
        blocked = self.archive / "D--other"
        real = Path.lstat

        def lstat(path):
            if path == blocked:
                raise PermissionError(13, "made-up inspection failure", str(path))
            return real(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat):
            self.worker.run_cycle()

        self.assertEqual(worker_module.store.token_totals(self.worker._con)[-1], 200)  # D--other's rows kept
        self.assertEqual(self.archive_errors(), ["PermissionError"])

    def test_a_rebuild_with_a_read_file_missing_from_the_scan_fails(self):
        # PR #3 review 2: the archive never deletes, so a file read before and now missing means the scan is wrong.
        self.write_session(assistant("msg_1", "req_1"))
        second = self.session.with_name("sess-2.jsonl")
        second.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")
        self.worker.run_cycle()
        self.rewrite_session(b"msg_1", b"msg_9")
        only_one = [self.archive / PROJECT / "sess-1.jsonl"]

        with mock.patch.object(worker_module, "_archived_files", return_value=only_one):
            self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(worker_module.store.token_totals(self.worker._con)[-1], 200)

    def test_any_refresh_with_a_read_file_missing_from_the_scan_fails(self):
        # PR #3 review 3: with no rebuild, the old totals were published with a new time, as if the archive were whole.
        self.write_session(assistant("msg_1", "req_1"))
        second = self.session.with_name("sess-2.jsonl")
        second.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")
        self.worker.run_cycle()
        only_one = [self.archive / PROJECT / "sess-1.jsonl"]

        with mock.patch.object(worker_module, "_archived_files", return_value=only_one):
            self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(self.results[-1][:5], self.results[0][:5])  # token pages keep the last good data and time

    def test_limits_are_read_when_the_archive_refresh_fails(self):
        # PR #3 review 4: an archive error stopped the limit cards updating until the archive was whole again.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.worker.run_cycle()
        # A new weekly reset too, so new slices would not match the kept rows.
        self.status_path.write_text(json.dumps(status(five=40, week_reset=WEEK_RESET + 3600)), encoding="utf-8")
        later = WRITTEN.timestamp() + 60
        os.utime(self.status_path, (later, later))

        with mock.patch.object(worker_module, "_archived_files", return_value=[]):  # a file read before is missing
            self.worker.run_cycle()

        self.assertEqual(self.failures, [])
        first, second = self.results
        self.assertEqual(second.archive_error, "OSError")
        self.assertEqual(second.limits["five_hour"].used_percentage, 40)
        # The token cards keep the last good totals and their time, and the graph its rows with their anchor.
        self.assertEqual((second.refreshed_at, second.totals), (first.refreshed_at, first.totals))
        self.assertEqual(second.by_slice, first.by_slice)
        self.assertEqual((second.by_day, second.by_project), (first.by_day, first.by_project))

    def test_a_failed_day_query_keeps_the_whole_last_token_read_and_the_next_refresh_recovers(self):
        # PR #16 review 1: the token queries are kept as one read, so no page shows totals from two refreshes.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.write_session(assistant("msg_2", "req_2"))  # the totals change

        with mock.patch.object(worker_module.store, "tokens_by_day", side_effect=RuntimeError(SECRET)):
            with self.assertLogs("headroom", level="ERROR") as logs:
                self.worker.run_cycle()
        self.worker.run_cycle()

        self.assertEqual(self.failures, [])
        first, failed, recovered = self.results
        self.assertEqual(failed.archive_error, "RuntimeError")
        self.assertNotIn(SECRET, "\n".join(logs.output))
        # Time, totals, slices, days, and projects, all from the last good read.
        self.assertEqual(failed[:5], first[:5])
        self.assertEqual(first.totals, (10, 20, 30, 40, 100))
        self.assertIsNone(recovered.archive_error)
        self.assertEqual(recovered.totals, (20, 40, 60, 80, 200))
        self.assertEqual([row[-1] for row in recovered.by_day], [200])
        self.assertEqual(recovered.by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])

    def test_a_failed_limit_read_still_copies_and_reads_the_sessions(self):
        # Claude Code deletes its old session files, so a failing limit read must not stop the copy (AID-022).
        self.write_session(assistant("msg_1", "req_1"))

        with mock.patch.object(worker_module.LimitTracker, "refresh", side_effect=RuntimeError(SECRET)):
            with self.assertLogs("headroom", level="ERROR"):
                self.worker.run_cycle()

        self.assertTrue((self.archive / PROJECT / "sess-1.jsonl").is_file())
        self.assertEqual(self.stored("SELECT count(*) FROM token_usage"), [(1,)])
        self.assertEqual((self.results, self.failures), ([], ["RuntimeError"]))  # reported as before

    def test_the_limit_readings_are_sent_before_the_sessions_are_copied_and_read(self):
        # Issue #24 (AID-062): a first start copied and read thousands of session files, for minutes, before the limit
        # cards got anything.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.write_codex()
        sent, sent_by_copy = [], []
        self.worker.refreshed.connect(sent.append)
        real_copy, real_read = worker_module.archive_sessions, worker_module.LimitTracker.refresh

        def copy(*args):
            sent_by_copy.append(len(sent))
            return real_copy(*args)

        with (
            mock.patch.object(worker_module, "archive_sessions", side_effect=copy),
            mock.patch.object(worker_module.LimitTracker, "refresh", autospec=True, side_effect=real_read) as reads,
        ):
            self.worker.run_cycle()

        early, done = sent
        self.assertEqual(sent_by_copy, [1])  # the readings were sent before the copy started
        self.assertEqual(reads.call_count, 2)  # each limit file once, so the weekly anchor uses the same reading
        self.assertTrue(early.in_progress)
        self.assertEqual((early.limits, early.limit_file_state), (GOOD, "found"))
        self.assertEqual((early.codex_limits, early.codex_file_state), (CODEX_GOOD, "found"))
        self.assertEqual((early.refreshed_at, early.totals, early.by_project), (None, (0, 0, 0, 0, 0), []))  # none yet
        self.assertFalse(done.in_progress)
        self.assertEqual((done.limits, done.codex_limits, done.totals), (GOOD, CODEX_GOOD, (10, 20, 30, 40, 100)))

    def refresh_until(self, clock: type[datetime], end: datetime, during=lambda: None) -> tuple:
        """One refresh on clock, whose copy runs `during` and moves the clock on to end. Returns the early and the
        finished refresh, and how many limit files were read."""
        sent = []
        self.worker.refreshed.connect(sent.append)
        real_copy, real_read = worker_module.archive_sessions, worker_module.LimitTracker.refresh

        def slow_copy(*args):
            during()
            clock.current = end
            return real_copy(*args)

        with (
            mock.patch.object(worker_module, "datetime", clock),
            mock.patch.object(worker_module, "archive_sessions", side_effect=slow_copy),
            mock.patch.object(worker_module.LimitTracker, "refresh", autospec=True, side_effect=real_read) as reads,
        ):
            self.worker.run_cycle()

        early, done = sent
        return early, done, reads.call_count

    def test_a_refresh_that_runs_past_the_weekly_reset_moves_the_graph_on_a_week(self):
        # PR #30 review R1: the graph's week was set when the limits were read, before the copy, so a refresh that ran
        # past the weekly reset still ended the graph at that reset.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        reset = GOOD["seven_day"].resets_at  # Nov 16 20:00 UTC

        early, done, reads = self.refresh_until(moving_clock(reset - timedelta(minutes=1)), reset + timedelta(minutes=2))

        self.assertEqual(reads, 2)  # each limit file once: the week moves on from the reading read first
        self.assertEqual(early.by_slice, (reset, []))
        # The lines' Nov 11 10:00 is 12 days 10 hours before Nov 23 20:00, so in slice -13.
        rows = [(-13, "claude-test", "unknown", "claude-code", KEY, "D:\\made\\up", 100)]
        self.assertEqual(done.by_slice, (reset + WEEK, rows))
        self.assertEqual(done.refreshed_at, reset + timedelta(minutes=2))

    def test_with_no_weekly_reading_a_line_written_during_the_refresh_is_in_the_graph(self):
        # PR #30 review R1: with no weekly reading the graph ended when the refresh started, so a line written while
        # the copy ran counted in the totals but fell after the graph's last day.
        written = datetime(2026, 11, 11, 10, tzinfo=UTC)  # the made-up line's time

        early, done, reads = self.refresh_until(
            moving_clock(written - timedelta(minutes=1)), written + timedelta(minutes=2),
            lambda: self.write_session(assistant("msg_1", "req_1")),
        )

        self.assertEqual(reads, 2)
        self.assertEqual(early.by_slice, (written - timedelta(minutes=1), []))
        self.assertEqual(done.totals[-1], 100)
        rows = [(-1, "claude-test", "unknown", "claude-code", KEY, "D:\\made\\up", 100)]
        self.assertEqual(done.by_slice, (written + timedelta(minutes=2), rows))
        self.assertEqual(done.refreshed_at, written + timedelta(minutes=2))

    def test_the_early_send_keeps_the_last_finished_refreshs_tokens_and_banner_counts(self):
        # AID-062: only the limit readings are new until the refresh ends, so the banner's lines do not flicker.
        self.write_session(assistant("msg_1", "req_1"), '{"not closed"')
        real = worker_module.archive_sessions
        with mock.patch.object(worker_module, "archive_sessions", lambda *args: (real(*args)[0], 1)):
            self.worker.run_cycle()
        [first] = self.results
        self.write_status()
        sent = []
        self.worker.refreshed.connect(sent.append)

        self.worker.run_cycle()

        early, done = sent
        self.assertEqual((first.copy_failures, first.format_problems, first.totals[-1]), (1, 1, 100))
        self.assertEqual(early, first._replace(limits=GOOD, limit_file_state="found", in_progress=True))
        self.assertEqual((done.copy_failures, done.format_problems, done.in_progress), (0, 1, False))

    def test_a_failed_limit_read_keeps_its_last_reading_and_stops_neither_the_other_nor_the_copy(self):
        # AID-062: the limit files are read first now, so each read is guarded; the failure is still reported once the
        # sessions are copied and read, as before.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.worker.run_cycle()
        self.write_codex()
        self.write_session(assistant("msg_2", "req_2"))
        real = worker_module.LimitTracker.refresh
        sent = []
        self.worker.refreshed.connect(sent.append)

        def claude_fails(tracker):
            if tracker is self.worker._limits:
                raise RuntimeError(SECRET)
            return real(tracker)

        with mock.patch.object(worker_module.LimitTracker, "refresh", autospec=True, side_effect=claude_fails):
            with self.assertLogs("headroom", level="ERROR") as logs:
                self.worker.run_cycle()

        [early] = sent
        self.assertEqual((early.limits, early.codex_limits), (GOOD, CODEX_GOOD))  # Claude's last reading stays
        self.assertEqual(self.stored("SELECT count(*) FROM token_usage"), [(2,)])  # copied and read
        self.assertEqual(self.failures, ["RuntimeError"])
        self.assertNotIn(SECRET, "\n".join(logs.output))

    def test_a_restart_whose_archive_refresh_fails_still_shows_the_stored_limits(self):
        # PR #3 review 4: after a restart the limit cards said "No limit data yet" despite a stored reading.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.worker.run_cycle()
        again, results = self.restart()

        with mock.patch.object(worker_module, "_archived_files", return_value=[]):
            again.run_cycle()

        [result] = results
        self.assertEqual(result.archive_error, "OSError")
        self.assertEqual(result.limits, GOOD)
        # No token refresh has succeeded since the start, so the token cards show no data, as before.
        self.assertIsNone(result.refreshed_at)
        self.assertEqual(result.by_project, [])
        self.assertEqual(result.by_slice[1], [])
        self.assertEqual(result.by_day, [])

    def test_an_incomplete_copy_is_reported_and_what_was_copied_is_still_read(self):
        # PR #3 review 4: a refresh after an incomplete copy looked whole, so totals fell behind with no warning.
        self.write_session(assistant("msg_1", "req_1"))
        real = worker_module.archive_sessions

        def one_failed(*args):
            copied, _ = real(*args)
            return copied, 1

        with mock.patch.object(worker_module, "archive_sessions", one_failed):
            self.worker.run_cycle()

        [result] = self.results
        self.assertEqual(result.copy_failures, 1)
        self.assertIsNone(result.archive_error)
        self.assertEqual(result.totals[-1], 100)

    def test_an_incomplete_copy_is_reported_when_the_archive_scan_also_fails(self):
        # PR #3 review 5: the copy count came back only after the scan and import, so a failed scan lost the copy
        # warning and the banner showed only the failed refresh.
        self.write_session(assistant("msg_1", "req_1"))
        real = worker_module.archive_sessions

        def one_failed(*args):
            copied, _ = real(*args)
            return copied, 1

        with (
            mock.patch.object(worker_module, "archive_sessions", one_failed),
            mock.patch.object(worker_module, "_archived_files", side_effect=PermissionError(13, "made-up")),
        ):
            self.worker.run_cycle()

        [result] = self.results
        self.assertEqual((result.copy_failures, result.archive_error), (1, "PermissionError"))

    def test_text_appended_to_a_counted_last_line_without_a_newline_rebuilds(self):
        # PR #3 review 2: the merged line no longer parses, so the row it held must not stay.
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_1", "req_1")))  # complete but with no newline: still counted (D-038)
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].totals[-1], 100)
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_2", "req_2")))  # appended straight after it, with no newline between

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].totals, (0, 0, 0, 0, 0))  # what a clean read of this file gives

    def test_text_appended_to_a_counted_last_line_padded_with_zero_bytes_rebuilds(self):
        # PR #29 review 1: NUL bytes at the line's end are removed, so it is counted, and stays open like any other.
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_1", "req_1")) + "\0" * 50)  # no newline
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].totals[-1], 100)
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_2", "req_2")) + "\n")  # the NUL bytes are now inside one complete line

        self.worker.run_cycle()

        self.assertEqual((self.results[-1].totals, self.results[-1].format_problems), ((0, 0, 0, 0, 0), 1))

    def test_a_checkpoint_saved_before_the_no_newline_rule_is_read_again(self):
        # PR #3 review 3: rules 2 gave such a file a digest, so text appended straight after it passed as an append.
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_1", "req_1")))  # complete but with no newline: still counted (D-038)
        self.worker.run_cycle()
        archived = self.archive / PROJECT / "sess-1.jsonl"
        rel = f"{PROJECT}/sess-1.jsonl"
        mtime_ns, size, problems, _, _ = worker_module.store.read_files(self.worker._con)[rel]
        digest = worker_module._digest(archived, size)
        worker_module.store.save_read_file(self.worker._con, rel, mtime_ns, size, problems, 2, digest)  # as 6906367
        again, results = self.restart()
        with open(self.session, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant("msg_2", "req_2")))  # appended straight after it, with no newline between

        again.start()

        self.assertEqual(results[0].totals, (0, 0, 0, 0, 0))  # what a clean read of this file gives

    def test_a_file_changed_while_it_is_read_is_not_checkpointed(self):
        # PR #3 review 3: the rows came from the old bytes and the digest from the new, so the change passed as an append.
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        self.write_session(assistant("msg_2", "req_2"))
        archived = self.archive / PROJECT / "sess-1.jsonl"
        real = worker_module.read_token_rows

        def changed_after_reading(archive, path):
            parsed = real(archive, path)
            self.session.unlink()  # gone from Claude Code, as after its cleanup, so only the archive holds it
            archived.write_bytes(archived.read_bytes().replace(b"msg_2", b"msg_8"))  # same size
            later = archived.stat().st_mtime_ns + 1_000_000_000
            os.utime(archived, ns=(later, later))
            return parsed

        with mock.patch.object(worker_module, "read_token_rows", side_effect=changed_after_reading):
            self.worker.run_cycle()
        self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["OSError"])
        self.assertEqual(self.results[-1].totals, (20, 40, 60, 80, 200))  # msg_1 and msg_8, as a clean read gives

    def test_a_failed_setup_is_retried_in_full(self):
        # PR #3 review: a setup step failing after the database opened must not leave the worker half set up.
        self.write_session(assistant("msg_1", "req_1"))
        real = worker_module.LimitTracker
        calls = []

        def fails_once(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("made-up setup failure")
            return real(*args, **kwargs)

        with mock.patch.object(worker_module, "LimitTracker", side_effect=fails_once):
            self.worker.run_cycle()
            self.worker.run_cycle()

        self.assertEqual(self.failures, ["OSError"])
        self.assertEqual(len(self.results), 1)
        self.assertEqual(self.results[0].totals, (10, 20, 30, 40, 100))

    def test_a_failed_codex_tracker_setup_is_retried_in_full(self):
        # D-049: the Codex tracker is built under the same all-or-nothing rule as Claude's.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_status()
        self.write_codex()
        real = worker_module.LimitTracker
        calls = []

        def codex_fails_once(*args, **kwargs):
            calls.append(args)
            if args[1] == self.codex_path and len(calls) == 2:
                raise OSError("made-up setup failure")
            return real(*args, **kwargs)

        with mock.patch.object(worker_module, "LimitTracker", side_effect=codex_fails_once):
            self.worker.run_cycle()
            self.worker.run_cycle()

        self.assertEqual(self.failures, ["OSError"])
        self.assertEqual([args[1] for args in calls], [self.status_path, self.codex_path] * 2)
        [result] = self.results
        self.assertEqual((result.limits, result.codex_limits), (GOOD, CODEX_GOOD))

    def test_a_folder_that_cannot_be_listed_fails_the_refresh(self):
        # PR #3 review: os.walk skips such a folder silently, which would report a refresh that missed files.
        self.assertEqual(list(worker_module._archived_files(self.archive)), [])  # nothing archived yet is not an error
        self.write_session(assistant("msg_1", "req_1"))
        self.worker.run_cycle()
        blocked = self.archive / PROJECT
        real = os.scandir

        def scandir(path="."):
            if Path(path) == blocked:
                raise PermissionError(13, "made-up listing failure", str(path))
            return real(path)

        with mock.patch("os.scandir", side_effect=scandir):
            self.worker.run_cycle()

        self.assertEqual(self.archive_errors(), ["PermissionError"])
        self.assertEqual(self.results[-1][:5], self.results[0][:5])  # token pages keep the last good data and time

    def test_an_archive_below_a_linked_app_folder_is_not_read(self):
        # PR #3 review: the scanner gets the copier's root checks, so it never reads through a linked app folder.
        real_app = self.archive.parent.parent / "elsewhere"
        (real_app / "archive" / PROJECT).mkdir(parents=True)
        (real_app / "archive" / PROJECT / "sess-1.jsonl").write_text(json.dumps(assistant()) + "\n", encoding="utf-8")
        linked_app = self.archive.parent.parent / "linked-app"
        make_dir_link(real_app, linked_app)

        self.assertEqual(list(worker_module._archived_files(linked_app / "archive")), [])

    def test_a_failed_refresh_is_logged_and_the_next_one_runs(self):
        self.write_session(assistant())

        with mock.patch.object(worker_module.store, "add_token_rows", side_effect=RuntimeError(SECRET)):
            with self.assertLogs("headroom", level="ERROR") as logs:
                self.worker.start()

        self.assertEqual(self.archive_errors(), ["RuntimeError"])
        self.assertIsNone(self.results[0].refreshed_at)  # no token data yet
        self.assertNotIn(SECRET, "\n".join(logs.output))

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].totals, (10, 20, 30, 40, 100))  # the file was not marked as read

    def test_work_runs_off_the_main_thread_and_arrives_by_signal(self):
        self.write_session(assistant())
        thread = QThread()
        self.worker.moveToThread(thread)
        thread.started.connect(self.worker.start)
        loop = QEventLoop()
        catcher = Catcher(loop)
        self.worker.refreshed.connect(catcher.got)
        guard = QTimer()  # a broken test fails instead of hanging
        guard.setSingleShot(True)
        guard.timeout.connect(loop.quit)
        work_threads = []
        real_archive = worker_module.archive_sessions

        def archive(*args):
            work_threads.append(threading.get_ident())
            return real_archive(*args)

        with mock.patch.object(worker_module, "archive_sessions", side_effect=archive):
            guard.start(10_000)
            thread.start()
            loop.exec()
            guard.stop()
            QMetaObject.invokeMethod(self.worker, "stop", Qt.ConnectionType.BlockingQueuedConnection)
            thread.quit()
            thread.wait()

        main = threading.get_ident()
        self.assertEqual(len(catcher.results), 1)
        self.assertEqual(catcher.results[0].totals, (10, 20, 30, 40, 100))
        self.assertEqual(len(work_threads), 1)
        self.assertNotEqual(work_threads[0], main)
        self.assertEqual(catcher.thread_id, main)

    @property
    def settings(self) -> Path:
        return self.root / "app" / "settings.json"  # beside the database, in the made-up app folder

    def restarted(self) -> RefreshWorker:
        """A new worker on the same app folder."""
        return RefreshWorker(
            self.source, self.pi_source, self.archive, self.root / "app" / "usage.duckdb", self.status_path,
            self.codex_path,
        )

    def loaded_after_restart(self, signal: str) -> list:
        """What a new worker on the same app folder sends on this signal when it starts (AID-048, AID-063)."""
        again = self.restarted()
        loaded = []
        getattr(again, signal).connect(loaded.append)
        try:
            again.start()
        finally:
            again.stop()
        return loaded

    def choice_after_restart(self) -> list[str]:
        """The close choice a new worker on the same app folder sends when it starts (AID-048)."""
        return self.loaded_after_restart("close_choice_loaded")

    def tracked_after_restart(self) -> list:
        """The tracked projects a new worker on the same app folder sends when it starts (AID-063)."""
        return self.loaded_after_restart("tracked_projects_loaded")

    def test_with_no_saved_close_choice_the_start_sends_unanswered(self):
        self.assertEqual(self.choice_after_restart(), [""])
        self.assertFalse(self.settings.exists())

    def test_a_saved_close_choice_is_sent_on_the_next_start(self):
        # D-079: the answer survives a restart.
        self.settings.parent.mkdir(parents=True)  # made at startup, before the worker (D-044)
        for choice in ("hide", "quit"):
            with self.subTest(choice=choice):
                self.worker.save_close_choice(choice)

                self.assertEqual(self.choice_after_restart(), [choice])

        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), {"on_close": "quit"})
        self.assertEqual(sorted(path.name for path in self.settings.parent.glob("settings*")), ["settings.json"])

    def test_an_invalid_or_unreadable_close_choice_counts_as_unanswered_and_its_text_is_never_logged(self):
        self.settings.parent.mkdir(parents=True)
        texts = (
            f'{{"on_close": "{SECRET}"}}', f"{SECRET} is not JSON", '{"on_close": ["hide"]}', '["hide"]', '"hide"',
            "{}", "\udcff",  # the last is not UTF-8 once written with surrogateescape
        )
        for text in texts:
            with self.subTest(text=text):
                self.settings.write_text(text, encoding="utf-8", errors="surrogateescape")

                with self.assertLogs(worker_module.log, "INFO") as logs:
                    self.assertEqual(self.choice_after_restart(), [""])

                self.assertTrue(any("close choice" in line for line in logs.output))
                self.assertNotIn(SECRET, "\n".join(logs.output))
        self.settings.unlink()
        self.settings.mkdir()  # there, but not a file that can be read
        self.assertEqual(self.choice_after_restart(), [""])

    def test_a_deeply_nested_close_choice_counts_as_unanswered_and_the_refresh_still_starts(self):
        # PR #20 review R1: json.loads raised RecursionError, which escaped start() before its timer was made, so no
        # refresh or archive copy ever ran.
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")  # as test_limits' deep file
        choices = []
        self.worker.close_choice_loaded.connect(choices.append)

        with self.assertLogs(worker_module.log, "INFO") as logs:
            self.worker.start()

        self.assertEqual(choices, [""])
        self.assertTrue(self.worker._timer.isActive())
        self.assertEqual(len(self.results), 1)  # the first refresh ran
        self.assertIn("INFO:headroom.worker:No saved close choice: RecursionError", logs.output)
        self.assertNotIn("[[", "\n".join(logs.output))

    def test_a_failed_save_keeps_the_last_saved_choice_and_leaves_no_temporary_file(self):
        # PR #20 review R3: a save that fails leaves settings.json as it was, so the next start loads the last saved
        # choice; it does not ask again.
        self.settings.parent.mkdir(parents=True)
        self.worker.save_close_choice("quit")

        with (
            mock.patch.object(worker_module.os, "replace", side_effect=PermissionError("settings.json is in use")),
            self.assertLogs(worker_module.log, "WARNING") as logs,
        ):
            self.worker.save_close_choice("hide")

        self.assertEqual(logs.output, ["WARNING:headroom.worker:The close choice was not saved: PermissionError"])
        self.assertEqual(sorted(path.name for path in self.settings.parent.glob("settings*")), ["settings.json"])
        self.assertEqual(self.choice_after_restart(), ["quit"])

    def test_a_linked_settings_file_is_neither_read_nor_written_through(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "settings.json").write_text('{"on_close": "hide"}', encoding="utf-8")
        self.settings.parent.mkdir(parents=True)
        try:
            os.symlink(outside / "settings.json", self.settings)
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.assertEqual(self.choice_after_restart(), [""])
        self.worker.save_close_choice("quit")  # replaces the link itself

        self.assertEqual((outside / "settings.json").read_text(encoding="utf-8"), '{"on_close": "hide"}')
        self.assertFalse(is_link(self.settings))
        self.assertEqual(self.choice_after_restart(), ["quit"])

    def test_the_close_choice_is_never_saved_through_a_linked_app_folder(self):
        # D-033's rule for the app folder: never write through a link.
        outside = self.root / "outside"
        outside.mkdir()
        make_dir_link(outside, self.root / "linked-app")
        app = self.root / "linked-app"
        linked = RefreshWorker(
            self.source, self.pi_source, app / "archive", app / "usage.duckdb", self.status_path, self.codex_path,
        )

        with self.assertLogs(worker_module.log, "WARNING") as logs:
            linked.save_close_choice("hide")

        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(logs.output, ["WARNING:headroom.worker:The close choice was not saved: OSError"])

    def test_a_close_choice_sent_as_the_app_quits_is_saved_on_the_worker_thread_before_it_stops(self):
        # AID-048: a "quit" answer is queued to the worker just before the event loop ends, and the shutdown that
        # closes the database must still run it.
        class Window(QObject):
            chosen = Signal(str)

        self.settings.parent.mkdir(parents=True)
        window = Window()
        window.chosen.connect(self.worker.save_close_choice)
        thread = QThread()
        self.worker.moveToThread(thread)
        thread.started.connect(self.worker.start)
        save_threads = []
        real_save = worker_module._save_settings

        def save(*args):
            save_threads.append(threading.get_ident())
            return real_save(*args)

        with mock.patch.object(worker_module, "_save_settings", side_effect=save):
            thread.start()
            window.chosen.emit("quit")  # queued behind the first refresh
            stop_worker(self.worker, thread)

        self.assertTrue(thread.isFinished())
        self.assertEqual(len(save_threads), 1)
        self.assertNotEqual(save_threads[0], threading.get_ident())
        self.assertEqual(self.choice_after_restart(), ["quit"])

    def test_with_no_saved_tracked_projects_nothing_is_tracked_without_a_warning(self):
        # D-086: every project starts untracked, also for a settings.json saved before tracking, with the close
        # choice only. Neither is a problem, so loading neither warns (the first refresh's own warnings aside).
        with self.assertNoLogs(worker_module.log, "WARNING"):
            worker_module._load_settings(self.settings)
        self.assertEqual(self.tracked_after_restart(), [[]])
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text('{"on_close": "hide"}', encoding="utf-8")

        with self.assertNoLogs(worker_module.log, "WARNING"):
            worker_module._load_settings(self.settings)
        self.assertEqual(self.tracked_after_restart(), [[]])
        self.assertEqual(self.choice_after_restart(), ["hide"])

    def test_the_tracked_projects_are_saved_and_sent_on_the_next_start(self):
        self.settings.parent.mkdir(parents=True)
        for keys in (["d:\\made\\up", "d:\\other"], []):
            with self.subTest(keys=keys):
                self.worker.save_tracked_projects(keys)

                self.assertEqual(self.tracked_after_restart(), [keys])

        self.assertEqual(sorted(path.name for path in self.settings.parent.glob("settings*")), ["settings.json"])

    def test_saving_the_tracked_projects_keeps_the_close_choice_and_saving_the_close_choice_keeps_them(self):
        # AID-063: both live in settings.json, and each save writes the whole file.
        self.settings.parent.mkdir(parents=True)
        self.worker.save_close_choice("hide")
        self.worker.save_tracked_projects(["d:\\made\\up"])
        self.assertEqual(self.choice_after_restart(), ["hide"])
        self.worker.save_close_choice("quit")
        self.assertEqual(self.tracked_after_restart(), [["d:\\made\\up"]])
        self.assertEqual(
            json.loads(self.settings.read_text(encoding="utf-8")),
            {"on_close": "quit", "tracked_projects": ["d:\\made\\up"]},
        )

        # A worker keeps what it loaded at its start, so a save after a restart keeps the other setting too.
        for save, (choice, tracked) in (
            (lambda worker: worker.save_tracked_projects(["d:\\other"]), ("quit", ["d:\\other"])),
            (lambda worker: worker.save_close_choice("hide"), ("hide", ["d:\\other"])),
        ):
            again = self.restarted()
            try:
                again.start()
                save(again)
            finally:
                again.stop()
            self.assertEqual(self.choice_after_restart(), [choice])
            self.assertEqual(self.tracked_after_restart(), [tracked])

    def test_a_broken_settings_file_or_tracked_value_tracks_nothing_and_warns_without_its_text(self):
        self.settings.parent.mkdir(parents=True)
        texts = (
            f"{SECRET} is not JSON", f'["{SECRET}"]', f'{{"tracked_projects": "{SECRET}"}}',
            f'{{"tracked_projects": {{"{SECRET}": 1}}}}', '{"tracked_projects": ["d:\\\\made\\\\up", 7]}',
            "[" * 100_000 + "]" * 100_000, "\udcff",  # the last is not UTF-8 once written with surrogateescape
        )
        for text in texts:
            with self.subTest(text=text[:40]):
                self.settings.write_text(text, encoding="utf-8", errors="surrogateescape")

                with self.assertLogs(worker_module.log, "WARNING") as logs:
                    self.assertEqual(self.tracked_after_restart(), [[]])

                self.assertTrue(any("tracked" in line for line in logs.output))
                self.assertNotIn(SECRET, "\n".join(logs.output))
                self.assertNotIn("[[", "\n".join(logs.output))
        # Each setting is checked on its own: a bad tracked value leaves a good close choice.
        self.settings.write_text('{"on_close": "hide", "tracked_projects": "d:\\\\made\\\\up"}', encoding="utf-8")
        self.assertEqual(self.choice_after_restart(), ["hide"])
        self.settings.unlink()
        self.settings.mkdir()  # there, but not a file that can be read
        with self.assertLogs(worker_module.log, "WARNING"):
            self.assertEqual(self.tracked_after_restart(), [[]])

    def test_a_failed_tracked_projects_save_keeps_the_last_saved_ones(self):
        self.settings.parent.mkdir(parents=True)
        self.worker.save_tracked_projects(["d:\\made\\up"])

        with (
            mock.patch.object(worker_module.os, "replace", side_effect=PermissionError("settings.json is in use")),
            self.assertLogs(worker_module.log, "WARNING") as logs,
        ):
            self.worker.save_tracked_projects([])

        self.assertEqual(logs.output, ["WARNING:headroom.worker:The tracked projects were not saved: PermissionError"])
        self.assertEqual(sorted(path.name for path in self.settings.parent.glob("settings*")), ["settings.json"])
        self.assertEqual(self.tracked_after_restart(), [["d:\\made\\up"]])

    def unreadable_settings(self, times: int):
        """Reading settings.json fails with PermissionError this many times, as while another program holds it."""
        real, left = Path.read_text, [times]

        def read_text(path: Path, *args, **kwargs) -> str:
            if path == self.settings and left[0]:
                left[0] -= 1
                raise PermissionError("settings.json is in use")
            return real(path, *args, **kwargs)

        return mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text)

    def write_both_settings(self) -> str:
        """Save a close choice and a tracked project, as an earlier run would have. Returns the file's text."""
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({"on_close": "hide", "tracked_projects": ["d:\\made\\up"]})
        self.settings.write_text(text, encoding="utf-8")
        return text

    def test_a_settings_file_unreadable_at_the_start_is_read_again_before_a_save_so_no_setting_is_lost(self):
        # PR #31 review R1 (AID-065): a read that failed once left nothing loaded, so the next save of one setting
        # wrote only that one and dropped the other.
        cases = (
            ("close choice", lambda worker: worker.save_close_choice("quit"), "quit", ["d:\\made\\up"]),
            ("tracked projects", lambda worker: worker.save_tracked_projects(["d:\\other"]), "hide", ["d:\\other"]),
        )
        for name, save, choice, tracked in cases:
            with self.subTest(saved=name):
                self.write_both_settings()
                again = self.restarted()
                loaded = []
                again.close_choice_loaded.connect(loaded.append)
                again.tracked_projects_loaded.connect(loaded.append)
                with self.unreadable_settings(1), self.assertLogs(worker_module.log, "WARNING") as logs:
                    try:
                        again.start()
                        save(again)
                    finally:
                        again.stop()

                self.assertEqual(loaded, ["", []])  # nothing applies while it can't be read
                self.assertTrue(any("settings.json can't be read: PermissionError" in line for line in logs.output))
                self.assertFalse(any("not saved" in line for line in logs.output))
                self.assertEqual(self.choice_after_restart(), [choice])
                self.assertEqual(self.tracked_after_restart(), [tracked])

    def test_a_settings_file_that_stays_unreadable_is_left_as_it_is_and_each_save_warns(self):
        # AID-065: with the file still unreadable, a save would write over settings it never saw.
        text = self.write_both_settings()
        again = self.restarted()
        with self.unreadable_settings(3):
            try:
                again.start()
                with self.assertLogs(worker_module.log, "WARNING") as logs:
                    again.save_close_choice("quit")
                    again.save_tracked_projects([])
            finally:
                again.stop()

        self.assertEqual(
            logs.output,
            [
                "WARNING:headroom.worker:The close choice was not saved: PermissionError",
                "WARNING:headroom.worker:The tracked projects were not saved: PermissionError",
            ],
        )
        self.assertEqual(self.settings.read_text(encoding="utf-8"), text)
        self.assertEqual(sorted(path.name for path in self.settings.parent.glob("settings*")), ["settings.json"])

    def test_a_corrupt_settings_file_is_replaced_by_the_next_save(self):
        # AID-065: text that is not valid settings holds nothing usable, so a save writes over it as before.
        self.settings.parent.mkdir(parents=True)
        for text in (f"{SECRET} is not JSON", "\udcff", '["hide"]'):
            with self.subTest(text=text):
                self.settings.write_text(text, encoding="utf-8", errors="surrogateescape")
                again = self.restarted()
                with self.assertLogs(worker_module.log, "WARNING"):
                    try:
                        again.start()
                        again.save_tracked_projects(["d:\\made\\up"])
                    finally:
                        again.stop()

                self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")),
                                 {"tracked_projects": ["d:\\made\\up"]})

    def test_a_value_whose_save_failed_is_not_written_by_a_later_save_of_the_other_setting(self):
        # PR #31 review R3: the failed value was kept as saved, so the next save of the other setting wrote it.
        self.settings.parent.mkdir(parents=True)
        cases = (
            ("close choice", lambda worker: worker.save_close_choice("quit"),
             lambda worker: worker.save_close_choice("hide"),
             lambda worker: worker.save_tracked_projects(["d:\\made\\up"]), ("quit", ["d:\\made\\up"])),
            ("tracked projects", lambda worker: worker.save_tracked_projects(["d:\\made\\up"]),
             lambda worker: worker.save_tracked_projects(["d:\\other"]),
             lambda worker: worker.save_close_choice("hide"), ("hide", ["d:\\made\\up"])),
        )
        for name, first, failing, other, (choice, tracked) in cases:
            with self.subTest(failed=name):
                self.settings.unlink(missing_ok=True)
                worker = self.restarted()
                first(worker)
                with (
                    mock.patch.object(worker_module.os, "replace", side_effect=PermissionError("settings.json in use")),
                    self.assertLogs(worker_module.log, "WARNING"),
                ):
                    failing(worker)
                other(worker)

                self.assertEqual(self.choice_after_restart(), [choice])
                self.assertEqual(self.tracked_after_restart(), [tracked])

    def test_the_tracked_projects_are_loaded_and_saved_on_the_worker_thread(self):
        # AID-063, as AID-048: settings.json is read and written on the worker's thread only.
        class Window(QObject):
            chosen = Signal(object)

        self.settings.parent.mkdir(parents=True)
        window = Window()
        window.chosen.connect(self.worker.save_tracked_projects)
        thread = QThread()
        self.worker.moveToThread(thread)
        thread.started.connect(self.worker.start)
        threads = {"load": [], "save": []}
        real = {"load": worker_module._load_settings, "save": worker_module._save_settings}

        def spy(name):
            def call(*args):
                threads[name].append(threading.get_ident())
                return real[name](*args)
            return call

        with (
            mock.patch.object(worker_module, "_load_settings", side_effect=spy("load")),
            mock.patch.object(worker_module, "_save_settings", side_effect=spy("save")),
        ):
            thread.start()
            window.chosen.emit(["d:\\made\\up"])  # queued behind the start and its first refresh
            stop_worker(self.worker, thread)

        self.assertEqual([len(threads["load"]), len(threads["save"])], [1, 1])
        self.assertNotIn(threading.get_ident(), threads["load"] + threads["save"])
        self.assertEqual(self.tracked_after_restart(), [["d:\\made\\up"]])

    def write_two_sessions(self):
        self.write_session(assistant("msg_1", "req_1"))
        other = self.session.with_name("sess-2.jsonl")
        other.write_text(json.dumps(assistant("msg_2", "req_2")) + "\n", encoding="utf-8")

    def after_restart(self) -> tuple:
        """A new worker on the same app folder, after its first refresh: that refresh's archive error and totals, and
        the message IDs then stored, so rows read again can be told from rows left from before."""
        again = RefreshWorker(
            self.source, self.pi_source, self.archive, self.root / "app" / "usage.duckdb", self.status_path,
            self.codex_path,
        )
        results = []
        again.refreshed.connect(finished(results))
        try:
            again.run_cycle()
            ids = [row[0] for row in again._con.execute("SELECT message_id FROM token_usage ORDER BY 1").fetchall()]
        finally:
            again.stop()
        return results[0].archive_error, results[0].totals, ids

    def test_a_stop_during_the_archive_copy_ends_the_refresh_without_a_checkpoint(self):
        # Issue #23 (AID-056): quitting waited for the whole first refresh. A stopped refresh ends like a failed one,
        # but with no error shown and nothing sent, and the next start copies and reads the files.
        self.write_two_sessions()
        real = archive_module._copy_if_changed
        sent = []
        self.worker.refreshed.connect(sent.append)

        def copy_then_quit(*args):
            copied = real(*args)
            self.worker.stopping.set()
            return copied

        with (
            mock.patch.object(archive_module, "_copy_if_changed", side_effect=copy_then_quit),
            self.assertLogs(worker_module.log, "INFO") as logs,
        ):
            self.worker.run_cycle()

        self.assertEqual(logs.output, ["INFO:headroom.worker:Refresh stopped early: Headroom is quitting"])
        self.assertEqual((self.results, self.failures), ([], []))
        self.assertEqual([result.in_progress for result in sent], [True])  # the limit readings, then nothing (AID-062)
        self.assertEqual(len(list((self.archive / PROJECT).iterdir())), 1)  # one whole copy
        self.assertEqual(worker_module.store.read_files(self.worker._con), {})
        self.worker.stop()
        self.assertEqual(self.after_restart(), (None, (20, 40, 60, 80, 200), ["msg_1", "msg_2"]))

    def test_a_stop_while_a_rebuild_reads_files_rolls_it_back(self):
        # Issue #23 (AID-056): the stop ends the read between files, and the rebuild's clear and rows roll back as for
        # a failed refresh, so no checkpoint or partial row is kept and the next start reads the files again.
        self.write_two_sessions()
        self.worker.run_cycle()
        con = self.worker._con
        before = (worker_module.store.read_files(con), worker_module.store.token_totals(con))
        self.rewrite_session(b"msg_1", b"msg_9")  # a rewrite, so the next refresh rebuilds
        real = worker_module.read_token_rows
        reads = []

        def read_then_quit(archive, path):
            reads.append(path.name)
            self.worker.stopping.set()  # the app quits while the first file is read
            return real(archive, path)

        with (
            mock.patch.object(worker_module, "read_token_rows", side_effect=read_then_quit),
            self.assertLogs(worker_module.log, "INFO") as logs,
        ):
            self.worker.run_cycle()

        self.assertEqual(len(reads), 1)
        self.assertIn("INFO:headroom.worker:Refresh stopped early: Headroom is quitting", logs.output)
        self.assertEqual(len(self.results), 1)  # only the first refresh's
        self.assertEqual(self.failures, [])
        self.assertEqual((worker_module.store.read_files(con), worker_module.store.token_totals(con)), before)
        self.worker.stop()
        self.assertEqual(self.after_restart(), (None, (20, 40, 60, 80, 200), ["msg_2", "msg_9"]))  # not msg_1

    def test_a_stop_while_a_rebuild_looks_up_recorded_cwds_ends_it_before_the_next_file(self):
        # PR #26 review 1 (R1): before reading rows, a rebuild reads every Claude Code file for its recorded cwd, to
        # the end of a file that records none, and that pass went on after the stop.
        for name, msg_id in (("a.jsonl", "msg_1"), ("b.jsonl", "msg_2"), ("c.jsonl", "msg_3")):
            self.claude_file(name, None, msg_id)
        self.worker.run_cycle()
        con = self.worker._con

        def state():
            ids = self.stored("SELECT message_id FROM token_usage ORDER BY 1")
            return worker_module.store.read_files(con), worker_module.store.token_totals(con), ids

        before = state()
        rewritten = self.source / "D--work-app" / "a.jsonl"
        rewritten.write_bytes(rewritten.read_bytes().replace(b"msg_1", b"msg_9"))  # same size: the next refresh rebuilds
        later = rewritten.stat().st_mtime_ns + 1_000_000_000
        os.utime(rewritten, ns=(later, later))
        real = worker_module.recorded_cwd
        lookups = []

        def look_up_then_quit(archive, path, size):
            lookups.append(path.name)
            self.worker.stopping.set()  # the app quits during the first lookup
            return real(archive, path, size)

        with (
            mock.patch.object(worker_module, "recorded_cwd", side_effect=look_up_then_quit),
            self.assertLogs(worker_module.log, "INFO") as logs,
        ):
            self.worker.run_cycle()

        self.assertEqual(len(lookups), 1)
        self.assertIn("INFO:headroom.worker:Refresh stopped early: Headroom is quitting", logs.output)
        self.assertEqual(len(self.results), 1)  # only the first refresh's
        self.assertEqual(self.failures, [])
        self.assertEqual(state(), before)
        self.worker.stop()
        self.assertEqual(self.after_restart(), (None, (30, 60, 90, 120, 300), ["msg_2", "msg_3", "msg_9"]))

    def test_quitting_during_a_refresh_ends_it_early_and_saves_the_close_choice_first(self):
        # Issue #23 (AID-056, AID-048): stop_worker no longer waits for the whole refresh, and a close choice queued
        # before it is still saved on the worker's thread before the database closes.
        class Window(QObject):
            chosen = Signal(str)

        self.write_two_sessions()
        self.settings.parent.mkdir(parents=True)
        window = Window()
        window.chosen.connect(self.worker.save_close_choice)
        thread = QThread()
        self.worker.moveToThread(thread)
        thread.started.connect(self.worker.start)
        reading = threading.Event()
        real = worker_module.read_token_rows
        reads = []

        def slow_read(archive, path):
            reads.append(path.name)
            reading.set()
            self.worker.stopping.wait(10)  # a long read, until the app quits
            return real(archive, path)

        with (
            mock.patch.object(worker_module, "read_token_rows", side_effect=slow_read),
            self.assertLogs(worker_module.log, "INFO") as logs,
        ):
            thread.start()
            try:
                self.assertTrue(reading.wait(10))
                window.chosen.emit("quit")  # queued behind the refresh in progress
            finally:  # also when the read never started, so no thread is left running
                stop_worker(self.worker, thread)

        self.assertTrue(thread.isFinished())
        self.assertEqual(len(reads), 1)
        self.assertIn("INFO:headroom.worker:Refresh stopped early: Headroom is quitting", logs.output)
        self.assertEqual((self.results, self.failures), ([], []))
        self.assertEqual(self.choice_after_restart(), ["quit"])
        self.assertEqual(self.after_restart(), (None, (20, 40, 60, 80, 200), ["msg_1", "msg_2"]))

    def stored(self, sql: str) -> list:
        return self.worker._con.execute(sql).fetchall()

    def test_pi_sessions_are_archived_under_pi_and_counted_with_claude_codes(self):
        # D-067: one project for both tools' sessions in D:\made\up, and every row says which tool and effort.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())

        self.worker.run_cycle()

        [result] = self.results
        self.assertTrue((self.archive / PROJECT / "sess-1.jsonl").is_file())  # Claude Code's files stay where they were
        self.assertEqual((self.archive / "pi" / self.pi_session.relative_to(self.pi_source)).read_bytes(),
                         self.pi_session.read_bytes())
        self.assertEqual(result.by_project, [(KEY, "D:\\made\\up", 11, 22, 33, 44, 110)])
        self.assertEqual((result.copy_failures, result.format_problems), (0, 0))
        self.assertEqual(
            self.stored("SELECT harness, effort, model FROM token_usage ORDER BY harness"),
            [("claude-code", "unknown", "claude-test"), ("pi", "high", "made-up-model")],
        )
        for table in ("token_usage", "project", "archived_file"):  # no row or column holds message text
            self.assertNotIn(SECRET, repr(self.stored(f"SELECT COLUMNS(*)::VARCHAR FROM {table}")))  # no pytz needed

    def test_a_pi_session_with_a_header_but_no_usage_still_brings_its_project(self):
        # PR #31 review R2 (AID-066): Choose projects lists it before its first usage, though it has no token rows.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(cwd="D:\\Header\\Only"))

        self.worker.run_cycle()

        [result] = self.results
        self.assertEqual(result.projects, [("d:\\header\\only", "D:\\Header\\Only"), (KEY, "D:\\made\\up")])
        self.assertEqual([key for key, *_ in result.by_project], [KEY])

    def test_a_pi_archive_folder_renamed_in_letter_case_is_still_read_as_pi(self):
        # PR #18 review 2 (R2-M): after the rename the scan gives Pi, and a check made for "pi" alone read Pi's file as
        # Claude Code's: no rows, but saved as read, so 100 tokens stayed where 110 belong, even after idle refreshes.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())
        self.worker.run_cycle()
        self.worker.stop()
        (self.archive / "pi").rename(self.archive / "Pi")
        again, results = self.restart()

        again.start()  # no session changed in either tool
        again.run_cycle()  # an idle refresh
        again.stop()
        rebuilt, rebuilt_results = self.restart()
        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):  # rebuilds from the archive
            rebuilt.start()

        for result in (*results, *rebuilt_results):
            self.assertIsNone(result.archive_error)
            self.assertEqual(result.totals, (11, 22, 33, 44, 110))
            self.assertEqual(result.by_project, [(KEY, "D:\\made\\up", 11, 22, 33, 44, 110)])
            self.assertEqual({harness for _, _, _, harness, *_ in result.by_day}, {"claude-code", "pi"})
        self.assertEqual(len(results), 2)

    def claude_file(self, name: str, cwd: str | None, *ids: str, folder: str = "D--work-app") -> Path:
        """Append one made-up response per ID to a Claude Code session file, its lines recorded in cwd, or in no cwd
        when it is None."""
        path = self.source / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for msg_id in ids:
                line = assistant(msg_id, msg_id)
                if cwd is None:
                    del line["cwd"]
                else:
                    line["cwd"] = cwd
                f.write(json.dumps(line) + "\n")
        return path

    def pi_file(self, name: str, cwd: str, *ids: str) -> Path:
        """A made-up Pi session file recorded in cwd, with one response per ID."""
        path = self.pi_source / "--D--work-app--" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [pi_header(name, cwd), *(pi_message(entry_id) for entry_id in ids)]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return path

    def write_app(self):
        """D:\\work\\app's sessions from both tools: 120 tokens. Pi's second session spells the folder another way,
        last, so the label keeps that spelling (PR #18 review 1, M1)."""
        stamp(self.claude_file("app.jsonl", "D:\\work\\app", "msg_a"), 1)
        stamp(self.pi_file("pi-app.jsonl", "D:\\work\\app", "e_a"), 2)
        stamp(self.pi_file("pi-app2.jsonl", "d:/WORK/app/", "e_a2"), 3)

    def write_work_app(self):
        """D:\\work-app's sessions from both tools: 210 tokens. Claude Code gives both folders the name D--work-app."""
        self.claude_file("work-app.jsonl", "D:\\work-app", "msg_b", "msg_c")
        self.pi_file("pi-work-app.jsonl", "D:\\work-app", "e_b")

    def check_two_projects(self, first, second):
        """Each folder's sessions arrive in their own refresh, then a READ_RULES change rebuilds them all."""
        first()
        self.worker.run_cycle()
        second()
        self.worker.run_cycle()
        again, results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):
            again.start()

        self.assertEqual(self.failures, [])
        for result in (self.results[-1], results[-1]):
            self.assertEqual(
                result.by_project,
                [
                    ("d:\\work-app", "D:\\work-app", 21, 42, 63, 84, 210),
                    ("d:\\work\\app", "d:/WORK/app/", 12, 24, 36, 48, 120),
                ],
            )
            # The Projects tab shows one row per folder, named by its path.
            projects = project_days(result.by_day, (None, None, None))
            self.assertEqual(
                [(project_label(key, cwd), sums[4]) for key, cwd, sums, _ in projects],
                [("D:\\work-app", 210), ("d:/WORK/app/", 120)],
            )

    def test_folders_claude_code_gives_one_name_are_two_projects(self):
        # Issue #14: D:\work\app and D:\work-app both flatten to D--work-app, so their tokens were added up as one.
        self.check_two_projects(self.write_app, self.write_work_app)

    def test_folders_claude_code_gives_one_name_are_two_projects_whichever_arrives_first(self):
        self.check_two_projects(self.write_work_app, self.write_app)

    def test_a_database_from_before_path_keys_keeps_each_projects_path_after_the_rebuild(self):
        # D-075: the READ_RULES bump reads the archive again and refills the project table from its cwd lines, so the
        # folder-name keys and their entries go, each project keeps its path, and the archive stays as it was.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())
        self.worker.run_cycle()
        self.worker.stop()
        old = duckdb.connect(str(self.archive.parent / "usage.duckdb"))
        old.execute("UPDATE token_usage SET project = ?", [PROJECT])  # keyed by folder name, as before
        old.execute("DELETE FROM project")
        old.execute("INSERT INTO project VALUES (?, ?)", [PROJECT, "D:\\made\\up"])
        old.execute("UPDATE archived_file SET rules = 4")  # the rules before D-075
        old.close()
        archived = {path: path.read_bytes() for path in self.archive.rglob("*.jsonl")}
        again, results = self.restart()

        again.run_cycle()

        self.assertEqual(results[0].by_project, [(KEY, "D:\\made\\up", 11, 22, 33, 44, 110)])
        self.assertEqual(again._con.execute("SELECT * FROM project").fetchall(), [(KEY, "D:\\made\\up")])
        self.assertEqual({path: path.read_bytes() for path in self.archive.rglob("*.jsonl")}, archived)

    @staticmethod
    def limit_history(con) -> list[list[tuple]]:
        """Both limit tables' readings in storage order, without last_seen_at, which moves on with every sighting."""
        return [
            con.execute(
                f'SELECT captured_at::VARCHAR, "window", used_percentage, resets_at::VARCHAR FROM {table} ORDER BY id'
            ).fetchall()
            for table in ("limit_snapshot", "codex_limit_snapshot")
        ]

    def test_limit_history_survives_the_upgrade_rebuild_and_its_retry(self):
        # PR #18 review 2 (R2-L2): the READ_RULES 5 rebuild clears only what the archive gives back, never limit
        # history, whether it fails partway and rolls back or commits. Each source's first reading is older than its
        # file now, so a cleared history could not come back from the files.
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())
        stamp(self.session, 1)
        stamp(self.pi_session, 2)  # read after Claude Code's file, so its failure comes partway through the rebuild
        self.write_status()
        self.write_codex()
        self.worker.run_cycle()
        later = WRITTEN + timedelta(minutes=1)
        self.status_path.write_text(json.dumps(status(five=18)), encoding="utf-8")
        os.utime(self.status_path, (later.timestamp(), later.timestamp()))
        five_hour = {"used_percentage": 43, "resets_at": 1797300600}
        self.write_codex({"rate_limits": {**CODEX["rate_limits"], "five_hour": five_hour}}, written=later)
        self.worker.run_cycle()
        self.worker.stop()
        old = duckdb.connect(str(self.archive.parent / "usage.duckdb"))
        old.execute("UPDATE archived_file SET rules = 4")  # the rules before D-075
        history = self.limit_history(old)
        old.close()
        again, results = self.restart()

        with mock.patch.object(worker_module, "read_pi_rows", side_effect=OSError("made-up read failure")):
            again.run_cycle()
        after_failure = self.limit_history(again._con)
        again.run_cycle()

        self.assertEqual([len(readings) for readings in history], [3, 3])  # each source changed once
        self.assertEqual([result.archive_error for result in results], ["OSError", None])
        self.assertEqual(results[-1].totals, (11, 22, 33, 44, 110))
        self.assertEqual(after_failure, history)
        self.assertEqual(self.limit_history(again._con), history)

    def test_one_folder_in_any_letter_case_is_one_project_named_by_its_latest_path(self):
        # D-077: Claude Code named this folder from d:\Made\UP and Pi recorded D:\made\up, one folder on Windows. The
        # label is the path recorded last: archived files are read oldest change first (AID-036).
        self.session.parent.rmdir()  # D--made-up: the same folder name as d--Made-UP on Windows
        claude = self.claude_file("sess-1.jsonl", "d:\\Made\\UP", "msg_1", folder="d--Made-UP")
        stamp(claude, 1)
        stamp(self.pi_file("pi.jsonl", "D:\\made\\up", "e1"), 2)
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].by_project, [(KEY, "D:\\made\\up", 11, 22, 33, 44, 110)])
        self.claude_file("sess-1.jsonl", "d:\\Made\\UP", "msg_2", folder="d--Made-UP")
        stamp(claude, 3)  # now Claude Code's file changed last
        self.worker.run_cycle()
        again, results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):  # rebuilds from the archive
            again.start()

        for result in (self.results[-1], results[-1]):
            self.assertEqual(result.by_project, [(KEY, "d:\\Made\\UP", 21, 42, 63, 84, 210)])
        self.assertIn("d--Made-UP", [folder.name for folder in self.archive.iterdir()])  # the archive is not renamed

    def test_a_cwd_named_in_another_letter_case_than_its_archive_folder_is_still_the_files_cwd(self):
        # AID-041, D-077: Claude Code made d--Made-UP first, so on Windows its D:\made\up sessions land there too.
        self.session.parent.rmdir()  # D--made-up: the same folder name as d--Made-UP on Windows
        stamp(self.claude_file("sess-1.jsonl", "D:\\made\\up", "msg_1", folder="d--Made-UP"), 1)
        stamp(self.pi_file("pi.jsonl", "D:\\Made\\Up", "e1"), 2)

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].by_project, [(KEY, "D:\\Made\\Up", 11, 22, 33, 44, 110)])

    def test_a_refresh_reads_its_files_oldest_change_first_as_a_rebuild_does(self):
        # AID-036, PR #18 review 1 (P1): a.jsonl comes first in the scan but changed last, so its path is the label.
        stamp(self.claude_file("c.jsonl", "D:\\MADE\\UP", "msg_0", folder=PROJECT), 0)
        self.worker.run_cycle()  # a new database is built from the archive; the next refresh reads only new files
        stamp(self.claude_file("a.jsonl", "D:\\Made\\Up", "msg_1", folder=PROJECT), 2)
        stamp(self.claude_file("b.jsonl", "D:\\made\\up", "msg_2", folder=PROJECT), 1)
        real = worker_module.store.clear_token_rows

        with mock.patch.object(worker_module.store, "clear_token_rows", wraps=real) as clear:
            self.worker.run_cycle()
        again, results = self.restart()
        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):  # rebuilds from the archive
            again.start()

        self.assertEqual(clear.call_count, 0)
        for result in (self.results[-1], results[-1]):
            self.assertEqual(result.by_project, [(KEY, "D:\\Made\\Up", 30, 60, 90, 120, 300)])

    def test_files_changed_at_the_same_time_are_read_in_path_order_as_a_rebuild_does(self):
        # AID-036, PR #18 review 1 (T2): the scan finds z.jsonl before the subagent file below it, but the path order
        # puts z.jsonl last, so its path is the label, in a refresh and after a rebuild.
        stamp(self.claude_file("c.jsonl", "D:\\MADE\\UP", "msg_0", folder=PROJECT), 0)
        self.worker.run_cycle()  # a new database is built from the archive; the next refresh reads only new files
        stamp(self.claude_file("z.jsonl", "D:\\made\\up", "msg_1", folder=PROJECT), 1)
        stamp(self.claude_file("a.jsonl", "D:\\Made\\Up", "msg_2", folder=f"{PROJECT}/sess-1/subagents"), 1)
        self.worker.run_cycle()
        again, results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):  # rebuilds from the archive
            again.start()

        for result in (self.results[-1], results[-1]):
            self.assertEqual(result.by_project, [(KEY, "D:\\made\\up", 30, 60, 90, 120, 300)])

    def test_a_claude_code_file_without_a_cwd_counts_under_the_one_its_folder_records(self):
        # D-076: every file in D--made-up that records a cwd records D:\made\up, so the one without counts there.
        self.write_session(assistant("msg_1", "req_1"))
        self.claude_file("sess-2.jsonl", None, "msg_2", folder=PROJECT)

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])

    def test_files_without_a_cwd_count_under_the_folder_name_when_the_recorded_cwds_disagree(self):
        # D-076: D--work-app holds both D:\work\app's and D:\work-app's sessions, so a file without a cwd could be
        # either, and is shown under the folder name.
        self.claude_file("app.jsonl", "D:\\work\\app", "msg_a")
        self.claude_file("work-app.jsonl", "D:\\work-app", "msg_b")
        self.claude_file("none.jsonl", None, "msg_c", "msg_d")

        self.worker.run_cycle()

        self.assertEqual(
            self.results[-1].by_project,
            [
                ("D--work-app", None, 20, 40, 60, 80, 200),
                ("d:\\work-app", "D:\\work-app", 10, 20, 30, 40, 100),
                ("d:\\work\\app", "D:\\work\\app", 10, 20, 30, 40, 100),
            ],
        )

    def test_a_file_without_a_cwd_follows_what_its_folder_records_across_refreshes_and_restarts(self):
        # AID-037: the same projects whether files arrive in one refresh or several, so a refresh that changes what the
        # folder's recorded cwds agree on rebuilds the rows already stored for a file without one.
        self.claude_file("none.jsonl", None, "msg_n", folder=PROJECT)
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].by_project, [(PROJECT, None, 10, 20, 30, 40, 100)])
        again, results = self.restart()  # a new worker learns the earlier file's cwd from the archive
        self.claude_file("up.jsonl", "D:\\made\\up", "msg_u", folder=PROJECT)
        again.start()
        self.assertEqual(results[-1].by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])
        self.claude_file("made-up.jsonl", "D:\\made-up", "msg_m", folder=PROJECT)  # also named D--made-up
        again.run_cycle()
        split = [
            (PROJECT, None, 10, 20, 30, 40, 100),
            ("d:\\made-up", "D:\\made-up", 10, 20, 30, 40, 100),
            (KEY, "D:\\made\\up", 10, 20, 30, 40, 100),
        ]
        self.assertEqual(results[-1].by_project, split)
        again.stop()
        rebuilt, rebuilt_results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):
            rebuilt.start()

        self.assertEqual(rebuilt_results[-1].by_project, split)

    def test_an_archive_folder_renamed_in_letter_case_gives_the_projects_a_rebuild_gives(self):
        # PR #18 review 1 (M2): Windows paths match their checkpoints in any letter case, but the folder names that
        # group files (D-076) did not, so the new disagreement was missed and the file without a cwd stayed in
        # D:\work\app.
        self.claude_file("app.jsonl", "D:\\work\\app", "msg_a", folder="D--Work-App")
        self.claude_file("none.jsonl", None, "msg_n", folder="D--Work-App")
        self.worker.run_cycle()
        self.assertEqual(self.results[-1].by_project, [("d:\\work\\app", "D:\\work\\app", 20, 40, 60, 80, 200)])
        (self.archive / "D--Work-App").rename(self.archive / "D--work-app")
        again, results = self.restart()
        self.claude_file("work-app.jsonl", "D:\\work-app", "msg_b", folder="D--Work-App")

        again.start()

        split = [
            ("D--work-app", None, 10, 20, 30, 40, 100),
            ("d:\\work-app", "D:\\work-app", 10, 20, 30, 40, 100),
            ("d:\\work\\app", "D:\\work\\app", 10, 20, 30, 40, 100),
        ]
        self.assertEqual(results[-1].by_project, split)
        again.stop()
        rebuilt, rebuilt_results = self.restart()
        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):
            rebuilt.start()
        self.assertEqual(rebuilt_results[-1].by_project, split)

    def test_a_file_that_records_its_cwd_later_moves_all_its_rows_there(self):
        # AID-037: its first rows were counted under the folder name, and an upsert would leave them there.
        self.claude_file("sess-1.jsonl", None, "msg_1", folder=PROJECT)
        self.worker.run_cycle()
        self.claude_file("sess-1.jsonl", "D:\\made\\up", "msg_2", folder=PROJECT)

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])

    def test_a_file_that_records_its_cwd_after_a_restart_moves_all_its_rows_there(self):
        # AID-037: the new worker reads what the file recorded when it was last read, not what it records now.
        self.claude_file("sess-1.jsonl", None, "msg_1", folder=PROJECT)
        self.worker.run_cycle()
        again, results = self.restart()
        self.claude_file("sess-1.jsonl", "D:\\made\\up", "msg_2", folder=PROJECT)

        again.start()

        self.assertEqual(results[-1].by_project, [(KEY, "D:\\made\\up", 20, 40, 60, 80, 200)])

    def test_an_append_beside_a_file_without_a_cwd_does_not_rebuild(self):
        # AID-037: what the folder's files agree on is unchanged, so nothing stored moves; after a restart too.
        self.write_session(assistant("msg_1", "req_1"))
        self.claude_file("none.jsonl", None, "msg_n", folder=PROJECT)
        self.worker.run_cycle()
        again, results = self.restart()
        self.write_session(assistant("msg_2", "req_2"))
        real = worker_module.store.clear_token_rows

        with mock.patch.object(worker_module.store, "clear_token_rows", wraps=real) as clear:
            again.start()

        self.assertEqual(clear.call_count, 0)
        self.assertEqual(results[-1].by_project, [(KEY, "D:\\made\\up", 30, 60, 90, 120, 300)])

    def test_reading_the_same_files_again_never_counts_a_row_twice(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())
        self.worker.run_cycle()
        self.worker.run_cycle()
        self.write_pi(pi_message("e2"))  # an append is read again from the start
        self.worker.run_cycle()
        again, results = self.restart()

        with mock.patch.object(worker_module, "READ_RULES", worker_module.READ_RULES + 1):  # rebuilds from the archive
            again.start()

        self.assertEqual([r.totals for r in self.results[-1:] + results], [(12, 24, 36, 48, 120)] * 2)
        self.assertEqual(again._con.execute("SELECT count(*) FROM token_usage").fetchone(), (3,))

    def test_a_database_from_before_harness_and_effort_is_read_again_once(self):
        # D-068: the columns are added, every archived file is read again under the new rules, and the archive and
        # totals stay as they were.
        self.write_session(assistant("msg_1", "req_1"), assistant("msg_2", "req_2"))
        self.worker.run_cycle()
        totals = self.results[-1].totals
        self.worker.stop()
        db = self.archive.parent / "usage.duckdb"
        old = duckdb.connect(str(db))  # not store.connect, which would add the columns back
        old.execute("ALTER TABLE token_usage DROP COLUMN harness")
        old.execute("ALTER TABLE token_usage DROP COLUMN effort")
        old.execute("UPDATE archived_file SET rules = 3")  # the rules before D-068
        old.close()
        archived = {path: path.read_bytes() for path in self.archive.rglob("*.jsonl")}
        again, results = self.restart()

        with mock.patch.object(worker_module, "read_token_rows", wraps=worker_module.read_token_rows) as read:
            again.run_cycle()
            again.run_cycle()

        self.assertEqual(read.call_count, 1)
        self.assertEqual([r.totals for r in results], [totals, totals])
        stored = again._con.execute("SELECT DISTINCT harness, effort FROM token_usage").fetchall()
        self.assertEqual(stored, [("claude-code", "unknown")])
        self.assertEqual({path: path.read_bytes() for path in self.archive.rglob("*.jsonl")}, archived)

    def test_an_entry_copied_into_a_forked_pi_session_counts_once(self):
        # A fork copies earlier entries with the same id and timestamp, which are their key (AID-013).
        self.write_pi(pi_header(), pi_message())
        fork = self.pi_session.with_name("2026-11-11_pi-sess-2.jsonl")
        lines = (pi_header("pi-sess-2"), pi_message(), pi_message("e2"))
        fork.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

        self.worker.run_cycle()

        self.assertEqual(self.results[-1].totals, (2, 4, 6, 8, 20))

    def test_no_pi_sessions_folder_means_no_pi_copy_and_no_warning(self):
        # AID-018: Pi is not installed, so there is nothing to copy and nothing to warn about every minute.
        self.write_session(assistant())
        self.worker.run_cycle()  # the first refresh warns that it builds the token rows

        with (
            mock.patch.object(worker_module, "archive_sessions", wraps=worker_module.archive_sessions) as copy,
            self.assertNoLogs("headroom", "WARNING"),
        ):
            self.worker.run_cycle()

        self.assertEqual([call.args[0] for call in copy.call_args_list], [self.source])
        self.assertEqual((self.results[-1].copy_failures, self.results[-1].totals[-1]), (0, 100))

    def test_a_broken_link_for_the_pi_sessions_folder_is_refused(self):
        # AID-018: a link whose target is gone still exists, so the link check refuses and counts it.
        gone = self.root / "gone"
        gone.mkdir()
        self.pi_source.parent.mkdir(parents=True)
        make_dir_link(gone, self.pi_source)
        gone.rmdir()

        with self.assertLogs("headroom", "WARNING"):
            self.worker.run_cycle()

        self.assert_nothing_from_pi(1)

    def test_a_linked_app_folder_is_refused_for_pi_sessions_too(self):
        # AID-017: the Pi run's own root checks stop at the archive folder, so the app folder above it is checked too.
        self.write_session(assistant())
        self.write_pi(pi_header(), pi_message())
        real_app = self.root / "elsewhere"
        real_app.mkdir()
        make_dir_link(real_app, self.root / "linked-app")
        linked = RefreshWorker(
            self.source, self.pi_source, self.root / "linked-app" / "archive", self.root / "db" / "usage.duckdb",
            self.status_path, self.codex_path,
        )
        self.addCleanup(linked.stop)
        results = []
        linked.refreshed.connect(finished(results))

        with self.assertLogs("headroom", "WARNING") as logs:
            linked.run_cycle()

        [result] = results
        self.assertEqual(result.copy_failures, 2)  # Claude Code's run and Pi's each refuse it
        self.assertEqual(list(real_app.iterdir()), [])
        self.assertIn("WARNING:headroom.worker:Archive skipped: linked-app is a link", logs.output)

    def pi_elsewhere(self, folder: Path) -> Path:
        """A Pi sessions tree outside ~/.pi, for a link to point at."""
        session = folder / "--D--elsewhere--" / "x.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps(pi_header()) + "\n" + json.dumps(pi_message()) + "\n", encoding="utf-8")
        return folder

    def assert_nothing_from_pi(self, copy_failures: int):
        [result] = self.results
        self.assertEqual((result.copy_failures, result.archive_error, result.totals[-1]), (copy_failures, None, 0))
        self.assertEqual(list(self.archive.rglob("*.jsonl")), [])

    def test_a_linked_pi_agent_folder_is_refused(self):
        elsewhere = self.pi_elsewhere(self.root / "elsewhere" / "sessions").parent
        self.pi_source.parent.parent.mkdir()
        make_dir_link(elsewhere, self.pi_source.parent)

        with self.assertLogs("headroom", "WARNING") as logs:
            self.worker.run_cycle()

        self.assert_nothing_from_pi(1)
        self.assertIn("WARNING:headroom.worker:Archive skipped: agent is a link", logs.output)

    def test_a_linked_pi_sessions_folder_is_refused(self):
        self.pi_source.parent.mkdir(parents=True)
        make_dir_link(self.pi_elsewhere(self.root / "elsewhere"), self.pi_source)

        with self.assertLogs("headroom", "WARNING"):
            self.worker.run_cycle()

        self.assert_nothing_from_pi(1)

    def assert_only_claude_code(self, copy_failures: int):
        """Pi's sessions were neither copied nor read, and Claude Code's refresh went on as usual."""
        [result] = self.results
        self.assertEqual((result.copy_failures, result.archive_error, result.totals[-1]), (copy_failures, None, 100))
        self.assertEqual(list(self.archive.rglob("*.jsonl")), [self.archive / PROJECT / "sess-1.jsonl"])

    def test_a_linked_pi_folder_is_refused(self):
        # PR #13 review 1 (R1): archive_sessions checks sessions and agent, so a linked ~/.pi above them went unseen.
        self.write_session(assistant())
        elsewhere = self.pi_elsewhere(self.root / "elsewhere" / "agent" / "sessions").parents[1]
        make_dir_link(elsewhere, self.pi_source.parents[1])

        with self.assertLogs("headroom", "WARNING") as logs:
            self.worker.run_cycle()

        self.assert_only_claude_code(1)
        self.assertIn("WARNING:headroom.worker:Archive skipped: .pi is a link", logs.output)

    def assert_denied_lookup_is_counted(self, denied: Path):
        # PR #13 review 1 (R2): os.path.lexists answers False on any error, so a denied lookup passed as "no Pi".
        self.write_session(assistant())
        self.write_pi(pi_header(), pi_message())
        real = Path.lstat

        def lstat(path):
            if path == denied:
                raise PermissionError(13, "made-up inspection failure", str(path))
            return real(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat):
            with self.assertLogs("headroom", "WARNING") as logs:
                self.worker.run_cycle()

        self.assert_only_claude_code(1)
        self.assertIn(f"WARNING:headroom.worker:Could not inspect {denied.name}: PermissionError", logs.output)
        self.assertNotIn(str(self.root), "\n".join(logs.output))  # folder names only, never a path

    def test_a_pi_folder_that_cannot_be_inspected_is_counted(self):
        self.assert_denied_lookup_is_counted(self.pi_source.parents[1])

    def test_a_pi_agent_folder_that_cannot_be_inspected_is_counted(self):
        self.assert_denied_lookup_is_counted(self.pi_source.parent)

    def test_a_pi_sessions_folder_that_cannot_be_inspected_is_counted(self):
        self.assert_denied_lookup_is_counted(self.pi_source)

    def test_nothing_below_a_refused_pi_folder_is_looked_up(self):
        # PR #13 review 2: once ~/.pi is refused, as a link or a failed lookup, agent and sessions are never inspected.
        pi = self.pi_source.parents[1]
        make_dir_link(self.pi_elsewhere(self.root / "elsewhere" / "agent" / "sessions").parents[1], pi)
        real, looked_up, denied = Path.lstat, [], []

        def lstat(path):
            looked_up.append(path)
            if path in denied:
                raise PermissionError(13, "made-up inspection failure", str(path))
            return real(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat), self.assertLogs("headroom", "WARNING"):
            self.worker.run_cycle()  # ~/.pi is a link
            pi.unlink()  # removes the link itself, never its target
            self.write_pi(pi_header(), pi_message())
            denied.append(pi)
            self.worker.run_cycle()  # ~/.pi cannot be inspected

        # Per refresh, the Pi copy and the Codex limit read (D-070) each look at ~/.pi once.
        self.assertEqual([path for path in looked_up if path.is_relative_to(pi)], [pi] * 4)
        self.assertEqual([result.copy_failures for result in self.results], [1, 1])
        self.assertEqual([result.codex_file_state for result in self.results], ["refused", "unreadable"])

    def test_a_linked_pi_archive_folder_is_refused(self):
        self.write_pi(pi_header(), pi_message())
        outside = self.root / "outside"
        outside.mkdir()
        self.archive.mkdir(parents=True)
        make_dir_link(outside, self.archive / "pi")

        with self.assertLogs(archive_module.log, "WARNING"):
            self.worker.run_cycle()

        self.assert_nothing_from_pi(1)
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_linked_folder_in_the_pi_sessions_folder_is_skipped(self):
        self.write_pi(pi_header(), pi_message())
        make_dir_link(self.pi_elsewhere(self.root / "elsewhere") / "--D--elsewhere--", self.pi_source / "--D--linked--")

        self.worker.run_cycle()

        [result] = self.results
        self.assertEqual((result.copy_failures, result.totals[-1]), (0, 10))
        archived = self.archive / "pi" / self.pi_session.relative_to(self.pi_source)
        self.assertEqual(list(self.archive.rglob("*.jsonl")), [archived])

    def test_a_linked_pi_session_file_is_skipped(self):
        outside = self.pi_elsewhere(self.root / "elsewhere") / "--D--elsewhere--" / "x.jsonl"
        self.pi_session.parent.mkdir(parents=True)
        try:
            os.symlink(outside, self.pi_session)
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.worker.run_cycle()

        self.assert_nothing_from_pi(0)

    def test_session_files_that_cannot_be_copied_are_counted_from_both_tools(self):
        self.write_session(assistant("msg_1", "req_1"))
        self.write_pi(pi_header(), pi_message())
        real = archive_module._copy_if_changed

        def fails(src, *args):
            if src in (self.session, self.pi_session):
                raise PermissionError(13, "made-up copy failure")
            return real(src, *args)

        with mock.patch.object(archive_module, "_copy_if_changed", fails):
            with self.assertLogs(archive_module.log, "WARNING"):
                self.worker.run_cycle()

        [result] = self.results
        self.assertEqual((result.copy_failures, result.archive_error), (2, None))

    def test_logs_and_results_hold_counts_and_file_names_only(self):
        self.write_session(assistant(), '{"broken": "' + SECRET)

        with self.assertLogs("headroom", level="DEBUG") as logs:
            self.worker.start()

        text = "\n".join(logs.output)
        self.assertIn("sess-1.jsonl", text)  # the format problem names its file
        self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET, repr(self.results))


class WeekEndTest(unittest.TestCase):
    def test_the_current_window_ends_at_the_weekly_reset_after_now_or_at_now(self):
        # AID-022: a passed reset, still shown by D-026, is moved on by whole weeks; no weekly reading means now.
        now = datetime(2026, 12, 15, 12, tzinfo=UTC)
        hour = timedelta(hours=1)
        cases = {
            now + hour: now + hour,
            now: now + WEEK,  # a reset at now has passed
            now - hour: now - hour + WEEK,
            now - 3 * WEEK - hour: now - hour + WEEK,
        }
        for resets_at, end in cases.items():
            with self.subTest(resets_at=resets_at):
                self.assertEqual(worker_module._week_end(LimitReading(WRITTEN, 31.0, resets_at), now), end)
        self.assertEqual(worker_module._week_end(None, now), now)


class DataFolderTest(unittest.TestCase):
    """PR #3 review: startup checks the app folder before it creates the lock, log, or database in it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_a_plain_folder_is_accepted_even_before_it_exists(self):
        self.assertIsNone(data_folder_problem(self.root / "headroom"))

    def test_a_linked_app_folder_or_parent_is_refused(self):
        (self.root / "real" / "headroom").mkdir(parents=True)
        make_dir_link(self.root / "real" / "headroom", self.root / "headroom")
        make_dir_link(self.root / "real", self.root / "linked-parent")
        for folder in (self.root / "headroom", self.root / "linked-parent" / "headroom"):
            with self.subTest(folder=folder):
                self.assertIn("Headroom did not start", data_folder_problem(folder))
                self.assertIn("is a link", data_folder_problem(folder))

    def test_a_folder_that_cannot_be_inspected_is_a_startup_error_not_a_link(self):
        # PR #3 review 4: a permission error on a plain folder was reported as a linked data folder.
        data = self.root / "headroom"
        data.mkdir()
        real = Path.lstat
        for blocked in (data, self.root):
            with self.subTest(blocked=blocked):

                def denied(path):
                    if path == blocked:
                        raise PermissionError("denied")
                    return real(path)

                with mock.patch.object(Path, "lstat", denied):
                    problem = data_folder_problem(data)
                self.assertEqual(problem, "Headroom did not start: it cannot write to its data folder.")
                self.assertNotIn("is a link", problem)

    def test_a_file_where_the_app_folder_should_be_is_a_startup_error(self):
        # PR #3 review 2: creating the folder raised before any window, with no message.
        (self.root / "headroom").write_text("made-up file", encoding="utf-8")
        with self.assertRaises(OSError):
            prepare_data_folder(self.root / "headroom")

    def test_a_log_that_cannot_be_opened_is_a_startup_error_and_frees_the_lock(self):
        data = self.root / "headroom"
        (data / "headroom.log").mkdir(parents=True)  # a folder where the log file should be
        with self.assertRaises(OSError):
            prepare_data_folder(data)
        lock = take_lock(data / "headroom.lock")
        self.assertIsNotNone(lock)
        lock.unlock()

    def test_the_app_folder_and_its_lock_are_named_for_headroom(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(app_data_dir(), self.root / "headroom")
        data = self.root / "headroom"
        data.mkdir()
        held = take_lock(data / "headroom.lock")
        self.addCleanup(held.unlock)
        self.assertIsNone(prepare_data_folder(data))  # another copy holds headroom.lock


# Left by a v0.1.0 copy that ended without unlocking: a process ID no running process has, and no host name.
STALE_LOCK = "2147483644\nusageapp.exe\n\n"


def files_in(folder: Path) -> dict[str, str]:
    return {path.relative_to(folder).as_posix(): path.read_text("utf-8") for path in folder.rglob("*") if path.is_file()}


class DataMoveTest(unittest.TestCase):
    """D-063: the first start renames v0.1.0's app folder (usageapp) to headroom, before the lock is taken."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old, self.new = self.root / "usageapp", self.root / "headroom"

    def make_data(self, folder: Path, label: str) -> dict[str, str]:
        for name in ("usage.duckdb", f"archive/{PROJECT}/s.jsonl"):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(f"made-up {label} {name}", encoding="utf-8")
        return files_in(folder)

    def test_the_old_folder_is_renamed_when_the_new_one_is_missing(self):
        before = self.make_data(self.old, "old")
        (self.old / "usageapp.log").write_text("made-up log", encoding="utf-8")
        (self.old / "usageapp.log.1").write_text("made-up rotated log", encoding="utf-8")
        (self.old / "usageapp.lock").write_text(STALE_LOCK, encoding="utf-8")

        self.assertIsNone(move_old_data(self.old, self.new))

        self.assertFalse(self.old.exists())
        logs = {"headroom.log": "made-up log", "headroom.log.1": "made-up rotated log"}
        self.assertEqual(files_in(self.new), before | logs)  # the stale usageapp.lock is gone
        with self.assertNoLogs("headroom"):
            log_old_folder_left(self.old, self.new)

    def test_when_both_folders_exist_the_new_one_is_used_and_the_old_one_left_with_a_warning(self):
        old_before, new_before = self.make_data(self.old, "old"), self.make_data(self.new, "new")

        self.assertIsNone(move_old_data(self.old, self.new))

        self.assertEqual(files_in(self.old), old_before)
        self.assertEqual(files_in(self.new), new_before)
        with self.assertLogs("headroom", level="WARNING") as logs:
            log_old_folder_left(self.old, self.new)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(r"%LOCALAPPDATA%\usageapp", logs.output[0])
        self.assertIn(r"%LOCALAPPDATA%\headroom", logs.output[0])
        self.assertNotIn(str(self.root), logs.output[0])  # an absolute path can hold the Windows user name

    def test_without_an_old_folder_nothing_happens(self):
        self.assertIsNone(move_old_data(self.old, self.new))
        self.assertFalse(self.new.exists())
        self.new.mkdir()
        self.assertIsNone(move_old_data(self.old, self.new))
        with self.assertNoLogs("headroom"):
            log_old_folder_left(self.old, self.new)

    def test_a_linked_old_folder_is_never_touched_and_stops_the_start(self):
        real = self.root / "real"
        before = self.make_data(real, "old")
        make_dir_link(real, self.old)
        for new_exists in (False, True):
            if new_exists:
                self.new.mkdir()
            with self.subTest(new_exists=new_exists):
                problem = move_old_data(self.old, self.new)
                self.assertEqual(problem, data_folder_problem(self.old))
                self.assertIn("is a link", problem)
                self.assertTrue(is_link(self.old))
                self.assertEqual(files_in(real), before)
                self.assertEqual(self.new.exists(), new_exists)

    def test_nothing_moves_while_the_old_app_is_running(self):
        self.make_data(self.old, "old")
        held = take_lock(self.old / "usageapp.lock")  # this test process plays the running v0.1.0 copy
        self.addCleanup(held.unlock)
        before = files_in(self.old)

        self.assertEqual(move_old_data(self.old, self.new), "Close usageapp before starting Headroom.")

        self.assertEqual(files_in(self.old), before)
        self.assertFalse(self.new.exists())

    def test_with_both_folders_the_start_still_waits_for_the_old_app_to_close(self):
        # PR #6 review R1: with both folders there, Headroom started while v0.1.0 was still running.
        self.make_data(self.old, "old")
        new_before = self.make_data(self.new, "new")
        held = take_lock(self.old / "usageapp.lock")  # this test process plays the running v0.1.0 copy
        self.addCleanup(held.unlock)
        old_before = files_in(self.old)

        self.assertEqual(move_old_data(self.old, self.new), "Close usageapp before starting Headroom.")

        self.assertEqual(files_in(self.old), old_before)
        self.assertEqual(files_in(self.new), new_before)  # no headroom.lock or headroom.log either
        held.unlock()
        self.assertIsNone(move_old_data(self.old, self.new))
        with self.assertLogs("headroom", level="WARNING"):
            log_old_folder_left(self.old, self.new)

    def test_with_both_folders_a_stale_old_lock_does_not_stop_the_start(self):
        self.make_data(self.old, "old")
        new_before = self.make_data(self.new, "new")
        (self.old / "usageapp.lock").write_text(STALE_LOCK, encoding="utf-8")
        old_before = files_in(self.old)

        self.assertIsNone(move_old_data(self.old, self.new))

        self.assertEqual(files_in(self.old), old_before)  # the stale lock file too
        self.assertEqual(files_in(self.new), new_before)

    def test_a_failed_rename_leaves_both_folders_and_stops_the_start(self):
        self.make_data(self.old, "old")
        (self.old / "usageapp.lock").write_text(STALE_LOCK, encoding="utf-8")  # PR #6 review R3: kept as well
        before = files_in(self.old)
        with open(self.old / "usage.duckdb", "rb"):  # a file in use, so Windows refuses to rename its folder
            problem = move_old_data(self.old, self.new)

        self.assertIn("Headroom did not start: it could not move", problem)
        self.assertEqual(files_in(self.old), before)
        self.assertFalse(self.new.exists())


class SingleInstanceLockTest(unittest.TestCase):
    def test_a_second_copy_cannot_take_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "headroom.lock"
            first = take_lock(path)
            self.assertIsNotNone(first)
            # However long the first copy has been open, its lock is not stale.
            hour_ago = time.time() - 3600
            os.utime(path, (hour_ago, hour_ago))

            self.assertIsNone(take_lock(path))

            first.unlock()
            again = take_lock(path)
            self.assertIsNotNone(again)
            again.unlock()

    def test_a_lock_that_cannot_be_created_is_not_reported_as_another_copy(self):
        # PR #3 review: "already running" is only for a lock another copy holds; other failures are errors.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):
                take_lock(Path(tmp) / "missing folder" / "headroom.lock")


if __name__ == "__main__":
    unittest.main()
