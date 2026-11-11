"""Turn archived Claude Code session files into token rows. No conversation text is kept."""

import json
import logging
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger(__name__)

# In TokenRow order: input, output, cache write, cache read.
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class TokenRow(NamedTuple):
    """One `token_usage` row, in the architecture plan's column order."""

    message_id: str
    request_id: str
    timestamp: str
    session_id: str
    project: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int


class SessionFile(NamedTuple):
    rows: list[TokenRow]
    problems: int  # lines that failed the format check (D-022)
    cwd: str | None  # last working folder seen, used to show the project's real path


def read_token_rows(archive_root: Path, path: Path) -> SessionFile:
    """Read one archived session file. Subagent files count under their session's project (D-025)."""
    project = path.relative_to(archive_root).parts[0]
    rows: dict[tuple[str, str], TokenRow] = {}
    problems = 0
    cwd = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.endswith("\n"):
                break  # cut off mid-write; the next archive copy completes it (CSC-004)
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                problems += 1
                continue
            if not isinstance(entry, dict):
                problems += 1
                continue
            if isinstance(entry.get("cwd"), str):
                cwd = entry["cwd"]
            message = entry.get("message")
            if entry.get("type") != "assistant" or (isinstance(message, dict) and message.get("model") == "<synthetic>"):
                continue  # Claude Code's own placeholder replies carry no tokens and no request ID
            row = _token_row(entry, project)
            if row is None:
                problems += 1
            else:
                rows.setdefault((row.message_id, row.request_id), row)  # usage repeats per response (D-017)
    if problems:
        log.warning("%d line(s) in %s failed the format check", problems, path.name)
    return SessionFile(list(rows.values()), problems, cwd)


def _token_row(entry: dict, project: str) -> TokenRow | None:
    """The row for an assistant line, or None when an expected field is missing or the wrong type."""
    message = entry.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    ids = (message.get("id"), entry.get("requestId"), entry.get("timestamp"), entry.get("sessionId"), message.get("model"))
    tokens = tuple(message["usage"].get(field) for field in USAGE_FIELDS)
    if not all(isinstance(v, str) and v for v in ids) or not all(type(v) is int and v >= 0 for v in tokens):
        return None
    message_id, request_id, timestamp, session_id, model = ids
    return TokenRow(message_id, request_id, timestamp, session_id, project, model, *tokens)
