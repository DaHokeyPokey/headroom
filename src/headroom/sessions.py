"""Turn archived Claude Code and Pi Agent session files into token rows. No conversation text is kept."""

import json
import logging
import ntpath
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, NamedTuple

log = logging.getLogger(__name__)

MAX_COUNT = 2**63 - 1  # largest value DuckDB's BIGINT holds

# In TokenRow order: input, output, cache write, cache read.
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
PI_USAGE_FIELDS = ("input", "output", "cacheWrite", "cacheRead")  # Pi's reasoning is part of its output (D-067)
# Bump whenever read_token_rows would read an existing file differently, or the worker would save a different
# checkpoint for it: files read under other rules are then read again on the next start (D-048).
# 2: requestRef stands in for a missing requestId (D-047).
# 3: a file whose counted last line has no newline is saved with no digest (D-050, D-051).
# 4: rows carry harness and effort, and Pi files under pi/ are read (D-067, D-068).
# 5: a row's project is the key of its real folder's path, not the name Claude Code gives the folder (D-075 to
#    D-077).
# 6: NUL padding is removed and zero-filled lines are skipped, not counted (AID-057).
READ_RULES = 6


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
    harness: str  # "claude-code" or "pi"
    effort: str  # the tool's own word for the response's effort or thinking level, or "unknown" (AID-012)


class SessionFile(NamedTuple):
    rows: list[TokenRow]
    problems: int  # lines that failed the format check (D-022)
    cwd: str | None  # the project's own folder path, if any line recorded it (CSC-006)
    open_row: bool = False  # a row came from a last line with no newline, which later text can merge into (D-050)


def read_token_rows(archive_root: Path, path: Path) -> SessionFile:
    """Read one archived session file. Subagent files count under their session's project (D-025). The rows' project
    is the key of the file's recorded cwd, or with none, its archive folder's name; the worker then moves a file with
    none to the one cwd its folder's other files record, if they agree (D-076)."""
    folder = project_name(path.relative_to(archive_root).parts[0])
    rows: dict[tuple[str, str], TokenRow] = {}
    problems = 0
    cwd = None
    open_row = False
    for entry, complete in _entries(path):
        if entry is None:
            problems += 1
            continue
        if cwd is None and _recorded(entry, folder):
            cwd = entry["cwd"]
        message = entry.get("message")
        if entry.get("type") != "assistant" or (isinstance(message, dict) and message.get("model") == "<synthetic>"):
            continue  # Claude Code's own placeholder replies carry no tokens and no request ID
        row = _token_row(entry, folder)
        if row is None:
            problems += 1
            continue
        open_row = open_row or not complete
        _keep(rows, row)
    if cwd is not None:  # every row of a file has one project, so _keep's choices stand
        rows = {key: row._replace(project=project_key(cwd)) for key, row in rows.items()}
    return _session_file(path, rows, problems, cwd, open_row)


def recorded_cwd(archive_root: Path, path: Path, size: int) -> str | None:
    """The cwd read_token_rows finds in the file's first size bytes, read only as far as that line (AID-037)."""
    folder = project_name(path.relative_to(archive_root).parts[0])
    return next((entry["cwd"] for entry, _ in _entries(path, size) if _recorded(entry, folder)), None)


def _recorded(entry: dict | None, folder: str) -> bool:
    """True when the line records the project's own folder, the one Claude Code named the archive folder after.
    Later lines can be in a subfolder. Letter case is ignored: on Windows, a folder's sessions land in its project
    folder even when that was first named from the path in another letter case (D-077, AID-041)."""
    cwd = entry.get("cwd") if entry is not None else None
    return _storable(cwd) and project_folder_name(cwd).lower() == folder.lower()


def read_pi_rows(path: Path) -> SessionFile:
    """Read one archived Pi Agent session file (AID-014). Its header line gives the session ID and working folder,
    which is the file's cwd, and the project is that folder's key, as for Claude Code, so both tools' sessions in one
    folder are one project."""
    rows: dict[tuple[str, str], TokenRow] = {}
    problems = 0
    header = None  # (session ID, cwd) from the first usable session line
    open_row = False
    for entry, complete in _entries(path):
        if entry is None:
            problems += 1
            continue
        if entry.get("type") == "session":
            if header is None and _storable(entry.get("id")) and _storable(entry.get("cwd")):
                header = (entry["id"], entry["cwd"])
            continue
        message = entry.get("message")
        if entry.get("type") != "message" or (
            isinstance(message, dict) and (message.get("role") != "assistant" or message.get("usage") is None)
        ):
            continue  # other entries, lines with only a recordType, and user, toolResult, or usage-less messages
        row = _pi_row(entry, header)
        if row is None:
            problems += 1
            continue
        open_row = open_row or not complete
        _keep(rows, row)
    return _session_file(path, rows, problems, header and header[1], open_row)


