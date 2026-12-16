"""Page tests. Made-up readings and counts only, never real data."""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # no window on screen, and no display needed

from PySide6.QtCharts import QChartView
from PySide6.QtCore import QPoint, QRect, QSize, Qt, QThread, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsTextItem,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QTableWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from headroom import window as window_module
from headroom import worker as worker_module
from headroom.__main__ import stop_worker
from headroom.limits import LimitReading
from headroom.window import (
    NO_CODEX_LIMITS,
    NO_LIMITS,
    NO_MATCH,
    NO_TOKENS,
    NO_TRACKED,
    NO_WEEK_TOKENS,
    FiveHourAlerts,
    ask_close_choice,
    axis_unit,
    banner_text,
    build_main_window,
    compact,
    day_label,
    filter_label,
    fit_to_screen,
    frame_fit,
    limit_view,
    oldest_week,
    project_label,
    stamp,
    week_lines,
    week_title,
)
from headroom.worker import Refresh, RefreshWorker
from tests.test_limits import CODEX, status
from tests.test_sessions import assistant

APP = QApplication.instance() or QApplication([])

FAILED = "The last refresh failed. Trying again in a minute."
COPY_FAILED = (
    "Some session files could not be copied from Claude Code or Pi, so token totals may be behind. "
    "Details are in headroom.log."
)
READING = "Reading session files. Token numbers update when it finishes."
NOT_FOUND = "statusline-last.json not found"
CANT_READ = "statusline-last.json can't be read"
CODEX_NOT_FOUND = "codex-limit-last.json not found"
CODEX_CANT_READ = "codex-limit-last.json can't be read"


def local(*args) -> datetime:
    """A local wall-clock time, so the expected text does not depend on the machine's time zone."""
    return datetime(*args).astimezone()


def clock(at: datetime) -> type[datetime]:
    """A datetime to patch into the window module, whose now() is at until its current is set."""

    class Clock(datetime):
        current = at

        @classmethod
        def now(cls, tz=None):
            return cls.current

    return Clock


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


def day_row(day, model="claude-opus-5-5", effort="xhigh", harness="claude-code", project="D--made-up",
            cwd="D:\\made\\up", counts=(1, 2, 3, 4)):
    """A made-up store.tokens_by_day row, for a day in December 2026."""
    return date(2026, 12, day), model, effort, harness, project, cwd, *counts, sum(counts)


def project_row(name: str, total: int, day: int = 14):
    """A made-up day row for project D--<name>, whose cwd is unknown, with total input tokens."""
    return day_row(day, project=f"D--{name}", cwd=None, counts=(total, 0, 0, 0))


REFRESH = Refresh(
    refreshed_at=local(2026, 11, 13, 14, 35),
    totals=(1_200_000, 384_000, 2_200_000, 18_600_000, 22_384_000),
    by_slice=(ANCHOR, SLICES),
    by_day=[
        day_row(12, counts=(400_000, 0, 0, 0)),
        day_row(14, counts=(600_000, 0, 0, 0)),
        day_row(14, effort="high", harness="pi", project="D--other", cwd=None, counts=(5, 0, 0, 0)),
    ],
    by_project=[  # they add up to totals, as the store's do
        ("D--made-up", "D:\\made\\up", 1_199_995, 384_000, 2_200_000, 18_600_000, 22_383_995),
        ("D--other", None, 5, 0, 0, 0, 5),
    ],
    limits={"five_hour": None, "seven_day": None},
    limit_file_state="missing",
    codex_limits={"five_hour": None, "seven_day": None},
    codex_file_state="missing",
    format_problems=2,
)


# Every project key these tests use. Nothing is tracked at first (D-086), so most tests track them all.
TEST_PROJECTS = ["D--made-up", "D--other", "D--a", "D--b", "D--c", "D--zero"]


def cells(item: QTreeWidgetItem) -> tuple[str, ...]:
    return tuple(item.text(column) for column in range(item.columnCount()))


