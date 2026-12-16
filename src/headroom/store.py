"""Local DuckDB storage: token rows, limit readings, and project paths. No conversation text.

Token rows can be rebuilt from the archive, but limit history cannot, so tables are
only ever created if missing, never dropped.
"""

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from headroom.sessions import TokenRow, project_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS token_usage (
    message_id VARCHAR NOT NULL,
    request_id VARCHAR NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL,
    session_id VARCHAR NOT NULL,
    project VARCHAR NOT NULL,
    model VARCHAR NOT NULL,
    input_tokens BIGINT NOT NULL,
    output_tokens BIGINT NOT NULL,
    cache_write_tokens BIGINT NOT NULL,
    cache_read_tokens BIGINT NOT NULL,
    harness VARCHAR,  -- 'claude-code' or 'pi' (D-068)
    effort VARCHAR,  -- the tool's own effort or thinking level word, or 'unknown'
    PRIMARY KEY (message_id, request_id)
);
-- Tables made before D-068 lack both; READ_RULES 4 then reads the archive again, so every row gets them.
ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS harness VARCHAR;
ALTER TABLE token_usage ADD COLUMN IF NOT EXISTS effort VARCHAR;
CREATE SEQUENCE IF NOT EXISTS limit_snapshot_order;
CREATE TABLE IF NOT EXISTS limit_snapshot (
    captured_at TIMESTAMPTZ NOT NULL,
    "window" VARCHAR NOT NULL CHECK ("window" IN ('five_hour', 'seven_day')),
    used_percentage DOUBLE NOT NULL,
    resets_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    -- Storage order. File times can tie or go backwards, so "latest" never relies on them.
    id BIGINT PRIMARY KEY DEFAULT nextval('limit_snapshot_order')
);
-- Codex's readings from Pi (D-083): limit_snapshot's columns in their own table, as its CHECK cannot be widened.
CREATE SEQUENCE IF NOT EXISTS codex_limit_snapshot_order;
CREATE TABLE IF NOT EXISTS codex_limit_snapshot (
    captured_at TIMESTAMPTZ NOT NULL,
    "window" VARCHAR NOT NULL CHECK ("window" IN ('five_hour', 'seven_day')),
    used_percentage DOUBLE NOT NULL,
    resets_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    id BIGINT PRIMARY KEY DEFAULT nextval('codex_limit_snapshot_order')
);
CREATE TABLE IF NOT EXISTS project (
    project VARCHAR PRIMARY KEY,  -- sessions.project_key of the cwd (AID-035)
    cwd VARCHAR NOT NULL  -- the path as recorded last, for its label (D-077)
);
-- Archived files already read, so a restart reads only new or changed ones (D-048).
CREATE TABLE IF NOT EXISTS archived_file (
    path VARCHAR PRIMARY KEY,  -- relative to the archive folder
    mtime_ns BIGINT NOT NULL,
    size BIGINT NOT NULL,
    problems BIGINT NOT NULL,  -- lines that failed the format check (D-022)
    rules INTEGER NOT NULL,  -- sessions.READ_RULES when it was read
    digest VARCHAR  -- SHA-256 of the content read, to tell an append from a rewrite (D-049)
);
-- Tables made before D-049 lack the digest; their rows read back without one.
ALTER TABLE archived_file ADD COLUMN IF NOT EXISTS digest VARCHAR;
"""

# Headline total (D-032): every count, so per-project and per-slice totals add up to it.
# It adds the per-category sums, which DuckDB keeps as HUGEINT, so large counts cannot overflow.
SUMS = """
    coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0),
    coalesce(sum(cache_write_tokens), 0), coalesce(sum(cache_read_tokens), 0),
    coalesce(sum(input_tokens), 0) + coalesce(sum(output_tokens), 0)
        + coalesce(sum(cache_write_tokens), 0) + coalesce(sum(cache_read_tokens), 0)
