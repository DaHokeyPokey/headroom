"""Page tests. Made-up readings and counts only, never real data."""

import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # no window on screen, and no display needed

from PySide6.QtCharts import QChartView
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsTextItem,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTabWidget,
)

from headroom import window as window_module
from headroom.limits import LimitReading
from headroom.window import (
    NO_LIMITS,
    NO_TOKENS,
    NO_WEEK_TOKENS,
    axis_unit,
    banner_text,
    build_main_window,
    compact,
    day_label,
    limit_view,
    oldest_week,
    project_label,
    stamp,
    week_lines,
    week_title,
)
from headroom.worker import Refresh

APP = QApplication.instance() or QApplication([])

FAILED = "The last refresh failed. Trying again in a minute."
COPY_FAILED = (
    "Some session files could not be copied from Claude Code or Pi, so token totals may be behind. "
    "Details are in headroom.log."
)
NOT_FOUND = "statusline-last.json not found"
CANT_READ = "statusline-last.json can't be read"


def local(*args) -> datetime:
    """A local wall-clock time, so the expected text does not depend on the machine's time zone."""
    return datetime(*args).astimezone()


def slice_row(day, model="claude-opus-5-5", effort="xhigh", harness="claude-code", project="D--made-up",
              cwd="D:\\made\\up", total=10):
    """A made-up store.tokens_by_slice row."""
    return day, model, effort, harness, project, cwd, total


ANCHOR = local(2026, 12, 15, 13, 0)  # the current window is Dec 8 13:00 to Dec 15 13:00
SLICES = [
    slice_row(-8, total=1000),  # last day of the week before
    slice_row(-7, total=5),  # first day of the current week
    slice_row(-5, model="gpt-made-up", effort="unknown", harness="other-tool", total=1),
    slice_row(-1, total=7),  # last day of the current week
    slice_row(-1, effort="high", harness="pi", project="D--other", cwd=None, total=100),
    slice_row(0, total=999),  # after the current window
]

REFRESH = Refresh(
    refreshed_at=local(2026, 11, 13, 14, 35),
    totals=(1_200_000, 384_000, 2_200_000, 18_600_000, 22_384_000),
    by_slice=(ANCHOR, SLICES),
    by_project=[
        ("D--made-up", "D:\\made\\up", 1_000_000, 0, 0, 0, 1_000_000),
        ("D--other", None, 5, 0, 0, 0, 5),
    ],
    limits={"five_hour": None, "seven_day": None},
    limit_file_state="missing",
    format_problems=2,
)


def reading(resets_at: datetime, percent: float = 62.4) -> LimitReading:
    return LimitReading(updated_at=local(2026, 11, 13, 11, 58), used_percentage=percent, resets_at=resets_at)


class FormatTest(unittest.TestCase):
    def test_compact_numbers(self):
        cases = {
            0: "0",
            950: "950",
            1_000: "1K",
            384_000: "384K",
            999_499: "999K",
            999_500: "1.0M",  # never "1000K"
            1_234_567: "1.2M",
            22_384_000: "22.4M",
            999_949_999: "999.9M",
            999_950_000: "1.0B",  # never "1000.0M"
        }
        for count, text in cases.items():
            with self.subTest(count=count):
                self.assertEqual(compact(count), text)

    def test_stamp_is_local_24_hour_time(self):
        self.assertEqual(stamp(local(2026, 11, 13, 21, 5)), "Last Updated: 21:05 (2026-11-13)")
        self.assertEqual(stamp(local(2026, 11, 13, 9, 7).astimezone(UTC)), "Last Updated: 09:07 (2026-11-13)")

    def test_banner(self):
        lines = "1 session line failed the format check. File names are in headroom.log."
        self.assertEqual(banner_text(0, False), "")
        self.assertEqual(banner_text(1, False), lines)
        self.assertEqual(banner_text(0, True), FAILED)
        self.assertEqual(
            banner_text(12, True),
            f"12 session lines failed the format check. File names are in headroom.log.\n{FAILED}",
        )
        self.assertEqual(banner_text(0, False, 3), COPY_FAILED)  # PR #3 review 4

    def test_project_labels(self):
        self.assertEqual(project_label("D--made-up", "D:\\made\\up"), "D:\\made\\up")
        self.assertEqual(project_label("D--made-up", "D:\\made\\up", short=True), "up")
        self.assertEqual(project_label("D--made-up", None), "D--made-up")
        self.assertEqual(project_label("D--made-up", None, short=True), "D--made-up")


