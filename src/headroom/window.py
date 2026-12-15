import html
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from pathlib import PureWindowsPath

from PySide6.QtCharts import QBarCategoryAxis, QChart, QChartView, QLineSeries, QValueAxis
from PySide6.QtCore import QItemSelectionModel, QModelIndex, Qt, Slot
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from headroom.limits import LimitReading
from headroom.worker import Refresh

NO_TOKENS = "No token data yet"
NO_LIMITS = "No limit data yet — send a message in Claude Code"
FAILED = "The last refresh failed. Trying again in a minute."
COPY_FAILED = (
    "Some session files could not be copied from Claude Code or Pi, so token totals may be behind. "
    "Details are in headroom.log."
)
FILE_LINES = {
    "missing": "statusline-last.json not found",
    "refused": "statusline-last.json can't be read",
    "unreadable": "statusline-last.json can't be read",
}
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # fixed, so the text never follows the system locale
COLUMNS = ("Input", "Output", "Cache write", "Cache read", "Total")  # the store's order for its five sums
HOME_ROWS = (("Input", 0), ("Output", 1), ("Cache read", 3), ("Cache write", 2))  # label, index into the sums
NO_WEEK_TOKENS = "No tokens in this week"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")  # fixed, as DAYS
WEEK, DAY = timedelta(days=7), timedelta(days=1)
GROUPS = ("Model + effort", "Harness", "Project")  # the graph's Group by choices; the first is the default
HARNESSES = {"claude-code": "Claude Code", "pi": "Pi"}
# Qt Charts does not take style.qss, so the graph's colours from the palette are here (AID-023).
TEXT, MUTED, LINE = "#e8eaf0", "#8b93a7", "#2a2e38"
LINE_COLORS = ("#7c8cff", "#ffb547", TEXT, MUTED)  # accent, amber, text, muted, largest week total first
LINE_STYLES = (Qt.PenStyle.SolidLine, Qt.PenStyle.DashLine, Qt.PenStyle.DotLine)  # each round of the colours

# Puts one refresh, or None before the first one, on screen.
Show = Callable[[Refresh | None, datetime], None]


def compact(count: int) -> str:
    """The short form on the cards. Each limit is where the smaller unit would round up to 1000."""
    if count >= 999_950_000:
        return f"{count / 1_000_000_000:.1f}B"
    if count >= 999_500:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}K"
    return str(count)


def stamp(moment: datetime) -> str:
    """The D-030 last-updated stamp, in local 24-hour time."""
    return f"Last Updated: {moment.astimezone():%H:%M (%Y-%m-%d)}"