def children(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
    return [item.child(index) for index in range(item.childCount())]


def dialog_titled(window: QWidget, title: str) -> QDialog:
    """The window's own dialog with this title: Settings or Choose projects."""
    return next(dialog for dialog in window.findChildren(QDialog) if dialog.windowTitle() == title)


def reading(
    resets_at: datetime, percent: float = 62.4, updated_at: datetime = local(2026, 11, 13, 11, 58)
) -> LimitReading:
    return LimitReading(updated_at=updated_at, used_percentage=percent, resets_at=resets_at)


# A reading with its update stamp on one card in each row of Home, and no reading on the other.
ONE_READING_PER_ROW = REFRESH._replace(
    limits={"five_hour": reading(local(2026, 11, 13, 16, 55)), "seven_day": None},
    limit_file_state="found",
    codex_limits={"five_hour": None, "seven_day": reading(local(2026, 11, 16, 9, 0), 17, local(2026, 11, 13, 12, 7))},
    codex_file_state="unreadable",
)
ONE_READING_PER_ROW_NOW = local(2026, 11, 13, 14, 41)  # before either reset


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
        self.assertEqual(project_label("D--made-up", None), "D--made-up")

    def test_filter_labels_never_read_alike_or_as_the_wildcard(self):
        # PR #16 review 2: quoted CSV style when a value could read as All or as such a quoted value.
        cases = {
            "All": '"All"',
            '"All"': '"""All"""',
            '"x': '"""x"',
            'x"': 'x"',
            "all": "all",
            "claude-opus-5-5": "claude-opus-5-5",
        }
        for value, label in cases.items():
            with self.subTest(value=value):
                self.assertEqual(filter_label(value), label)


class LimitViewTest(unittest.TestCase):
    """limit_view returns (value, bar percent, note, limit-file line, stamp) for one agent's limit card."""

    def test_no_reading_yet(self):
        now = local(2026, 11, 13, 12, 0)
        self.assertEqual(limit_view("Claude", None, "found", now), ("—", 0, NO_LIMITS, "", ""))
        self.assertEqual(limit_view("Claude", None, "missing", now)[2:4], (NO_LIMITS, NOT_FOUND))
        self.assertEqual(limit_view("Codex", None, "found", now), ("—", 0, NO_CODEX_LIMITS, "", ""))
        self.assertEqual(limit_view("Codex", None, "missing", now)[2:4], (NO_CODEX_LIMITS, CODEX_NOT_FOUND))
        self.assertEqual(NO_CODEX_LIMITS, "No limit data yet — use a Codex model in Pi")

    def test_reset_text_shows_time_date_and_wait(self):
        resets = local(2026, 11, 16, 16, 55)
        five = limit_view("Claude", reading(resets), "found", resets - timedelta(hours=2, minutes=14, seconds=30))
        updated = "Last Updated: 11:58 (2026-11-13)"
        self.assertEqual(five, ("62%", 62, "Resets 16:55 (2026-11-16), in 2h 14m", "", updated))
        week = limit_view("Codex", reading(resets), "found", resets - timedelta(days=3, hours=4, minutes=5))
        self.assertEqual(week[2], "Resets 16:55 (2026-11-16), in 3d 4h")

    def test_passed_reset_keeps_the_last_reading(self):
        resets = local(2026, 11, 13, 16, 55)
        for agent in ("Claude", "Codex"):
            for now in (resets, resets + timedelta(hours=3)):
                with self.subTest(agent=agent, now=now):
                    view = limit_view(agent, reading(resets), "found", now)
                    self.assertEqual(view[:3], ("62%", 62, "Reset at 16:55, no reading since"))
                    self.assertEqual(view[4], "Last Updated: 11:58 (2026-11-13)")

    def test_limit_file_line(self):
        # D-031: "not found" only for a missing file, each agent naming its own file.
        resets = local(2026, 11, 13, 16, 55)
        lines = {"Claude": (NOT_FOUND, CANT_READ), "Codex": (CODEX_NOT_FOUND, CODEX_CANT_READ)}
        for agent, (not_found, cant_read) in lines.items():
            states = {"found": "", "missing": not_found, "refused": cant_read, "unreadable": cant_read}
            for state, line in states.items():
                with self.subTest(agent=agent, state=state):
                    view = limit_view(agent, reading(resets), state, resets - timedelta(hours=1))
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


# The fullest Home: readings in both rows, a file line and a stamp on every limit card (both limit files are
# missing), and a two-line banner.
FULLEST_HOME = REFRESH._replace(
    limits={"five_hour": reading(local(2026, 11, 13, 16, 55)), "seven_day": reading(local(2026, 11, 16, 9))},
    codex_limits={"five_hour": reading(local(2026, 11, 13, 16, 55)), "seven_day": reading(local(2026, 11, 16, 9))},
    copy_failures=1,
)


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class MainWindowTest(unittest.TestCase):
    def setUp(self):
        self.window = build_main_window()
        self.addCleanup(self.window.deleteLater)
        self.window.show_tracked_projects(TEST_PROJECTS)

    def texts(self) -> set[str]:
        return {label.text() for label in self.window.findChildren(QLabel) if label.text()}

    def card_texts(self, name: str) -> list[str]:
        """The shown texts of the card with this accessible name, top to bottom. A hidden label is not shown, whatever
        its text."""
        card = next(frame for frame in self.window.findChildren(QFrame, "card") if frame.accessibleName() == name)
        return [label.text() for label in card.findChildren(QLabel) if label.isVisibleTo(card) and label.text()]

    def test_starts_with_no_data(self):
        texts = self.texts()
        self.assertIn(NO_TOKENS, texts)
        self.assertIn(NO_LIMITS, texts)
        self.assertIn(NO_CODEX_LIMITS, texts)
        self.assertNotIn("22.4M", texts)  # no sample numbers left

    def test_the_tabs_are_home_tokens_and_projects(self):
        # D-066: Home shows both agents' limits, so there is no Limits tab.
        tabs = self.window.findChild(QTabWidget)
        self.assertEqual([tabs.tabText(index) for index in range(tabs.count())], ["Home", "Tokens", "Projects"])

    def styled_window(self, available_height: int):
        """A window built in the app style for a primary screen whose free area is this high, and wide enough."""
        APP.setStyleSheet(Path(window_module.__file__).with_name("style.qss").read_text(encoding="utf-8"))
        self.addCleanup(APP.setStyleSheet, "")
        with mock.patch.object(QGuiApplication, "primaryScreen") as screen:
            screen.return_value.availableGeometry.return_value = QRect(0, 0, 1920, available_height)
            window = build_main_window()
        self.addCleanup(window.deleteLater)
        window.show_tracked_projects(TEST_PROJECTS)  # so Tokens and Projects are at their fullest
        return window

    def home_on_screen(self, window):
        """Show the window offscreen and lay it out. Returns Home's scroll area."""
        window.show()
        self.addCleanup(window.close)
        APP.processEvents()
        return window.findChild(QTabWidget).widget(0)

    def test_the_whole_frame_fits_the_screens_free_area(self):
        # AID-050: the title bar and borders come on top of the window's size, so the frame itself is fitted.
        free = QRect(0, 0, 1280, 672)  # 1080p at 150%, less the taskbar
        cases = [
            # A frame 8 px wider and 39 px taller than the inside, put 26 px from the corner: shorter, and up.
            ((free, QRect(26, 26, 928, 711), QSize(920, 672)), (QPoint(26, 0), QSize(920, 633))),
            ((free, QRect(26, 0, 928, 672), QSize(920, 633)), (QPoint(26, 0), QSize(920, 633))),  # it fits: kept
            ((free, QRect(600, 9, 928, 400), QSize(920, 361)), (QPoint(352, 9), QSize(920, 361))),  # past the right
            # A taskbar at the top: the frame moves below it.
            ((QRect(0, 48, 1280, 672), QRect(0, 0, 928, 711), QSize(920, 672)), (QPoint(0, 48), QSize(920, 633))),
        ]
        for args, fitted in cases:
            with self.subTest(frame=args[1]):
                self.assertEqual(frame_fit(*args), fitted)

    def test_a_shown_window_is_fitted_into_its_screen(self):
        widget = QWidget()
        self.addCleanup(widget.deleteLater)
        free = widget.screen().availableGeometry()
        widget.setGeometry(free.right() - 100, free.bottom() - 100, 300, 300)  # partly off the screen
        widget.show()
        self.addCleanup(widget.close)
        APP.processEvents()
        self.assertFalse(free.contains(widget.frameGeometry()))

        fit_to_screen(widget)

        self.assertTrue(free.contains(widget.frameGeometry()), widget.frameGeometry())
        self.assertEqual(widget.size(), QSize(300, 300))

    def test_the_default_height_holds_every_page_in_the_app_style(self):
        # AID-055: the smallest height that holds every page with no scrolling, but not below the 640 from before
        # AID-045. Offscreen fonts are not Segoe UI and run wide, so only the height is compared. Home scrolls
        # (AID-045), so the window's own minimum does not hold Home's height: Home's content must fit instead.
        window = self.styled_window(1040)
        home = self.home_on_screen(window)

        self.assertEqual(window.height(), 640)
        self.assertGreaterEqual(home.viewport().height(), home.widget().minimumSizeHint().height())
        self.assertEqual(home.widget().height(), home.viewport().height())  # the page fills Home, as before
        tabs = window.findChild(QTabWidget)
        for index in (1, 2):  # Tokens and Projects do not scroll: the window's minimum holds them
            with self.subTest(page=tabs.tabText(index)):
                tabs.setCurrentIndex(index)
                APP.processEvents()
                self.assertGreaterEqual(tabs.widget(index).height(), tabs.widget(index).minimumSizeHint().height())

    def short_full_home(self, client_height: int = 680):
        """The fullest Home in a window no higher inside than client_height, 680 px unless given. The free area that
        bounds the window's size leaves out the title bar and borders, which offscreen windows barely have. Returns
        the window and Home's scroll area, on screen."""
        window = self.styled_window(client_height)
        window.show_refresh(FULLEST_HOME)
        return window, self.home_on_screen(window)

    def test_home_scrolls_in_a_short_window_so_its_bottom_cards_stay_in_reach(self):
        # PR #19 review 1 (AID-045): at 150% on a 1080p screen, the fixed 920x780 window cut off Home's token cards.
        # With only its limit cards (D-085), the fullest Home fits a 680 px client height, and a 560 px one scrolls.
        # These are client heights: test_a_short_work_area_holds_the_whole_frame_and_every_page fits the frame.
        for client, scrolls in ((680, False), (560, True)):
            with self.subTest(client_height=client):
                window, home = self.short_full_home(client)

                self.assertLessEqual(window.height(), client)
                self.assertEqual(home.verticalScrollBar().isVisible(), scrolls)
                self.assertIsInstance(home, QScrollArea)
                self.assertEqual(home.frameShape(), QFrame.Shape.NoFrame)
                # The page keeps the window's background: the scroll area paints none of its own.
                corner = home.viewport().mapTo(window, home.viewport().rect().topLeft())  # in the page's margin
                self.assertEqual(window.grab().toImage().pixelColor(corner.x() + 5, corner.y() + 5).name(), "#111318")
                home.verticalScrollBar().setValue(home.verticalScrollBar().maximum())
                for name in ("Codex 5-hour usage", "Codex weekly usage"):  # Home's bottom row
                    card = next(frame for frame in home.findChildren(QFrame, "card") if frame.accessibleName() == name)
                    bottom = card.mapTo(home.viewport(), card.rect().bottomLeft()).y()
                    self.assertLess(bottom, home.viewport().height(), name)

    def test_a_short_work_area_holds_the_whole_frame_and_every_page(self):
        # PR #25 review 1: as __main__.py does, show the window, then fit it, then the fullest refresh arrives. The
        # work area is 1080p at 150% less the taskbar. The frame is 8 px wider and 39 px taller than the inside, as in
        # test_the_whole_frame_fits_the_screens_free_area, and starts where move() puts it. The work area is wide,
        # since offscreen fonts run wide: only the height is fitted.
        free = QRect(0, 0, 1920, 672)
        window = self.styled_window(free.height())
        home = self.home_on_screen(window)
        tabs = window.findChild(QTabWidget)

        def frame() -> QRect:
            return QRect(window.pos(), window.size() + QSize(8, 39))

        with mock.patch.object(window, "screen") as screen, mock.patch.object(window, "frameGeometry", frame):
            screen.return_value.availableGeometry.return_value = free
            fit_to_screen(window)
            window.show_refresh(FULLEST_HOME)
            APP.processEvents()

            self.assertTrue(free.contains(window.frameGeometry()), window.frameGeometry())
            home.verticalScrollBar().setValue(home.verticalScrollBar().maximum())
            for name in ("Codex 5-hour usage", "Codex weekly usage"):  # Home's bottom row
                card = next(card for card in home.findChildren(QFrame, "card") if card.accessibleName() == name)
                self.assertLess(card.mapTo(home.viewport(), card.rect().bottomLeft()).y(), home.viewport().height())
            # A page lays out its new data only once shown, so Tokens can raise the window's minimum then.
            for index in (1, 2):  # Tokens and Projects do not scroll: they must fit
                with self.subTest(page=tabs.tabText(index)):
                    tabs.setCurrentIndex(index)
                    APP.processEvents()
                    page = tabs.widget(index)
                    self.assertGreaterEqual(page.height(), page.minimumSizeHint().height())
            APP.processEvents()
            self.assertTrue(free.contains(window.frameGeometry()), window.frameGeometry())

    def test_home_never_scrolls_sideways_and_its_cards_still_set_the_minimum_width(self):
        # AID-050: as before AID-045, Home's cards set the window's minimum width, with room for the scroll bar.
        window, home = self.short_full_home(560)  # a client height short enough to scroll
        page = home.widget()

        def narrowest() -> int:
            """Home's inside width once the window is as narrow as it goes."""
            APP.processEvents()
            window.resize(1, window.height())
            APP.processEvents()
            return home.viewport().width()

        self.assertEqual(home.horizontalScrollBarPolicy(), Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.assertGreaterEqual(narrowest(), page.minimumSizeHint().width())
        self.assertTrue(home.verticalScrollBar().isVisible())
        window.show_refresh(REFRESH)  # no readings: the no-data texts run wider than the readings
        self.assertGreaterEqual(narrowest(), page.minimumSizeHint().width())

    def test_tab_reaches_home_whose_keys_scroll_it_and_a_click_clears_the_focus(self):
        # AID-050: like the graph and the table, Home is a Tab stop after the tab bar, with the same focus border.
        window, home = self.short_full_home(560)  # a client height short enough to scroll
        window.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(window))
        edge = home.mapTo(window, QPoint(0, home.height() // 2))  # on Home's left border

        def border() -> str:
            return window.grab().toImage().pixelColor(edge).name()

        self.assertEqual(border(), "#111318")  # no outline until Tab is pressed
        for focused in (window.findChild(QTabWidget).tabBar(), home):
            QTest.keyClick(APP.focusWidget(), Qt.Key.Key_Tab)
            self.assertIs(APP.focusWidget(), focused)
        self.assertEqual(home.accessibleName(), "Home")
        self.assertEqual(border(), "#7c8cff")
        bar = home.verticalScrollBar()
        for key, way in ((Qt.Key.Key_Down, 1), (Qt.Key.Key_PageDown, 1), (Qt.Key.Key_Up, -1), (Qt.Key.Key_PageUp, -1)):
            with self.subTest(key=key):
                before = bar.value()
                QTest.keyClick(home, key)
                self.assertEqual((bar.value() > before) - (bar.value() < before), way)

        QTest.mouseClick(home.findChild(QLabel, "bigValue"), Qt.MouseButton.LeftButton)
        self.assertIs(APP.focusWidget(), window)
        self.assertEqual(border(), "#111318")

    def test_home_has_only_a_claude_and_a_codex_row_of_limit_cards(self):
        # D-085: the token totals are on the Tokens page and every project is on the Projects page.
        home = self.window.findChild(QTabWidget).widget(0).widget()  # the page inside Home's scroll area
        grid = home.layout()

        def row_and_column(widget) -> tuple[int, int]:
            return grid.getItemPosition(grid.indexOf(widget))[:2]

        headings = {label.text(): row_and_column(label) for label in home.findChildren(QLabel)
                    if label.text() in ("Claude", "Codex")}
        cards = {card.accessibleName(): row_and_column(card) for card in home.findChildren(QFrame, "card")}
        self.assertEqual(headings, {"Claude": (0, 0), "Codex": (2, 0)})
        self.assertEqual(
            cards,
            {
                "Claude 5-hour usage": (1, 0),
                "Claude weekly usage": (1, 1),
                "Codex 5-hour usage": (3, 0),
                "Codex weekly usage": (3, 1),
            },
        )
        self.assertEqual(grid.count(), 6)  # the two headings and the four cards, nothing else

    def test_cards_in_a_home_row_share_its_height_and_none_stretches_into_the_spare_height(self):
        """AID-055, AID-058: a row is as tall as its tallest card's size hint and both its cards take that height, so
        the 5-hour and weekly cards line up. The spare page height stays below the rows."""
        window = self.styled_window(1040)
        home = self.home_on_screen(window)
        with mock.patch.object(window_module, "datetime", clock(ONE_READING_PER_ROW_NOW)):
            window.show_refresh(ONE_READING_PER_ROW)
        APP.processEvents()
        page = home.widget()
        grid = page.layout()
        cards = page.findChildren(QFrame, "card")

        for row in (1, 3):
            with self.subTest(row=row):
                in_row = [card for card in cards if grid.getItemPosition(grid.indexOf(card))[0] == row]
                hints = [card.sizeHint().height() for card in in_row]
                self.assertEqual(len(set(hints)), 2)  # the card with a reading is the taller one
                self.assertEqual([card.height() for card in in_row], [max(hints)] * 2)
        lowest = max(card.geometry().bottom() for card in cards)
        self.assertGreater(page.height() - 1 - lowest, page.layout().contentsMargins().bottom())

    def test_each_limit_card_shows_its_own_agents_reading(self):
        with mock.patch.object(window_module, "datetime", clock(ONE_READING_PER_ROW_NOW)):
            self.window.show_refresh(ONE_READING_PER_ROW)

        cards = {
            "Claude 5-hour usage": [
                "5-hour usage", "62%", "Resets 16:55 (2026-11-13), in 2h 14m", "Last Updated: 11:58 (2026-11-13)"
            ],
            "Claude weekly usage": ["Weekly usage", "—", NO_LIMITS],
            "Codex 5-hour usage": ["5-hour usage", "—", NO_CODEX_LIMITS, CODEX_CANT_READ],
            "Codex weekly usage": [
                "Weekly usage", "17%", "Resets 09:00 (2026-11-16), in 2d 18h", CODEX_CANT_READ,
                "Last Updated: 12:07 (2026-11-13)",
            ],
        }
        for name, texts in cards.items():
            with self.subTest(card=name):
                self.assertEqual(self.card_texts(name), texts)
        bars = {bar.accessibleName(): bar.value() for bar in self.window.findChildren(QProgressBar)}
        self.assertEqual(
            bars,
            {
                "Claude 5-hour usage, percent used": 62,
                "Claude weekly usage, percent used": 0,
                "Codex 5-hour usage, percent used": 0,
                "Codex weekly usage, percent used": 17,
            },
        )

        self.window.show_refresh(REFRESH)  # both limit files missing

        self.assertEqual(self.card_texts("Claude weekly usage")[-1], NOT_FOUND)
        self.assertEqual(self.card_texts("Codex weekly usage")[-1], CODEX_NOT_FOUND)

    def test_the_window_and_its_limit_bars_are_named_for_headroom_and_its_style(self):
        self.assertEqual(self.window.windowTitle(), "Headroom")
        # Home shows both limits for each agent; style.qss colors each bar by its limit's name.
        bars = sorted((bar.accessibleName(), bar.objectName()) for bar in self.window.findChildren(QProgressBar))
        self.assertEqual(
            bars,
            [
                ("Claude 5-hour usage, percent used", "fiveHourBar"),
                ("Claude weekly usage, percent used", "weeklyBar"),
                ("Codex 5-hour usage, percent used", "fiveHourBar"),
                ("Codex weekly usage, percent used", "weeklyBar"),
            ],
        )
        style = Path(window_module.__file__).with_name("style.qss").read_text(encoding="utf-8")
        for name in ("fiveHourBar", "weeklyBar"):
            self.assertIn(f"QProgressBar#{name}::chunk", style)

    def tree(self) -> QTreeWidget:
        """The Projects page's table, not Choose projects' list."""
        return next(tree for tree in self.window.findChildren(QTreeWidget) if tree.accessibleName() == "Projects")

    def filters(self) -> list[QComboBox]:
        boxes = {box.accessibleName(): box for box in self.window.findChildren(QComboBox)}
        return [boxes["Model"], boxes["Effort"], boxes["Harness"]]

    def shown(self) -> list[tuple[str, str, list[tuple[str, str]]]]:
        """Each project row's label and total, with its day rows' dates and totals."""
        tree = self.tree()
        projects = [tree.topLevelItem(index) for index in range(tree.topLevelItemCount())]
        return [(p.text(0), p.text(5), [(day.text(0), day.text(5)) for day in children(p)]) for p in projects]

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
        self.chart_parts()[1].setCurrentText("Harness")  # Group by; the Projects tab has combo boxes too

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
        self.window.findChild(QTabWidget).setCurrentIndex(1)  # the Tokens tab, so the legend has room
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
        self.assertEqual(len(cards), 1)  # D-085: on the Tokens page only, not on Home
        self.assertTrue(self.window.findChild(QTabWidget).widget(1).isAncestorOf(cards[0]))
        self.assertEqual([label.text() for label in cards[0].findChildren(QLabel, "bigValue")], ["22.4M"])

    def test_a_refresh_fills_every_page(self):
        self.window.show_refresh(REFRESH)
        texts = self.texts()
        # Input, output, cache read, and cache write, from store order (input, output, cache write, cache read).
        for text in ("22.4M", "1.2M", "384K", "18.6M", "2.2M", "Last Updated: 14:35 (2026-11-13)", NOT_FOUND):
            self.assertIn(text, texts)
        self.assertNotIn(NO_TOKENS, texts)
        self.assertIn(banner_text(2, False), texts)

        self.assertEqual(self.window.findChildren(QTableWidget), [])  # the Projects tab is a tree now (AID-029)
        self.assertEqual(self.tree().accessibleName(), "Projects")
        self.assertEqual(
            self.shown(),
            [
                ("D:\\made\\up", "1,000,000", [("2026-12-14", "600,000"), ("2026-12-12", "400,000")]),
                ("D--other", "5", [("2026-12-14", "5")]),
            ],
        )

        self.window.show_failure("OSError")
        self.assertIn(banner_text(2, True), self.texts())
        self.assertIn("22.4M", self.texts())  # the last data stays

    def test_a_project_opens_into_its_days_newest_first_and_they_add_up_to_it(self):
        rows = [
            day_row(13),
            day_row(15, counts=(1000, 0, 0, 0)),
            day_row(15, model="gpt-made-up", effort="unknown", harness="pi", counts=(0, 0, 0, 1)),  # same day: one row
            day_row(14, project="D--other", cwd=None),
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))

        project = self.tree().topLevelItem(0)
        self.assertFalse(project.isExpanded())
        self.assertEqual(cells(project), ("D:\\made\\up", "1,001", "2", "3", "5", "1,011"))
        days = [cells(day) for day in children(project)]
        self.assertEqual(
            days, [("2026-12-15", "1,000", "0", "0", "1", "1,001"), ("2026-12-13", "1", "2", "3", "4", "10")]
        )
        for column in range(1, 6):
            number = lambda text: int(text.replace(",", ""))
            self.assertEqual(sum(number(day[column]) for day in days), number(project.text(column)))

    def test_a_click_enter_and_the_arrow_keys_open_and_close_a_project(self):
        self.window.show()
        self.addCleanup(self.window.close)
        tabs = self.window.findChild(QTabWidget)
        tabs.setCurrentIndex(tabs.count() - 1)
        self.window.show_refresh(REFRESH)
        APP.processEvents()
        tree = self.tree()
        project = tree.topLevelItem(0)
        middle = tree.visualItemRect(project).center()

        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        self.assertTrue(project.isExpanded())
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        self.assertFalse(project.isExpanded())
        # A double click, as Windows sends one: it opens the project, rather than opening and closing it.
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        QTest.mouseDClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        QTest.mouseRelease(tree.viewport(), Qt.MouseButton.LeftButton, pos=middle)
        self.assertTrue(project.isExpanded())

        tree.setCurrentItem(project)
        for key, expanded in ((Qt.Key.Key_Left, False), (Qt.Key.Key_Right, True), (Qt.Key.Key_Return, False),
                              (Qt.Key.Key_Enter, True)):  # Enter is the keypad's
            with self.subTest(key=key):
                QTest.keyClick(tree, key)
                self.assertEqual(project.isExpanded(), expanded)
        tree.setCurrentItem(project.child(0))
        QTest.keyClick(tree, Qt.Key.Key_Return)  # a day row has nothing to open
        self.assertTrue(project.isExpanded())

    def test_the_keyboard_reaches_the_filters_then_the_tree_and_moves_through_both(self):
        # PR #16 review 1: keys alone, in the order README's Keyboard section gives, as on a real window.
        rows = [
            day_row(14, counts=(1, 0, 0, 0)),
            day_row(15, effort="high", counts=(10, 0, 0, 0)),
            day_row(15, model="gpt-made-up", effort="unknown", harness="pi", counts=(100, 0, 0, 0)),
            day_row(15, harness="pi", project="D--other", cwd=None, counts=(1000, 0, 0, 0)),
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))
        self.window.show()
        self.addCleanup(self.window.close)
        self.window.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.window))
        tabs = self.window.findChild(QTabWidget)
        model, effort, harness = self.filters()
        tree = self.tree()

        def press(key: Qt.Key):
            """Press a key where the focus is, and return where the focus is then."""
            QTest.keyClick(APP.focusWidget(), key)
            return APP.focusWidget()

        self.assertIs(press(Qt.Key.Key_Tab), tabs.tabBar())
        for _ in range(2):  # Home, Tokens, Projects
            press(Qt.Key.Key_Right)
        self.assertEqual(tabs.tabText(tabs.currentIndex()), "Projects")
        self.assertIs(press(Qt.Key.Key_Tab), model)
        self.assertEqual(
            self.shown(),
            [
                ("D--other", "1,000", [("2026-12-15", "1,000")]),
                ("D:\\made\\up", "111", [("2026-12-15", "110"), ("2026-12-14", "1")]),
            ],
        )

        self.assertIs(press(Qt.Key.Key_Down), model)
        self.assertEqual(model.currentText(), "claude-opus-5-5")
        self.assertEqual(
            self.shown(),
            [
                ("D--other", "1,000", [("2026-12-15", "1,000")]),
                ("D:\\made\\up", "11", [("2026-12-15", "10"), ("2026-12-14", "1")]),
            ],
        )

        self.assertIs(press(Qt.Key.Key_Tab), effort)
        self.assertIs(press(Qt.Key.Key_Tab), harness)
        self.assertEqual(press(Qt.Key.Key_Tab).accessibleName(), "Choose projects")  # issue #28
        self.assertIs(press(Qt.Key.Key_Tab), tree)
        project = tree.topLevelItem(1)  # D:\made\up
        for key in (Qt.Key.Key_Down, Qt.Key.Key_Right, Qt.Key.Key_Down, Qt.Key.Key_Down):
            press(key)  # to the second project, open it, then to its second day
        self.assertTrue(project.isExpanded())
        day = tree.currentItem()
        self.assertEqual((day.parent().text(0), day.text(0)), ("D:\\made\\up", "2026-12-14"))
        press(Qt.Key.Key_Left)
        self.assertEqual(tree.currentItem().text(0), "D:\\made\\up")

    def test_the_filters_start_at_all_and_are_reached_with_tab(self):
        for box in self.filters():  # found by their accessible names
            self.assertEqual(box.currentText(), "All")
            self.assertEqual(box.focusPolicy(), Qt.FocusPolicy.TabFocus)

    def test_each_filter_and_two_together_narrow_every_row(self):
        rows = [
            day_row(14, counts=(1, 0, 0, 0)),
            day_row(15, effort="high", counts=(10, 0, 0, 0)),
            day_row(15, model="gpt-made-up", effort="unknown", harness="pi", counts=(100, 0, 0, 0)),
            day_row(15, harness="pi", project="D--other", cwd=None, counts=(1000, 0, 0, 0)),
            day_row(13, project="D--other", cwd=None, counts=(5, 0, 0, 0)),
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))

        options = [[box.itemText(index) for index in range(box.count())] for box in self.filters()]
        self.assertEqual(
            options,
            [
                ["All", "claude-opus-5-5", "gpt-made-up"],
                ["All", "high", "unknown", "xhigh"],
                ["All", "Claude Code", "Pi"],
            ],
        )
        everything = [
            ("D--other", "1,005", [("2026-12-15", "1,000"), ("2026-12-13", "5")]),
            ("D:\\made\\up", "111", [("2026-12-15", "110"), ("2026-12-14", "1")]),
        ]
        self.assertEqual(self.shown(), everything)
        cases = [
            (("gpt-made-up", "All", "All"), [("D:\\made\\up", "100", [("2026-12-15", "100")])]),
            (("All", "xhigh", "All"), [everything[0], ("D:\\made\\up", "1", [("2026-12-14", "1")])]),
            # Sorted by the filtered totals, so D--other drops below.
            (("All", "All", "Claude Code"), [
                ("D:\\made\\up", "11", [("2026-12-15", "10"), ("2026-12-14", "1")]),
                ("D--other", "5", [("2026-12-13", "5")]),
            ]),
            (("All", "xhigh", "Pi"), [("D--other", "1,000", [("2026-12-15", "1,000")])]),
            (("claude-opus-5-5", "high", "All"), [("D:\\made\\up", "10", [("2026-12-15", "10")])]),
            (("All", "All", "All"), everything),
        ]
        for chosen, expected in cases:
            with self.subTest(chosen=chosen):
                for box, text in zip(self.filters(), chosen):
                    box.setCurrentText(text)
                self.assertEqual(self.shown(), expected)

    def test_projects_with_equal_totals_sort_by_folder_name(self):
        # PR #16 review 1: as store.tokens_by_project, by folder name and not by the label. D--b's cwd is known, so
        # its label "D:\b" sorts after "D--c"; each arrives after D--c, so the arrival order would not do either.
        later, earlier = {"project": "D--c", "cwd": None}, {"project": "D--b", "cwd": "D:\\b"}
        totals = lambda: [(label, total) for label, total, _ in self.shown()]
        self.window.show_refresh(REFRESH._replace(by_day=[day_row(15, **later), day_row(15, **earlier)]))
        self.assertEqual(totals(), [("D:\\b", "10"), ("D--c", "10")])

        rows = [
            day_row(15, **later),
            day_row(15, harness="pi", counts=(100, 0, 0, 0), **later),
            day_row(15, **earlier),
            day_row(15, harness="pi", counts=(50, 0, 0, 0), **earlier),
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))
        self.assertEqual(totals(), [("D--c", "110"), ("D:\\b", "60")])
        self.filters()[2].setCurrentText("Claude Code")  # equal once Pi's tokens are left out
        self.assertEqual(totals(), [("D:\\b", "10"), ("D--c", "10")])

    def test_filters_that_match_nothing_say_so(self):
        self.window.show_refresh(REFRESH)
        _, effort, harness = self.filters()

        effort.setCurrentText("high")  # only D--other, which is Pi's
        harness.setCurrentText("Claude Code")

        self.assertEqual(NO_MATCH, "No tokens match these filters")
        self.assertIn(NO_MATCH, self.texts())
        self.assertTrue(self.tree().isHidden())
        harness.setCurrentText("All")
        self.assertNotIn(NO_MATCH, self.texts())
        self.assertFalse(self.tree().isHidden())

    def test_rows_without_tokens_are_left_out_of_the_rows_and_the_filter_lists(self):
        # AID-031: the store keeps rows whose four counts are all zero, but they hold no tokens.
        rows = [
            day_row(15, counts=(5, 0, 0, 0)),
            day_row(14, counts=(0, 0, 0, 0)),  # a day with zero counts only
            day_row(15, model="zero-model", counts=(0, 0, 0, 0)),  # a model seen only without tokens
            day_row(13, project="D--zero", cwd=None, counts=(0, 0, 0, 0)),  # a project without tokens
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))

        self.assertEqual(self.shown(), [("D:\\made\\up", "5", [("2026-12-15", "5")])])
        model = self.filters()[0]
        self.assertEqual([model.itemText(index) for index in range(model.count())], ["All", "claude-opus-5-5"])

    def test_a_filter_that_matches_only_rows_without_tokens_says_so(self):
        rows = [
            day_row(15, counts=(5, 0, 0, 0)),
            day_row(15, effort="high", harness="pi", project="D--other", cwd=None, counts=(7, 0, 0, 0)),
            day_row(14, effort="high", counts=(0, 0, 0, 0)),  # high effort in Claude Code, without tokens
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))
        _, effort, harness = self.filters()

        effort.setCurrentText("high")
        harness.setCurrentText("Claude Code")

        self.assertIn(NO_MATCH, self.texts())
        self.assertTrue(self.tree().isHidden())

    def test_history_with_only_rows_without_tokens_says_there_is_no_token_data(self):
        self.window.show_refresh(REFRESH._replace(by_day=[day_row(15, counts=(0, 0, 0, 0))]))

        texts = self.texts()  # the Tokens card still has data, from by_project
        self.assertIn(NO_TOKENS, texts)
        self.assertNotIn(NO_MATCH, texts)
        self.assertTrue(self.tree().isHidden())
        self.assertEqual([box.count() for box in self.filters()], [1, 1, 1])  # All only

    def test_a_model_named_all_reads_apart_from_the_wildcard(self):
        # PR #16 reviews 1 and 2: a session's model can be any text, so a model named All, or "All" with the quote
        # marks, must read apart from the wildcard and from each other.
        rows = [
            day_row(15, model="All", counts=(3, 0, 0, 0)),
            day_row(15, model='"All"', counts=(7, 0, 0, 0)),
            day_row(15, counts=(20, 0, 0, 0)),
        ]
        self.window.show_refresh(REFRESH._replace(by_day=rows))
        model = self.filters()[0]
        self.assertEqual(
            [model.itemText(index) for index in range(model.count())],
            ["All", '"""All"""', '"All"', "claude-opus-5-5"],
        )

        for value, caption, total in (("All", '"All"', "3"), ('"All"', '"""All"""', "7"), (None, "All", "30")):
            with self.subTest(value=value):
                model.setCurrentIndex(0 if value is None else model.findData(value))
                self.assertEqual(model.currentText(), caption)
                self.assertEqual(self.shown(), [("D:\\made\\up", total, [("2026-12-15", total)])])

        for value, caption in (("All", '"All"'), ('"All"', '"""All"""')):
            with self.subTest(kept=value):
                model.setCurrentIndex(model.findData(value))
                self.window.show_refresh(REFRESH._replace(by_day=rows))  # still there: kept
                self.assertEqual((model.currentText(), model.currentData()), (caption, value))
        self.window.show_refresh(REFRESH._replace(by_day=rows[2:]))  # gone: back to the wildcard
        self.assertEqual((model.currentText(), model.currentData()), ("All", None))
        self.assertEqual(self.shown(), [("D:\\made\\up", "20", [("2026-12-15", "20")])])

    def test_a_chosen_value_gone_after_a_refresh_goes_back_to_all(self):
        self.window.show_refresh(REFRESH)
        _, effort, harness = self.filters()
        effort.setCurrentText("high")
        harness.setCurrentText("Pi")

        rows = [day_row(15), day_row(15, harness="pi", project="D--other", cwd=None)]  # no high effort now
        self.window.show_refresh(REFRESH._replace(by_day=rows))

        self.assertEqual((effort.currentText(), harness.currentText()), ("All", "Pi"))
        self.assertEqual(self.shown(), [("D--other", "10", [("2026-12-15", "10")])])

    def test_an_open_project_and_the_current_day_stay_across_a_refresh_and_a_filter(self):
        self.window.show_refresh(REFRESH._replace(by_day=[project_row("a", 10), project_row("b", 1)]))
        tree = self.tree()
        tree.topLevelItem(0).setExpanded(True)
        tree.setCurrentItem(tree.topLevelItem(0).child(0), 3)

        # D--b moves to the top, and D--a gains a newer day above the current one.
        rows = [project_row("a", 10), project_row("a", 10, day=15), project_row("b", 100)]
        self.window.show_refresh(REFRESH._replace(by_day=rows))

        b, a = (tree.topLevelItem(index) for index in range(2))
        self.assertEqual((a.text(0), a.isExpanded(), b.isExpanded()), ("D--a", True, False))
        current = tree.currentItem()
        self.assertEqual((current.parent().text(0), current.text(0), tree.currentColumn()), ("D--a", "2026-12-14", 3))

        self.filters()[2].setCurrentText("Claude Code")  # a filter change redraws the rows too

        self.assertTrue(tree.topLevelItem(1).isExpanded())
        current = tree.currentItem()
        self.assertEqual((current.parent().text(0), current.text(0)), ("D--a", "2026-12-14"))

    def test_a_refresh_keeps_the_selected_project_selected(self):
        # PR #3 review: the selection followed the row number, so a reordering refresh moved it to another project.
        self.window.show_refresh(REFRESH._replace(by_day=[project_row("a", 5), project_row("b", 1)]))
        tree = self.tree()
        tree.topLevelItem(0).setSelected(True)

        self.window.show_refresh(REFRESH._replace(by_day=[project_row("a", 5), project_row("b", 9)]))
        self.assertEqual([item.text(0) for item in tree.selectedItems()], ["D--a"])

        self.window.show_refresh(REFRESH._replace(by_day=[project_row("b", 1)]))  # gone: nothing is selected instead
        self.assertEqual(tree.selectedItems(), [])

    def test_the_selection_follows_the_project_not_its_text_and_keeps_every_row(self):
        # PR #3 review 2: a project whose cwd was found lost its selection, and only the first selected row stayed.
        self.window.show_refresh(REFRESH._replace(by_day=[project_row("a", 5), project_row("b", 1)]))
        tree = self.tree()
        tree.selectAll()

        found = day_row(14, project="D--a", cwd="D:\\a", counts=(5, 0, 0, 0))  # its cwd is found
        self.window.show_refresh(REFRESH._replace(by_day=[found, project_row("b", 1)]))

        self.assertEqual({item.text(0) for item in tree.selectedItems()}, {"D:\\a", "D--b"})

    def test_the_current_row_follows_its_project(self):
        # PR #3 review 3: the current cell kept its row number, so the arrow keys moved on from another project.
        abc = lambda *totals: [project_row(name, total) for name, total in zip("abc", totals)]
        self.window.show_refresh(REFRESH._replace(by_day=abc(3, 2, 1)))
        tree = self.tree()
        tree.setCurrentItem(tree.topLevelItem(0), 2)

        self.window.show_refresh(REFRESH._replace(by_day=abc(1, 3, 2)))
        self.assertEqual((tree.indexOfTopLevelItem(tree.currentItem()), tree.currentColumn()), (2, 2))
        self.assertEqual([item.text(0) for item in tree.selectedItems()], ["D--a"])

        self.window.show_refresh(REFRESH._replace(by_day=[project_row("b", 3), project_row("c", 2)]))  # gone
        self.assertIsNone(tree.currentItem())

    def test_a_failed_refresh_still_moves_the_reset_text_on(self):
        # PR #3 review: after a failure the countdown froze until the next good refresh.
        resets = local(2026, 11, 13, 16, 55)
        limits = {"five_hour": reading(resets), "seven_day": None}
        codex_limits = {"five_hour": reading(resets, 30, local(2026, 11, 13, 12, 7)), "seven_day": None}
        cards = {"Claude 5-hour usage": ("62%", "11:58"), "Codex 5-hour usage": ("30%", "12:07")}
        now = clock(resets - timedelta(minutes=5))

        with mock.patch.object(window_module, "datetime", now):
            self.window.show_refresh(REFRESH._replace(limits=limits, codex_limits=codex_limits))
            for name in cards:
                self.assertIn("Resets 16:55 (2026-11-13), in 0h 5m", self.card_texts(name))
            now.current = resets + timedelta(minutes=1)
            self.window.show_failure("OSError")

        for name, (percent, updated) in cards.items():
            with self.subTest(card=name):
                texts = self.card_texts(name)
                self.assertIn("Reset at 16:55, no reading since", texts)
                self.assertIn(percent, texts)  # each agent's reading and its stamp stay
                self.assertIn(f"Last Updated: {updated} (2026-11-13)", texts)
        self.assertIn(banner_text(2, True), self.texts())

    def test_an_archive_failure_shows_new_limits_under_the_failure_banner(self):
        # PR #3 review 4: limits have their own file, so an archive failure still brings their new readings.
        limits = {"five_hour": reading(local(2026, 11, 13, 16, 55), 40), "seven_day": None}
        no_tokens_yet = REFRESH._replace(
            refreshed_at=None, by_day=[], by_project=[], limits=limits, archive_error="OSError"
        )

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

    def test_a_failed_refresh_keeps_the_copy_warning_of_the_last_good_one(self):
        # PR #19 review 1: the failure banner dropped the copy line while the old totals stayed on screen.
        banner = self.window.findChild(QLabel, "banner")
        self.window.show_refresh(REFRESH._replace(copy_failures=1))
        self.window.show_failure("OSError")
        self.assertEqual(banner.text(), banner_text(2, True, 1))

        self.window.show_refresh(REFRESH._replace(format_problems=0))  # a clean refresh clears it
        self.assertEqual(banner.text(), "")
        self.assertFalse(banner.isVisibleTo(self.window))

    def test_a_long_refresh_says_so_until_it_ends_and_its_limit_readings_show_at_once(self):
        # Issue #24 (AID-062): a first start showed nothing for minutes, with no sign that a refresh was running.
        banner = self.window.findChild(QLabel, "banner")
        self.window.show_refresh(REFRESH._replace(copy_failures=1))
        limits = {"five_hour": reading(local(2026, 11, 13, 16, 55), 40), "seven_day": None}
        early = REFRESH._replace(copy_failures=1, limits=limits, in_progress=True)

        with mock.patch.object(window_module, "READING_NOTE_MS", 10):
            self.window.show_refresh(early)
            self.assertIn("40%", self.texts())  # the limit cards take the early readings
            self.assertEqual(banner.text(), banner_text(2, False, 1))  # the last refresh's lines, no note yet
            QTest.qWait(200)
            self.assertEqual(banner.text(), banner_text(2, False, 1) + "\n" + READING)

            self.window.show_failure("OSError")  # a failure ends it too
            self.assertEqual(banner.text(), banner_text(2, True, 1))
            self.window.show_refresh(early)
            QTest.qWait(200)
            self.assertEqual(banner.text(), banner_text(2, True, 1) + "\n" + READING)  # the failure line stays

            self.window.show_refresh(REFRESH._replace(limits=limits))
            self.assertEqual(banner.text(), banner_text(2, False))
            QTest.qWait(200)

        self.assertEqual(banner.text(), banner_text(2, False))
        self.assertIn("40%", self.texts())

    def test_a_refresh_that_ends_before_the_delay_shows_no_note(self):
        banner = self.window.findChild(QLabel, "banner")

        with mock.patch.object(window_module, "READING_NOTE_MS", 50):
            self.window.show_refresh(REFRESH._replace(in_progress=True))
            self.window.show_refresh(REFRESH)
            QTest.qWait(200)

        self.assertEqual(banner.text(), banner_text(2, False))
        self.assertNotIn(READING, self.texts())


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class TrackedProjectsTest(unittest.TestCase):
    """Issue #28 (D-086, AID-063): Tokens and Projects count only the projects the owner tracks, chosen in Choose
    projects. Here the tracked set only reaches a signal; the worker's tests save it, in temporary folders only."""

    def setUp(self):
        self.window = build_main_window()
        self.addCleanup(self.window.deleteLater)
        self.saved = []
        self.window.tracked_projects_chosen.connect(self.saved.append)

    def page_texts(self, index: int) -> list[str]:
        """The shown label texts on a page: 1 is Tokens, 2 is Projects."""
        page = self.window.findChild(QTabWidget).widget(index)
        return [label.text() for label in page.findChildren(QLabel) if label.isVisibleTo(page) and label.text()]

    def token_total(self) -> str:
        card = next(frame for frame in self.window.findChildren(QFrame) if frame.accessibleName() == "Token totals")
        return card.findChild(QLabel, "bigValue").text()

    def shown(self) -> list[tuple[str, str]]:
        """Each project row's label and total on the Projects page; none when the table is hidden."""
        tree = next(tree for tree in self.window.findChildren(QTreeWidget) if tree.accessibleName() == "Projects")
        if tree.isHidden():
            return []
        return [(tree.topLevelItem(i).text(0), tree.topLevelItem(i).text(5)) for i in range(tree.topLevelItemCount())]

    def lines(self) -> list[str]:
        return [series.name() for series in self.window.findChild(QChartView).chart().series()]

    def choose_button(self) -> QPushButton:
        return next(button for button in self.window.findChildren(QPushButton) if button.text() == "Choose projects")

    def picker(self) -> tuple[QDialog, QTreeWidget]:
        """Open Choose projects. Returns it and its list."""
        self.choose_button().click()
        dialog = dialog_titled(self.window, "Choose projects")
        self.addCleanup(dialog.hide)
        return dialog, dialog.findChild(QTreeWidget)

    def listed(self, projects: QTreeWidget) -> list[tuple[str, str, bool]]:
        """Each listed project's folder, last-used day, and whether it is ticked, top to bottom."""
        items = [projects.topLevelItem(index) for index in range(projects.topLevelItemCount())]
        return [(item.text(0), item.text(1), item.checkState(0) == Qt.CheckState.Checked) for item in items]

    def tick(self, projects: QTreeWidget, label: str, ticked: bool = True) -> None:
        item = next(projects.topLevelItem(i) for i in range(projects.topLevelItemCount())
                    if projects.topLevelItem(i).text(0) == label)
        item.setCheckState(0, Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)

    def test_with_nothing_saved_no_project_is_tracked_and_tokens_and_projects_say_so(self):
        self.assertEqual(NO_TRACKED, "No projects tracked yet. Choose them with Choose projects on the Projects page.")
        for saved in (None, []):  # before the worker's load arrives, and a load with nothing saved
            with self.subTest(saved=saved):
                if saved is not None:
                    self.window.show_tracked_projects(saved)
                self.window.show_refresh(REFRESH)

                tokens = self.page_texts(1)
                self.assertEqual(tokens.count(NO_TRACKED), 2)  # on the total card and on the graph
                self.assertEqual(self.token_total(), "\u2014")
                self.assertEqual(self.lines(), [])
                self.assertIn(NO_TRACKED, self.page_texts(2))
                self.assertEqual(self.shown(), [])
                self.assertIn(NOT_FOUND, {label.text() for label in self.window.findChildren(QLabel)})  # limit cards
                self.assertEqual(self.saved, [])

    def test_before_any_token_data_the_pages_say_there_is_none_rather_than_to_choose(self):
        # With no project to choose, the tracking note would point at an empty list.
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, []), by_day=[], by_project=[]))

        self.assertNotIn(NO_TRACKED, self.page_texts(1) + self.page_texts(2))
        self.assertIn(NO_TOKENS, self.page_texts(1))
        self.assertIn(NO_TOKENS, self.page_texts(2))

    def test_ticking_a_project_shows_it_and_adds_its_tokens_and_unticking_removes_them(self):
        self.window.show_refresh(REFRESH)
        _, projects = self.picker()

        self.tick(projects, "D--other")

        self.assertEqual(self.shown(), [("D--other", "5")])
        self.assertEqual(self.token_total(), "5")
        self.assertEqual(self.lines(), ["claude-opus-5-5 \u00b7 high"])  # D--other's only tokens in the week
        self.assertNotIn(NO_TRACKED, self.page_texts(1) + self.page_texts(2))
        self.assertEqual(self.saved, [["D--other"]])

        self.tick(projects, "D:\\made\\up")

        self.assertEqual(self.shown(), [("D:\\made\\up", "1,000,000"), ("D--other", "5")])
        self.assertEqual(self.token_total(), "22.4M")
        self.assertEqual(len(self.lines()), 3)
        self.assertEqual(self.saved[-1], ["D--made-up", "D--other"])

        self.tick(projects, "D--other", False)

        self.assertEqual(self.shown(), [("D:\\made\\up", "1,000,000")])
        self.assertNotIn("claude-opus-5-5 \u00b7 high", self.lines())
        self.assertEqual(self.saved[-1], ["D--made-up"])

        self.tick(projects, "D:\\made\\up", False)

        self.assertEqual(self.shown(), [])
        self.assertEqual(self.page_texts(1).count(NO_TRACKED), 2)
        self.assertEqual(self.saved[-1], [])

    def test_the_saved_projects_are_ticked_and_shown_without_saving_them_again(self):
        self.window.show_tracked_projects(["D--other", "D--gone"])  # D--gone: a key no project has now
        self.window.show_refresh(REFRESH)
        _, projects = self.picker()

        self.assertEqual(self.shown(), [("D--other", "5")])
        self.assertEqual([ticked for *_, ticked in self.listed(projects)], [False, True])
        self.assertEqual(self.saved, [])

        self.tick(projects, "D:\\made\\up")

        self.assertEqual(self.saved, [["D--gone", "D--made-up", "D--other"]])  # a key not seen now stays tracked

    def test_a_tracked_key_that_no_project_has_now_still_says_to_choose(self):
        self.window.show_tracked_projects(["D--gone"])
        self.window.show_refresh(REFRESH)

        self.assertEqual(self.page_texts(1).count(NO_TRACKED), 2)
        self.assertIn(NO_TRACKED, self.page_texts(2))

    def test_the_picker_lists_every_project_with_its_folder_and_last_used_day_newest_first(self):
        refresh = REFRESH._replace(
            by_day=[
                day_row(15, model="gpt-made-up"),
                day_row(12, project="D--old", cwd=None),
                day_row(14, project="D--old", cwd=None),
                day_row(13, project="D--mid", cwd="D:\\mid"),
                day_row(11),
                day_row(14, project="D--also", cwd=None),  # the same day as D--old: by key
            ],
            by_project=[
                ("D--made-up", "D:\\made\\up", 20, 0, 0, 0, 20),
                ("D--old", None, 10, 0, 0, 0, 10),
                ("D--mid", "D:\\mid", 10, 0, 0, 0, 10),
                ("D--also", None, 10, 0, 0, 0, 10),
                ("D--undated", None, 0, 0, 0, 0, 0),  # no day the day rows can hold
            ],
        )
        self.window.show_tracked_projects(["D--mid"])
        self.window.show_refresh(refresh)

        dialog, projects = self.picker()

        self.assertTrue(dialog.isVisible())
        self.assertEqual(projects.accessibleName(), "Choose projects")
        self.assertEqual([projects.headerItem().text(column) for column in range(2)], ["Project", "Last used"])
        self.assertEqual(
            self.listed(projects),
            [
                ("D:\\made\\up", "2026-12-15", False),
                ("D--also", "2026-12-14", False),
                ("D--old", "2026-12-14", False),
                ("D:\\mid", "2026-12-13", True),
                ("D--undated", "", False),
            ],
        )

        # A refresh while it is open lists a new project, and keeps the row the keys are on.
        projects.setCurrentItem(projects.topLevelItem(3))
        self.window.show_refresh(refresh._replace(by_project=[*refresh.by_project, ("D--new", None, 1, 0, 0, 0, 1)]))

        self.assertEqual(self.listed(projects)[-2:], [("D--new", "", False), ("D--undated", "", False)])
        self.assertEqual(projects.currentItem().text(0), "D:\\mid")
        self.assertEqual(self.saved, [])  # listing saves nothing

    def test_a_project_without_token_rows_is_listed_and_can_be_ticked_before_its_first_usage(self):
        # PR #31 review R2 (AID-066): a Pi session with a header but no usage saves its project's path only.
        header_only = REFRESH._replace(projects=[("D--header", "D:\\header"), ("D--early", "D:\\early")])
        self.window.show_tracked_projects(["D--made-up"])
        self.window.show_refresh(header_only)
        _, projects = self.picker()

        self.assertEqual(
            self.listed(projects),
            [
                ("D:\\made\\up", "2026-12-14", True),
                ("D--other", "2026-12-14", False),
                ("D:\\early", "", False),  # undated last, by key
                ("D:\\header", "", False),
            ],
        )

        self.tick(projects, "D:\\header")

        self.assertEqual(self.saved, [["D--header", "D--made-up"]])
        self.assertEqual(self.shown(), [("D:\\made\\up", "1,000,000")])  # it adds no tokens
        self.assertEqual(self.token_total(), "22.4M")

        first_usage = header_only._replace(
            by_day=[*REFRESH.by_day, day_row(15, project="D--header", cwd="D:\\header", counts=(7, 0, 0, 0))],
            by_project=[*REFRESH.by_project, ("D--header", "D:\\header", 7, 0, 0, 0, 7)],
        )
        self.window.show_refresh(first_usage)

        self.assertEqual(self.listed(projects)[0], ("D:\\header", "2026-12-15", True))
        self.assertEqual(self.shown(), [("D:\\made\\up", "1,000,000"), ("D:\\header", "7")])
        self.tick(projects, "D:\\made\\up", False)
        self.assertEqual(self.token_total(), "7")

    def test_a_tracked_project_without_tokens_yet_says_there_are_none_rather_than_to_choose(self):
        self.window.show_tracked_projects(["D--header"])
        self.window.show_refresh(REFRESH._replace(projects=[("D--header", "D:\\header")]))

        self.assertNotIn(NO_TRACKED, self.page_texts(1) + self.page_texts(2))
        self.assertIn(NO_TOKENS, self.page_texts(1))
        self.assertIn(NO_TOKENS, self.page_texts(2))
        self.assertEqual(self.token_total(), "\u2014")

    def test_untracking_moves_the_graph_back_into_the_remaining_history_and_keeps_a_week_still_in_it(self):
        # PR #31 review R4: the week stayed further back than any tracked token, empty, with Previous week off.
        slices = [
            slice_row(-22, project="D--a", cwd="D:\\a"),  # three weeks before the current window
            slice_row(-1, project="D--a", cwd="D:\\a"),
            slice_row(-1, project="D--b", cwd="D:\\b", total=20),  # the current window only
        ]
        by_project = [("D--a", "D:\\a", 20, 0, 0, 0, 20), ("D--b", "D:\\b", 20, 0, 0, 0, 20)]
        self.window.show_tracked_projects(["D--a", "D--b"])
        self.window.show_refresh(REFRESH._replace(by_slice=(ANCHOR, slices), by_day=[], by_project=by_project))
        view = self.window.findChild(QChartView)
        buttons = {button.accessibleName(): button for button in self.window.findChildren(QPushButton)}
        back, forward = buttons["Previous week"], buttons["Next week"]
        group = next(box for box in self.window.findChildren(QComboBox) if box.accessibleName() == "Group by")
        group.setCurrentText("Project")
        _, projects = self.picker()
        for _ in range(3):
            back.click()
        three_back = week_title(ANCHOR - timedelta(days=7) * 4)

        self.tick(projects, "D:\\b", False)  # A still has tokens in the week shown

        self.assertIn(three_back, view.accessibleName())
        self.assertEqual(self.lines(), ["D:\\a"])

        self.tick(projects, "D:\\b")
        self.tick(projects, "D:\\a", False)  # B has no tokens before the current window

        self.assertIn(week_title(ANCHOR - timedelta(days=7)), view.accessibleName())
        self.assertEqual(self.lines(), ["D:\\b"])
        self.assertEqual((back.isEnabled(), forward.isEnabled()), (False, False))
        self.assertEqual(group.currentText(), "Project")

    def test_the_keyboard_opens_the_picker_and_ticks_a_project(self):
        self.window.show_refresh(REFRESH)
        self.window.show()
        self.addCleanup(self.window.close)
        self.window.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.window))
        tabs = self.window.findChild(QTabWidget)
        tabs.setCurrentIndex(2)
        button = self.choose_button()
        self.assertTrue(button.focusPolicy() & Qt.FocusPolicy.TabFocus)
        button.setFocus(Qt.FocusReason.TabFocusReason)

        QTest.keyClick(button, Qt.Key.Key_Space)
        dialog = dialog_titled(self.window, "Choose projects")
        self.addCleanup(dialog.hide)
        self.assertTrue(QTest.qWaitForWindowActive(dialog))
        APP.processEvents()  # the activation, which focuses the list, is queued
        projects = dialog.findChild(QTreeWidget)
        self.assertIs(APP.focusWidget(), projects)
        for key in (Qt.Key.Key_Home, Qt.Key.Key_Down, Qt.Key.Key_Space):  # to the second project, and tick it
            QTest.keyClick(APP.focusWidget(), key)

        self.assertEqual(self.saved, [["D--other"]])
        self.assertEqual(self.shown(), [("D--other", "5")])
        QTest.keyClick(APP.focusWidget(), Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())


