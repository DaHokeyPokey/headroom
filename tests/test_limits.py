"""Limit reading tests. Temporary status files and databases only, never the real status file."""

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from headroom import limits as limits_module
from headroom import store
from headroom.limits import LimitReading, LimitTracker
from tests.test_archive import make_dir_link

WRITTEN = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)  # the status file's modified time in these tests
FIVE_RESET = 1794436200
WEEK_RESET = 1794859200


def status(five=17, week=31, five_reset=FIVE_RESET, week_reset=WEEK_RESET):
    return {
        "session_id": "made-up",
        "rate_limits": {
            "five_hour": {"used_percentage": five, "resets_at": five_reset},
            "seven_day": {"used_percentage": week, "resets_at": week_reset},
        },
    }


GOOD = {
    "five_hour": LimitReading(WRITTEN, 17.0, datetime.fromtimestamp(FIVE_RESET, UTC)),
    "seven_day": LimitReading(WRITTEN, 31.0, datetime.fromtimestamp(WEEK_RESET, UTC)),
}

# A made-up codex-limit-last.json, as pi/codex-limit-file.js writes it (D-081).
CODEX = {
    "rate_limits": {
        "five_hour": {"used_percentage": 42, "resets_at": 1797300600},
        "seven_day": {"used_percentage": 12, "resets_at": 1797883200},
    }
}
CODEX_GOOD = {
    "five_hour": LimitReading(WRITTEN, 42.0, datetime.fromtimestamp(1797300600, UTC)),
    "seven_day": LimitReading(WRITTEN, 12.0, datetime.fromtimestamp(1797883200, UTC)),
}


def file_time_fails(error: type[Exception], file_time: datetime) -> type[datetime]:
    """A stand-in for limits.datetime that cannot convert one file time, as for an unsupported modification time.
    Every other time, such as a reset time, still converts."""

    class FileTimeFails(datetime):
        @classmethod
        def fromtimestamp(cls, timestamp, tz=None):
            if timestamp == file_time.timestamp():
                raise error("made-up unsupported file time")
            return datetime.fromtimestamp(timestamp, tz)

    return FileTimeFails


class LimitTrackerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "statusline-last.json"
        self.con = store.connect(Path(tmp.name) / "usage.duckdb")
        self.addCleanup(self.con.close)
        self.tracker = LimitTracker(self.con, self.path)

    def write(self, data, written=WRITTEN, path=None):
        path = path or self.path
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        os.utime(path, (written.timestamp(), written.timestamp()))

    def snapshot_count(self, table="limit_snapshot"):
        return self.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_codex_and_claude_readings_are_kept_apart_and_each_survives_a_restart(self):
        # D-083: Codex readings go in their own table, so neither agent's rows change the other's.
        codex_path = self.path.with_name("codex-limit-last.json")
        codex = LimitTracker(self.con, codex_path, "codex_limit_snapshot")
        self.write(status())
        self.write(CODEX, path=codex_path)

        self.assertEqual(self.tracker.refresh(), GOOD)
        self.assertEqual(codex.refresh(), CODEX_GOOD)
        self.assertEqual((self.snapshot_count(), self.snapshot_count("codex_limit_snapshot")), (2, 2))

        later = datetime(2026, 11, 11, 11, 0, tzinfo=UTC)
        self.write(status(five=18), written=later)
        self.tracker.refresh()
        self.assertEqual((self.snapshot_count(), self.snapshot_count("codex_limit_snapshot")), (3, 2))
        self.write({"rate_limits": {"seven_day": {"used_percentage": 13, "resets_at": 1797883200}}}, later, codex_path)
        codex.refresh()
        self.assertEqual((self.snapshot_count(), self.snapshot_count("codex_limit_snapshot")), (3, 3))

        # A real restart (PR #17 review A1): the database is closed and the same file opened again.
        self.path.unlink()
        codex_path.unlink()
        self.con.close()
        self.con = con = store.connect(self.path.with_name("usage.duckdb"))
        self.addCleanup(con.close)

        def history(table):
            return con.execute(f'SELECT "window", used_percentage FROM {table} ORDER BY id').fetchall()

        self.assertEqual(history("limit_snapshot"), [("five_hour", 17.0), ("seven_day", 31.0), ("five_hour", 18.0)])
        self.assertEqual(
            history("codex_limit_snapshot"), [("five_hour", 42.0), ("seven_day", 12.0), ("seven_day", 13.0)]
        )
        claude_again = LimitTracker(con, self.path)
        codex_again = LimitTracker(con, codex_path, "codex_limit_snapshot")

        claude = {"five_hour": LimitReading(later, 18.0, GOOD["five_hour"].resets_at),
                  "seven_day": GOOD["seven_day"]._replace(updated_at=later)}  # seen again in the later file
        codex_week = LimitReading(later, 13.0, CODEX_GOOD["seven_day"].resets_at)
        self.assertEqual(claude_again.refresh(), claude)
        self.assertEqual(codex_again.refresh(), {**CODEX_GOOD, "seven_day": codex_week})

    def test_a_linked_pi_folder_above_the_codex_files_folder_is_refused(self):
        # As for Pi's sessions (PR #13 review 2): nothing below a linked ~/.pi is read, so ~/.pi is checked too.
        real = self.path.parent / "real-pi"
        (real / "agent").mkdir(parents=True)
        self.write(CODEX, path=real / "agent" / "codex-limit-last.json")
        linked = self.path.parent / ".pi"
        make_dir_link(real, linked)
        tracker = LimitTracker(self.con, linked / "agent" / "codex-limit-last.json", "codex_limit_snapshot", 2)

        self.assertEqual(tracker.refresh(), {"five_hour": None, "seven_day": None})
        self.assertEqual(tracker.file_state, "refused")

    def test_valid_data_returns_both_windows(self):
        self.write(status())

        self.assertEqual(self.tracker.refresh(), GOOD)
        self.assertEqual(self.tracker.file_state, "found")

    def test_nothing_yet_returns_no_readings(self):
        self.assertEqual(self.tracker.refresh(), {"five_hour": None, "seven_day": None})
        self.assertEqual(self.tracker.file_state, "missing")

    def test_missing_file_keeps_last_good_values(self):
        self.write(status())
        self.tracker.refresh()
        self.path.unlink()

        self.assertEqual(self.tracker.refresh(), GOOD)
        self.assertEqual(self.tracker.file_state, "missing")

    def test_partial_or_invalid_file_keeps_last_good_values(self):
        self.write(status())
        self.tracker.refresh()

        for bad in ('{"rate_limits": {"five_hour": {"used_perc', "", "[]", "null", '{"rate_limits": []}'):
            with self.subTest(bad=bad):
                self.write(bad)
                self.assertEqual(self.tracker.refresh(), GOOD)
                self.assertEqual(self.tracker.file_state, "found")

    def test_deeply_nested_file_keeps_last_good_values(self):
        self.write(status())
        self.tracker.refresh()

        self.write("[" * 100_000 + "]" * 100_000)  # json.loads raises RecursionError here, not ValueError

        self.assertEqual(self.tracker.refresh(), GOOD)
        self.assertEqual(self.tracker.file_state, "found")

    def test_a_file_time_that_cannot_be_converted_keeps_last_good_values(self):
        # PR #17 review F2: the error escaped the reader and failed the whole refresh.
        self.write(status())
        self.tracker.refresh()
        odd = datetime(2026, 11, 11, 10, 7, tzinfo=UTC)
        self.write(status(five=50), written=odd)

        for error in (OSError, OverflowError, ValueError):
            with self.subTest(error=error.__name__):
                with mock.patch.object(limits_module, "datetime", file_time_fails(error, odd)):
                    self.assertEqual(self.tracker.refresh(), GOOD)
                self.assertEqual(self.tracker.file_state, "found")

        self.assertEqual(self.tracker.refresh()["five_hour"], LimitReading(odd, 50.0, GOOD["five_hour"].resets_at))

    def test_file_without_rate_limits_keeps_last_good_values(self):
        self.write(status())
        self.tracker.refresh()
        self.write({"session_id": "made-up"})

        self.assertEqual(self.tracker.refresh(), GOOD)

    def test_out_of_range_values_are_rejected(self):
        self.write(status())
        self.tracker.refresh()

        bad_values = [
            {"five": 101},
            {"five": -1},
            {"five": "17"},
            {"five": True},
            {"five": None},
            {"five_reset": 0},
            {"five_reset": "1794436200"},
            {"five_reset": 10**20},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                self.write(status(**bad), written=datetime(2026, 11, 11, 11, 0, tzinfo=UTC))
                self.assertEqual(self.tracker.refresh()["five_hour"], GOOD["five_hour"])

    def test_one_bad_window_does_not_block_the_other(self):
        later = datetime(2026, 11, 11, 11, 0, tzinfo=UTC)
        self.write(status())
        self.tracker.refresh()
        self.write(status(five=101, week=40), written=later)

        readings = self.tracker.refresh()

        self.assertEqual(readings["five_hour"], GOOD["five_hour"])
        self.assertEqual(readings["seven_day"], LimitReading(later, 40.0, GOOD["seven_day"].resets_at))

    def test_passed_reset_time_still_returns_last_reading(self):
        self.write(status(five_reset=1))

        self.assertEqual(self.tracker.refresh()["five_hour"].resets_at, datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC))

    def test_snapshot_added_only_when_a_value_changes(self):
        self.write(status())
        self.tracker.refresh()
        self.write(status(), written=datetime(2026, 11, 11, 10, 5, tzinfo=UTC))  # rewritten, same values
        self.tracker.refresh()
        self.tracker.refresh()
        self.assertEqual(self.snapshot_count(), 2)

        self.write(status(five=18), written=datetime(2026, 11, 11, 10, 9, tzinfo=UTC))
        self.tracker.refresh()

        self.assertEqual(self.snapshot_count(), 3)
        self.assertEqual(store.latest_limit_reading(self.con, "five_hour")[1], 18.0)

    def test_unchanged_value_still_updates_last_updated_time(self):
        later = datetime(2026, 11, 11, 10, 5, tzinfo=UTC)
        self.write(status())
        self.tracker.refresh()
        self.write(status(), written=later)

        self.assertEqual(self.tracker.refresh()["five_hour"].updated_at, later)

    def test_restart_keeps_the_latest_time_an_unchanged_reading_was_seen(self):
        later = datetime(2026, 11, 11, 10, 5, tzinfo=UTC)
        self.write(status())
        self.tracker.refresh()
        self.write(status(), written=later)  # same values, written again
        self.tracker.refresh()
        self.path.unlink()

        restarted = LimitTracker(self.con, self.path)

        self.assertEqual(restarted.refresh()["five_hour"].updated_at, later)

    def test_restart_returns_the_newest_reading_when_file_times_tie(self):
        self.write(status())  # 17% at WRITTEN
        self.tracker.refresh()
        self.write(status(five=40))  # 40% with the same file time
        self.tracker.refresh()
        self.path.unlink()

        restarted = LimitTracker(self.con, self.path)

        self.assertEqual(restarted.refresh()["five_hour"].used_percentage, 40.0)

    def test_unreadable_status_file_keeps_last_values(self):
        self.write(status())
        self.tracker.refresh()

        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            self.assertEqual(self.tracker.refresh(), GOOD)

        self.assertEqual(self.tracker.file_state, "unreadable")

    def test_status_file_that_cannot_be_checked_keeps_last_values(self):
        self.write(status())
        self.tracker.refresh()
        real_stat = Path.stat

        def denied_stat(path, *, follow_symlinks=True):
            if path == self.path and follow_symlinks:  # lstat (the link check) still works
                raise PermissionError("denied")
            return real_stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(Path, "stat", denied_stat):
            self.assertEqual(self.tracker.refresh(), GOOD)

        self.assertEqual(self.tracker.file_state, "unreadable")

    def test_status_path_that_cannot_be_inspected_is_unreadable_not_missing(self):
        self.write(status())
        real_stat = Path.stat

        def denied_lstat(path, *, follow_symlinks=True):
            if path == self.path and not follow_symlinks:  # the link check itself is denied
                raise PermissionError("denied")
            return real_stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(Path, "stat", denied_lstat):
            self.tracker.refresh()

        self.assertEqual(self.tracker.file_state, "unreadable")

    def test_folder_at_status_path_is_refused(self):
        self.path.mkdir()

        self.assertEqual(self.tracker.refresh(), {"five_hour": None, "seven_day": None})
        self.assertEqual(self.tracker.file_state, "refused")

    def test_status_rewritten_while_being_read_keeps_last_values(self):
        later = datetime(2026, 11, 11, 10, 5, tzinfo=UTC)
        self.write(status())
        self.tracker.refresh()
        real_read_text = Path.read_text

        def rewrite_then_read(path, *args, **kwargs):
            self.write(status(five=50), written=later)  # statusline.js writes again after the time was taken
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", rewrite_then_read):
            self.assertEqual(self.tracker.refresh(), GOOD)

        self.assertEqual(self.tracker.refresh()["five_hour"], LimitReading(later, 50.0, GOOD["five_hour"].resets_at))

    def test_linked_status_file_is_refused(self):
        self.write(status())
        self.tracker.refresh()
        other = self.path.with_name("other.json")
        other.write_text(json.dumps(status(five=99)), encoding="utf-8")
        self.path.unlink()
        try:
            os.symlink(other, self.path)
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.assertEqual(self.tracker.refresh(), GOOD)
        self.assertEqual(self.tracker.file_state, "refused")

    def test_linked_claude_folder_is_refused(self):
        real = self.path.parent / "real-claude"
        real.mkdir()
        (real / "statusline-last.json").write_text(json.dumps(status()), encoding="utf-8")
        linked = self.path.parent / "linked-claude"
        make_dir_link(real, linked)
        tracker = LimitTracker(self.con, linked / "statusline-last.json")

        self.assertEqual(tracker.refresh(), {"five_hour": None, "seven_day": None})
        self.assertEqual(tracker.file_state, "refused")

    def test_linked_claude_folder_without_the_file_is_refused(self):
        real = self.path.parent / "real-claude"
        real.mkdir()  # no status file at the link's target
        linked = self.path.parent / "linked-claude"
        make_dir_link(real, linked)
        tracker = LimitTracker(self.con, linked / "statusline-last.json")

        tracker.refresh()

        self.assertEqual(tracker.file_state, "refused")

    def test_claude_folder_that_cannot_be_inspected_is_unreadable(self):
        self.write(status())
        folder = self.path.parent
        real_lstat = Path.lstat

        def denied(path):
            if path == folder:
                raise PermissionError("denied")
            return real_lstat(path)

        with mock.patch.object(Path, "lstat", denied):
            self.tracker.refresh()

        self.assertEqual(self.tracker.file_state, "unreadable")

    def test_status_file_is_inspected_once(self):
        self.write(status())
        real_lstat = Path.lstat
        lookups = []

        def second_lookup_denied(path):
            if path == self.path:
                lookups.append(path)
                if len(lookups) > 1:
                    raise PermissionError("denied")
            return real_lstat(path)

        with mock.patch.object(Path, "lstat", second_lookup_denied):
            self.assertEqual(self.tracker.refresh(), GOOD)

        self.assertEqual(self.tracker.file_state, "found")

    def test_restart_returns_stored_readings(self):
        self.write(status())
        self.tracker.refresh()
        self.path.unlink()

        restarted = LimitTracker(self.con, self.path)

        self.assertEqual(restarted.refresh(), GOOD)


if __name__ == "__main__":
    unittest.main()