def reset_note(window: str, resets_at: datetime, now: datetime, detailed: bool = False) -> str:
    at = resets_at.astimezone()
    if resets_at <= now:
        return f"Reset at {at:%H:%M}, no reading since"  # D-031
    days, minutes = divmod(int((resets_at - now).total_seconds()) // 60, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    wait = f"{days}d {hours}h" if days else f"{hours}h {minutes}m"
    if detailed:
        return f"Resets {at:%H:%M (%Y-%m-%d)}, in {wait}"
    return f"Resets in {wait}" if window == "five_hour" else f"Resets {DAYS[at.weekday()]} {at:%H:%M}"


def limit_view(
    window: str, reading: LimitReading | None, file_state: str, now: datetime, detailed: bool = False
) -> tuple[str, int, str, str, str]:
    """Value, bar percent, note, status-file line, and stamp for one limit card (D-030, D-031)."""
    file_line = FILE_LINES.get(file_state, "")
    if reading is None:
        return "—", 0, NO_LIMITS, file_line, ""
    percent = round(reading.used_percentage)
    note = reset_note(window, reading.resets_at, now, detailed)
    return f"{percent}%", percent, note, file_line, stamp(reading.updated_at)


def banner_text(format_problems: int, failed: bool, copy_failures: int = 0) -> str:
    """The strip above the tabs: the D-022 format-problem count, an incomplete copy from Claude Code or Pi, then a
    failed refresh. Empty hides it."""
    lines = []
    if format_problems:
        noun = "line" if format_problems == 1 else "lines"
        lines.append(f"{format_problems} session {noun} failed the format check. File names are in headroom.log.")
    if copy_failures:
        lines.append(COPY_FAILED)
    if failed:
        lines.append(FAILED)
    return "\n".join(lines)


def project_label(folder: str, cwd: str | None, short: bool = False) -> str:
    """A project's cwd, or the cwd's last folder when short; the archive folder name when the cwd is unknown."""
    if cwd is None:
        return folder
    return (PureWindowsPath(cwd).name or cwd) if short else cwd


def day_label(moment: datetime) -> str:
    """The local date, as "Dec 8"."""
    at = moment.astimezone()
    return f"{MONTHS[at.month - 1]} {at.day}"


def week_title(start: datetime) -> str:
    """A week's local start and end, in 24-hour time like the D-030 stamps: "Dec 8 13:00 – Dec 15 13:00"."""
    return " – ".join(f"{day_label(moment)} {moment.astimezone():%H:%M}" for moment in (start, start + WEEK))


def group_label(group: str, model: str, effort: str, harness: str, project: str, cwd: str | None) -> str:
    """The line a store.tokens_by_slice row counts towards, under one Group by choice (AID-023)."""
    if group == "Harness":
        return HARNESSES.get(harness, harness)
    if group == "Project":
        return project_label(project, cwd)
    return f"{model} · {effort}"


def week_lines(rows: list, weeks_back: int, group: str) -> list[tuple[str, list[int]]]:
    """One line per group with tokens in the week weeks_back before the current window, as its label and its total
    for each of the 7 days. Largest week total first (AID-023). Rows are store.tokens_by_slice's."""
    first = -7 * (weeks_back + 1)  # the week's first slice; the current window is slices -7 to -1
    lines: dict[str, list[int]] = {}
    for day, *keys, total in rows:
        if first <= day < first + 7:
            lines.setdefault(group_label(group, *keys), [0] * 7)[day - first] += total
    drawn = [(name, points) for name, points in lines.items() if any(points)]
    return sorted(drawn, key=lambda line: (-sum(line[1]), line[0]))


def oldest_week(rows: list) -> int:
    """How many weeks before the current window the earliest token is; 0 without tokens. A row of zero counts is
    stored but holds no token (PR #15 review 1)."""
    return max(((-day - 1) // 7 for day, *_, total in rows if day < 0 and total > 0), default=0)


def axis_unit(top: int) -> tuple[int, str]:
    """A divisor and label format for the token axis, so its labels read like the cards' numbers."""
    for size, suffix in ((10**9, "B"), (10**6, "M"), (10**3, "K")):
        if top >= size:
            return size, f"%g{suffix}"
    return 1, "%g"


def set_text(label: QLabel, text: str) -> None:
    """Empty text hides the label, so it leaves no gap. Call it once the label has a parent."""
    label.setText(text)
    label.setVisible(bool(text))


def new_card(title: str) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame(objectName="card", accessibleName=title)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)
    layout.addWidget(QLabel(title, objectName="cardTitle"))
    return card, layout


def add_updated(layout: QVBoxLayout) -> QLabel:
    layout.addStretch()
    updated = QLabel(objectName="updated")
    layout.addWidget(updated)
    return updated


def add_rows(layout: QVBoxLayout, names: list[str]) -> list[tuple[QLabel, QLabel]]:
    """One name label and one value label per row."""
    grid = QGridLayout()
    grid.setColumnStretch(0, 1)
    rows = []
    for index, name in enumerate(names):
        row = QLabel(name, objectName="muted"), QLabel()
        grid.addWidget(row[0], index, 0)
        grid.addWidget(row[1], index, 1, Qt.AlignmentFlag.AlignRight)
        rows.append(row)
    layout.addLayout(grid)
    return rows


BAR_NAMES = {"five_hour": "fiveHourBar", "seven_day": "weeklyBar"}  # style.qss colors each like its logo ring


def limit_card(title: str, window: str, detailed: bool = False) -> tuple[QFrame, Show]:
    card, layout = new_card(title)
    value = QLabel(objectName="bigValue")
    bar = QProgressBar(textVisible=False, accessibleName=f"{title}, percent used", objectName=BAR_NAMES[window])
    note, file_line = QLabel(objectName="muted"), QLabel(objectName="muted")
    for widget in (value, bar, note, file_line):
        layout.addWidget(widget)
    updated = add_updated(layout)

    def show(refresh: Refresh | None, now: datetime) -> None:
        reading, state = (refresh.limits[window], refresh.limit_file_state) if refresh else (None, "")
        texts = limit_view(window, reading, state, now, detailed)
        value.setText(texts[0])
        bar.setValue(texts[1])
        note.setText(texts[2])
        set_text(file_line, texts[3])
        set_text(updated, texts[4])

    return card, show


def token_card() -> tuple[QFrame, Show]:
    card, layout = new_card("Token totals")
    total, empty = QLabel(objectName="bigValue"), QLabel(objectName="muted")
    layout.addWidget(total)
    layout.addWidget(empty)
    rows = add_rows(layout, [name for name, _ in HOME_ROWS])
    updated = add_updated(layout)

    def show(refresh: Refresh | None, now: datetime) -> None:
        has_rows = bool(refresh and refresh.by_project)
        total.setText(compact(refresh.totals[4]) if has_rows else "—")
        set_text(empty, "" if has_rows else NO_TOKENS)
        for (_, value), (_, index) in zip(rows, HOME_ROWS):
            value.setText(compact(refresh.totals[index]) if has_rows else "—")
        set_text(updated, stamp(refresh.refreshed_at) if refresh and refresh.refreshed_at else "")

    return card, show


def top_projects_card() -> tuple[QFrame, Show]:
    card, layout = new_card("Top projects")
    empty = QLabel(objectName="muted")
    layout.addWidget(empty)
    rows = add_rows(layout, ["", "", ""])
    for name, _ in rows:
        # A long name is clipped to the card instead of widening the window; its tooltip shows all of it. The
        # explicit minimum matters: without it the layout falls back to the label's full text width.
        name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        name.setMinimumWidth(1)
    updated = add_updated(layout)

    def show(refresh: Refresh | None, now: datetime) -> None:
        top = refresh.by_project[:3] if refresh else []
        set_text(empty, "" if top else NO_TOKENS)
        for (name, value), project in zip_longest(rows, top):
            label = project_label(project[0], project[1], short=True) if project else ""
            set_text(name, label)
            name.setToolTip(label)
            set_text(value, compact(project[6]) if project else "")
        set_text(updated, stamp(refresh.refreshed_at) if refresh and refresh.refreshed_at else "")

    return card, show


def new_table(name: str, headers: tuple[str, ...]) -> QTableWidget:
    table = QTableWidget(0, len(headers), accessibleName=name)
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    return table


def fill_table(table: QTableWidget, rows: list[tuple[str, list[str]]]) -> None:
    """Replace the rows, given as (key, cells). Selected rows stay selected by key (a project's archive folder)
    wherever they move and whatever their text becomes; keys that are gone drop out of the selection. The
    current cell, where the arrow keys move from, follows its key the same way."""
    selected = table.selectionModel().selectedRows()
    keep = {table.item(index.row(), 0).data(Qt.ItemDataRole.UserRole) for index in selected}
    current = table.currentIndex()
    current_key = table.item(current.row(), 0).data(Qt.ItemDataRole.UserRole) if current.isValid() else None
    new_current = QModelIndex()
    table.clearSelection()
    table.setRowCount(len(rows))
    for row, (key, cells) in enumerate(rows):
        for column, text in enumerate(cells):
            item = QTableWidgetItem(text)
            if column:  # numbers line up on the right
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            else:
                item.setData(Qt.ItemDataRole.UserRole, key)
            table.setItem(row, column, item)
        if key in keep:
            flags = QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
            table.selectionModel().select(table.model().index(row, 0), flags)
        if key == current_key:
            new_current = table.model().index(row, current.column())
    table.selectionModel().setCurrentIndex(new_current, QItemSelectionModel.SelectionFlag.NoUpdate)


def new_page() -> tuple[QWidget, QGridLayout]:
    page = QWidget()
    grid = QGridLayout(page)
    grid.setContentsMargins(20, 8, 20, 20)
    grid.setSpacing(16)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    grid.setRowStretch(1, 1)
    return page, grid


def home_page() -> tuple[QWidget, list[Show]]:
    page, grid = new_page()
    cards = [
        limit_card("5-hour usage", "five_hour"),
        limit_card("Weekly usage", "seven_day"),
        token_card(),
        top_projects_card(),
    ]
    for index, (card, _) in enumerate(cards):
        grid.addWidget(card, index // 2, index % 2)
    return page, [show for _, show in cards]


def limits_page() -> tuple[QWidget, list[Show]]:
    page, grid = new_page()
    cards = [limit_card("5-hour usage", "five_hour", True), limit_card("Weekly usage", "seven_day", True)]
    for column, (card, _) in enumerate(cards):
        grid.addWidget(card, 0, column)
    return page, [show for _, show in cards]


def week_card() -> tuple[QFrame, Show]:
    """A line graph of one weekly limit window's tokens per day, one line per group (D-069). The rows come with each
    refresh, so choosing a grouping or another week only redraws (AID-022, AID-024)."""
    card, layout = new_card("Tokens per day")
    # Tab focus only, so a click shows no focus outline, as on the tab bar.
    group = QComboBox(accessibleName="Group by", focusPolicy=Qt.FocusPolicy.TabFocus)
    group.addItems(GROUPS)
    back = QPushButton("Previous week", accessibleName="Previous week", focusPolicy=Qt.FocusPolicy.TabFocus)
    forward = QPushButton("Next week", accessibleName="Next week", focusPolicy=Qt.FocusPolicy.TabFocus)
    title = QLabel()
    controls = QHBoxLayout()
    for widget in (QLabel("Group by", objectName="muted"), group):
        controls.addWidget(widget)
    controls.addStretch()
    for widget in (back, title, forward):
        controls.addWidget(widget)
    layout.addLayout(controls)

    days, tokens = QBarCategoryAxis(), QValueAxis()
    chart = QChart(backgroundVisible=False)  # the card shows through
    for axis, side in ((days, Qt.AlignmentFlag.AlignBottom), (tokens, Qt.AlignmentFlag.AlignLeft)):
        axis.setLabelsColor(QColor(MUTED))
        axis.setGridLineColor(QColor(LINE))
        axis.setLinePenColor(QColor(LINE))
        chart.addAxis(axis, side)
    chart.legend().setAlignment(Qt.AlignmentFlag.AlignBottom)
    chart.legend().setLabelColor(QColor(TEXT))
    # A Tab stop too, so a screen reader reads its name, which gives the week and grouping.
    view = QChartView(chart, renderHints=QPainter.RenderHint.Antialiasing, focusPolicy=Qt.FocusPolicy.TabFocus)
    empty = QLabel(objectName="muted")
    layout.addWidget(view, 1)
    layout.addWidget(empty)
    anchor, rows, weeks_back = None, [], 0  # the shown refresh's slices, and the week shown, as weeks back

    def draw() -> None:
        lines = week_lines(rows, weeks_back, group.currentText())
        start = anchor - WEEK * (weeks_back + 1)
        week = week_title(start)
        title.setText(week)
        view.setAccessibleName(f"Tokens per day, {week}, by {group.currentText()}")
        back.setEnabled(weeks_back < oldest_week(rows))
        forward.setEnabled(weeks_back > 0)
        view.setVisible(bool(lines))
        set_text(empty, "" if lines else NO_WEEK_TOKENS)
        labels = []
        for day in range(7):
            label = day_label(start + DAY * day)
            # The axis drops a repeated label, and a clock change can start two slices on one date.
            labels.append(label + "\u200b" * labels.count(label))
        days.setCategories(labels)
        top = max((max(points) for _, points in lines), default=0)
        size, label_format = axis_unit(top)
        chart.removeAllSeries()
        for index, (name, points) in enumerate(lines):
            series = QLineSeries(name=html.escape(name))  # the legend reads it as rich text (PR #15 review 1)
            pen = QPen(QColor(LINE_COLORS[index % 4]), 2, LINE_STYLES[index // 4 % len(LINE_STYLES)])
            series.setPen(pen)
            for day, total in enumerate(points):
                series.append(day, total / size)
            chart.addSeries(series)
            series.attachAxis(days)
            series.attachAxis(tokens)
        tokens.setRange(0, top / size or 1)
        tokens.applyNiceNumbers()
        tokens.setLabelFormat(label_format)

    def step(weeks: int) -> None:
        nonlocal weeks_back
        weeks_back += weeks
        draw()

    def show(refresh: Refresh | None, now: datetime) -> None:
        nonlocal anchor, rows
        anchor, rows = refresh.by_slice if refresh else (now, [])  # before a refresh, the week ends now
        draw()

    back.clicked.connect(lambda: step(1))
    forward.clicked.connect(lambda: step(-1))
    group.currentIndexChanged.connect(lambda _: draw())
    return card, show


def tokens_page() -> tuple[QWidget, list[Show]]:
    page, grid = new_page()
    card, show_card = token_card()
    graph, show_graph = week_card()
    grid.addWidget(card, 0, 0)
    grid.addWidget(graph, 1, 0, 1, 2)
    return page, [show_card, show_graph]


def projects_page() -> tuple[QWidget, list[Show]]:
    page, grid = new_page()
    empty = QLabel(objectName="muted")
    table = new_table("Projects", ("Project", *COLUMNS))
    grid.addWidget(empty, 0, 0)
    grid.addWidget(table, 1, 0, 1, 2)

    def show(refresh: Refresh | None, now: datetime) -> None:
        projects = refresh.by_project if refresh else []
        set_text(empty, "" if projects else NO_TOKENS)
        table.setVisible(bool(projects))
        rows = [(folder, [project_label(folder, cwd), *(f"{n:,}" for n in sums)]) for folder, cwd, *sums in projects]
        fill_table(table, rows)

    return page, [show]


class MainWindow(QMainWindow):
    """Puts each refresh on screen. Its slots are queued from the worker's signals, so they run on the UI thread."""

    def __init__(self, banner: QLabel, shows: list[Show]):
        super().__init__()
        self._banner = banner
        self._shows = shows
        self._last: Refresh | None = None  # the last good refresh, drawn again when one fails

    # Pages, cards, and labels ignore clicks, so a click on any of them lands here.
    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()

    @Slot(object)
    def show_refresh(self, refresh: Refresh) -> None:
        self._last = refresh
        self._draw(refresh)
        failed = refresh.archive_error is not None
        set_text(self._banner, banner_text(refresh.format_problems, failed, refresh.copy_failures))

    @Slot(str)
    def show_failure(self, error_type: str) -> None:
        # The error type is already in the log; the screen gets a safe message only. The last good data is drawn
        # again, so its numbers and stamps stay while time-based text such as a reset countdown moves on.
        self._draw(self._last)
        set_text(self._banner, banner_text(self._last.format_problems if self._last else 0, True))

    def _draw(self, refresh: Refresh | None) -> None:
        now = datetime.now(UTC)
        for show in self._shows:
            show(refresh, now)


def build_main_window() -> MainWindow:
    tabs = QTabWidget(documentMode=True)
    shows = []
    pages = (("Home", home_page), ("Limits", limits_page), ("Tokens", tokens_page), ("Projects", projects_page))
    for name, build in pages:
        page, page_shows = build()
        tabs.addTab(page, name)
        shows += page_shows

    central = QWidget()
    layout = QVBoxLayout(central)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    banner = QLabel(objectName="banner", wordWrap=True)
    layout.addWidget(banner)
    layout.addWidget(tabs)

    window = MainWindow(banner, shows)
    window.setWindowTitle("Headroom")
    window.setCentralWidget(central)
    window.resize(920, 640)
    now = datetime.now(UTC)
    for show in shows:
        show(None, now)  # the no-data state until the first refresh arrives
    set_text(banner, "")
    # Start with no tab focused, so the focus outline appears only after Tab is pressed.
    window.setFocus()
    # The tab bar keeps its own clicks, so they never reach MainWindow.
    tabs.tabBarClicked.connect(lambda: window.setFocus())
    return window