FIVE_RESET = local(2026, 11, 13, 16, 55)
BEFORE_RESET = FIVE_RESET - timedelta(hours=2, minutes=15)


class FiveHourAlertsTest(unittest.TestCase):
    """Issue #9: alerts at 75, 50, 25, 10 and 5 percent of Claude's 5-hour limit left."""

    def due(self, *used: float, alerts: FiveHourAlerts | None = None, resets_at: datetime = FIVE_RESET,
            now: datetime = BEFORE_RESET) -> list[int | None]:
        """The threshold each made-up reading, in percent used, alerts for."""
        alerts = alerts or FiveHourAlerts()
        return [alerts.due(reading(resets_at, percent), now) for percent in used]

    def test_each_threshold_alerts_once_as_the_remaining_percent_falls_past_it(self):
        self.assertEqual(
            self.due(10, 25, 30, 25, 50, 60, 75, 80, 90, 92, 95, 99),
            [None, 75, None, None, 50, None, 25, None, 10, None, 5, None],
        )

    def test_the_remaining_percent_is_the_one_the_cards_show(self):
        self.assertEqual(self.due(24.6), [75])  # shown as 25% used
        self.assertEqual(self.due(24.4), [None])  # shown as 24% used

    def test_a_new_window_rearms_every_threshold(self):
        alerts = FiveHourAlerts()
        self.assertEqual(self.due(30, 60, alerts=alerts), [75, 50])
        next_reset = FIVE_RESET + timedelta(hours=5)
        after = FIVE_RESET + timedelta(minutes=1)
        self.assertEqual(self.due(5, 30, 60, alerts=alerts, resets_at=next_reset, now=after), [None, 75, 50])

    def test_a_reading_back_on_an_earlier_reset_time_does_not_alert_again(self):
        # PR #20 review R2 (AID-053): readings can move between two reset times that are both still ahead. Each one
        # keeps what it sent, and a reset time not seen before is still a new window (AID-049).
        alerts = FiveHourAlerts()
        other = FIVE_RESET + timedelta(minutes=30)
        readings = ((FIVE_RESET, 60), (other, 10), (FIVE_RESET, 60), (other, 60), (FIVE_RESET, 80))

        due = [alerts.due(reading(resets_at, used), BEFORE_RESET) for resets_at, used in readings]

        self.assertEqual(due, [50, None, None, 50, 25])
        later = FIVE_RESET + timedelta(minutes=1)
        self.assertIsNone(alerts.due(reading(other, 60), later))
        self.assertEqual(list(alerts._lowest_sent), [other])  # a window whose reset passed is forgotten

    def test_no_alert_without_data_or_when_the_remaining_percent_only_goes_up(self):
        alerts = FiveHourAlerts()
        self.assertIsNone(alerts.due(None, BEFORE_RESET))
        self.assertEqual(self.due(24, 20, 10, 0), [None] * 4)
        self.assertEqual(self.due(60, 40, 20, 0, 60, alerts=alerts), [50, None, None, None, None])

    def test_a_reading_past_several_thresholds_alerts_once_for_the_lowest(self):
        # D-080: a start, or a jump, past several thresholds sends one alert, and the higher ones count as sent.
        self.assertEqual(self.due(92, 80, 60, 30, 94, 96), [10, None, None, None, None, 5])
        self.assertEqual(self.due(10, 80), [None, 25])

    def test_a_reading_kept_after_its_reset_sends_nothing(self):
        # D-026 keeps the last reading on screen after its reset, but it no longer says what is left.
        self.assertEqual(self.due(95, now=FIVE_RESET), [None])
        self.assertEqual(self.due(95, now=FIVE_RESET + timedelta(minutes=1)), [None])


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class TrayTest(unittest.TestCase):
    """Issue #9: the tray icon and its menu, alerts, the first-close question, and Settings. Here the close choice
    only reaches a signal; the worker's tests save it, in temporary folders only."""

    def setUp(self):
        pixmap = QPixmap(16, 16)
        pixmap.fill(QColor("#ffb547"))
        self.icon = QIcon(pixmap)  # a made-up icon, standing in for the one __main__.py loads
        APP.setWindowIcon(self.icon)
        self.addCleanup(APP.setWindowIcon, QIcon())
        with mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            self.window = build_main_window()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.hide)
        self.saved = []
        self.window.close_choice_chosen.connect(self.saved.append)
        self.messages = mock.patch.object(self.window.tray, "showMessage").start()  # no real notification
        self.quit_patch = mock.patch.object(self.window, "quit_app")
        self.quits = self.quit_patch.start()
        self.addCleanup(mock.patch.stopall)
        self.window.show()

    def menu_action(self, text: str):
        return next(action for action in self.window.tray.contextMenu().actions() if action.text() == text)

    def close(self, answer: str | None = None) -> bool:
        """Close the window, answering the first-close question with answer if it is asked. True if it asked."""
        with mock.patch.object(window_module, "ask_close_choice", return_value=answer) as ask:
            self.window.close()
        return ask.called

    def settings(self) -> tuple[QDialog, QComboBox]:
        self.menu_action("Settings").trigger()
        dialog = dialog_titled(self.window, "Headroom settings")
        return dialog, dialog.findChild(QComboBox)

    def test_the_tray_has_the_app_icon_and_a_menu(self):
        tray = self.window.tray
        self.assertTrue(tray.isVisible())
        self.assertEqual(tray.icon().cacheKey(), self.icon.cacheKey())  # the icon already loaded, not read again
        actions = [action.text() for action in tray.contextMenu().actions()]
        self.assertEqual(actions, ["Show Headroom", "Settings", "Quit"])

    def test_the_tooltip_shows_what_is_left_of_each_limit(self):
        self.assertEqual(self.window.tray.toolTip(), "Headroom\n5-hour: no data yet\nWeekly: no data yet")
        limits = {"five_hour": reading(FIVE_RESET, 62.4), "seven_day": reading(local(2026, 11, 16, 20, 0), 20)}

        with mock.patch.object(window_module, "datetime", clock(BEFORE_RESET)):
            self.window.show_refresh(REFRESH._replace(limits=limits))

        self.assertEqual(self.window.tray.toolTip(), "Headroom\n5-hour: 38% left\nWeekly: 80% left")

    def test_a_refresh_past_a_threshold_sends_one_windows_notification(self):
        def refresh(used: float):
            limits = {"five_hour": reading(FIVE_RESET, used), "seven_day": None}
            self.window.show_refresh(REFRESH._replace(limits=limits))

        with mock.patch.object(window_module, "datetime", clock(BEFORE_RESET)):
            refresh(20)
            refresh(60)
            self.window.show_failure("OSError")  # the last reading, drawn again, sends nothing new
            refresh(61)

        self.messages.assert_called_once_with(
            "40% of Claude's 5-hour limit left",
            "Resets 16:55 (2026-11-13), in 2h 15m",  # as Home's 5-hour card says it
            QSystemTrayIcon.MessageIcon.Warning,
        )

    def test_the_first_close_asks_and_hide_keeps_headroom_running_in_the_tray(self):
        self.assertTrue(self.close("hide"))
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.saved, ["hide"])
        self.window.show()

        self.assertFalse(self.close())  # remembered: hidden again without asking

        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.saved, ["hide"])
        self.quits.assert_not_called()

    def test_the_first_close_asks_and_quit_saves_it_and_quits(self):
        self.assertTrue(self.close("quit"))

        self.assertEqual(self.saved, ["quit"])
        self.quits.assert_called_once()

    def test_dismissing_the_question_keeps_the_window_open_and_saves_nothing(self):
        self.window.show_close_choice("")  # the worker found no saved answer
        self.assertTrue(self.close(None))

        self.assertTrue(self.window.isVisible())
        self.assertEqual(self.saved, [])
        self.quits.assert_not_called()
        self.assertTrue(self.close("hide"))  # it asks again on the next close

    def test_a_saved_hide_hides_without_asking(self):
        self.window.show_close_choice("hide")

        self.assertFalse(self.close("quit"))

        self.assertFalse(self.window.isVisible())
        self.quits.assert_not_called()
        self.assertEqual(self.saved, [])  # loaded, so not saved again

    def test_a_saved_quit_quits_without_asking(self):
        self.window.show_close_choice("quit")

        self.assertFalse(self.close("hide"))

        self.quits.assert_called_once()
        self.assertEqual(self.saved, [])

    def test_an_answer_given_before_the_saved_choice_arrives_stands(self):
        # AID-048: until the worker's load arrives a close counts as unanswered, and a late load changes nothing.
        self.assertTrue(self.close("hide"))
        self.window.show_close_choice("quit")
        self.window.show()

        self.assertFalse(self.close())

        self.assertFalse(self.window.isVisible())
        self.quits.assert_not_called()

    def test_settings_changes_the_choice_for_the_next_close(self):
        dialog, choice = self.settings()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(choice.currentIndex(), -1)  # not answered yet
        self.assertEqual(choice.placeholderText(), "Ask the next time the window is closed")

        choice.setCurrentIndex(choice.findText("Quit Headroom"))

        self.assertEqual(self.saved, ["quit"])
        self.assertFalse(self.close("hide"))
        self.quits.assert_called_once()

    def test_settings_opens_on_the_saved_choice(self):
        self.window.show_close_choice("hide")

        _, choice = self.settings()

        self.assertEqual(choice.currentText(), "Hide Headroom to the tray")
        self.assertEqual(self.saved, [])  # opening it saves nothing

    def test_show_headroom_brings_the_hidden_window_back(self):
        self.window.show_close_choice("hide")
        self.close()

        self.menu_action("Show Headroom").trigger()

        self.assertTrue(self.window.isVisible())

    def test_quit_in_the_menu_quits_without_asking_or_hiding(self):
        self.quit_patch.stop()  # the real quit_app, with only the app's own quit faked
        with mock.patch.object(window_module.QApplication, "quit") as app_quit:
            self.menu_action("Quit").trigger()
            asked = self.close()  # the app closes its windows on the way out

        app_quit.assert_called_once()
        self.assertFalse(asked)
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.saved, [])

    def test_quitting_hides_the_tray_icon_and_the_window_before_the_app_quits(self):
        # Issue #23 (AID-056): the worker is stopped once the event loop ends, so nothing may stay on screen meanwhile,
        # least of all a tray icon that can no longer answer.
        self.quit_patch.stop()  # the real quit_app, with only the app's own quit faked
        on_screen = []

        def app_quit():
            on_screen.append((self.window.tray.isVisible(), self.window.isVisible()))

        with mock.patch.object(window_module.QApplication, "quit", side_effect=app_quit):
            self.close("quit")  # the first-close question, answered Quit
            self.window.show()
            self.window.tray.show()
            self.menu_action("Quit").trigger()

        self.assertEqual(on_screen, [(False, False), (False, False)])

    def test_a_click_or_double_click_on_the_tray_icon_shows_the_window(self):
        # Issue #23: only the menu's Show Headroom brought the window back.
        reasons = QSystemTrayIcon.ActivationReason
        for reason in (reasons.Trigger, reasons.DoubleClick):
            with self.subTest(reason=reason):
                self.window.hide()

                self.window.tray.activated.emit(reason)

                self.assertTrue(self.window.isVisible())
        self.window.hide()
        self.window.tray.activated.emit(reasons.Context)  # a right click opens the menu only
        self.assertFalse(self.window.isVisible())

    def test_the_question_gives_hide_or_quit_and_esc_or_its_close_button_dismisses_it(self):
        def answer(act) -> str | None:
            QTimer.singleShot(0, lambda: act(QApplication.activeModalWidget()))
            guard = QTimer(singleShot=True)  # a broken test fails instead of hanging
            guard.timeout.connect(lambda: [w.done(0) for w in APP.topLevelWidgets() if isinstance(w, QMessageBox)])
            guard.start(5_000)
            try:
                return ask_close_choice(self.window)
            finally:
                guard.stop()

        def click(text: str):
            return lambda box: next(button for button in box.buttons() if button.text() == text).click()

        self.assertEqual(answer(click("Hide to tray")), "hide")
        self.assertEqual(answer(click("Quit")), "quit")
        self.assertIsNone(answer(lambda box: QTest.keyClick(box, Qt.Key.Key_Escape)))
        self.assertIsNone(answer(lambda box: box.close()))

    def test_the_menu_settings_and_question_get_the_dark_style(self):
        # QWidget text is light, so a window left on the system's light background would be unreadable.
        style = Path(window_module.__file__).with_name("style.qss").read_text(encoding="utf-8")
        self.assertIn("QDialog", style)  # Settings and the first-close question, a QMessageBox
        self.assertIn("QMenu", style)


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class NoTrayTest(unittest.TestCase):
    def test_with_no_system_tray_closing_quits_without_asking(self):
        # AID-049: no tray, so nothing to hide to and nowhere to show an alert.
        with (
            mock.patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False),
            self.assertLogs(window_module.log, "INFO") as logs,
        ):
            window = build_main_window()
        self.addCleanup(window.deleteLater)
        window.show()

        with (
            mock.patch.object(window, "quit_app") as quits,
            mock.patch.object(window_module, "ask_close_choice") as ask,
        ):
            window.close()

        self.assertIsNone(window.tray)
        self.assertEqual(
            logs.output, ["INFO:headroom.window:No system tray, so closing the window quits and no alerts are shown"]
        )
        ask.assert_not_called()
        quits.assert_called_once()
        self.assertFalse(window.isVisible())


