// Headroom's Codex limit companion for Pi 1.10 or newer. Copy it into ~/.pi/agent/extensions/.
//
// Each Codex reply carries its 5-hour limit, its weekly limit, or both, and Pi hands them to extensions as a
// provider_stream_event. This extension only listens: it saves the windows a reply carries to
// ~/.pi/agent/codex-limit-last.json in the rate_limits shape of Claude Code's statusline-last.json, so Headroom
// reads both files the same way and keeps the last good reading for each window. It makes no network calls, reads
// no login token, email, or plan, never touches auth.json, and runs no timers.

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const WINDOWS = new Map([
  [300, "five_hour"],
  [10080, "seven_day"],
]); // by length in minutes, never by primary or secondary

function isNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

// Unix seconds, or undefined. A reset_at above 1e11 is milliseconds; without one, now plus the seconds left.
function resetSeconds(window) {
  const at = window.reset_at;
  if (isNumber(at)) return at > 0 ? Math.round(at > 1e11 ? at / 1000 : at) : undefined;
  const after = window.reset_after_seconds;
  return isNumber(after) && after >= 0 ? Math.round(Date.now() / 1000 + after) : undefined;
}

// Whether the file holds exactly these bytes, reading no more than their length. It is opened without following a
// link where the platform can (Windows cannot) and without waiting on a pipe. A read error is thrown, so the event
// is skipped rather than writing an unchanged reading again; the next reply tries again.
function holds(file, bytes) {
  const { O_RDONLY, O_NOFOLLOW = 0, O_NONBLOCK = 0 } = fs.constants;
  const descriptor = fs.openSync(file, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
  try {
    const opened = fs.fstatSync(descriptor);
    if (!opened.isFile() || opened.size !== bytes.length) return false;
    const found = Buffer.alloc(bytes.length);
    return fs.readSync(descriptor, found, 0, bytes.length, 0) === bytes.length && found.equals(bytes);
  } finally {
    fs.closeSync(descriptor);
  }
}

export default function (pi) {
  pi.on("provider_stream_event", (event) => {
    let temporary = null; // set only once this call has created its temporary file, so only that one is removed
    try {
      if (event?.provider !== "openai-codex" || event.data?.type !== "codex.rate_limits") return;
      const limits = event.data.rate_limits;
      const found = {};
      for (const window of [limits?.primary, limits?.secondary]) {
        if (typeof window !== "object" || window === null) continue;
        const name = WINDOWS.get(window.window_minutes);
        const used = window.used_percent;
        const resetsAt = resetSeconds(window);
        if (name && isNumber(used) && used >= 0 && used <= 100 && resetsAt !== undefined) {
          found[name] = { used_percentage: used, resets_at: resetsAt };
        }
      }
      // Five-hour first, then weekly, whatever order the reply used, so the same values always give the same text.
      const rateLimits = {};
      for (const name of WINDOWS.values()) if (name in found) rateLimits[name] = found[name];
      if (Object.keys(rateLimits).length === 0) return;
      const text = JSON.stringify({ rate_limits: rateLimits });
      const piFolder = path.join(os.homedir(), ".pi");
      const folder = path.join(piFolder, "agent");
      const destination = path.join(folder, "codex-limit-last.json");
      // Checked without following links, as Headroom checks them (AID-039): a linked ~/.pi or ~/.pi/agent, or a file
      // that is a link or not a plain file, skips the event, so nothing is read or written through a link.
      if (![piFolder, folder].every((item) => fs.lstatSync(item).isDirectory())) return;
      let existing = null;
      try {
        existing = fs.lstatSync(destination);
      } catch (error) {
        if (error.code !== "ENOENT") throw error; // only a missing file is created
      }
      if (existing && !existing.isFile()) return;
      // Compared with the file itself, not this session's last write: other Pi sessions write the same file. Only a
      // file the size of the new text can match, so a larger one is never read. This skips duplicates on a best-effort
      // basis only: each replacement is atomic, but the comparison and the replacement together are not, so two Pi
      // processes can both see the old file and write the same update. That costs only a duplicate write, which
      // Headroom treats as the same reading seen again.
      const bytes = Buffer.from(text);
      if (existing?.size === bytes.length && holds(destination, bytes)) return;
      // A new name each time, created only if nothing is there yet ("wx"), so a file or link already at that name
      // is never written through or removed.
      const unique = `${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}`;
      const name = path.join(folder, `.codex-limit-last.${unique}.tmp`);
      const descriptor = fs.openSync(name, "wx");
      temporary = name;
      try {
        fs.writeFileSync(descriptor, text);
      } finally {
        fs.closeSync(descriptor);
      }
      // A rename replaces the file in one step, so Headroom never reads half a file.
      fs.renameSync(temporary, destination);
    } catch {
      // A failed write must never disturb Pi; the next reply tries again.
      try {
        if (temporary) fs.rmSync(temporary, { force: true });
      } catch {}
    }
  });
}
