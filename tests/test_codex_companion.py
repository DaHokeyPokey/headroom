"""Tests for pi/codex-limit-file.js, run under Node with a stand-in for Pi.

Made-up events and temporary folders only. Node runs with its home set to a temporary folder, and the harness
stops before loading the companion if Node's home is anything else, so a test never touches the real ~/.pi.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from headroom import store
from headroom.limits import LimitReading, LimitTracker
from headroom.paths import codex_limit_file

NODE = shutil.which("node")
COMPANION = Path(__file__).resolve().parent.parent / "pi" / "codex-limit-file.js"

# Loads the companion, hands it each event as Pi would, and prints what each event wrote (null for nothing) and
# the files left in ~/.pi/agent. The string "make agent folder" is a harness step, not an event.
HARNESS = r"""
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [home, companion, events] = process.argv.slice(1);
if (path.resolve(os.homedir()) !== path.resolve(home)) {
  console.error("Node's home is not the test folder");
  process.exit(2);
}
const handlers = [];
const { default: register } = await import(pathToFileURL(companion).href);
register({ on: (name, handler) => handlers.push([name, handler]) });
const agent = path.join(home, ".pi", "agent");
const file = path.join(agent, "codex-limit-last.json");
const written = [];
for (const event of JSON.parse(events)) {
  if (event === "make agent folder") {
    fs.rmSync(agent, { force: true });
    fs.mkdirSync(agent);
    continue;
  }
  if (fs.existsSync(file)) fs.rmSync(file);
  for (const [name, handler] of handlers) if (name === "provider_stream_event") await handler(event, {});
  written.push(fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, "utf8")) : null);
}
const files = fs.existsSync(agent) && fs.statSync(agent).isDirectory() ? fs.readdirSync(agent) : null;
console.log(JSON.stringify({ written, files }));
"""

FIVE = {"used_percent": 42, "window_minutes": 300, "reset_at": 1797300600, "reset_after_seconds": 3600}
WEEK = {"used_percent": 12, "window_minutes": 10080, "reset_at": 1797883200, "reset_after_seconds": 600000}
FIVE_FILE = {"used_percentage": 42, "resets_at": 1797300600}
WEEK_FILE = {"used_percentage": 12, "resets_at": 1797883200}
BOTH = {"rate_limits": {"five_hour": FIVE_FILE, "seven_day": WEEK_FILE}}


def codex_event(primary=FIVE, secondary=WEEK, provider="openai-codex", kind="codex.rate_limits"):
    """A made-up provider_stream_event in the shape the owner's debug run confirmed (D-082)."""
    limits = {"allowed": True, "limit_reached": False, "primary": primary, "secondary": secondary}
    return {"provider": provider, "data": {"type": kind, "rate_limits": limits}}


