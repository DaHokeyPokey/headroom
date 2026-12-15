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

// The file's text, or null when it cannot be read, which counts as different.
function readText(file) {
  try {
    return fs.readFileSync(file, "utf8");
  } catch {
    return null;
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
      const folder = path.join(os.homedir(), ".pi", "agent");
      const destination = path.join(folder, "codex-limit-last.json");
      // Compared with the file itself, not this session's last write: other Pi sessions write the same file.
      if (text === readText(destination)) return;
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
