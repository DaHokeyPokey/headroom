"""Session parsing tests. Temporary folders and made-up session lines only."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from headroom import sessions
from headroom.sessions import TokenRow


def assistant(msg_id="msg_1", req_id="req_1", model="claude-test", **extra_usage):
    usage = {
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_creation_input_tokens": 30,
        "cache_read_input_tokens": 40,
        **extra_usage,
    }
    return {
        "type": "assistant",
        "timestamp": "2026-11-11T10:00:00.000Z",
        "sessionId": "sess-1",
        "requestId": req_id,
        "cwd": "D:\\made\\up",
        "message": {
            "id": msg_id,
            "model": model,
            "content": [{"type": "text", "text": "SECRET-CONTENT"}],
            "usage": usage,
        },
    }


# Timestamps are checked and stored in one ISO form, so DuckDB never rejects a batch over one.
ROW = TokenRow(
    "msg_1", "req_1", "2026-11-11T10:00:00+00:00", "sess-1", "proj-a", "claude-test", 10, 20, 30, 40, "claude-code",
    "unknown",
)

PI_CWD = "D:\\made\\up"  # Claude Code names this folder D--made-up; its project key is d:\made\up


def pi_header(session_id="pi-sess-1", cwd=PI_CWD):
    return {"type": "session", "version": 3, "id": session_id, "timestamp": "2026-11-11T09:59:00.000Z", "cwd": cwd}


def pi_message(entry_id="e1", role="assistant", model="made-up-model", thinking="high", **usage):
    """A made-up Pi Agent message entry. Pi's usage keys differ from Claude Code's."""
    message = {
        "role": role,
        "content": [{"type": "text", "text": "SECRET-CONTENT"}],
        "provider": "made-up-provider",
        "model": model,
        "thinkingLevel": thinking,
        "usage": {
            "input": 1, "output": 2, "cacheRead": 4, "cacheWrite": 3, "reasoning": 2, "totalTokens": 10,
            "cost": {"total": 0.5}, **usage,
        },
    }
    timestamp = "2026-11-11T12:00:00+02:00"
    return {"type": "message", "id": entry_id, "parentId": None, "timestamp": timestamp, "message": message}


# Pi's entry id and its timestamp as written are the key; the timestamp column is the same time in UTC (AID-013).
PI_ROW = TokenRow(
    "e1", "2026-11-11T12:00:00+02:00", "2026-11-11T10:00:00+00:00", "pi-sess-1", "d:\\made\\up", "made-up-model",
    1, 2, 3, 4, "pi", "high",
)


class ReadTokenRowsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.archive = Path(tmp.name)

    def read(self, *lines, rel="proj-a/sess-1.jsonl"):
        path = self.archive / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines)
        path.write_text(text, encoding="utf-8")
        return sessions.read_token_rows(self.archive, path)

    def test_one_row_per_assistant_line_with_table_fields(self):
        result = self.read({"type": "user", "message": {"content": "hi"}}, "\n", assistant())

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 0)

    def test_request_ref_stands_in_for_a_missing_request_id(self):
        # Newer Claude Code versions sometimes write requestRef and no requestId (D-047).
        both = assistant()
        both["requestRef"] = "ref-1"
        partial = assistant(msg_id="msg_2", output_tokens=5)
        full = assistant(msg_id="msg_2")
        for line in (partial, full):
            del line["requestId"]
            line["requestRef"] = "ref-2"
        empty_id = assistant(msg_id="msg_3")
        empty_id["requestId"] = ""  # there but empty: still a format problem, never replaced by requestRef
        empty_id["requestRef"] = "ref-3"

        with self.assertLogs(sessions.log, "WARNING"):
            result = self.read(both, partial, full, empty_id)

        self.assertEqual(result.rows, [ROW, ROW._replace(message_id="msg_2", request_id="ref-2")])
        self.assertEqual(result.problems, 1)

    def test_a_row_from_a_last_line_without_a_newline_is_reported(self):
        # D-050: such a row can vanish if text is appended without a newline, so the worker must not trust an append.
        self.assertTrue(self.read(json.dumps(assistant())).open_row)
        self.assertFalse(self.read(assistant()).open_row)
        self.assertFalse(self.read(assistant(), '{"type": "assistant", "cut off').open_row)  # skipped, no row

    def test_duplicate_lines_produce_one_row(self):
        result = self.read(assistant(), assistant(), assistant(), assistant(msg_id="msg_2", req_id="req_2"))

        self.assertEqual([(r.message_id, r.request_id) for r in result.rows], [("msg_1", "req_1"), ("msg_2", "req_2")])

    def test_iterations_and_attachment_usage_are_ignored(self):
        result = self.read(
            assistant(iterations=[{"input_tokens": 999, "output_tokens": 999}]),
            {"type": "attachment", "attachment": {"usage": {"input_tokens": 999}}},
        )

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 0)

    def test_malformed_lines_are_counted_and_skipped(self):
        missing_request = assistant(msg_id="msg_2")
        del missing_request["requestId"]
        text_tokens = assistant(msg_id="msg_3", input_tokens="10")
        no_usage = assistant(msg_id="msg_4")
        del no_usage["message"]["usage"]
        negative = assistant(msg_id="msg_5", output_tokens=-1)
        too_big = assistant(msg_id="msg_6", output_tokens=2**63)  # past DuckDB's BIGINT
        bad_time = assistant(msg_id="msg_7")
        bad_time["timestamp"] = "not a date"
        no_zone = assistant(msg_id="msg_8")
        no_zone["timestamp"] = "2026-11-11T10:00:00"

        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = self.read(
                "not json\n",
                "[1, 2]\n",
                missing_request,
                text_tokens,
                no_usage,
                negative,
                too_big,
                bad_time,
                no_zone,
                assistant(),
            )

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 9)
        self.assertEqual(logs.output, ["WARNING:headroom.sessions:9 line(s) in sess-1.jsonl failed the format check"])

    def test_text_that_cannot_be_stored_is_counted(self):
        # json.dumps escapes the lone surrogate, and json.loads turns it back into text UTF-8 cannot encode.
        with self.assertLogs(sessions.log, "WARNING"):
            result = self.read(assistant(msg_id="\ud800"), assistant())

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 1)

    def test_cwd_that_cannot_be_stored_is_not_returned(self):
        odd = {"type": "user", "cwd": "D:\\made\\up\ud800", "message": {"content": "hi"}}

        self.assertIsNone(self.read(odd, rel="D--made-up-/sess-1.jsonl").cwd)

    def test_tie_keeps_the_earlier_record(self):
        later = assistant()
        later["timestamp"] = "2026-11-11T10:05:00.000Z"

        self.assertEqual(self.read(later, assistant()).rows, [ROW])  # same counts; the earlier one comes second

    def test_timestamps_are_stored_in_utc(self):
        line = assistant()
        line["timestamp"] = "2026-11-11T12:00:00+02:00"

        self.assertEqual(self.read(line).rows, [ROW])

    def test_full_tie_keeps_the_same_record_in_either_order(self):
        other = assistant(input_tokens=11, output_tokens=19)  # same pair, total, and timestamp as the default
        other["sessionId"] = "sess-0"

        self.assertEqual(self.read(assistant(), other).rows, self.read(other, assistant()).rows)

    def test_timestamp_past_the_utc_range_is_counted(self):
        early = assistant(msg_id="msg_0")
        early["timestamp"] = "0001-01-01T00:30:00+01:00"  # parses, but falls before year 1 in UTC

        with self.assertLogs(sessions.log, "WARNING"):
            result = self.read(early, assistant())

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 1)

    def test_invalid_utf8_in_a_complete_line_is_counted(self):
        path = self.archive / "proj-a" / "sess-1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        bad = json.dumps(assistant(msg_id="msg_X")).encode().replace(b"msg_X", b"msg_\xff") + b"\n"
        path.write_bytes(bad + (json.dumps(assistant()) + "\n").encode())

        with self.assertLogs(sessions.log, "WARNING"):
            result = sessions.read_token_rows(self.archive, path)

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 1)

    def test_deeply_nested_line_is_counted(self):
        nested = "[" * 100_000 + "]" * 100_000 + "\n"  # json.loads raises RecursionError here, not ValueError

        with self.assertLogs(sessions.log, "WARNING"):
            result = self.read(nested, assistant())

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 1)

    def test_last_line_cut_off_mid_character_is_skipped(self):
        path = self.archive / "proj-a" / "sess-1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        cut = '{"type": "assistant", "x": "é'.encode()[:-1]  # ends inside a two-byte character
        path.write_bytes((json.dumps(assistant()) + "\n").encode() + cut)

        result = sessions.read_token_rows(self.archive, path)

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 0)

    def test_lines_of_zero_bytes_a_crash_left_are_skipped_logged_and_not_counted(self):
        # Issue #27, AID-057: a crash can leave NUL bytes where data never reached the disk, and the file never changes.
        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = self.read("\0" * 8666 + "\n", assistant(), "\0\n", "\0" * 3)  # the last line has no newline
        path = self.archive / "proj-a" / "sess-1.jsonl"

        self.assertEqual((result.rows, result.problems, result.open_row), ([ROW], 0, False))
        self.assertEqual(
            logs.output,
            ["WARNING:headroom.sessions:3 zero-filled line(s) in sess-1.jsonl were skipped: left by a crash"],
        )
        with self.assertNoLogs(sessions.log):  # a cwd lookup reads part of a file the worker reads in full too
            self.assertIsNone(sessions.recorded_cwd(self.archive, path, path.stat().st_size))

    def test_zero_bytes_at_a_lines_ends_are_removed(self):
        line = json.dumps(assistant())
        for padded in ("\0" * 50 + line + "\n", line + "\0" * 50 + "\n"):
            with self.subTest(before=padded.startswith("\0")):
                result = self.read(padded)

                self.assertEqual((result.rows, result.problems), ([ROW], 0))

    def test_zero_bytes_inside_a_line_and_other_bad_bytes_still_count(self):
        path = self.archive / "proj-a" / "sess-1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(assistant()).encode()
        inside = line.replace(b"msg_1", b"msg_\0")  # not padding, and JSON text cannot hold a raw NUL
        path.write_bytes(inside + b"\n" + b"\0\0\xff\0\0\n" + b"\x01\x01\n" + line + b"\n")

        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = sessions.read_token_rows(self.archive, path)

        self.assertEqual((result.rows, result.problems), ([ROW], 3))
        self.assertEqual(logs.output, ["WARNING:headroom.sessions:3 line(s) in sess-1.jsonl failed the format check"])

    def test_a_cwd_line_padded_with_zero_bytes_still_gives_the_cwd(self):
        user = {"type": "user", "cwd": "D:\\made\\up", "message": {"content": "hi"}}
        result = self.read("\0" * 50 + json.dumps(user) + "\0\n", rel="D--made-up/sess-1.jsonl")
        path = self.archive / "D--made-up" / "sess-1.jsonl"

        self.assertEqual(result.cwd, "D:\\made\\up")
        self.assertEqual(sessions.recorded_cwd(self.archive, path, path.stat().st_size), "D:\\made\\up")

    def test_largest_valid_count_is_kept(self):
        result = self.read(assistant(input_tokens=2**63 - 1))

        self.assertEqual(result.rows[0].input_tokens, 2**63 - 1)
        self.assertEqual(result.problems, 0)

    def test_most_complete_usage_is_kept_for_each_pair(self):
        partial, final = assistant(output_tokens=1), assistant(output_tokens=20)

        for order in ([partial, final], [final, partial]):
            with self.subTest(first_output=order[0]["message"]["usage"]["output_tokens"]):
                self.assertEqual(self.read(*order).rows, [ROW])

    def test_unknown_fields_are_ignored(self):
        line = assistant(server_tool_use={"web_search_requests": 1})
        line["newField"] = {"nested": True}

        result = self.read(line)

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 0)

    def test_subagent_file_counts_under_session_project(self):
        result = self.read(assistant(), rel="proj-a/sess-1/subagents/agent-1.jsonl")

        self.assertEqual(result.rows[0].project, "proj-a")

    def test_message_content_is_never_kept(self):
        result = self.read(assistant())

        self.assertNotIn("SECRET-CONTENT", repr(result))

    def test_cut_off_last_line_is_skipped_and_not_counted(self):
        result = self.read(assistant(), '{"type": "assistant", "mess')

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 0)

    def test_complete_last_line_without_newline_is_kept(self):
        last = json.dumps(assistant(msg_id="msg_2", req_id="req_2"))  # valid JSON, no trailing newline

        result = self.read(assistant(), last)

        self.assertEqual([r.message_id for r in result.rows], ["msg_1", "msg_2"])
        self.assertEqual(result.problems, 0)

    def test_synthetic_lines_are_skipped_and_not_counted(self):
        synthetic = assistant(model="<synthetic>")
        del synthetic["requestId"]

        result = self.read(synthetic)

        self.assertEqual(result.rows, [])
        self.assertEqual(result.problems, 0)

    def test_cwd_matching_the_project_folder_is_returned(self):
        root = {"type": "user", "cwd": "D:\\made\\up", "message": {"content": "hi"}}
        sub = {"type": "user", "cwd": "D:\\made\\up\\sub", "message": {"content": "hi"}}

        for order in ([root, sub], [sub, root]):
            with self.subTest(first=order[0]["cwd"]):
                self.assertEqual(self.read(*order, rel="D--made-up/sess-1.jsonl").cwd, "D:\\made\\up")

    def test_no_matching_cwd_returns_none(self):
        other = {"type": "user", "cwd": "D:\\somewhere\\else", "message": {"content": "hi"}}

        self.assertIsNone(self.read(other, rel="D--made-up/sess-1.jsonl").cwd)

    def test_rows_take_their_project_from_the_recorded_cwd_in_one_letter_case(self):
        # D-077, AID-035: the key is the path Windows compares, so D:\work\app and D:\work-app, which Claude Code
        # gives one folder name, are two projects, and one folder in any letter case is one.
        for cwd, folder, key in (
            ("D:\\work\\app", "D--work-app", "d:\\work\\app"),
            ("D:\\work-app", "D--work-app", "d:\\work-app"),
            ("d:/Work/APP", "d--Work-APP", "d:\\work\\app"),
            # AID-041: Windows gave this folder's sessions a folder already named in another letter case.
            ("D:\\work\\app", "d--Work-APP", "d:\\work\\app"),
        ):
            line = assistant()
            line["cwd"] = cwd
            with self.subTest(cwd=cwd):
                result = self.read(line, rel=f"{folder}/sess-1.jsonl")

                self.assertEqual(([row.project for row in result.rows], result.cwd), ([key], cwd))

    def test_a_file_recording_two_matching_cwds_takes_its_project_from_the_first(self):
        # PR #18 review 1 (T1): both paths flatten to D--work-app, so either could be the file's folder; the first line
        # that records one decides, for every row, and recorded_cwd, which the worker groups files by, agrees.
        app, work_app = assistant("msg_1", "req_1"), assistant("msg_2", "req_2")
        app["cwd"], work_app["cwd"] = "D:\\work\\app", "D:\\work-app"
        path = self.archive / "D--work-app" / "sess-1.jsonl"
        for lines, cwd, key in (
            ((app, work_app), "D:\\work\\app", "d:\\work\\app"),
            ((work_app, app), "D:\\work-app", "d:\\work-app"),
        ):
            with self.subTest(first=cwd):
                result = self.read(*lines, rel="D--work-app/sess-1.jsonl")

                self.assertEqual(([row.project for row in result.rows], result.cwd), ([key, key], cwd))
                self.assertEqual(sessions.recorded_cwd(self.archive, path, path.stat().st_size), cwd)

    def test_recorded_cwd_reads_only_the_bytes_it_is_given(self):
        # AID-037: the cwd a file had recorded when it was that size, so the worker can tell what an earlier read saw.
        first = json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"
        self.read(first, assistant(), rel="D--made-up/sess-1.jsonl")
        path = self.archive / "D--made-up" / "sess-1.jsonl"

        for size, cwd in ((len(first), None), (len(first) + 20, None), (path.stat().st_size, "D:\\made\\up")):
            with self.subTest(size=size):  # the second size cuts the cwd line off
                self.assertEqual(sessions.recorded_cwd(self.archive, path, size), cwd)

    def test_recorded_cwd_never_fetches_a_long_line_past_its_size(self):
        # PR #18 review 1 (P2): a long line appended after the size read before is not read in full only to be cut off.
        first = json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"
        long_line = assistant()
        long_line["message"]["content"][0]["text"] = "x" * 4_000_000
        self.read(first, long_line, rel="D--made-up/sess-1.jsonl")
        path = self.archive / "D--made-up" / "sess-1.jsonl"
        fetched = []

        class CountedFile(io.FileIO):
            """The file as the disk gives it, counting every byte fetched."""

            def readinto(self, buffer):
                count = super().readinto(buffer)
                fetched.append(count or 0)
                return count

        def counted_open(file, mode):
            return io.BufferedReader(CountedFile(file))

        with mock.patch.object(sessions, "open", counted_open, create=True):
            self.assertIsNone(sessions.recorded_cwd(self.archive, path, len(first)))

        self.assertLessEqual(sum(fetched), len(first) + io.DEFAULT_BUFFER_SIZE)  # at most one buffer past the size

    def test_effort_comes_from_per_turn_effort_then_effort(self):
        # AID-012: both sit on each assistant entry; perTurnEffort wins, and a response with neither is "unknown".
        def with_effort(msg_id, **fields):
            line = assistant(msg_id=msg_id, req_id=msg_id)
            line.update(fields)
            return line

        result = self.read(
            with_effort("both", perTurnEffort="xhigh", effort="medium"),
            with_effort("turn", perTurnEffort="max"),
            with_effort("effort", effort="medium"),
            with_effort("odd", perTurnEffort=5, effort="low"),  # not text, so the next field stands in
            with_effort("none"),
        )

        self.assertEqual(
            [(r.message_id, r.harness, r.effort) for r in result.rows],
            [
                ("both", "claude-code", "xhigh"),
                ("turn", "claude-code", "max"),
                ("effort", "claude-code", "medium"),
                ("odd", "claude-code", "low"),
                ("none", "claude-code", "unknown"),
            ],
        )
        self.assertEqual(result.problems, 0)


class ProjectNameTest(unittest.TestCase):
    """PR #13 review 1 (R3), AID-019: d:\\work\\app and D:\\work\\app are one folder on Windows, so one project."""

    def test_a_drive_letter_is_upper_case_in_project_names(self):
        for cwd in ("d:\\work\\App", "D:\\work\\App"):
            self.assertEqual(sessions.project_folder_name(cwd), "D--work-App")
        self.assertEqual(sessions.project_name("d--work-App"), "D--work-App")

    def test_a_project_key_drops_trailing_separators_and_keeps_roots(self):
        # PR #18 review 1 (M1): Claude Code's D:\work\app and Pi's d:/WORK/app/ are one folder, so one key.
        for cwds, key in (
            (("D:\\work\\app", "d:/WORK/app/", "D:\\Work\\App\\\\"), "d:\\work\\app"),
            (("D:\\", "d:/"), "d:\\"),
            (("\\\\server\\share\\", "\\\\Server\\Share", "//server/share/"), "\\\\server\\share\\"),
            # PR #18 review 2 (R2-L1): a bare drive means that drive's current folder, not its root.
            (("D:", "d:"), "d:"),
        ):
            for cwd in cwds:
                with self.subTest(cwd=cwd):
                    self.assertEqual(sessions.project_key(cwd), key)
        self.assertNotEqual(sessions.project_key("D:"), sessions.project_key("D:\\"))

    def test_names_without_a_drive_letter_are_unchanged(self):
        for name in ("D--work-app", "-home-me-app", "--server-share-app", "dd--app", "d-app"):
            with self.subTest(name=name):
                self.assertEqual(sessions.project_name(name), name)

    def test_a_file_without_a_recorded_cwd_takes_its_folder_name_with_an_upper_case_drive_letter(self):
        # D-076: the worker then moves it to its folder's one recorded cwd, when every file recording one agrees.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "d--made-up" / "sess-1.jsonl"
        path.parent.mkdir()
        line = assistant()
        del line["cwd"]
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")

        result = sessions.read_token_rows(Path(tmp.name), path)

        self.assertEqual(([row.project for row in result.rows], result.cwd), (["D--made-up"], None))