def wait_until(condition, seconds: float = 30) -> bool:
    """Process UI events until condition holds, or False once the time is up."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        APP.processEvents()
        time.sleep(0.01)  # lets a worker thread's Python run; QTest.qWait starved it, so the test took seconds
    return True


@unittest.skipUnless(isinstance(APP, QApplication), "needs a QApplication, but a QCoreApplication was created first")
class WorkerToWindowTest(unittest.TestCase):
    """The real worker on its own thread, wired to the window as __main__.main does, on made-up files only."""

    def test_the_limit_cards_and_the_note_show_while_the_session_read_is_held(self):
        # PR #30 review R2: the early send, its queued delivery, and the delayed note, end to end.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        session = root / ".claude" / "projects" / "D--made-up" / "sess-1.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps(assistant()) + "\n", encoding="utf-8")
        status_path = root / ".claude" / "statusline-last.json"
        status_path.write_text(json.dumps(status()), encoding="utf-8")
        codex_path = root / ".pi" / "agent" / "codex-limit-last.json"
        codex_path.parent.mkdir(parents=True)
        codex_path.write_text(json.dumps(CODEX), encoding="utf-8")
        # The session's project, tracked as the owner would have saved it, so the token total counts it (D-086).
        (root / "app").mkdir()
        tracked = {"tracked_projects": ["d:\\made\\up"]}  # the project key of assistant()'s cwd, D:\made\up
        (root / "app" / "settings.json").write_text(json.dumps(tracked), encoding="utf-8")
        window = build_main_window()
        self.addCleanup(window.deleteLater)
        worker = RefreshWorker(
            session.parent.parent, root / ".pi" / "agent" / "sessions", root / "app" / "archive",
            root / "app" / "usage.duckdb", status_path, codex_path,
        )
        worker.refreshed.connect(window.show_refresh)
        worker.failed.connect(window.show_failure)
        worker.close_choice_loaded.connect(window.show_close_choice)
        window.close_choice_chosen.connect(worker.save_close_choice)
        worker.tracked_projects_loaded.connect(window.show_tracked_projects)
        window.tracked_projects_chosen.connect(worker.save_tracked_projects)
        thread = QThread()
        worker.moveToThread(thread)
        thread.started.connect(worker.start)
        banner = window.findChild(QLabel, "banner")
        reading, gate = threading.Event(), threading.Event()
        real = worker_module.read_token_rows

        def held_read(archive, path):
            reading.set()
            gate.wait(30)  # bounded, so a broken test cannot hang the run
            return real(archive, path)

        def texts() -> set[str]:
            return {label.text() for label in window.findChildren(QLabel)}

        limits = {"17%", "31%", "42%", "12%"}  # Claude's 5-hour and weekly, then Codex's, as used
        with (
            mock.patch.object(worker_module, "read_token_rows", side_effect=held_read),
            mock.patch.object(window_module, "READING_NOTE_MS", 50),
        ):
            thread.start()
            try:
                self.assertTrue(wait_until(lambda: reading.is_set() and limits <= texts() and READING in banner.text()))
                self.assertIn(NO_TOKENS, texts())  # the token numbers wait for the read
                gate.set()
                self.assertTrue(wait_until(lambda: READING not in banner.text()))
            finally:  # also after a failed assertion, so no thread is left running
                gate.set()
                stop_worker(worker, thread)

        self.assertEqual(banner.text(), "")
        self.assertTrue(limits <= texts())
        self.assertIn("100", texts())  # the token total
        self.assertNotIn(NO_TOKENS, texts())