def _entries(path: Path, size: int | None = None) -> Iterator[tuple[dict | None, bool]]:
    """Each line's JSON object, or None when the line fails the format check, and whether the line ended with a
    newline. Blank lines are skipped. Given a size, only the file's first size bytes are read."""
    zero_filled = 0
    with open(path, "rb") as f:
        for raw in f if size is None else _first_lines(f, size):
            # Only the last line can lack a newline. Cut off mid-write (even mid-character), it is skipped without
            # counting and read in full after the next archive copy (CSC-004). A complete one decodes and is kept.
            complete = raw.endswith(b"\n")
            # A crash can leave NUL bytes where data never reached the disk, and the file never changes. At a line's
            # ends they are padding, and a line of nothing else is skipped and logged, not counted (AID-057).
            data = raw.rstrip(b"\r\n").strip(b"\0")
            if not data and b"\0" in raw:
                zero_filled += 1
                continue
            try:
                line = data.decode("utf-8")  # strict, so a bad byte cannot pass as a replacement character
            except UnicodeDecodeError:
                if complete:
                    yield None, complete
                continue
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):  # very deep nesting raises RecursionError, not ValueError
                if complete:
                    yield None, complete
                continue
            yield (entry if isinstance(entry, dict) else None), complete
    if zero_filled and size is None:  # a cwd lookup reads part of a file that is read in full too, which logs
        log.warning("%d zero-filled line(s) in %s were skipped: left by a crash", zero_filled, path.name)


def _first_lines(f: BinaryIO, size: int) -> Iterator[bytes]:
    """The lines in a file's first size bytes, the last one cut off there. Each read asks for no more than the bytes
    left, so a long line past them is never fetched (PR #18 review 1)."""
    while size > 0 and (raw := f.readline(size)):
        size -= len(raw)
        yield raw


def _keep(rows: dict[tuple[str, str], TokenRow], row: TokenRow) -> None:
    # A response's usage repeats, and early records can hold partial counts, so keep the most complete (D-017).
    key = (row.message_id, row.request_id)
    if key not in rows or _better(row, rows[key]):
        rows[key] = row


def _session_file(path: Path, rows: dict, problems: int, cwd: str | None, open_row: bool) -> SessionFile:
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
    if not all(_storable(v) for v in ids) or not _counts(tokens):
        return None
    message_id, request_id, timestamp, session_id, model = ids
    when = _utc(timestamp)
    if when is None:
        return None
    effort = next((e for e in (entry.get("perTurnEffort"), entry.get("effort")) if _storable(e)), "unknown")
    return TokenRow(message_id, request_id, when, session_id, project, model, *tokens, "claude-code", effort)


def _pi_row(entry: dict, header: tuple[str, str] | None) -> TokenRow | None:
    """The row for a Pi assistant message with a usage, or None when its file has no usable header or an expected
    field is missing or the wrong type. The entry's ID and timestamp as written are its key (AID-013)."""
    message = entry.get("message")
    if header is None or not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    ids = (entry.get("id"), entry.get("timestamp"), message.get("model"))
    tokens = tuple(message["usage"].get(field) for field in PI_USAGE_FIELDS)
    if not all(_storable(v) for v in ids) or not _counts(tokens):
        return None
    entry_id, timestamp, model = ids
    when = _utc(timestamp)
    if when is None:
        return None
    session_id, cwd = header
    effort = message.get("thinkingLevel") if _storable(message.get("thinkingLevel")) else "unknown"
    return TokenRow(entry_id, timestamp, when, session_id, project_key(cwd), model, *tokens, "pi", effort)


def _counts(tokens: tuple) -> bool:
    return all(type(v) is int and 0 <= v <= MAX_COUNT for v in tokens)


def _utc(timestamp: str) -> str | None:
    """The time in one ISO form, in UTC so records are compared on the same clock, or None when it has no zone or
    cannot be read. One bad value would make DuckDB reject the whole batch."""
    try:
        when = datetime.fromisoformat(timestamp)
        if when.tzinfo is None:
            return None
        return when.astimezone(UTC).isoformat()
    except (ValueError, OverflowError):  # unparseable, or outside the date range once moved to UTC
        return None


def _better(new: TokenRow, old: TokenRow) -> bool:
    """The rule store.py uses too, so an incremental import and a clean rebuild keep the same record."""
    return _keep_first(new) < _keep_first(old)


def _keep_first(row: TokenRow) -> tuple:
    """Sorts the record to keep first: the largest total, then the earliest timestamp, then the smallest
    remaining fields in column order, so even a full tie is settled the same way every time."""
    return (-sum(row[6:10]), datetime.fromisoformat(row.timestamp), *row[3:])  # row[6:10]: the four counts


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


def project_key(cwd: str) -> str:
    """A project's key: its folder's path as Windows compares paths, in lower case, with "/" read as "\\", and with no
    trailing separator but a drive's or share's root, which always has one. So one folder however it is spelled is
    one project, and folders Claude Code gives one name are two (D-077, AID-035, PR #18 reviews 1 and 2). A bare drive
    such as D: means that drive's current folder, so it stays apart from D:\\."""
    drive, rest = ntpath.splitdrive(ntpath.normpath(cwd))
    if not rest and drive.startswith("\\\\"):  # normpath leaves a share root as written: with or without "\"
        rest = "\\"
    return ntpath.normcase(drive + rest)


def project_folder_name(cwd: str) -> str:
    """The folder name Claude Code gives a project: its path with every non-alphanumeric character turned into "-".
    Its drive letter is in upper case (AID-019), as project_name gives it."""
    return project_name(re.sub(r"[^A-Za-z0-9]", "-", cwd))


def project_name(folder: str) -> str:
    """A project folder name with its drive letter in upper case, so d--x and D--x match (AID-019). It names the
    project of a file with no recorded cwd (D-076). The archive keeps Claude Code's own folder names."""
    return folder[0].upper() + folder[1:] if re.match(r"[a-z]--", folder) else folder