class LimitViewTest(unittest.TestCase):
    """limit_view returns (value, bar percent, note, status-file line, stamp) for one limit card."""

    def test_no_reading_yet(self):
        now = local(2026, 11, 13, 12, 0)
        self.assertEqual(limit_view("five_hour", None, "found", now), ("\u2014", 0, NO_LIMITS, "", ""))
        self.assertEqual(limit_view("five_hour", None, "missing", now)[2:4], (NO_LIMITS, NOT_FOUND))

    def test_five_hour_counts_down(self):
        resets = local(2026, 11, 13, 16, 55)
        view = limit_view("five_hour", reading(resets), "found", resets - timedelta(hours=2, minutes=14, seconds=30))
        self.assertEqual(view, ("62%", 62, "Resets in 2h 14m", "", "Last Updated: 11:58 (2026-11-13)"))

    def test_weekly_shows_day_and_time(self):
        resets = local(2026, 11, 16, 9, 0)  # a Monday
        view = limit_view("seven_day", reading(resets), "found", resets - timedelta(days=2))
        self.assertEqual(view[2], "Resets Mon 09:00")

    def test_limits_page_shows_time_date_and_wait(self):
        resets = local(2026, 11, 16, 16, 55)
        week = limit_view("seven_day", reading(resets), "found", resets - timedelta(days=3, hours=4, minutes=5), True)
        self.assertEqual(week[2], "Resets 16:55 (2026-11-16), in 3d 4h")
        five = limit_view("five_hour", reading(resets), "found", resets - timedelta(hours=2, minutes=14), True)
        self.assertEqual(five[2], "Resets 16:55 (2026-11-16), in 2h 14m")

    def test_passed_reset_keeps_the_last_reading(self):
        resets = local(2026, 11, 13, 16, 55)
        for now in (resets, resets + timedelta(hours=3)):
            with self.subTest(now=now):
                view = limit_view("five_hour", reading(resets), "found", now)
                self.assertEqual(view[:3], ("62%", 62, "Reset at 16:55, no reading since"))
                self.assertEqual(view[4], "Last Updated: 11:58 (2026-11-13)")

    def test_status_file_line(self):
        resets = local(2026, 11, 13, 16, 55)
        lines = {"found": "", "missing": NOT_FOUND, "refused": CANT_READ, "unreadable": CANT_READ}
        for state, line in lines.items():
            with self.subTest(state=state):
                view = limit_view("five_hour", reading(resets), state, resets - timedelta(hours=1))
                self.assertEqual(view[0], "62%")  # the last value stays
                self.assertEqual(view[3], line)