"""

COUNTS = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens")


def _total(table: str) -> str:
    return " + ".join(f"{table}.{count}::HUGEINT" for count in COUNTS)


# One statement for the whole batch: DuckDB runs executemany row by row, which is slow for all-time imports.
# Early records of a response can hold partial counts, so each pair keeps one record, chosen by the same
# order as sessions._keep_first: the largest total, then the earliest timestamp, then the smallest remaining
# fields in column order. The winner replaces the whole row, so an incremental import and a clean rebuild
# store the same rows whatever the scan order (D-017).
NON_KEY = [field for field in TokenRow._fields if field not in ("message_id", "request_id")]


def _keep_first(table: str) -> str:
    """SQL twin of sessions._keep_first: a row value that sorts the record to keep first."""
    rest = ", ".join(f"{table}.{field}" for field in NON_KEY)
    return f"ROW(-({_total(table)}), {rest})"


INSERT_ROWS = (
    "INSERT INTO token_usage SELECT DISTINCT ON (message_id, request_id) * FROM (SELECT "
    # The timestamp is cast here, so the ordering and the update guard compare TIMESTAMPTZ values.
    + ", ".join(
        f"unnest(?)::TIMESTAMPTZ AS {field}" if field == "timestamp" else f"unnest(?) AS {field}"
        for field in TokenRow._fields
    )
    + f") AS batch ORDER BY message_id, request_id, {_keep_first('batch')}"
    + " ON CONFLICT (message_id, request_id) DO UPDATE SET "
    + ", ".join(f"{field} = excluded.{field}" for field in NON_KEY)
    + f" WHERE {_keep_first('excluded')} < {_keep_first('token_usage')}"
)


def connect(path: Path) -> duckdb.DuckDBPyConnection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute(SCHEMA)
    return con


def add_token_rows(con: duckdb.DuckDBPyConnection, rows: list[TokenRow]) -> None:
    """Store rows, one per message ID and request ID pair, keeping the most complete record (D-017)."""
    if rows:
        con.execute(INSERT_ROWS, [list(column) for column in zip(*rows)])


def token_totals(con: duckdb.DuckDBPyConnection) -> tuple[int, int, int, int, int]:
    """All-time input, output, cache write, cache read, and headline total."""
    return con.execute(f"SELECT {SUMS} FROM token_usage").fetchone()


def tokens_by_slice(
    con: duckdb.DuckDBPyConnection, anchor: datetime
) -> list[tuple[int, str, str, str, str, str | None, int]]:
    """Headline totals (D-032) per 24-hour slice counted from anchor (slice 0 starts at it, slice -1 ends at it),
    model, effort, harness, and project with its cwd if known (AID-022). Ordered by slice, then the rest."""
    # Microseconds stay exact as doubles for any real date, and floor keeps slices before the anchor negative.
    return con.execute(
        "SELECT floor((epoch_us(t.timestamp) - epoch_us(?::TIMESTAMPTZ)) / 86400e6)::BIGINT,"
        f" t.model, t.effort, t.harness, t.project, p.cwd, sum({_total('t')})"
        " FROM token_usage t LEFT JOIN project p ON p.project = t.project GROUP BY ALL ORDER BY ALL",
        [anchor],
    ).fetchall()


def tokens_by_day(
    con: duckdb.DuckDBPyConnection,
) -> list[tuple[date, str, str, str, str, str | None, int, int, int, int, int]]:
    """Per local calendar day, model, effort, harness, and project with its cwd if known: the same five sums as
    token_totals (AID-028). Ordered by day, then the rest."""
    # Any time in years 1 to 9999 UTC is valid (sessions._utc), but its local day can fall in year 0 west of UTC or
    # in year 10000 east of it. DuckDB returns such a day as text, since Python's date holds years 1 to 9999 only,
    # so it is left out here; the other queries still count it (PR #16 reviews 1 and 2).
    return con.execute(
        f"SELECT CAST(t.timestamp AS DATE), t.model, t.effort, t.harness, t.project, p.cwd, {SUMS}"
        " FROM token_usage t LEFT JOIN project p ON p.project = t.project"
        " WHERE CAST(t.timestamp AS DATE) BETWEEN DATE '0001-01-01' AND DATE '9999-12-31' GROUP BY ALL ORDER BY ALL"
    ).fetchall()


def tokens_by_project(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str | None, int, int, int, int, int]]:
    """Per project, largest first, then by key: its key, its cwd if known, then the same five sums."""
    return con.execute(
        f"SELECT t.project, p.cwd, {SUMS} FROM token_usage t LEFT JOIN project p ON p.project = t.project"
        " GROUP BY t.project, p.cwd ORDER BY 7 DESC, t.project"
    ).fetchall()


def project_paths(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    """Every project with a saved cwd, with token rows or not, by key: its key and its path as saved last. A Pi
    session with a header but no usage saves one (AID-066)."""
    return con.execute("SELECT project, cwd FROM project ORDER BY project").fetchall()


def save_project_cwd(con: duckdb.DuckDBPyConnection, cwd: str | None) -> None:
    """Keep a file's recorded cwd as its project's path. A later one for the same project replaces it, so the label
    is the path as recorded last (D-077, AID-036)."""
    if cwd:
        con.execute("INSERT OR REPLACE INTO project VALUES (?, ?)", [project_key(cwd), cwd])


def read_files(con: duckdb.DuckDBPyConnection) -> dict[str, tuple[int, int, int, int, str | None]]:
    """Archived files already read: relative path -> (modified time ns, size, format problems, rules, digest)."""
    rows = con.execute("SELECT path, mtime_ns, size, problems, rules, digest FROM archived_file").fetchall()
    return {path: tuple(rest) for path, *rest in rows}


def save_read_file(
    con: duckdb.DuckDBPyConnection, path: str, mtime_ns: int, size: int, problems: int, rules: int, digest: str | None
) -> None:
    """Record an archived file as read, in the same transaction as its rows. No digest means its next change
    cannot be checked as an append, so it rebuilds (D-049, D-050)."""
    values = [path, mtime_ns, size, problems, rules, digest]
    con.execute("INSERT OR REPLACE INTO archived_file VALUES (?, ?, ?, ?, ?, ?)", values)


def clear_token_rows(con: duckdb.DuckDBPyConnection) -> None:
    """Forget every token row, read file, and project path, so the whole archive is read again (D-049) and every
    path comes from it under the rules that key the rows (D-075). Limit history stays: the archive cannot rebuild it.
    The worker calls it inside the refresh's transaction, so the clear and the new rows commit together (D-050)."""
    con.execute("DELETE FROM token_usage")
    con.execute("DELETE FROM archived_file")
    con.execute("DELETE FROM project")


