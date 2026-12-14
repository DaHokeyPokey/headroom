"""Turn archived Claude Code session files into token rows. No conversation text is kept."""

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger(__name__)

MAX_COUNT = 2**63 - 1  # largest value DuckDB's BIGINT holds

# In TokenRow order: input, output, cache write, cache read.
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
# Bump whenever read_token_rows would read an existing file differently, or the worker would save a different
# checkpoint for it: files read under other rules are then read again on the next start (D-048).
# 2: requestRef stands in for a missing requestId (D-047).
# 3: a file whose counted last line has no newline is saved with no digest (D-050, D-051).
READ_RULES = 3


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
    cwd: str | None  # the project's own folder path, if any line recorded it (CSC-006)
    open_row: bool = False  # a row came from a last line with no newline, which later text can merge into (D-050)


def read_token_rows(archive_root: Path, path: Path) -> SessionFile:
    """Read one archived session file. Subagent files count under their session's project (D-025)."""
    project = path.relative_to(archive_root).parts[0]
    rows: dict[tuple[str, str], TokenRow] = {}
    problems = 0
    cwd = None
    open_row = False
    with open(path, "rb") as f:
        for raw in f:
            # Only the last line can lack a newline. Cut off mid-write (even mid-character), it is skipped without
            # counting and read in full after the next archive copy (CSC-004). A complete one decodes and is kept.
            complete = raw.endswith(b"\n")
            try:
                line = raw.decode("utf-8")  # strict, so a bad byte cannot pass as a replacement character
            except UnicodeDecodeError:
                if complete:
                    problems += 1
                continue
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):  # very deep nesting raises RecursionError, not ValueError
                if complete:
                    problems += 1
                continue
            if not isinstance(entry, dict):
                problems += 1
                continue
            if cwd is None and _storable(entry.get("cwd")) and project_folder_name(entry["cwd"]) == project:
                cwd = entry["cwd"]  # the project's own folder; later lines can be in a subfolder
            message = entry.get("message")
            if entry.get("type") != "assistant" or (isinstance(message, dict) and message.get("model") == "<synthetic>"):
                continue  # Claude Code's own placeholder replies carry no tokens and no request ID
            row = _token_row(entry, project)
            if row is None:
                problems += 1
                continue
            open_row = open_row or not complete
            # A response's usage repeats, and early records can hold partial counts, so keep the most complete (D-017).
            key = (row.message_id, row.request_id)
            if key not in rows or _better(row, rows[key]):
                rows[key] = row
    if problems:
        log.warning("%d line(s) in %s failed the format check", problems, path.name)
    return SessionFile(list(rows.values()), problems, cwd, open_row)


def _token_row(entry: dict, project: str) -> TokenRow | None:
    """The row for an assistant line, or None when an expected field is missing or the wrong type."""
    message = entry.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    # Newer Claude Code versions sometimes write only requestRef. It stands in only when requestId is absent, since
    # a response is written all one way or all the other, so its lines never split across two keys (D-047).
    request_id = entry["requestId"] if "requestId" in entry else entry.get("requestRef")
    ids = (message.get("id"), request_id, entry.get("timestamp"), entry.get("sessionId"), message.get("model"))
    tokens = tuple(message["usage"].get(field) for field in USAGE_FIELDS)
    if not all(_storable(v) for v in ids) or not all(type(v) is int and 0 <= v <= MAX_COUNT for v in tokens):
        return None
    message_id, request_id, timestamp, session_id, model = ids
    # One bad value would make DuckDB reject the whole batch, so the timestamp is checked and stored in one
    # ISO form, in UTC so records are compared on the same clock.
    try:
        when = datetime.fromisoformat(timestamp)
        if when.tzinfo is None:
            return None
        when = when.astimezone(UTC)
    except (ValueError, OverflowError):  # unparseable, or outside the date range once moved to UTC
        return None
    return TokenRow(message_id, request_id, when.isoformat(), session_id, project, model, *tokens)


def _better(new: TokenRow, old: TokenRow) -> bool:
    """The rule store.py uses too, so an incremental import and a clean rebuild keep the same record."""
    return _keep_first(new) < _keep_first(old)


def _keep_first(row: TokenRow) -> tuple:
    """Sorts the record to keep first: the largest total, then the earliest timestamp, then the smallest
    remaining fields in column order, so even a full tie is settled the same way every time."""
    return (-sum(row[6:]), datetime.fromisoformat(row.timestamp), *row[3:])


def _storable(value: object) -> bool:
    """Non-empty text DuckDB can store. A lone surrogate (valid escaped JSON) cannot be encoded as UTF-8
    and would make DuckDB reject the whole batch."""
    if not isinstance(value, str) or not value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def project_folder_name(cwd: str) -> str:
    """The folder name Claude Code gives a project: its path with every non-alphanumeric character turned into "-"."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)