class WeekTest(unittest.TestCase):
    def test_title_and_day_labels_are_local_24_hour_times(self):
        self.assertEqual(week_title(local(2026, 12, 8, 13, 0)), "Dec 8 13:00 \u2013 Dec 15 13:00")
        self.assertEqual(week_title(local(2026, 12, 28, 9, 5).astimezone(UTC)), "Dec 28 09:05 \u2013 Jan 4 09:05")
        self.assertEqual(day_label(local(2026, 1, 9, 23, 59)), "Jan 9")

    def test_each_grouping_draws_one_line_per_group_with_a_point_per_day(self):
        # AID-023: only the shown week's groups, each with its total per day, largest week total first.
        lines = {
            "Model + effort": [
                ("claude-opus-5-5 \u00b7 high", [0, 0, 0, 0, 0, 0, 100]),
                ("claude-opus-5-5 \u00b7 xhigh", [5, 0, 0, 0, 0, 0, 7]),
                ("gpt-made-up \u00b7 unknown", [0, 0, 1, 0, 0, 0, 0]),
            ],
            "Harness": [
                ("Pi", [0, 0, 0, 0, 0, 0, 100]),
                ("Claude Code", [5, 0, 0, 0, 0, 0, 7]),
                ("other-tool", [0, 0, 1, 0, 0, 0, 0]),
            ],
            "Project": [("D--other", [0, 0, 0, 0, 0, 0, 100]), ("D:\\made\\up", [5, 0, 1, 0, 0, 0, 7])],
        }
        for group, expected in lines.items():
            with self.subTest(group=group):
                self.assertEqual(week_lines(SLICES, 0, group), expected)

    def test_rows_for_one_day_and_one_group_add_up_to_one_point(self):
        rows = [slice_row(-1, total=7), slice_row(-1, project="D--other", cwd=None, total=5)]  # two projects

        self.assertEqual(week_lines(rows, 0, "Model + effort"), [("claude-opus-5-5 · xhigh", [0] * 6 + [12])])

    def test_earlier_weeks_and_the_oldest_one(self):
        self.assertEqual(week_lines(SLICES, 1, "Harness"), [("Claude Code", [0, 0, 0, 0, 0, 0, 1000])])
        self.assertEqual(week_lines(SLICES, 2, "Harness"), [])
        self.assertEqual(oldest_week(SLICES), 1)
        self.assertEqual(oldest_week([slice_row(-15)]), 2)
        self.assertEqual(oldest_week([]), 0)
        # PR #15 review 1: a row of four zero counts is stored, but it holds no token.
        self.assertEqual(oldest_week([slice_row(-15, total=0), slice_row(-1)]), 0)
        self.assertEqual(oldest_week([slice_row(-15, total=0)]), 0)
        self.assertEqual(oldest_week([slice_row(-15, total=0), slice_row(-9)]), 1)

    def test_the_token_axis_reads_like_the_cards(self):
        cases = {0: (1, "%g"), 999: (1, "%g"), 1_000: (1_000, "%gK"), 2_500_000: (1_000_000, "%gM")}
        cases[3 * 10**9] = (10**9, "%gB")
        for top, unit in cases.items():
            with self.subTest(top=top):
                self.assertEqual(axis_unit(top), unit)


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class MainWindowTest(unittest.TestCase):
    def setUp(self):
        self.window = build_main_window()
        self.addCleanup(self.window.deleteLater)

    def texts(self) -> set[str]:
        return {label.text() for label in self.window.findChildren(QLabel) if label.text()}

    def test_starts_with_no_data(self):
        texts = self.texts()
        self.assertIn(NO_TOKENS, texts)
        self.assertIn(NO_LIMITS, texts)
        self.assertNotIn("22.4M", texts)  # no sample numbers left

    def test_the_window_and_its_limit_bars_are_named_for_headroom_and_its_style(self):
        self.assertEqual(self.window.windowTitle(), "Headroom")
        # The Home and Limits pages each show both limits; style.qss colors each bar by its limit's name.
        bars = sorted((bar.accessibleName(), bar.objectName()) for bar in self.window.findChildren(QProgressBar))
        five_hour, weekly = ("5-hour usage, percent used", "fiveHourBar"), ("Weekly usage, percent used", "weeklyBar")
        self.assertEqual(bars, [five_hour, five_hour, weekly, weekly])
        style = Path(window_module.__file__).with_name("style.qss").read_text(encoding="utf-8")
        for _, name in (five_hour, weekly):
            self.assertIn(f"QProgressBar#{name}::chunk", style)

    def tables(self) -> dict[str, QTableWidget]:
        return {table.accessibleName(): table for table in self.window.findChildren(QTableWidget)}

    def chart_parts(self) -> tuple[QChartView, QComboBox, QPushButton, QPushButton]:
        view = self.window.findChild(QChartView)
        group = next(box for box in self.window.findChildren(QComboBox) if box.accessibleName() == "Group by")
        buttons = {button.accessibleName(): button for button in self.window.findChildren(QPushButton)}
        return view, group, buttons["Previous week"], buttons["Next week"]

    def lines(self) -> list[tuple[str, list[float]]]:
        chart = self.window.findChild(QChartView).chart()
        return [(series.name(), [point.y() for point in series.points()]) for series in chart.series()]

    def test_the_tokens_tab_graphs_the_week_by_the_chosen_grouping(self):
        self.window.show_refresh(REFRESH)
        view, group, back, forward = self.chart_parts()

        self.assertIn("Dec 8 13:00 \u2013 Dec 15 13:00", self.texts())
        self.assertEqual(group.currentText(), "Model + effort")  # the default
        self.assertEqual(
            self.lines(),
            [
                ("claude-opus-5-5 \u00b7 high", [0, 0, 0, 0, 0, 0, 100]),
                ("claude-opus-5-5 \u00b7 xhigh", [5, 0, 0, 0, 0, 0, 7]),
                ("gpt-made-up \u00b7 unknown", [0, 0, 1, 0, 0, 0, 0]),
            ],
        )
        days = view.chart().axes(Qt.Orientation.Horizontal)[0].categories()
        self.assertEqual(days, ["Dec 8", "Dec 9", "Dec 10", "Dec 11", "Dec 12", "Dec 13", "Dec 14"])
        self.assertEqual(view.accessibleName(), "Tokens per day, Dec 8 13:00 \u2013 Dec 15 13:00, by Model + effort")
        self.assertFalse(view.isHidden())
        self.assertNotIn(NO_WEEK_TOKENS, self.texts())
        for control in (group, back, forward, view):  # reached with Tab, so they work from the keyboard
            self.assertTrue(control.focusPolicy() & Qt.FocusPolicy.TabFocus)

        group.setCurrentText("Harness")

        self.assertEqual([name for name, _ in self.lines()], ["Pi", "Claude Code", "other-tool"])
        self.assertEqual(view.accessibleName(), "Tokens per day, Dec 8 13:00 \u2013 Dec 15 13:00, by Harness")

    def test_line_colours_come_from_the_palette_then_repeat_dashed(self):
        rows = [slice_row(-1, model=f"m{n}", total=10 - n) for n in range(6)]
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, rows)))

        pens = [series.pen() for series in self.window.findChild(QChartView).chart().series()]
        colours = ["#7c8cff", "#ffb547", "#e8eaf0", "#8b93a7", "#7c8cff", "#ffb547"]
        self.assertEqual([pen.color().name() for pen in pens], colours)
        self.assertEqual([pen.style() for pen in pens], [Qt.PenStyle.SolidLine] * 4 + [Qt.PenStyle.DashLine] * 2)

    def test_back_and_forward_step_one_week_and_a_refresh_keeps_the_week(self):
        self.window.show_refresh(REFRESH)
        view, group, back, forward = self.chart_parts()
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (True, False))  # forward stops at the current week

        back.click()

        self.assertIn("Dec 1 13:00 \u2013 Dec 8 13:00", self.texts())
        # 1000 tokens, drawn on an axis in thousands.
        self.assertEqual(self.lines(), [("claude-opus-5-5 \u00b7 xhigh", [0, 0, 0, 0, 0, 0, 1])])
        self.assertEqual(view.chart().axes(Qt.Orientation.Vertical)[0].labelFormat(), "%gK")
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (False, True))  # back stops at the earliest token

        group.setCurrentText("Project")
        self.window.show_refresh(REFRESH)  # AID-024: a refresh keeps the week and the grouping

        self.assertEqual(self.lines(), [("D:\\made\\up", [0, 0, 0, 0, 0, 0, 1])])

        forward.click()

        self.assertIn("Dec 8 13:00 \u2013 Dec 15 13:00", self.texts())
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (True, False))

    def test_lines_rank_by_week_total_not_by_their_peak_day(self):
        peak = slice_row(-1, harness="pi", total=50)  # the highest day, but 50 in the week
        steady = [slice_row(-3, total=30), slice_row(-2, total=30)]  # 60 in the week
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, [peak, *steady])))
        self.window.findChild(QComboBox).setCurrentText("Harness")

        self.assertEqual(self.lines(), [("Claude Code", [0, 0, 0, 0, 30, 30, 0]), ("Pi", [0, 0, 0, 0, 0, 0, 50])])
        pens = [series.pen().color().name() for series in self.window.findChild(QChartView).chart().series()]
        self.assertEqual(pens, ["#7c8cff", "#ffb547"])  # the first colour goes to the larger week

    def test_a_refresh_with_the_next_weeks_anchor_redraws_the_chosen_week_and_grouping(self):
        # The weekly reset passed: the anchor moves a week on and the counts change. One week back is now Dec 8 to 15.
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, [slice_row(-8, total=4), slice_row(-1, total=5)])))
        view, group, back, forward = self.chart_parts()
        group.setCurrentText("Project")
        back.click()
        self.assertIn("Dec 1 13:00 \u2013 Dec 8 13:00", self.texts())

        rows = [slice_row(-14, project="D--other", cwd=None, total=3), slice_row(-8, total=6), slice_row(-1, total=100)]
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR + timedelta(days=7), rows)))

        self.assertIn("Dec 8 13:00 \u2013 Dec 15 13:00", self.texts())
        days = view.chart().axes(Qt.Orientation.Horizontal)[0].categories()
        self.assertEqual(days, ["Dec 8", "Dec 9", "Dec 10", "Dec 11", "Dec 12", "Dec 13", "Dec 14"])
        self.assertEqual(self.lines(), [("D:\\made\\up", [0, 0, 0, 0, 0, 0, 6]), ("D--other", [3, 0, 0, 0, 0, 0, 0])])
        self.assertEqual(group.currentText(), "Project")
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (False, True))  # still one week back

    def test_two_days_that_start_on_one_date_keep_a_label_each(self):
        # A clock change can start two 24-hour days on one date, and the axis drops a repeated label.
        real = window_module.day_label

        def ninth_reads_as_eighth(moment: datetime) -> str:
            return "Dec 8" if moment.astimezone().day == 9 else real(moment)

        with mock.patch.object(window_module, "day_label", ninth_reads_as_eighth):
            self.window.show_refresh(REFRESH)

        days = self.window.findChild(QChartView).chart().axes(Qt.Orientation.Horizontal)[0].categories()
        self.assertEqual(days, ["Dec 8", "Dec 8\u200b", "Dec 10", "Dec 11", "Dec 12", "Dec 13", "Dec 14"])

    def test_previous_week_stops_at_the_first_token_not_at_a_zero_count_row(self):
        # PR #15 review 1: a row of four zero counts sent Previous week into empty weeks before the first token.
        _, _, back, _ = self.chart_parts()
        cases = (
            ([slice_row(-15, total=0), slice_row(-1)], False),
            ([slice_row(-15, total=0)], False),
            ([slice_row(-15, total=0), slice_row(-9)], True),  # an older week with tokens
        )
        for rows, enabled in cases:
            with self.subTest(rows=rows):
                self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, rows)))
                self.assertEqual(back.isEnabled(), enabled)

    def test_before_any_refresh_the_week_ends_now_and_has_no_tokens(self):
        # The worker sends now as the anchor when there is no weekly reading (AID-022); before a refresh, so does this.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return local(2026, 12, 15, 9, 30)

        with mock.patch.object(window_module, "datetime", Clock):
            self.window.show_failure("OSError")

        view, _, back, forward = self.chart_parts()
        self.assertIn("Dec 8 09:30 \u2013 Dec 15 09:30", self.texts())
        self.assertIn(NO_WEEK_TOKENS, self.texts())
        self.assertTrue(view.isHidden())
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (False, False))

    def test_the_legend_shows_a_name_from_a_session_file_as_written(self):
        # PR #15 review 1: the legend reads its text as rich text, so markup in a model name was drawn, not shown.
        self.window.findChild(QTabWidget).setCurrentIndex(2)  # the Tokens tab, so the legend has room
        self.window.show()
        self.addCleanup(self.window.close)
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, [slice_row(-1, model="made-up <b>model</b>")])))
        APP.processEvents()

        view, group, _, _ = self.chart_parts()
        drawn = {item.toPlainText() for item in view.scene().items() if isinstance(item, QGraphicsTextItem)}
        self.assertIn("made-up <b>model</b> · xhigh", drawn)
        self.assertEqual(group.count(), 3)  # the grouping itself is untouched

    def test_a_week_with_no_tokens_says_so(self):
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, [slice_row(-30)])))

        view, _, back, _ = self.chart_parts()
        self.assertIn(NO_WEEK_TOKENS, self.texts())
        self.assertTrue(view.isHidden())
        self.assertEqual(self.lines(), [])
        self.assertTrue(back.isEnabled())  # an earlier week has tokens

    def test_the_tokens_tab_keeps_the_token_total_card(self):
        self.window.show_refresh(REFRESH)

        cards = [frame for frame in self.window.findChildren(QFrame) if frame.accessibleName() == "Token totals"]
        self.assertEqual(len(cards), 2)  # Home and Tokens
        for card in cards:
            self.assertEqual([label.text() for label in card.findChildren(QLabel, "bigValue")], ["22.4M"])

    def test_a_refresh_fills_every_page(self):
        self.window.show_refresh(REFRESH)
        texts = self.texts()
        # Input, output, cache read, and cache write, from store order (input, output, cache write, cache read).
        for text in ("22.4M", "1.2M", "384K", "18.6M", "2.2M", "Last Updated: 14:35 (2026-11-13)", "up", NOT_FOUND):
            self.assertIn(text, texts)
        self.assertNotIn(NO_TOKENS, texts)
        self.assertIn(banner_text(2, False), texts)

        tables = self.tables()
        self.assertEqual(list(tables), ["Projects"])  # the Tokens tab's day table is gone
        projects = tables["Projects"]
        self.assertEqual(projects.rowCount(), 2)
        self.assertEqual(projects.item(0, 0).text(), "D:\\made\\up")
        self.assertEqual(projects.item(0, 5).text(), "1,000,000")
        self.assertEqual(projects.item(1, 0).text(), "D--other")

        self.window.show_failure("OSError")
        self.assertIn(banner_text(2, True), self.texts())
        self.assertIn("22.4M", self.texts())  # the last data stays

    def test_a_long_project_name_does_not_widen_the_window(self):
        # PR #3 review: a valid 133-character folder name grew the window past 2,000 pixels. Measured on the card
        # that holds the name: offscreen, the window's own minimum is set by other pages and their fonts.
        card = next(frame for frame in self.window.findChildren(QFrame) if frame.accessibleName() == "Top projects")
        self.window.show()
        self.addCleanup(self.window.close)
        self.window.show_refresh(REFRESH)
        APP.processEvents()
        usual = card.minimumSizeHint().width()
        name = "D--" + "x" * 130
        self.window.show_refresh(REFRESH._replace(by_project=[(name, None, 1, 0, 0, 0, 1)]))
        APP.processEvents()

        self.assertEqual(card.minimumSizeHint().width(), usual)
        self.assertIn(name, {label.toolTip() for label in self.window.findChildren(QLabel)})

    def test_a_refresh_keeps_the_selected_project_selected(self):
        # PR #3 review: the selection followed the row number, so a reordering refresh moved it to another project.
        a, b = ("D--a", None, 5, 0, 0, 0, 5), ("D--b", None, 1, 0, 0, 0, 1)
        self.window.show_refresh(REFRESH._replace(by_project=[a, b]))
        projects = self.tables()["Projects"]
        projects.selectRow(0)

        self.window.show_refresh(REFRESH._replace(by_project=[("D--b", None, 9, 0, 0, 0, 9), a]))
        self.assertEqual({projects.item(item.row(), 0).text() for item in projects.selectedItems()}, {"D--a"})

        self.window.show_refresh(REFRESH._replace(by_project=[b]))  # gone: nothing is selected in its place
        self.assertEqual(projects.selectedItems(), [])

    def test_the_selection_follows_the_project_not_its_text_and_keeps_every_row(self):
        # PR #3 review 2: a project whose cwd was found lost its selection, and only the first selected row stayed.
        a, b = ("D--a", None, 5, 0, 0, 0, 5), ("D--b", None, 1, 0, 0, 0, 1)
        self.window.show_refresh(REFRESH._replace(by_project=[a, b]))
        projects = self.tables()["Projects"]
        projects.selectAll()

        self.window.show_refresh(REFRESH._replace(by_project=[("D--a", "D:\\a", 5, 0, 0, 0, 5), b]))  # cwd found

        rows = sorted(index.row() for index in projects.selectionModel().selectedRows())
        self.assertEqual([projects.item(row, 0).text() for row in rows], ["D:\\a", "D--b"])

    def test_the_current_cell_follows_its_project(self):
        # PR #3 review 3: the current cell kept its row number, so the arrow keys moved on from another project.
        a, b, c = (("D--" + name, None, 1, 0, 0, 0, 1) for name in "abc")
        self.window.show_refresh(REFRESH._replace(by_project=[a, b, c]))
        projects = self.tables()["Projects"]
        projects.setCurrentCell(0, 2)

        self.window.show_refresh(REFRESH._replace(by_project=[b, c, a]))
        self.assertEqual((projects.currentRow(), projects.currentColumn()), (2, 2))
        self.assertEqual([index.row() for index in projects.selectionModel().selectedRows()], [2])

        self.window.show_refresh(REFRESH._replace(by_project=[b, c]))  # gone: no other project takes its place
        self.assertEqual(projects.currentRow(), -1)

    def test_a_failed_refresh_still_moves_the_reset_text_on(self):
        # PR #3 review: after a failure the countdown froze until the next good refresh.
        resets = local(2026, 11, 13, 16, 55)
        limits = {"five_hour": reading(resets), "seven_day": None}

        class Clock(datetime):
            current = resets - timedelta(minutes=5)

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with mock.patch.object(window_module, "datetime", Clock):
            self.window.show_refresh(REFRESH._replace(limits=limits))
            self.assertIn("Resets in 0h 5m", self.texts())
            Clock.current = resets + timedelta(minutes=1)
            self.window.show_failure("OSError")

        texts = self.texts()
        self.assertIn("Reset at 16:55, no reading since", texts)
        self.assertIn("62%", texts)  # the reading and its stamp stay
        self.assertIn("Last Updated: 11:58 (2026-11-13)", texts)
        self.assertIn(banner_text(2, True), texts)

    def test_an_archive_failure_shows_new_limits_under_the_failure_banner(self):
        # PR #3 review 4: limits have their own file, so an archive failure still brings their new readings.
        limits = {"five_hour": reading(local(2026, 11, 13, 16, 55), 40), "seven_day": None}
        no_tokens_yet = REFRESH._replace(refreshed_at=None, by_project=[], limits=limits, archive_error="OSError")

        self.window.show_refresh(no_tokens_yet)

        texts = self.texts()
        self.assertIn("40%", texts)
        self.assertIn(NO_TOKENS, texts)
        self.assertNotIn("Last Updated: 14:35 (2026-11-13)", texts)  # no token time without a good token refresh
        self.assertIn(banner_text(2, True), texts)

    def test_an_incomplete_copy_is_shown_in_the_banner(self):
        # PR #3 review 4: the pages showed a fresh time with no sign that some files were not copied.
        self.window.show_refresh(REFRESH._replace(copy_failures=1))

        self.assertIn(banner_text(2, False, 1), self.texts())
        self.assertIn(COPY_FAILED, banner_text(2, False, 1))
