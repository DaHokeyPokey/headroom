"""Archive tests. Temporary folders and made-up session files only."""

import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from headroom import archive

LINE = '{"type": "made-up"}\n'


def make_dir_link(target, link):
    """A junction on Windows (no admin needed), a symlink elsewhere."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


class ArchiveSessionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "projects"
        self.archive = self.root / "archive"
        self.source.mkdir()

    def write(self, rel, text=LINE):
        path = self.source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_archive(self):
        """The number of files copied."""
        return archive.archive_sessions(self.source, self.archive)[0]

    def archived(self, rel):
        return (self.archive / rel).read_text(encoding="utf-8")

    def make_outside_file(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.jsonl").write_text(LINE, encoding="utf-8")
        return outside

    def test_copies_new_jsonl_files_with_same_relative_path(self):
        self.write("proj-a/s1.jsonl")
        self.write("proj-a/s1/subagents/agent-1.jsonl")
        self.write("proj-a/notes.txt")

        self.assertEqual(self.run_archive(), 2)
        self.assertEqual(self.archived("proj-a/s1.jsonl"), LINE)
        self.assertEqual(self.archived("proj-a/s1/subagents/agent-1.jsonl"), LINE)
        self.assertFalse((self.archive / "proj-a/notes.txt").exists())

    def test_unchanged_files_are_not_copied_again(self):
        self.write("p/s.jsonl")
        self.run_archive()

        self.assertEqual(self.run_archive(), 0)

    def test_grown_file_is_copied_again(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write('{"type": "more"}\n')

        self.assertEqual(self.run_archive(), 1)
        self.assertEqual(self.archived("p/s.jsonl"), src.read_text(encoding="utf-8"))

    def test_same_size_file_with_new_time_is_copied_again(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        src.write_text('{"type": "changed"}\n', encoding="utf-8")  # same length as LINE
        later = src.stat().st_mtime_ns + 5_000_000_000
        os.utime(src, ns=(later, later))

        self.assertEqual(self.run_archive(), 1)
        self.assertEqual(self.archived("p/s.jsonl"), '{"type": "changed"}\n')

    def test_interrupted_copy_leaves_no_partial_file(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write('{"type": "more"}\n')
        self.write("p/new.jsonl")  # never archived, so this one is a first copy

        def partial_copy(_fsrc, fdst):
            fdst.write(b"partial")
            raise OSError("interrupted")

        with (
            mock.patch.object(archive.shutil, "copyfileobj", side_effect=partial_copy),
            self.assertLogs(archive.log, "WARNING") as logs,
        ):
            self.assertEqual(self.run_archive(), 0)

        self.assertCountEqual(
            logs.output,
            [
                "WARNING:headroom.archive:Could not archive new.jsonl: OSError",
                "WARNING:headroom.archive:Could not archive s.jsonl: OSError",
            ],
        )
        self.assertEqual(self.archived("p/s.jsonl"), LINE)
        self.assertEqual([p.name for p in (self.archive / "p").iterdir()], ["s.jsonl"])

    def test_source_that_shrinks_during_copy_keeps_longer_copy(self):
        src = self.write("p/s.jsonl", LINE * 2)
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write(LINE)  # grown, so a copy starts

        def shrunk_copy(_fsrc, fdst):
            fdst.write(LINE.encode())  # the source was cut down while it was being copied

        with (
            mock.patch.object(archive.shutil, "copyfileobj", side_effect=shrunk_copy),
            self.assertLogs(archive.log, "WARNING") as logs,
        ):
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Kept the longer archived copy of s.jsonl"])
        self.assertEqual(self.archived("p/s.jsonl"), LINE * 2)
        self.assertEqual([p.name for p in (self.archive / "p").iterdir()], ["s.jsonl"])

    def test_failed_link_lookup_does_not_hide_the_longer_copy(self):
        src = self.write("p/s.jsonl", LINE * 2)
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write(LINE)  # grown, so a copy starts
        dest = self.archive / "p" / "s.jsonl"
        real_is_link = archive.is_link

        def shrunk_copy(_fsrc, fdst):
            fdst.write(LINE.encode())  # the source was cut down while it was being copied

        with (
            mock.patch.object(archive.shutil, "copyfileobj", side_effect=shrunk_copy),
            # is_link answers True when it cannot read metadata, as on an access error
            mock.patch.object(archive, "is_link", side_effect=lambda p: p == dest or real_is_link(p)),
            self.assertLogs(archive.log, "WARNING"),
        ):
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(self.archived("p/s.jsonl"), LINE * 2)

    def test_archived_entry_that_cannot_be_inspected_is_left_alone(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write(LINE)
        dest = self.archive / "p" / "s.jsonl"
        real_lstat = Path.lstat

        def denied(path):
            if path == dest:
                raise PermissionError("denied")
            return real_lstat(path)

        with mock.patch.object(Path, "lstat", denied), self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Could not archive s.jsonl: PermissionError"])
        self.assertEqual(self.archived("p/s.jsonl"), LINE)

    def test_archive_runs_one_at_a_time(self):
        self.write("p/s.jsonl")

        with archive._run_lock:
            worker = threading.Thread(target=self.run_archive)
            worker.start()
            worker.join(timeout=0.2)
            self.assertTrue(worker.is_alive())  # waits for the run already in progress

        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.archived("p/s.jsonl"), LINE)

    def test_a_stop_ends_the_copy_between_files_and_keeps_whole_copies(self):
        # Issue #23: quitting waited for the whole copy. A stop ends it before the next file, so every copy made is
        # whole (D-033), and the next run copies the rest.
        for name in ("a", "b", "c"):
            self.write(f"p/{name}.jsonl")
        stop = threading.Event()
        real = archive._copy_if_changed

        def copy_then_quit(*args):
            copied = real(*args)
            stop.set()  # the app quits while the first file is copied
            return copied

        with mock.patch.object(archive, "_copy_if_changed", side_effect=copy_then_quit) as copies:
            with self.assertRaises(archive.Stopped):
                archive.archive_sessions(self.source, self.archive, stop)

        self.assertEqual(copies.call_count, 1)
        archived = list((self.archive / "p").iterdir())
        self.assertEqual(len(archived), 1)  # one whole copy, and no temporary file
        self.assertEqual(archived[0].read_text(encoding="utf-8"), LINE)
        self.assertEqual(self.run_archive(), 2)

    def test_failed_replace_keeps_old_copy(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        with src.open("a", encoding="utf-8") as f:
            f.write('{"type": "more"}\n')

        with (
            mock.patch.object(archive.os, "replace", side_effect=PermissionError("locked")),
            self.assertLogs(archive.log, "WARNING"),
        ):
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(self.archived("p/s.jsonl"), LINE)
        self.assertEqual([p.name for p in (self.archive / "p").iterdir()], ["s.jsonl"])

    def test_copy_is_flushed_to_disk_before_replace(self):
        self.write("p/s.jsonl")
        calls = mock.Mock()
        calls.fsync.side_effect = os.fsync
        calls.replace.side_effect = os.replace

        with (
            mock.patch.object(archive.os, "fsync", calls.fsync),
            mock.patch.object(archive.os, "replace", calls.replace),
        ):
            self.run_archive()

        self.assertEqual([name for name, _args, _kwargs in calls.mock_calls], ["fsync", "replace"])
        self.assertEqual(self.archived("p/s.jsonl"), LINE)

    def test_read_only_source_does_not_block_later_copies(self):
        src = self.write("p/s.jsonl")
        os.chmod(src, stat.S_IREAD)
        self.run_archive()
        os.chmod(src, stat.S_IREAD | stat.S_IWRITE)
        with src.open("a", encoding="utf-8") as f:
            f.write('{"type": "more"}\n')

        self.assertEqual(self.run_archive(), 1)

    def test_smaller_source_keeps_longer_archived_copy(self):
        src = self.write("p/s.jsonl", LINE * 2)
        self.run_archive()
        src.write_text(LINE, encoding="utf-8")

        with self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Kept the longer archived copy of s.jsonl"])
        self.assertEqual(self.archived("p/s.jsonl"), LINE * 2)

    def test_unreadable_folder_is_logged(self):
        with self.assertLogs(archive.log, "WARNING") as logs:
            # No projects folder yet means nothing to copy, not an incomplete copy.
            self.assertEqual(archive.archive_sessions(self.root / "missing", self.archive), (0, 0))

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Could not list missing: FileNotFoundError"])

    def test_files_that_cannot_be_copied_are_counted_and_the_rest_are_copied(self):
        # PR #3 review 4: the worker could not tell a copy was incomplete, so totals fell behind with no warning.
        self.write("p/s.jsonl")
        self.write("q/t.jsonl")
        real = archive._copy_if_changed

        def fails_for_s(src, *args):
            if src.name == "s.jsonl":
                raise PermissionError("denied")
            return real(src, *args)

        with mock.patch.object(archive, "_copy_if_changed", fails_for_s), self.assertLogs(archive.log, "WARNING"):
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (1, 1))

        self.assertEqual(self.archived("q/t.jsonl"), LINE)

    def test_folders_that_cannot_be_listed_are_counted(self):
        def denied(top, onerror):
            onerror(PermissionError(13, "denied", str(top / "p")))
            return iter(())

        with mock.patch.object(archive.os, "walk", denied), self.assertLogs(archive.log, "WARNING"):
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (0, 1))

    def test_source_entries_that_cannot_be_inspected_are_counted(self):
        # PR #3 review 5: is_link counts a failed lookup as a link, so such an entry was skipped with no warning or
        # count, and the pages showed a fresh time while the totals were behind.
        self.write("p/s.jsonl")
        self.write("q/t.jsonl")
        self.write("r/u.jsonl")
        real = Path.lstat

        def lstat(path):
            if path.name in ("q", "u.jsonl"):  # a project folder and a session file
                raise PermissionError(13, "made-up inspection failure", str(path))
            return real(path)

        with mock.patch.object(Path, "lstat", autospec=True, side_effect=lstat), self.assertLogs(archive.log, "WARNING"):
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (1, 2))

        self.assertEqual(self.archived("p/s.jsonl"), LINE)

    def test_a_file_removed_before_it_is_copied_is_not_counted(self):
        src = self.write("p/s.jsonl")

        def removed(*_):
            src.unlink()  # Claude Code removed it after the listing
            raise FileNotFoundError(2, "made-up", str(src))

        with mock.patch.object(archive, "_copy_if_changed", side_effect=removed):
            with self.assertLogs(archive.log, "WARNING"):
                self.assertEqual(archive.archive_sessions(self.source, self.archive), (0, 0))

    def test_a_missing_staging_file_is_counted_while_the_source_is_there(self):
        # PR #3 review 5: every FileNotFoundError was taken for a source that had gone, so a copy that failed on the
        # archive side went uncounted and the pages showed incomplete totals with no warning.
        self.write("p/s.jsonl")

        with (
            mock.patch.object(archive.os, "replace", side_effect=FileNotFoundError(2, "made-up", "s.jsonl.tmp")),
            self.assertLogs(archive.log, "WARNING"),
        ):
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (0, 1))

    def test_removed_source_file_keeps_archived_copy(self):
        src = self.write("p/s.jsonl")
        self.run_archive()
        src.unlink()

        self.run_archive()
        self.assertEqual(self.archived("p/s.jsonl"), LINE)

    def test_symlinks_are_skipped(self):
        outside = self.make_outside_file()
        (self.source / "p").mkdir()
        try:
            os.symlink(outside / "secret.jsonl", self.source / "p" / "link.jsonl")
            os.symlink(outside, self.source / "linked-dir", target_is_directory=True)
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(list(self.archive.rglob("*.jsonl")), [])

    def test_linked_projects_folder_is_refused(self):
        self.write("p/s.jsonl")
        linked = self.root / "linked-projects"
        make_dir_link(self.source, linked)

        with self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(archive.archive_sessions(linked, self.archive), (0, 1))

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Archive skipped: linked-projects is a link"])
        self.assertFalse(self.archive.exists())

    def test_linked_claude_folder_is_refused(self):
        real = self.root / "real-claude"
        (real / "projects" / "p").mkdir(parents=True)
        (real / "projects" / "p" / "s.jsonl").write_text(LINE, encoding="utf-8")
        make_dir_link(real, self.root / "linked-claude")

        with self.assertLogs(archive.log, "WARNING"):
            self.assertEqual(archive.archive_sessions(self.root / "linked-claude" / "projects", self.archive), (0, 1))

        self.assertFalse(self.archive.exists())

    def test_linked_archive_folder_is_refused(self):
        self.write("p/s.jsonl")
        outside = self.root / "outside"
        outside.mkdir()
        make_dir_link(outside, self.archive)

        with self.assertLogs(archive.log, "WARNING"):
            self.assertEqual(self.run_archive(), 0)

        self.assertEqual(list(outside.iterdir()), [])

    def test_linked_folder_inside_archive_is_refused(self):
        self.write("p/s.jsonl")
        self.write("q/t.jsonl")
        outside = self.root / "outside"
        outside.mkdir()
        self.archive.mkdir()
        make_dir_link(outside, self.archive / "p")

        with self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (1, 1))

        self.assertIn("WARNING:headroom.archive:Could not archive s.jsonl: an archive folder is a link", logs.output)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.archived("q/t.jsonl"), LINE)

    def test_staging_link_left_behind_is_not_followed(self):
        self.write("p/s.jsonl")
        outside = self.root / "outside.txt"
        outside.write_text("untouched", encoding="utf-8")
        (self.archive / "p").mkdir(parents=True)
        try:
            os.symlink(outside, self.archive / "p" / "s.jsonl.tmp")
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.assertEqual(self.run_archive(), 1)

        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")
        self.assertEqual(self.archived("p/s.jsonl"), LINE)
        self.assertFalse(os.path.lexists(self.archive / "p" / "s.jsonl.tmp"))

    def test_staging_file_left_by_a_crash_is_replaced(self):
        self.write("p/s.jsonl")
        (self.archive / "p").mkdir(parents=True)
        (self.archive / "p" / "s.jsonl.tmp").write_text("half a copy", encoding="utf-8")

        self.assertEqual(self.run_archive(), 1)

        self.assertEqual(self.archived("p/s.jsonl"), LINE)
        self.assertEqual([p.name for p in (self.archive / "p").iterdir()], ["s.jsonl"])

    def test_linked_archive_folder_is_checked_before_reading_the_copy(self):
        src = self.write("p/s.jsonl")
        outside = self.root / "outside"
        outside.mkdir()
        twin = outside / "s.jsonl"  # looks exactly like an up-to-date archived copy
        twin.write_bytes(src.read_bytes())
        os.utime(twin, ns=(src.stat().st_atime_ns, src.stat().st_mtime_ns))
        self.archive.mkdir()
        make_dir_link(outside, self.archive / "p")

        with self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(self.run_archive(), 0)

        self.assertIn("WARNING:headroom.archive:Could not archive s.jsonl: an archive folder is a link", logs.output)

    def test_linked_final_entry_is_replaced_by_the_real_copy(self):
        src = self.write("p/s.jsonl")
        outside = self.root / "outside.jsonl"
        outside.write_bytes(src.read_bytes())  # looks exactly like an up-to-date archived copy
        os.utime(outside, ns=(src.stat().st_atime_ns, src.stat().st_mtime_ns))
        (self.archive / "p").mkdir(parents=True)
        try:
            os.symlink(outside, self.archive / "p" / "s.jsonl")
        except OSError:
            self.skipTest("creating symlinks needs Developer Mode or admin on Windows")

        self.assertEqual(self.run_archive(), 1)

        self.assertFalse((self.archive / "p" / "s.jsonl").is_symlink())
        self.assertEqual(self.archived("p/s.jsonl"), LINE)
        self.assertEqual(outside.read_bytes(), src.read_bytes())  # the link's target is untouched

    def test_folder_at_final_entry_is_a_conflict(self):
        self.write("p/s.jsonl")
        (self.archive / "p" / "s.jsonl").mkdir(parents=True)

        with self.assertLogs(archive.log, "WARNING") as logs:
            self.assertEqual(archive.archive_sessions(self.source, self.archive), (0, 1))

        self.assertEqual(logs.output, ["WARNING:headroom.archive:Could not archive s.jsonl: the archived entry is not a file"])
        self.assertTrue((self.archive / "p" / "s.jsonl").is_dir())

    @unittest.skipUnless(os.name == "nt", "junctions exist only on Windows")
    def test_junctions_are_skipped(self):
        import _winapi  # CPython's own tests create junctions this way; no admin needed

        outside = self.make_outside_file()
        _winapi.CreateJunction(str(outside), str(self.source / "junction"))

        self.assertEqual(self.run_archive(), 0)
        self.assertEqual(list(self.archive.rglob("*.jsonl")), [])


if __name__ == "__main__":
    unittest.main()
