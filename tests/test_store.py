"""Storage tests. Temporary databases and made-up rows only."""

import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb

from headroom import store
from headroom.sessions import TokenRow


def row(msg="msg_1", req="req_1", project="D--made-up", ts="2026-11-11T10:00:00.000Z", tokens=(1, 2, 3, 4)):
    return TokenRow(msg, req, ts, "sess-1", project, "claude-test", *tokens, "claude-code", "xhigh")


T0 = datetime(2026, 11, 11, 10, tzinfo=UTC)


class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data" / "usage.duckdb"
        self.con = store.connect(self.path)
        self.addCleanup(lambda: self.con.close())  # runs before the folder is removed

    def columns(self, table):
        sql = "SELECT column_name FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position"
        return [name for (name,) in self.con.execute(sql, [table]).fetchall()]

    def test_tables_match_the_plan(self):
        self.assertEqual(self.columns("token_usage"), list(TokenRow._fields))
        limit_columns = ["captured_at", "window", "used_percentage", "resets_at", "last_seen_at", "id"]
        self.assertEqual(self.columns("limit_snapshot"), limit_columns)
        self.assertEqual(self.columns("codex_limit_snapshot"), limit_columns)  # D-083
        self.assertEqual(self.columns("project"), ["project", "cwd"])
        self.assertEqual(self.columns("archived_file"), ["path", "mtime_ns", "size", "problems", "rules", "digest"])

    def test_same_pair_is_stored_once(self):
        store.add_token_rows(self.con, [row(), row(), row(msg="msg_2", req="req_2")])
        store.add_token_rows(self.con, [row()])

        self.assertEqual(self.con.execute("SELECT count(*) FROM token_usage").fetchone()[0], 2)

    def test_most_complete_usage_is_kept_across_imports(self):
        store.add_token_rows(self.con, [row(tokens=(1, 1, 0, 0)), row(tokens=(1, 10, 0, 0))])  # one batch
        self.assertEqual(store.token_totals(self.con), (1, 10, 0, 0, 11))

        store.add_token_rows(self.con, [row(tokens=(1, 1, 0, 0))])  # an older, partial record later
        self.assertEqual(store.token_totals(self.con), (1, 10, 0, 0, 11))

        store.add_token_rows(self.con, [row(tokens=(1, 25, 0, 0))])  # a more complete record later
        self.assertEqual(store.token_totals(self.con), (1, 25, 0, 0, 26))
        self.assertEqual(self.con.execute("SELECT count(*) FROM token_usage").fetchone()[0], 1)

    def test_incremental_import_and_rebuild_store_the_same_rows(self):
        partial = row(ts="2026-11-12T05:59:00+00:00", tokens=(1, 1, 0, 0))  # 23:59 on Nov 11 in Chicago
        final = row(ts="2026-11-12T06:01:00+00:00", tokens=(1, 9, 0, 0))  # 00:01 on Nov 12 in Chicago
        tied_later = row(ts="2026-11-12T06:05:00+00:00", tokens=(1, 9, 0, 0))  # same total, later
        rebuilt = store.connect(self.path.with_name("rebuilt.duckdb"))
        self.addCleanup(rebuilt.close)

        for record in (partial, final, tied_later):  # one import per archive refresh
            store.add_token_rows(self.con, [record])
        store.add_token_rows(rebuilt, [tied_later, partial, final])  # a clean rebuild: one batch

        def dump(con):
            con.execute("SET TimeZone = 'America/Chicago'")
            rows = con.execute("SELECT * EXCLUDE (timestamp), epoch(timestamp) FROM token_usage").fetchall()
            return rows, store.tokens_by_slice(con, T0)

        self.assertEqual(dump(self.con), dump(rebuilt))
        self.assertEqual(dump(self.con)[1], [(0, "claude-test", "xhigh", "claude-code", "D--made-up", None, 10)])

    def test_full_tie_stores_the_same_row_in_any_order(self):
        a = row(project="D--a", tokens=(1, 10, 0, 0))
        b = row(project="D--b", tokens=(2, 9, 0, 0))  # same pair, total, and timestamp
        stored = []
        for imports in ([[a], [b]], [[b], [a]], [[a, b]], [[b, a]]):
            con = store.connect(self.path.with_name(f"tie{len(stored)}.duckdb"))
            self.addCleanup(con.close)
            for batch in imports:
                store.add_token_rows(con, batch)
            stored.append(con.execute("SELECT project, input_tokens, output_tokens FROM token_usage").fetchall())

        self.assertEqual(stored, [[("D--a", 1, 10)]] * 4)

    def test_largest_counts_do_not_overflow_totals(self):
        big = 2**63 - 1
        store.add_token_rows(self.con, [row(tokens=(big, big, big, big)), row(msg="msg_2", tokens=(big, 0, 0, 0))])

        self.assertEqual(store.token_totals(self.con), (2 * big, big, big, big, 5 * big))
        self.assertEqual(store.tokens_by_project(self.con)[0][-1], 5 * big)
        self.assertEqual(store.tokens_by_slice(self.con, T0)[0][-1], 5 * big)
        self.assertEqual(store.tokens_by_day(self.con)[0][-1], 5 * big)

    def test_empty_store_totals_are_zero(self):
        store.add_token_rows(self.con, [])

        self.assertEqual(store.token_totals(self.con), (0, 0, 0, 0, 0))

    def test_totals_cover_all_time_and_sum_four_counts(self):
        store.add_token_rows(
            self.con,
            [row(tokens=(1, 2, 3, 4)), row(msg="msg_2", ts="2020-01-01T00:00:00Z", tokens=(10, 20, 30, 40))],
        )

        self.assertEqual(store.token_totals(self.con), (11, 22, 33, 44, 110))

    def test_slices_are_24_hours_from_the_anchor_by_model_effort_harness_and_project(self):
        # AID-022: slice 0 starts at the anchor and slice -1 ends at it, whatever the time zone.
        self.con.execute("SET TimeZone = 'America/Chicago'")
        anchor = datetime(2026, 11, 16, 13, tzinfo=UTC)
        store.add_token_rows(
            self.con,
            [
                row(msg="msg_1", ts="2026-11-15T12:59:59.999Z"),  # the last moment of slice -2
                row(msg="msg_2", ts="2026-11-15T13:00:00Z"),  # the first moment of slice -1
                row(msg="msg_3", ts="2026-11-16T12:59:59.999Z", tokens=(5, 5, 5, 5)),  # the last moment of -1
                row(msg="msg_4", ts="2026-11-16T03:00:00Z", project="d:\\projects\\a"),
                row(msg="msg_5", ts="2026-11-16T03:00:00Z")._replace(model="other", harness="pi", effort="high"),
                row(msg="msg_6", ts="2026-11-16T13:00:00Z"),  # the first moment of slice 0
            ],
        )
        store.save_project_cwd(self.con, "D:\\Projects\\a")

        self.assertEqual(
            store.tokens_by_slice(self.con, anchor),
            [
                (-2, "claude-test", "xhigh", "claude-code", "D--made-up", None, 10),
                (-1, "claude-test", "xhigh", "claude-code", "D--made-up", None, 30),
                (-1, "claude-test", "xhigh", "claude-code", "d:\\projects\\a", "D:\\Projects\\a", 10),
                (-1, "other", "high", "pi", "D--made-up", None, 10),
                (0, "claude-test", "xhigh", "claude-code", "D--made-up", None, 10),
            ],
        )

    def test_day_totals_use_the_local_day_by_model_effort_harness_and_project(self):
        # AID-028: the Projects tab's day rows, with every key its filters use.
        self.con.execute("SET TimeZone = 'America/Chicago'")
        store.add_token_rows(
            self.con,
            [
                row(msg="msg_1", ts="2026-11-11T03:00:00Z"),  # 21:00 on Nov 10 in Chicago
                row(msg="msg_2", ts="2026-11-11T18:00:00Z", project="d:\\projects\\a"),
                row(msg="msg_3", ts="2026-11-11T19:00:00Z", project="d:\\projects\\a", tokens=(10, 20, 30, 40)),
                row(msg="msg_4", ts="2026-11-11T18:00:00Z")._replace(model="other", harness="pi", effort="high"),
            ],
        )
        store.save_project_cwd(self.con, "D:\\Projects\\a")

        self.assertEqual(
            store.tokens_by_day(self.con),
            [
                (date(2026, 11, 10), "claude-test", "xhigh", "claude-code", "D--made-up", None, 1, 2, 3, 4, 10),
                (date(2026, 11, 11), "claude-test", "xhigh", "claude-code", "d:\\projects\\a", "D:\\Projects\\a",
                 11, 22, 33, 44, 110),
                (date(2026, 11, 11), "other", "high", "pi", "D--made-up", None, 1, 2, 3, 4, 10),
            ],
        )

    def test_a_day_past_9999_in_local_time_is_left_out_of_the_day_rows(self):
        # PR #16 review 1: sessions._utc takes times up to 9999-12-31 UTC, which in Tokyo is a day in year 10000.
        # Python's date stops at 9999, so DuckDB returned that day as the text '10000-01-01' among the dates.
        self.con.execute("SET TimeZone = 'Asia/Tokyo'")
        store.add_token_rows(
            self.con,
            [
                row(),
                row(msg="msg_2", ts="9999-12-31T12:00:00+00:00"),  # 21:00 on 9999-12-31 in Tokyo: the last day kept
                row(msg="msg_3", ts="9999-12-31T23:30:00+00:00"),  # 08:30 on 10000-01-01 in Tokyo
            ],
        )

        self.assertEqual(
            store.tokens_by_day(self.con),
            [
                (date(2026, 11, 11), "claude-test", "xhigh", "claude-code", "D--made-up", None, 1, 2, 3, 4, 10),
                (date(9999, 12, 31), "claude-test", "xhigh", "claude-code", "D--made-up", None, 1, 2, 3, 4, 10),
            ],
        )
        self.assertEqual(store.token_totals(self.con), (3, 6, 9, 12, 30))  # only the day rows leave it out

    def test_a_day_before_year_1_in_local_time_is_left_out_of_the_day_rows(self):
        # PR #16 review 2: the earliest time sessions._utc takes is in year 1 UTC, so west of UTC its day is in year 0.
        self.con.execute("SET TimeZone = 'America/New_York'")
        store.add_token_rows(
            self.con,
            [
                row(),
                row(msg="msg_2", ts="0001-01-01T12:00:00+00:00"),  # 0001-01-01 morning in New York: the first day kept
                row(msg="msg_3", ts="0001-01-01T00:30:00+00:00"),  # evening on 0000-12-31 in New York
            ],
        )

        self.assertEqual(
            store.tokens_by_day(self.con),
            [
                (date(1, 1, 1), "claude-test", "xhigh", "claude-code", "D--made-up", None, 1, 2, 3, 4, 10),
                (date(2026, 11, 11), "claude-test", "xhigh", "claude-code", "D--made-up", None, 1, 2, 3, 4, 10),
            ],
        )
        self.assertEqual(store.token_totals(self.con), (3, 6, 9, 12, 30))  # only the day rows leave it out

    def test_project_totals_add_up_and_show_each_projects_latest_path(self):
        # D-077, AID-035: a project's key is its path in one letter case; its label is the path as saved last.
        store.add_token_rows(
            self.con,
            [row(project="d:\\projects\\a"), row(msg="msg_2", project="D--Projects-b", tokens=(5, 5, 5, 5))],
        )
        store.save_project_cwd(self.con, "d:\\projects\\A")
        store.save_project_cwd(self.con, "D:/Projects/a")  # the same folder, saved again: its label follows
        store.save_project_cwd(self.con, None)

        by_project = store.tokens_by_project(self.con)

        self.assertEqual(
            by_project,
            [("D--Projects-b", None, 5, 5, 5, 5, 20), ("d:\\projects\\a", "D:/Projects/a", 1, 2, 3, 4, 10)],
        )
        self.assertEqual(sum(p[-1] for p in by_project), store.token_totals(self.con)[-1])
        self.assertEqual(self.con.execute("SELECT count(*) FROM project").fetchone(), (1,))

    def test_project_paths_list_every_saved_project_with_or_without_token_rows(self):
        # PR #31 review R2 (AID-066): a Pi session with a header but no usage saves its cwd and no token row.
        store.add_token_rows(self.con, [row(project="d:\\projects\\a")])
        store.save_project_cwd(self.con, "D:/Projects/a")
        store.save_project_cwd(self.con, "D:\\Projects\\header-only")

        self.assertEqual(
            store.project_paths(self.con),
            [("d:\\projects\\a", "D:/Projects/a"), ("d:\\projects\\header-only", "D:\\Projects\\header-only")],
        )
        self.assertEqual([key for key, *_ in store.tokens_by_project(self.con)], ["d:\\projects\\a"])

    def test_latest_limit_reading_per_window(self):
        self.assertIsNone(store.latest_limit_reading(self.con, "five_hour"))
        reset = T0 + timedelta(hours=5)
        store.add_limit_reading(self.con, T0, "five_hour", 10.0, reset)
        store.add_limit_reading(self.con, T0 + timedelta(minutes=5), "five_hour", 12.5, reset)
        store.add_limit_reading(self.con, T0 + timedelta(minutes=9), "seven_day", 40.0, T0 + timedelta(days=3))

        self.assertEqual(store.latest_limit_reading(self.con, "five_hour"), (T0 + timedelta(minutes=5), 12.5, reset))

    def test_seeing_a_reading_again_moves_only_its_last_seen_time(self):
        reset = T0 + timedelta(hours=5)
        store.add_limit_reading(self.con, T0, "five_hour", 10.0, reset)

        store.touch_limit_reading(self.con, "five_hour", T0 + timedelta(minutes=5))

        self.assertEqual(store.latest_limit_reading(self.con, "five_hour"), (T0 + timedelta(minutes=5), 10.0, reset))
        self.assertEqual(
            self.con.execute('SELECT count(*), min(captured_at) = ? FROM limit_snapshot', [T0]).fetchone(), (1, True)
        )

    def test_latest_reading_follows_storage_order_not_file_time(self):
        reset = T0 + timedelta(hours=5)
        store.add_limit_reading(self.con, T0, "five_hour", 17.0, reset)
        store.add_limit_reading(self.con, T0, "five_hour", 40.0, reset)  # same file time
        self.assertEqual(store.latest_limit_reading(self.con, "five_hour")[1], 40.0)

        store.add_limit_reading(self.con, T0 - timedelta(minutes=1), "five_hour", 55.0, reset)  # file time went back
        self.assertEqual(store.latest_limit_reading(self.con, "five_hour")[1], 55.0)

        seen = T0 + timedelta(minutes=9)
        store.touch_limit_reading(self.con, "five_hour", seen)
        touched = self.con.execute("SELECT used_percentage FROM limit_snapshot WHERE last_seen_at = ?", [seen]).fetchall()
        self.assertEqual(touched, [(55.0,)])

    def test_unknown_limit_window_is_rejected(self):
        for table in ("limit_snapshot", "codex_limit_snapshot"):
            with self.subTest(table=table), self.assertRaises(duckdb.ConstraintException):
                store.add_limit_reading(self.con, T0, "monthly", 1.0, T0, table)

    def test_reopening_keeps_data(self):
        store.add_token_rows(self.con, [row()])
        store.add_limit_reading(self.con, T0, "seven_day", 40.0, T0 + timedelta(days=3))
        self.con.close()

        self.con = store.connect(self.path)

        self.assertEqual(store.token_totals(self.con)[-1], 10)
        self.assertIsNotNone(store.latest_limit_reading(self.con, "seven_day"))

    def test_clearing_token_rows_keeps_limit_history_and_forgets_project_paths(self):
        # D-049, D-075: a rebuild forgets the token rows, read files, and project paths, which the archive rebuilds,
        # and nothing else, so every project path comes from the archive under the rules that key its rows.
        store.add_token_rows(self.con, [row()])
        store.save_project_cwd(self.con, "D:\\made\\up")
        store.add_limit_reading(self.con, T0, "seven_day", 40.0, T0 + timedelta(days=3))
        store.save_read_file(self.con, "D--made-up/sess-1.jsonl", 1, 2, 0, 2, "made-up digest")

        store.clear_token_rows(self.con)

        self.assertEqual(store.token_totals(self.con)[-1], 0)
        self.assertEqual(store.read_files(self.con), {})
        self.assertIsNotNone(store.latest_limit_reading(self.con, "seven_day"))
        self.assertEqual(self.con.execute("SELECT * FROM project").fetchall(), [])

    def test_a_read_file_table_from_before_digests_gains_the_column(self):
        # D-048 databases already have archived_file without digest; their rows read back with no digest.
        self.con.close()
        old = duckdb.connect(str(self.path))
        old.execute("DROP TABLE archived_file")
        old.execute(
            "CREATE TABLE archived_file (path VARCHAR PRIMARY KEY, mtime_ns BIGINT NOT NULL, size BIGINT NOT NULL,"
            " problems BIGINT NOT NULL, rules INTEGER NOT NULL)"
        )
        old.execute("INSERT INTO archived_file VALUES ('D--made-up/sess-1.jsonl', 1, 2, 0, 2)")
        old.close()

        self.con = store.connect(self.path)

        self.assertEqual(store.read_files(self.con), {"D--made-up/sess-1.jsonl": (1, 2, 0, 2, None)})

    def test_a_token_table_from_before_harness_and_effort_gains_the_columns(self):
        # D-068: databases made before it keep their rows; READ_RULES 4 then reads the archive again to fill both.
        self.con.close()
        old = duckdb.connect(str(self.path))
        old.execute("DROP TABLE token_usage")
        old.execute(
            "CREATE TABLE token_usage (message_id VARCHAR NOT NULL, request_id VARCHAR NOT NULL,"
            " timestamp TIMESTAMPTZ NOT NULL, session_id VARCHAR NOT NULL, project VARCHAR NOT NULL,"
            " model VARCHAR NOT NULL, input_tokens BIGINT NOT NULL, output_tokens BIGINT NOT NULL,"
            " cache_write_tokens BIGINT NOT NULL, cache_read_tokens BIGINT NOT NULL,"
            " PRIMARY KEY (message_id, request_id))"
        )
        old.execute("INSERT INTO token_usage VALUES ('msg_1', 'req_1', '2026-11-11T10:00Z', 's', 'p', 'm', 1, 2, 3, 4)")
        old.close()

        self.con = store.connect(self.path)
        store.add_token_rows(self.con, [row(msg="msg_2")])

        self.assertEqual(self.columns("token_usage"), list(TokenRow._fields))
        self.assertEqual(store.token_totals(self.con), (2, 4, 6, 8, 20))
        self.assertEqual(
            self.con.execute("SELECT message_id, harness, effort FROM token_usage ORDER BY message_id").fetchall(),
            [("msg_1", None, None), ("msg_2", "claude-code", "xhigh")],
        )

    def test_values_are_parameters_not_sql(self):
        tricky = "x'); DROP TABLE token_usage; --"

        store.add_token_rows(self.con, [row(project=tricky)])

        self.assertEqual(store.tokens_by_project(self.con)[0][0], tricky)


if __name__ == "__main__":
    unittest.main()