def add_limit_reading(
    con: duckdb.DuckDBPyConnection, captured_at: datetime, window: str, used_percentage: float, resets_at: datetime,
    table: str = "limit_snapshot",
) -> None:
    """Store a changed reading. captured_at is when the value changed; last_seen_at starts there too.
    table is limit_snapshot (Claude) or codex_limit_snapshot (D-083), never outside input."""
    con.execute(
        f'INSERT INTO {table} (captured_at, "window", used_percentage, resets_at, last_seen_at)'
        " VALUES (?, ?, ?, ?, ?)",
        [captured_at, window, used_percentage, resets_at, captured_at],
    )


def touch_limit_reading(
    con: duckdb.DuckDBPyConnection, window: str, seen_at: datetime, table: str = "limit_snapshot"
) -> None:
    """The newest reading was seen again unchanged: move only its last_seen_at, so history stays one row per change."""
    con.execute(
        f'UPDATE {table} SET last_seen_at = ? WHERE id = (SELECT max(id) FROM {table} WHERE "window" = ?)',
        [seen_at, window],
    )


def latest_limit_reading(
    con: duckdb.DuckDBPyConnection, window: str, table: str = "limit_snapshot"
) -> tuple[datetime, float, datetime] | None:
    """The newest reading for one window: last_seen_at, used_percentage, resets_at."""
    # Read back as UTC wall time: returning TIMESTAMPTZ values to Python would need the pytz package.
    found = con.execute(
        "SELECT last_seen_at AT TIME ZONE 'UTC', used_percentage, resets_at AT TIME ZONE 'UTC'"
        f' FROM {table} WHERE "window" = ? ORDER BY id DESC LIMIT 1',
        [window],
    ).fetchone()
    if found is None:
        return None
    last_seen_at, used_percentage, resets_at = found
    return last_seen_at.replace(tzinfo=UTC), used_percentage, resets_at.replace(tzinfo=UTC)