@unittest.skipUnless(NODE, "node is not installed")
class CodexCompanionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.agent = self.home / ".pi" / "agent"
        self.agent.mkdir(parents=True)

    def run_companion(self, *events) -> dict:
        result = subprocess.run(
            [NODE, "--input-type=module", "-e", HARNESS, str(self.home), str(COMPANION), json.dumps(events)],
            env={**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_rate_limits_event_writes_both_windows(self):
        self.assertEqual(self.run_companion(codex_event()), {"written": [BOTH], "files": ["codex-limit-last.json"]})

    def test_a_null_secondary_writes_the_primary_window(self):
        written = self.run_companion(codex_event(FIVE, None))["written"]

        self.assertEqual(written, [{"rate_limits": {"five_hour": FIVE_FILE}}])

    def test_windows_are_named_by_length_not_position(self):
        written = self.run_companion(codex_event(WEEK, FIVE), codex_event(WEEK, None))["written"]

        self.assertEqual(written, [BOTH, {"rate_limits": {"seven_day": WEEK_FILE}}])

    def test_other_providers_and_event_types_write_nothing(self):
        events = [
            codex_event(provider="openai"),
            codex_event(provider="anthropic"),
            codex_event(kind="response.output_text.delta"),
            {"provider": "openai-codex"},
            {"provider": "openai-codex", "data": None},
            {"provider": "openai-codex", "data": {"type": "codex.rate_limits"}},
            {"provider": "openai-codex", "data": {"type": "codex.rate_limits", "rate_limits": None}},
            {},
            None,
        ]

        self.assertEqual(self.run_companion(*events), {"written": [None] * len(events), "files": []})

    def test_invalid_values_write_nothing(self):
        bad_windows = [
            {**FIVE, "used_percent": 101},
            {**FIVE, "used_percent": -1},
            {**FIVE, "used_percent": "42"},
            {**FIVE, "used_percent": None},
            {**FIVE, "used_percent": True},
            {**FIVE, "window_minutes": 60},
            {**FIVE, "window_minutes": "300"},
            {**FIVE, "window_minutes": "constructor"},
            {**FIVE, "reset_at": None, "reset_after_seconds": None},
            {**FIVE, "reset_at": "1797300600", "reset_after_seconds": "3600"},
            {**FIVE, "reset_at": 0},
            {**FIVE, "reset_at": -5},
            {"used_percent": 42, "window_minutes": 300},
            5,
            "five",
            [],
        ]
        events = [codex_event(bad, None) for bad in bad_windows]

        self.assertEqual(self.run_companion(*events), {"written": [None] * len(events), "files": []})

    def test_a_millisecond_reset_time_is_written_in_seconds(self):
        # AID-038: a reset_at above 1e11 is milliseconds; up to 1e11 it is seconds.
        events = [
            codex_event({**FIVE, "reset_at": 1797300600_000}, None),
            codex_event({**FIVE, "reset_at": 100_000_000_000}, None),
            codex_event({**FIVE, "reset_at": 100_000_000_001}, None),
        ]

        written = self.run_companion(*events)["written"]

        resets = [entry["rate_limits"]["five_hour"]["resets_at"] for entry in written]
        self.assertEqual(resets, [1797300600, 100_000_000_000, 100_000_000])

    def test_without_a_numeric_reset_time_the_reset_is_now_plus_the_seconds_left(self):
        for reset_at in ("soon", None):
            with self.subTest(reset_at=reset_at):
                before = time.time()
                written = self.run_companion(codex_event({**FIVE, "reset_at": reset_at}, None))["written"]
                after = time.time()

                resets_at = written[0]["rate_limits"]["five_hour"]["resets_at"]
                self.assertIsInstance(resets_at, int)
                self.assertTrue(before + 3600 - 1 <= resets_at <= after + 3600 + 1)

    def test_writes_only_when_a_value_changes(self):
        changed = codex_event({**FIVE, "used_percent": 43})
        same_values = codex_event({**FIVE, "used_percent": 43, "reset_after_seconds": 10})  # reset_at still wins

        written = self.run_companion(codex_event(), codex_event(), changed, same_values, codex_event())["written"]

        changed_file = {"rate_limits": {"five_hour": {**FIVE_FILE, "used_percentage": 43}, "seven_day": WEEK_FILE}}
        self.assertEqual(written, [BOTH, None, changed_file, None, BOTH])

    def test_a_folder_that_cannot_be_written_does_not_throw_and_the_next_reply_tries_again(self):
        self.agent.rmdir()
        self.agent.write_text("", encoding="utf-8")  # a file where the folder should be, so every write fails

        result = self.run_companion(codex_event(), codex_event(), "make agent folder", codex_event())

        self.assertEqual(result, {"written": [None, None, BOTH], "files": ["codex-limit-last.json"]})

    def test_limit_tracker_reads_the_companions_file_with_the_same_numbers(self):
        self.run_companion(codex_event({**FIVE, "used_percent": 42.5}))
        written = datetime.fromtimestamp((self.agent / "codex-limit-last.json").stat().st_mtime, UTC)
        con = store.connect(self.home.parent / "usage.duckdb")
        self.addCleanup(con.close)

        with mock.patch.object(Path, "home", return_value=self.home):
            tracker = LimitTracker(con, codex_limit_file(), "codex_limit_snapshot")

        expected = {
            "five_hour": LimitReading(written, 42.5, datetime.fromtimestamp(1797300600, UTC)),
            "seven_day": LimitReading(written, 12.0, datetime.fromtimestamp(1797883200, UTC)),
        }
        self.assertEqual(tracker.refresh(), expected)
        self.assertEqual(tracker.file_state, "found")


if __name__ == "__main__":
    unittest.main()
