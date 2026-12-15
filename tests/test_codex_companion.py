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
from headroom.paths import codex_limit_file, is_link
from tests.test_archive import make_dir_link

NODE = shutil.which("node")
COMPANION = Path(__file__).resolve().parent.parent / "pi" / "codex-limit-file.js"

# Loads the companion, hands it each event as Pi would, and prints what each event wrote (null when it left the
# file as it was), the files left in ~/.pi/agent, and the paths each event opened or read in full. The file is never deleted between events: a write shows as a
# new file id, time, or size. Events go to registration A, or to B when sent as ["B", event]. These strings are
# harness steps, not events:
#   "make agent folder": replace the file at ~/.pi/agent with a folder
#   "freeze temporary names": fix the clock and random numbers, so the companion's next name repeats its last
#   "plant a file at the last temporary name": put a made-up file where the companion last wrote its temporary file
#   "fail the next rename": the companion's next rename fails, as when Headroom has the file open
#   "fail the next read": the companion's next read of the file fails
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
const realRename = fs.renameSync;
const renamedFrom = [];
let failNextRename = false;
fs.renameSync = (from, to) => {
  renamedFrom.push(from);
  if (failNextRename) {
    failNextRename = false;
    throw Object.assign(new Error("made-up rename failure"), { code: "EPERM" });
  }
  return realRename(from, to);
};
// The paths the companion opens or reads in full while it handles each event.
const opened = [];
let handling = false;
for (const name of ["openSync", "readFileSync"]) {
  const real = fs[name];
  fs[name] = (target, ...rest) => {
    if (handling && typeof target === "string") opened.at(-1).push(target);
    return real(target, ...rest);
  };
}
const realRead = fs.readSync;
let failNextRead = false;
fs.readSync = (...args) => {
  if (handling && failNextRead) {
    failNextRead = false;
    throw Object.assign(new Error("made-up read failure"), { code: "EIO" });
  }
  return realRead(...args);
};
// Two registrations share the home, as two Pi sessions do. An event goes to A, or to B when sent as ["B", event].
const sessions = { A: [], B: [] };
const { default: register } = await import(pathToFileURL(companion).href);
for (const handlers of Object.values(sessions)) register({ on: (name, handler) => handlers.push([name, handler]) });
const agent = path.join(home, ".pi", "agent");
const file = path.join(agent, "codex-limit-last.json");
function stamp() {
  try {
    const found = fs.statSync(file, { bigint: true });
    return `${found.ino}/${found.mtimeNs}/${found.size}`;
  } catch {
    return null;
  }
}
const written = [];
for (const event of JSON.parse(events)) {
  if (event === "make agent folder") {
    fs.rmSync(agent, { force: true });
    fs.mkdirSync(agent);
  } else if (event === "freeze temporary names") {
    Date.now = () => 1_800_000_000_000;
    Math.random = () => 0.5;
  } else if (event === "plant a file at the last temporary name") {
    fs.writeFileSync(renamedFrom.at(-1), "made-up entry");
  } else if (event === "fail the next rename") {
    failNextRename = true;
  } else if (event === "fail the next read") {
    failNextRead = true;
  } else {
    const [session, sent] = Array.isArray(event) ? event : ["A", event];
    const before = stamp();
    opened.push([]);
    handling = true;
    for (const [name, handler] of sessions[session]) if (name === "provider_stream_event") await handler(sent, {});
    handling = false;
    const after = stamp();
    written.push(after !== null && after !== before ? JSON.parse(fs.readFileSync(file, "utf8")) : null);
  }
}
const files = fs.existsSync(agent) && fs.statSync(agent).isDirectory() ? fs.readdirSync(agent).sort() : null;
console.log(JSON.stringify({ written, files, opened }));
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

    def run_companion(self, *events, home=None) -> dict:
        """The harness's written and files. The paths each event opened or read in full are left in self.opened."""
        home = home or self.home
        result = subprocess.run(
            [NODE, "--input-type=module", "-e", HARNESS, str(home), str(COMPANION), json.dumps(events)],
            env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.opened = output.pop("opened")
        return output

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
                # Each case starts without the file: the same reset time, already saved, would rightly not be written.
                (self.agent / "codex-limit-last.json").unlink(missing_ok=True)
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

    def test_the_same_values_in_either_window_order_are_written_once(self):
        # PR #17 review F3: the windows are written in a fixed order, so the text does not change with the reply's.
        written = self.run_companion(codex_event(FIVE, WEEK), codex_event(WEEK, FIVE))["written"]

        self.assertEqual(written, [BOTH, None])

    def test_a_session_rewrites_a_file_another_session_changed_even_when_its_own_reading_did_not_change(self):
        # PR #17 review F3: session B leaves only the weekly window, then A's unchanged reading must still be saved.
        result = self.run_companion(codex_event(FIVE, WEEK), ["B", codex_event(WEEK, None)], codex_event(FIVE, WEEK))

        self.assertEqual(result["written"], [BOTH, {"rate_limits": {"seven_day": WEEK_FILE}}, BOTH])
        self.assertEqual(json.loads((self.agent / "codex-limit-last.json").read_text(encoding="utf-8")), BOTH)

    def test_a_folder_that_cannot_be_written_does_not_throw_and_the_next_reply_tries_again(self):
        self.agent.rmdir()
        self.agent.write_text("", encoding="utf-8")  # a file where the folder should be, so every write fails

        result = self.run_companion(codex_event(), codex_event(), "make agent folder", codex_event())

        self.assertEqual(result, {"written": [None, None, BOTH], "files": ["codex-limit-last.json"]})

    def test_an_entry_already_at_the_temporary_name_is_never_written_through_or_removed(self):
        # PR #17 review F1: the temporary file is created only where nothing is yet, so a file or link already at
        # that name is left alone. A frozen clock and random numbers make the companion's next name repeat its last.
        changed = codex_event({**FIVE, "used_percent": 43})

        result = self.run_companion(
            "freeze temporary names", codex_event(), "plant a file at the last temporary name", changed
        )

        self.assertEqual(result["written"], [BOTH, None])
        [planted] = [name for name in result["files"] if name != "codex-limit-last.json"]
        self.assertEqual((self.agent / planted).read_text(encoding="utf-8"), "made-up entry")
        self.assertEqual(json.loads((self.agent / "codex-limit-last.json").read_text(encoding="utf-8")), BOTH)

    def test_a_failed_rename_keeps_the_old_file_removes_only_its_own_temporary_file_and_the_next_reply_retries(self):
        # PR #17 review F1.
        other = self.agent / ".codex-limit-last.1.tmp"  # as another Pi might leave
        other.write_text("made-up entry", encoding="utf-8")
        changed = codex_event({**FIVE, "used_percent": 43})

        result = self.run_companion(codex_event(), "fail the next rename", changed)

        self.assertEqual(result["written"], [BOTH, None])
        # Checked before the retry, which would hide a deleted file (PR #17 review round 2).
        self.assertEqual(json.loads((self.agent / "codex-limit-last.json").read_text(encoding="utf-8")), BOTH)
        self.assertEqual(result["files"], [".codex-limit-last.1.tmp", "codex-limit-last.json"])
        self.assertEqual(other.read_text(encoding="utf-8"), "made-up entry")

        changed_file = {"rate_limits": {"five_hour": {**FIVE_FILE, "used_percentage": 43}, "seven_day": WEEK_FILE}}
        self.assertEqual(self.run_companion(changed)["written"], [changed_file])

    def test_a_failed_read_skips_the_event_and_the_next_reply_writes(self):
        # PR #17 review round 2: a read error is not a missing file, so an identical reading is not written again
        # with a new file time. The next reply tries again.
        changed = codex_event({**FIVE, "used_percent": 43})

        written = self.run_companion(codex_event(), "fail the next read", codex_event(), changed)["written"]

        changed_file = {"rate_limits": {"five_hour": {**FIVE_FILE, "used_percentage": 43}, "seven_day": WEEK_FILE}}
        self.assertEqual(written, [BOTH, None, changed_file])

    def test_a_link_on_the_way_to_the_file_is_never_read_or_written_through(self):
        # PR #17 review round 2: as Headroom refuses them (AID-039), a linked ~/.pi, ~/.pi/agent, or file skips the
        # event, so nothing is opened through it. Once the path is put right, the next event writes as usual.
        def linked_pi(home, elsewhere):
            (elsewhere / "agent").mkdir(parents=True)
            make_dir_link(elsewhere, home / ".pi")
            return elsewhere / "agent" / "codex-limit-last.json", home / ".pi"

        def linked_agent(home, elsewhere):
            elsewhere.mkdir()
            (home / ".pi").mkdir()
            make_dir_link(elsewhere, home / ".pi" / "agent")
            return elsewhere / "codex-limit-last.json", home / ".pi" / "agent"

        def linked_file(home, elsewhere):
            elsewhere.mkdir()
            (home / ".pi" / "agent").mkdir(parents=True)
            link = home / ".pi" / "agent" / "codex-limit-last.json"
            try:
                os.symlink(elsewhere / "codex-limit-last.json", link)
            except OSError:
                self.skipTest("creating a file symlink needs Developer Mode or admin on Windows")
            return elsewhere / "codex-limit-last.json", link

        for index, make in enumerate((linked_pi, linked_agent, linked_file)):
            with self.subTest(case=make.__name__):
                home, elsewhere = self.home.parent / f"home-{index}", self.home.parent / f"elsewhere-{index}"
                home.mkdir()
                sentinel, link = make(home, elsewhere)
                sentinel.write_text("made-up sentinel", encoding="utf-8")

                self.assertEqual(self.run_companion(codex_event(), home=home)["written"], [None])
                self.assertEqual(self.opened, [[]])
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "made-up sentinel")
                self.assertTrue(is_link(link))

                link.unlink()  # removes the link itself, never its target
                (home / ".pi" / "agent").mkdir(parents=True, exist_ok=True)

                self.assertEqual(self.run_companion(codex_event(), home=home)["written"], [BOTH])
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "made-up sentinel")

    def test_a_folder_or_an_oversized_file_at_the_files_path_is_never_read(self):
        # PR #17 review round 2: only a plain file the size of the new text can match, and only then is it read, so
        # a folder or a huge file can neither stall Pi nor be read in full. A folder also skips the write.
        destination = self.agent / "codex-limit-last.json"
        destination.mkdir()

        self.assertEqual(self.run_companion(codex_event())["written"], [None])
        self.assertEqual(self.opened, [[]])
        self.assertTrue(destination.is_dir())

        destination.rmdir()
        destination.write_bytes(b"x" * 2_000_000)

        self.assertEqual(self.run_companion(codex_event())["written"], [BOTH])
        self.assertNotIn(destination, [Path(opened) for opened in self.opened[0]])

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
