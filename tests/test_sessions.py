"""Session parsing tests. Temporary folders and made-up session lines only."""

import json
import tempfile
import unittest
from pathlib import Path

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
ROW = TokenRow("msg_1", "req_1", "2026-11-11T10:00:00+00:00", "sess-1", "proj-a", "claude-test", 10, 20, 30, 40)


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


if __name__ == "__main__":
    unittest.main()
