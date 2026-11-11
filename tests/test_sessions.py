"""Session parsing tests. Temporary folders and made-up session lines only."""

import json
import tempfile
import unittest
from pathlib import Path

from usageapp import sessions
from usageapp.sessions import TokenRow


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


ROW = TokenRow("msg_1", "req_1", "2026-11-11T10:00:00.000Z", "sess-1", "proj-a", "claude-test", 10, 20, 30, 40)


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

        with self.assertLogs(sessions.log, "WARNING") as logs:
            result = self.read("not json\n", "[1, 2]\n", missing_request, text_tokens, no_usage, negative, assistant())

        self.assertEqual(result.rows, [ROW])
        self.assertEqual(result.problems, 6)
        self.assertEqual(logs.output, ["WARNING:usageapp.sessions:6 line(s) in sess-1.jsonl failed the format check"])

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

    def test_synthetic_lines_are_skipped_and_not_counted(self):
        synthetic = assistant(model="<synthetic>")
        del synthetic["requestId"]

        result = self.read(synthetic)

        self.assertEqual(result.rows, [])
        self.assertEqual(result.problems, 0)

    def test_last_cwd_is_returned(self):
        later = {"type": "user", "cwd": "D:\\made\\up\\later", "message": {"content": "hi"}}

        result = self.read(assistant(), later)

        self.assertEqual(result.cwd, "D:\\made\\up\\later")


if __name__ == "__main__":
    unittest.main()