class ReadPiRowsTest(unittest.TestCase):
    """Pi Agent session files, archived under pi/ (D-067, AID-014)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pi" / "--D--made-up--" / "2026-11-11_pi-sess-1.jsonl"
        self.path.parent.mkdir(parents=True)

    def read(self, *lines):
        text = "".join(line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines)
        self.path.write_text(text, encoding="utf-8")
        return sessions.read_pi_rows(self.path)

    def test_one_row_per_assistant_message_with_usage(self):
        second = pi_message("e2", model="other-model", thinking="off", input=10, output=20, cacheRead=40, cacheWrite=30)
        second["timestamp"] = "2026-11-11T10:05:00.000Z"

        result = self.read(
            pi_header(),
            {"type": "model_change", "id": "m1", "provider": "made-up-provider", "modelId": "other-model"},
            {"type": "thinking_level_change", "id": "t1", "thinkingLevel": "xhigh"},  # the message's own level wins
            pi_message("u1", role="user"),
            pi_message(),
            second,
        )

        self.assertEqual(
            result.rows,
            [
                PI_ROW,
                PI_ROW._replace(
                    message_id="e2", request_id="2026-11-11T10:05:00.000Z", timestamp="2026-11-11T10:05:00+00:00",
                    model="other-model",
                    input_tokens=10, output_tokens=20, cache_write_tokens=30, cache_read_tokens=40, effort="off",
                ),
            ],
        )
        self.assertEqual((result.problems, result.cwd, result.open_row), (0, PI_CWD, False))

    def test_claude_code_and_pi_sessions_in_one_folder_are_one_project(self):
        claude = self.path.parents[2] / "D--made-up" / "sess-1.jsonl"
        claude.parent.mkdir()
        claude.write_text(json.dumps(assistant()) + "\n", encoding="utf-8")

        claude_rows = sessions.read_token_rows(claude.parents[1], claude).rows

        self.assertEqual({r.project for r in claude_rows + self.read(pi_header(), pi_message()).rows}, {"d:\\made\\up"})

    def test_lines_without_tokens_are_skipped_and_not_counted(self):
        no_usage = pi_message("e2")
        del no_usage["message"]["usage"]
        # AID-016: a toolResult's usage is a subagent's, whose own session file is counted.
        tool_result = pi_message("e3", role="toolResult", nestedCalls=[{"input": 5}])

        result = self.read(
            pi_header(),
            {"recordType": "made-up-record", "value": 1},  # no type at all
            {"type": "custom", "id": "c1", "data": {"usage": {"input": 999}}},
            no_usage,
            tool_result,
            pi_message(),
        )

        self.assertEqual(result.rows, [PI_ROW])
        self.assertEqual(result.problems, 0)

    def test_a_missing_thinking_level_is_unknown(self):
        line = pi_message()
        del line["message"]["thinkingLevel"]
        odd = pi_message("e2", thinking=["not", "text"])

        result = self.read(pi_header(), line, odd)

        self.assertEqual([r.effort for r in result.rows], ["unknown", "unknown"])
        self.assertEqual(result.problems, 0)

    def test_malformed_lines_are_counted_and_skipped(self):
        def broken(entry_id, **changes):
            line = pi_message(entry_id)
            for key, value in changes.items():
                target = line if key in ("id", "timestamp", "message") else line["message"]
                if value is None:
                    del target[key]
                else:
                    target[key] = value
            return line

        bad_counts = [broken(f"c{i}") for i in range(4)]
        bad_counts[0]["message"]["usage"]["input"] = "1"
        bad_counts[1]["message"]["usage"]["output"] = -1
        bad_counts[2]["message"]["usage"]["cacheRead"] = 2**63  # past DuckDB's BIGINT
        del bad_counts[3]["message"]["usage"]["cacheWrite"]

        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = self.read(
                pi_header(),
                "not json\n",
                "[1, 2]\n",
                broken("x", id=None),
                broken("x", timestamp=None),
                broken("x1", timestamp="not a date"),
                broken("x2", timestamp="2026-11-11T10:00:00"),  # no zone
                broken("x3", model=None),
                broken("x4", model=7),
                broken("x5", usage="lots"),
                broken("x6", message="text"),
                *bad_counts,
                pi_message(),
            )

        self.assertEqual(result.rows, [PI_ROW])
        self.assertEqual(result.problems, 14)
        self.assertEqual(
            logs.output, ["WARNING:headroom.sessions:14 line(s) in 2026-11-11_pi-sess-1.jsonl failed the format check"]
        )

    def test_messages_in_a_file_with_no_usable_header_are_counted(self):
        for header in ([], [pi_header(cwd="")], [pi_header(session_id=None)], [{"type": "session"}]):
            with self.subTest(header=header), self.assertLogs(sessions.log, "WARNING"):
                result = self.read(*header, pi_message(), pi_message("e2"))

                self.assertEqual((result.rows, result.problems, result.cwd), ([], 2, None))

    def test_a_row_from_a_last_line_without_a_newline_is_reported(self):
        self.assertTrue(self.read(pi_header(), json.dumps(pi_message())).open_row)
        cut = self.read(pi_header(), pi_message(), '{"type": "message", "cut off')

        self.assertEqual((cut.rows, cut.problems, cut.open_row), ([PI_ROW], 0, False))

    def test_lines_of_zero_bytes_a_crash_left_are_skipped_logged_and_not_counted(self):
        # Issue #27: the owner's banner came from one such line in a Pi file, 8,666 NUL bytes and a newline.
        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = self.read(pi_header(), "\0" * 8666 + "\n", pi_message())

        self.assertEqual((result.rows, result.problems), ([PI_ROW], 0))
        self.assertEqual(
            logs.output,
            [f"WARNING:headroom.sessions:1 zero-filled line(s) in {self.path.name} were skipped: left by a crash"],
        )

    def test_zero_bytes_at_a_lines_ends_are_removed(self):
        header, line = "\0" * 5 + json.dumps(pi_header()) + "\n", json.dumps(pi_message())
        for padded in ("\0" * 50 + line + "\n", line + "\0" * 50 + "\n"):
            with self.subTest(before=padded.startswith("\0")):
                result = self.read(header, padded)

                self.assertEqual((result.rows, result.problems, result.cwd), ([PI_ROW], 0, PI_CWD))

    def test_the_same_message_twice_gives_one_row(self):
        self.assertEqual(self.read(pi_header(), pi_message(), pi_message()).rows, [PI_ROW])

    def test_message_content_is_never_kept(self):
        result = self.read(pi_header(), pi_message())

        self.assertNotIn("SECRET-CONTENT", repr(result))


if __name__ == "__main__":
    unittest.main()
