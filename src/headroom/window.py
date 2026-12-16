import html
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta

from PySide6.QtCharts import QBarCategoryAxis, QChart, QChartView, QLineSeries, QValueAxis
from PySide6.QtCore import QItemSelectionModel, QPoint, QRect, QSignalBlocker, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent, QColor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from headroom.limits import LimitReading
from headroom.worker import CLOSE_CHOICES, Refresh

log = logging.getLogger(__name__)

NO_TOKENS = "No token data yet"
NO_TRACKED = "No projects tracked yet. Choose them with Choose projects on the Projects page."  # D-086, AID-063
NO_MATCH = "No tokens match these filters"
NO_LIMITS = "No limit data yet — send a message in Claude Code"
NO_CODEX_LIMITS = "No limit data yet — use a Codex model in Pi"
FAILED = "The last refresh failed. Trying again in a minute."
COPY_FAILED = (
    "Some session files could not be copied from Claude Code or Pi, so token totals may be behind. "
    "Details are in headroom.log."
)
READING = "Reading session files. Token numbers update when it finishes."
READING_NOTE_MS = 3_000  # a refresh still running after this gets the READING note (AID-062)
LIMIT_FILES = {"Claude": ("statusline-last.json", NO_LIMITS), "Codex": ("codex-limit-last.json", NO_CODEX_LIMITS)}
FILE_PROBLEMS = {"missing": "not found", "refused": "can't be read", "unreadable": "can't be read"}  # D-031
COLUMNS = ("Input", "Output", "Cache write", "Cache read", "Total")  # the store's order for its five sums
TOKEN_ROWS = (("Input", 0), ("Output", 1), ("Cache read", 3), ("Cache write", 2))  # label, index into the sums
NO_WEEK_TOKENS = "No tokens in this week"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")  # fixed, as DAYS
WEEK, DAY = timedelta(days=7), timedelta(days=1)
GROUPS = ("Model + effort", "Harness", "Project")  # the graph's Group by choices; the first is the default
HARNESSES = {"claude-code": "Claude Code", "pi": "Pi"}
FILTERS = ("Model", "Effort", "Harness")  # the Projects tab's filters, in store.tokens_by_day's column order
# Qt Charts does not take style.qss, so the graph's colours from the palette are here (AID-023).
TEXT, MUTED, LINE = "#e8eaf0", "#8b93a7", "#2a2e38"
LINE_COLORS = ("#7c8cff", "#ffb547", TEXT, MUTED)  # accent, amber, text, muted, largest week total first
LINE_STYLES = (Qt.PenStyle.SolidLine, Qt.PenStyle.DashLine, Qt.PenStyle.DotLine)  # each round of the colours
FIVE_HOUR_ALERTS = (75, 50, 25, 10, 5)  # percent of Claude's 5-hour limit left (issue #9, D-078)
CLOSE_TEXTS = ("Hide Headroom to the tray", "Quit Headroom")  # Settings' names for CLOSE_CHOICES, in order
ASK_ON_CLOSE = "Ask the next time the window is closed"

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


def reset_note(resets_at: datetime, now: datetime) -> str:
    at = resets_at.astimezone()
    if resets_at <= now:
        return f"Reset at {at:%H:%M}, no reading since"  # D-031
    days, minutes = divmod(int((resets_at - now).total_seconds()) // 60, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    wait = f"{days}d {hours}h" if days else f"{hours}h {minutes}m"
    return f"Resets {at:%H:%M (%Y-%m-%d)}, in {wait}"


def limit_view(
    agent: str, reading: LimitReading | None, file_state: str, now: datetime
) -> tuple[str, int, str, str, str]:
    """Value, bar percent, note, limit-file line, and stamp for one of an agent's limit cards (D-030, D-031)."""
    file_name, no_data = LIMIT_FILES[agent]
    file_line = f"{file_name} {FILE_PROBLEMS[file_state]}" if file_state in FILE_PROBLEMS else ""
    if reading is None:
        return "—", 0, no_data, file_line, ""
    percent = round(reading.used_percentage)
    return f"{percent}%", percent, reset_note(reading.resets_at, now), file_line, stamp(reading.updated_at)


def percent_left(reading: LimitReading) -> int:
    """What is left of a limit, as the cards show it: 100 less their rounded percent used."""
    return 100 - round(reading.used_percentage)


def tray_tip(limits: dict[str, LimitReading | None]) -> str:
    lines = ["Headroom"]
    for window, name in (("five_hour", "5-hour"), ("seven_day", "Weekly")):
        reading = limits.get(window)
        lines.append(f"{name}: {percent_left(reading)}% left" if reading else f"{name}: no data yet")
    return "\n".join(lines)


class FiveHourAlerts:
    """Which 5-hour alert to send: each threshold once per 5-hour window, which is one resets_at, and only the lowest
    when a reading passes several (D-080). Kept in memory only, so a restart alerts once for the lowest passed
    (AID-049)."""

    def __init__(self) -> None:
        # Each window's lowest threshold sent, by reset time, so readings that move between two reset times still
        # ahead alert once per window (AID-053).
        self._lowest_sent: dict[datetime, int] = {}

    def due(self, reading: LimitReading | None, now: datetime) -> int | None:
        """The threshold to alert for now, or None."""
        # A reading kept after its reset (D-026) no longer says what is left.
        if reading is None or reading.resets_at <= now:
            return None
        # A window whose reset has passed takes no more readings, so it is forgotten and memory stays small.
        self._lowest_sent = {resets_at: sent for resets_at, sent in self._lowest_sent.items() if resets_at > now}
        lowest = self._lowest_sent.get(reading.resets_at, 101)  # 101: a reset time not seen before is a new window
        passed = [limit for limit in FIVE_HOUR_ALERTS if percent_left(reading) <= limit < lowest]
        if not passed:
            return None
        self._lowest_sent[reading.resets_at] = min(passed)
        return min(passed)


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


def project_label(folder: str, cwd: str | None) -> str:
    """A project's cwd; the archive folder name when the cwd is unknown."""
    return folder if cwd is None else cwd


def filter_label(label: str) -> str:
    """A value as a filter lists it. One that is "All", or starts with a quote mark, is quoted with its quote marks
    doubled, as in CSV, so no value reads as the wildcard All or as another value (PR #16 reviews 1 and 2)."""
    if label == "All" or label.startswith('"'):
        return '"' + label.replace('"', '""') + '"'
    return label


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


def project_days(rows: list, chosen: tuple[str | None, str | None, str | None]) -> list:
    """The Projects tab's rows from the store.tokens_by_day rows whose model, effort, and harness are the chosen ones
    (None matches any): per project, its key, cwd, five sums, and (day, five sums) for each day, newest first.
    Largest total first, then by key, as store.tokens_by_project. A project or day with no matching tokens is left
    out (AID-030, AID-031)."""
    projects: dict[str, tuple[str | None, list[int], dict[date, list[int]]]] = {}
    for day, model, effort, harness, folder, cwd, *sums in rows:
        if sums[4] == 0:  # a row of zero counts is stored but holds no token (AID-031); counts are never negative
            continue
        if any(want is not None and want != key for want, key in zip(chosen, (model, effort, harness))):
            continue
        _, total, days = projects.setdefault(folder, (cwd, [0] * 5, {}))
        for counts in (total, days.setdefault(day, [0] * 5)):
            counts[:] = [a + b for a, b in zip(counts, sums)]
    shown = [(folder, cwd, total, sorted(days.items(), reverse=True)) for folder, (cwd, total, days) in projects.items()]
    return sorted(shown, key=lambda project: (-project[2][4], project[0]))


def nothing_tracked(refresh: Refresh | None, tracked: set[str]) -> bool:
    """True when there are projects but the owner tracks none of them, so Tokens and Projects say how to choose some
    (D-086, AID-063). With no project at all, or a tracked one with no tokens yet, they say there is no token data
    instead."""
    if refresh is None:
        return False
    known = {row[0] for row in refresh.by_project} | {folder for folder, _ in refresh.projects}
    return bool(known) and not known & tracked


def project_choices(projects: list, by_project: list, by_day: list) -> list[tuple[str, str | None, date | None]]:
    """Every project seen, for Choose projects: those with token rows (store.tokens_by_project) and those with only a
    saved path (store.project_paths, AID-066). Each as its key, its cwd if known, and its last-used local day, the
    latest of its store.tokens_by_day days (None without one). Newest first, then by key (AID-063)."""
    last: dict[str, date] = {}
    for day, _, _, _, folder, *_ in by_day:
        last[folder] = max(day, last.get(folder, day))
    cwds = {folder: cwd for folder, cwd, *_ in by_project}
    cwds.update(projects)  # the same path where both have one
    choices = sorted((folder, cwd, last.get(folder)) for folder, cwd in cwds.items())
    return sorted(choices, key=lambda choice: choice[2] or date.min, reverse=True)  # stable, so keys stay in order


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


def limit_card(agent: str, title: str, window: str) -> tuple[QFrame, Show]:
    name = f"{agent} {title.lower()}"  # "Codex weekly usage": the agent is in the row's heading, not the title
    card, layout = new_card(title)
    card.setAccessibleName(name)
    value = QLabel(objectName="bigValue")
    bar = QProgressBar(textVisible=False, accessibleName=f"{name}, percent used", objectName=BAR_NAMES[window])
    note, file_line = QLabel(objectName="muted"), QLabel(objectName="muted")
    for widget in (value, bar, note, file_line):
        layout.addWidget(widget)
    updated = add_updated(layout)

    def show(refresh: Refresh | None, now: datetime) -> None:
        if refresh is None:
            readings, state = {}, ""
        elif agent == "Claude":
            readings, state = refresh.limits, refresh.limit_file_state
        else:
            readings, state = refresh.codex_limits, refresh.codex_file_state
        texts = limit_view(agent, readings.get(window), state, now)
        value.setText(texts[0])
        bar.setValue(texts[1])
        note.setText(texts[2])
        set_text(file_line, texts[3])
        set_text(updated, texts[4])

    return card, show


def token_card(tracked: set[str]) -> tuple[QFrame, Show]:
    """The tracked projects' all-time totals, from their store.tokens_by_project rows (AID-063)."""
    card, layout = new_card("Token totals")
    total, empty = QLabel(objectName="bigValue"), QLabel(objectName="muted")
    layout.addWidget(total)
    layout.addWidget(empty)
    rows = add_rows(layout, [name for name, _ in TOKEN_ROWS])
    updated = add_updated(layout)

    def show(refresh: Refresh | None, now: datetime) -> None:
        projects = [row[2:] for row in refresh.by_project if row[0] in tracked] if refresh else []
        sums = [sum(column) for column in zip(*projects)]
        total.setText(compact(sums[4]) if projects else "—")
        set_text(empty, "" if projects else NO_TRACKED if nothing_tracked(refresh, tracked) else NO_TOKENS)
        for (_, value), (_, index) in zip(rows, TOKEN_ROWS):
            value.setText(compact(sums[index]) if projects else "—")
        set_text(updated, stamp(refresh.refreshed_at) if refresh and refresh.refreshed_at else "")

    return card, show


class ProjectTree(QTreeWidget):
    """The Projects tab's table: a row per project, which a click or Enter opens into a row per day and closes again.
    Right and Left open and close it too; those come from Qt (AID-029)."""

    def __init__(self):
        super().__init__(accessibleName="Projects")
        self.setHeaderLabels(["Project", *COLUMNS])
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)  # as the table it replaced
        self.setExpandsOnDoubleClick(False)  # a click opens or closes, so a double click would do both
        self.itemClicked.connect(self.toggle)
        header = self.header()
        header.setStretchLastSection(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)  # as the table's headers
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)

    def toggle(self, item: QTreeWidgetItem) -> None:
        if item.parent() is None:  # a project; a day row has nothing to open
            item.setExpanded(not item.isExpanded())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentItem() is not None:
            self.toggle(self.currentItem())
        else:
            super().keyPressEvent(event)


def tree_items(tree: QTreeWidget) -> Iterator[QTreeWidgetItem]:
    """Every row: each project, then its days."""
    for index in range(tree.topLevelItemCount()):
        project = tree.topLevelItem(index)
        yield project
        yield from (project.child(row) for row in range(project.childCount()))


def tree_key(item: QTreeWidgetItem) -> tuple[str, str | None]:
    """A row's key: its project's key, and a day row's date too."""
    parent = item.parent()
    if parent is None:
        return item.data(0, Qt.ItemDataRole.UserRole), None
    return parent.data(0, Qt.ItemDataRole.UserRole), item.text(0)


def tree_row(parent: QTreeWidget | QTreeWidgetItem, label: str, sums: list[int]) -> QTreeWidgetItem:
    item = QTreeWidgetItem(parent, [label, *(f"{n:,}" for n in sums)])
    for column in range(1, item.columnCount()):  # numbers line up on the right
        item.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return item


def fill_tree(tree: QTreeWidget, projects: list) -> None:
    """Replace the rows with project_days' projects. Open projects, selected rows, and the current row stay by key
    wherever they move and whatever their text becomes; keys that are gone drop out (AID-029). The current row is
    where the arrow keys move from."""
    expanded = {tree_key(item) for item in tree_items(tree) if item.isExpanded()}
    selected = {tree_key(item) for item in tree.selectedItems()}
    current = tree.currentItem()
    current_key, column = (tree_key(current), tree.currentColumn()) if current is not None else (None, 0)
    tree.clear()
    for folder, cwd, sums, days in projects:
        project = tree_row(tree, project_label(folder, cwd), sums)
        project.setData(0, Qt.ItemDataRole.UserRole, folder)
        for day, day_sums in days:
            tree_row(project, day.isoformat(), day_sums)
    for item in tree_items(tree):
        key = tree_key(item)
        if key in expanded:
            item.setExpanded(True)
        if key in selected:
            item.setSelected(True)
        if key == current_key:
            tree.setCurrentItem(item, column, QItemSelectionModel.SelectionFlag.NoUpdate)


def new_page() -> tuple[QWidget, QGridLayout]:
    page = QWidget()
    grid = QGridLayout(page)
    grid.setContentsMargins(20, 8, 20, 20)
    grid.setSpacing(16)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    grid.setRowStretch(1, 1)
    return page, grid


class HomeArea(QScrollArea):
    """Home's scroll area. Only its height scrolls: its page's minimum width is still the window's (AID-050)."""

    def minimumSizeHint(self) -> QSize:
        width = self.widget().minimumSizeHint().width() + self.verticalScrollBar().sizeHint().width()
        return QSize(width + 2 * self.frameWidth(), super().minimumSizeHint().height())


def home_page() -> tuple[QWidget, list[Show]]:
    """A row of 5-hour and weekly cards under "Claude", and one under "Codex" (D-066, D-085)."""
    page, grid = new_page()
    grid.setRowStretch(1, 0)
    # AID-055, AID-058: cards in a row share its height, the tallest card's size hint. No card stretches into the
    # spare page height: the empty row below takes it.
    grid.setRowStretch(4, 1)
    shows = []
    for row, agent in ((0, "Claude"), (2, "Codex")):
        grid.addWidget(QLabel(agent, objectName="cardTitle"), row, 0, 1, 2)
        for column, (title, window) in enumerate((("5-hour usage", "five_hour"), ("Weekly usage", "seven_day"))):
            card, show = limit_card(agent, title, window)
            grid.addWidget(card, row + 1, column)
            shows.append(show)
    # AID-045: a short screen scrolls Home rather than cutting off its bottom cards. With no frame or fill, the
    # window's background shows through as before. Tab reaches it so the keys can scroll it, but a click does not
    # focus it, so clicks still reach MainWindow and clear the focus (AID-050).
    scroll = HomeArea(
        widgetResizable=True, frameShape=QFrame.Shape.NoFrame, focusPolicy=Qt.FocusPolicy.TabFocus,
        horizontalScrollBarPolicy=Qt.ScrollBarPolicy.ScrollBarAlwaysOff, accessibleName="Home", objectName="home",
    )
    scroll.setWidget(page)
    scroll.viewport().setAutoFillBackground(False)
    page.setAutoFillBackground(False)  # setWidget turns it on
    return scroll, shows


def week_card(tracked: set[str]) -> tuple[QFrame, Show]:
    """A line graph of one weekly limit window's tracked tokens per day, one line per group (D-069, AID-063). The rows
    come with each refresh, so choosing a grouping or another week only redraws (AID-022, AID-024)."""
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
    anchor, rows, weeks_back = None, [], 0  # the shown refresh's tracked slices, and the week shown, as weeks back
    note = NO_WEEK_TOKENS  # what an empty week says

    def draw() -> None:
        lines = week_lines(rows, weeks_back, group.currentText())
        start = anchor - WEEK * (weeks_back + 1)
        week = week_title(start)
        title.setText(week)
        view.setAccessibleName(f"Tokens per day, {week}, by {group.currentText()}")
        back.setEnabled(weeks_back < oldest_week(rows))
        forward.setEnabled(weeks_back > 0)
        view.setVisible(bool(lines))
        set_text(empty, "" if lines else note)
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
        nonlocal anchor, rows, note, weeks_back
        anchor, rows = refresh.by_slice if refresh else (now, [])  # before a refresh, the week ends now
        rows = [row for row in rows if row[4] in tracked]
        # Untracking can take away the week shown: stay in the history left (PR #31 review R4).
        weeks_back = min(weeks_back, oldest_week(rows))
        note = NO_TRACKED if nothing_tracked(refresh, tracked) else NO_WEEK_TOKENS
        draw()

    back.clicked.connect(lambda: step(1))
    forward.clicked.connect(lambda: step(-1))
    group.currentIndexChanged.connect(lambda _: draw())
    return card, show


def tokens_page(tracked: set[str]) -> tuple[QWidget, list[Show]]:
    page, grid = new_page()
    card, show_card = token_card(tracked)
    graph, show_graph = week_card(tracked)
    grid.addWidget(card, 0, 0)
    grid.addWidget(graph, 1, 0, 1, 2)
    return page, [show_card, show_graph]


def projects_page(tracked: set[str], choose: Callable[[], None]) -> tuple[QWidget, list[Show]]:
    """A row per tracked project that opens into a row per day, narrowed by the Model, Effort, and Harness filters.
    The rows come with each refresh, so a filter change only redraws (AID-028, AID-030). Choose projects calls choose
    (D-086, AID-063)."""
    page, grid = new_page()
    # Tab focus only, as the graph's Group by list.
    filters = [QComboBox(accessibleName=name, focusPolicy=Qt.FocusPolicy.TabFocus) for name in FILTERS]
    controls = QHBoxLayout()
    for name, box in zip(FILTERS, filters):
        controls.addWidget(QLabel(name, objectName="muted"))
        controls.addWidget(box)
    controls.addStretch()
    pick = QPushButton("Choose projects", accessibleName="Choose projects", focusPolicy=Qt.FocusPolicy.TabFocus)
    pick.clicked.connect(choose)
    controls.addWidget(pick)
    empty = QLabel(objectName="muted")
    top = QVBoxLayout()
    top.addLayout(controls)
    top.addWidget(empty)
    tree = ProjectTree()
    grid.addLayout(top, 0, 0, 1, 2)
    grid.addWidget(tree, 1, 0, 1, 2)
    rows, note = [], NO_TOKENS  # the shown refresh's tracked store.tokens_by_day rows, and what none of them says

    def draw() -> None:
        chosen = tuple(box.currentData() for box in filters)
        projects = project_days(rows, chosen)
        filtered = any(value is not None for value in chosen)
        set_text(empty, "" if projects else NO_MATCH if filtered else note)
        tree.setVisible(bool(projects))
        fill_tree(tree, projects)

    def show(refresh: Refresh | None, now: datetime) -> None:
        nonlocal rows, note
        rows = [row for row in refresh.by_day if row[4] in tracked] if refresh else []
        note = NO_TRACKED if nothing_tracked(refresh, tracked) else NO_TOKENS
        for index, box in enumerate(filters):
            chosen = box.currentData()
            with QSignalBlocker(box):  # one redraw below, not one per change
                box.clear()
                box.addItem("All")  # no data: matches every row
                for value in sorted({row[1 + index] for row in rows if row[-1] > 0}):  # values with tokens (AID-031)
                    label = HARNESSES.get(value, value) if FILTERS[index] == "Harness" else value
                    box.addItem(filter_label(label), value)  # the data stays the value, for matching
                box.setCurrentIndex(max(box.findData(chosen), 0))  # a value that is gone goes back to All
        draw()

    for box in filters:
        box.currentIndexChanged.connect(lambda _: draw())
    return page, [show]


class MainWindow(QMainWindow):
    """Puts each refresh on screen. Its slots are queued from the worker's signals, so they run on the UI thread."""

    close_choice_chosen = Signal(str)  # the owner's answer, queued to the worker, which saves it (AID-048)
    tracked_projects_chosen = Signal(object)  # the tracked keys, sorted, queued to the worker to save (AID-063)

    def __init__(self, banner: QLabel, shows: list[Show]):
        super().__init__()
        self._banner = banner
        self._shows = shows
        self._last: Refresh | None = None  # the last good refresh, drawn again when one fails
        self._reading = QTimer(self, singleShot=True)  # started by a refresh in progress, stopped when it ends
        self._reading.timeout.connect(self._show_reading)
        self.tray: QSystemTrayIcon | None = None  # None with no system tray: closing quits (AID-049)
        self.close_choice = ""  # not answered until the worker's load arrives or the owner answers (AID-048)
        # The tracked projects' keys, none until the worker's load arrives (D-086). The pages hold this set, so it is
        # only ever changed in place.
        self.tracked: set[str] = set()
        self._quitting = False

    # Pages, cards, and labels ignore clicks, so a click on any of them lands here.
    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Hide to the tray or quit, as the owner chose. The first close asks (D-079); with no tray it quits."""
        if self.tray is not None and not self._quitting:
            if not self.close_choice:
                answer = ask_close_choice(self)
                if answer is None:  # dismissed: the window stays and nothing is saved (AID-049)
                    event.ignore()
                    return
                self.set_close_choice(answer)
            if self.close_choice == "hide":
                event.ignore()
                self.hide()
                return
        event.accept()
        if not self._quitting:
            self.quit_app()

    def quit_app(self) -> None:
        self._quitting = True  # so the window, closed on the way out, neither asks nor hides
        # At once: the worker is stopped after the event loop ends, and an icon left meanwhile could not answer
        # (AID-056).
        self.hide()
        if self.tray is not None:
            self.tray.hide()
        QApplication.quit()

    @Slot(str)
    def show_close_choice(self, choice: str) -> None:
        """The worker's saved close choice. An answer given before it arrived stands."""
        if not self.close_choice:
            self.close_choice = choice

    def set_close_choice(self, choice: str) -> None:
        """Use the owner's answer from now on, and have the worker save it."""
        self.close_choice = choice
        self.close_choice_chosen.emit(choice)

    @Slot(object)
    def show_tracked_projects(self, keys: list[str]) -> None:
        """The worker's saved tracked projects. It sends them before its first refresh, so before any can be ticked."""
        self.tracked.clear()
        self.tracked.update(keys)
        self._draw(self._last)

    def set_tracked(self, key: str, tracked: bool) -> None:
        """Track or untrack a project, redraw the pages at once, and have the worker save the set (AID-063). A key no
        project has now stays tracked, in case it comes back."""
        if tracked:
            self.tracked.add(key)
        else:
            self.tracked.discard(key)
        self._draw(self._last)
        self.tracked_projects_chosen.emit(sorted(self.tracked))

    @Slot(object)
    def show_refresh(self, refresh: Refresh) -> None:
        self._last = refresh
        self._draw(refresh)
        if refresh.in_progress:  # the banner keeps its lines until the refresh ends; a long one gets a note (AID-062)
            if not self._reading.isActive():
                self._reading.start(READING_NOTE_MS)
            return
        self._reading.stop()
        failed = refresh.archive_error is not None
        set_text(self._banner, banner_text(refresh.format_problems, failed, refresh.copy_failures))

    @Slot(str)
    def show_failure(self, error_type: str) -> None:
        # The error type is already in the log; the screen gets a safe message only. The last good data is drawn
        # again, so its numbers and stamps stay while time-based text such as a reset countdown moves on.
        self._reading.stop()
        self._draw(self._last)
        problems, copy_failures = (self._last.format_problems, self._last.copy_failures) if self._last else (0, 0)
        set_text(self._banner, banner_text(problems, True, copy_failures))

    def _show_reading(self) -> None:
        """Add the READING note under the banner's lines; the refresh's end sets them again without it."""
        set_text(self._banner, "\n".join(filter(None, (self._banner.text(), READING))))

    def _draw(self, refresh: Refresh | None) -> None:
        now = datetime.now(UTC)
        for show in self._shows:
            show(refresh, now)


def bring_up(widget: QWidget) -> None:
    """Show a window, also one hidden to the tray or minimized, in front."""
    widget.showNormal()
    widget.raise_()
    widget.activateWindow()


def ask_close_choice(parent: QWidget) -> str | None:
    """The first-close question (D-079): "hide", "quit", or None when Esc or its close button dismisses it."""
    box = QMessageBox(
        QMessageBox.Icon.Question,
        "Headroom",
        "When you close the window, should Headroom keep running in the system tray, or quit?",
        parent=parent,
        informativeText="Headroom remembers your answer. To change it, choose Settings in the tray icon's menu.",
    )
    answers = {
        box.addButton("Hide to tray", QMessageBox.ButtonRole.AcceptRole): "hide",
        box.addButton("Quit", QMessageBox.ButtonRole.DestructiveRole): "quit",
    }
    box.addButton(QMessageBox.StandardButton.Cancel)  # what Esc and the close button pick
    box.exec()
    return answers.get(box.clickedButton())


def settings_window(window: MainWindow) -> Callable[[], None]:
    """Builds the small Settings window, and returns what opens it on the current close choice (D-079)."""
    dialog = QDialog(window, windowTitle="Headroom settings")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)
    layout.addWidget(QLabel("When the window is closed", objectName="cardTitle"))
    choice = QComboBox(accessibleName="When the window is closed", placeholderText=ASK_ON_CLOSE)
    choice.addItems(CLOSE_TEXTS)
    # Opening sets the box with its signals blocked, so only the owner's picks are saved.
    choice.currentIndexChanged.connect(lambda index: window.set_close_choice(CLOSE_CHOICES[index]))
    layout.addWidget(choice)

    def open_settings() -> None:
        with QSignalBlocker(choice):
            choice.setCurrentIndex(CLOSE_CHOICES.index(window.close_choice) if window.close_choice else -1)
        bring_up(dialog)

    return open_settings


def project_picker(window: MainWindow) -> tuple[Callable[[], None], Show]:
    """Builds the small Choose projects window: every project seen, with its folder and last-used day, newest first,
    ticked when tracked. A tick applies at once (D-086, AID-063). Returns what opens it, and its Show, which relists
    the projects when a refresh or the saved set changes them."""
    dialog = QDialog(window, windowTitle="Choose projects")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)
    layout.addWidget(QLabel("Tokens and Projects count only the ticked projects", objectName="cardTitle"))
    projects = QTreeWidget(accessibleName="Choose projects", rootIsDecorated=False)
    projects.setHeaderLabels(["Project", "Last used"])
    projects.header().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    layout.addWidget(projects)
    key = Qt.ItemDataRole.UserRole

    def listed() -> list[tuple[str, str, str, bool]]:
        items = (projects.topLevelItem(index) for index in range(projects.topLevelItemCount()))
        return [(item.data(0, key), item.text(0), item.text(1), item.checkState(0) == Qt.CheckState.Checked)
                for item in items]

    def show(refresh: Refresh | None, now: datetime) -> None:
        choices = project_choices(refresh.projects, refresh.by_project, refresh.by_day) if refresh else []
        rows = [(folder, project_label(folder, cwd), day.isoformat() if day else "", folder in window.tracked)
                for folder, cwd, day in choices]
        # A tick redraws every page from its own itemChanged, and the list already shows it: clearing the list
        # there would delete the item being ticked.
        if rows == listed():
            return
        current = projects.currentItem()
        current_key = current.data(0, key) if current is not None else None
        with QSignalBlocker(projects):  # only the owner's ticks are tracked and saved
            projects.clear()
            for folder, label, day, ticked in rows:
                item = QTreeWidgetItem(projects, [label, day])
                item.setData(0, key, folder)
                item.setCheckState(0, Qt.CheckState.Checked if ticked else Qt.CheckState.Unchecked)
                if folder == current_key:
                    projects.setCurrentItem(item)

    projects.itemChanged.connect(
        lambda item: window.set_tracked(item.data(0, key), item.checkState(0) == Qt.CheckState.Checked)
    )
    return lambda: bring_up(dialog), show


def tray_menu(window: MainWindow) -> QMenu:
    menu = QMenu(window)
    menu.addAction("Show Headroom", lambda: bring_up(window))
    menu.addAction("Settings", settings_window(window))
    menu.addAction("Quit", window.quit_app)
    return menu


def tray_show(tray: QSystemTrayIcon) -> Show:
    """The tray's tooltip and Claude's 5-hour alerts, from the readings the window already gets (AID-049)."""
    alerts = FiveHourAlerts()

    def show(refresh: Refresh | None, now: datetime) -> None:
        limits = refresh.limits if refresh else {}
        tray.setToolTip(tray_tip(limits))
        five_hour = limits.get("five_hour")
        if alerts.due(five_hour, now):
            tray.showMessage(
                f"{percent_left(five_hour)}% of Claude's 5-hour limit left",
                reset_note(five_hour.resets_at, now),
                QSystemTrayIcon.MessageIcon.Warning,
            )

    return show


def frame_fit(free: QRect, frame: QRect, size: QSize) -> tuple[QPoint, QSize]:
    """Where a window's frame goes and its inside size, so the whole frame, title bar included, lies in the screen's
    free area (AID-050). A frame that fits keeps its place and size."""
    margins = frame.size() - size
    size = size.boundedTo(free.size() - margins)
    outside = size + margins
    x = max(free.left(), min(frame.left(), free.left() + free.width() - outside.width()))
    y = max(free.top(), min(frame.top(), free.top() + free.height() - outside.height()))
    return QPoint(x, y), size


def fit_to_screen(window: QWidget) -> None:
    """Call once the window is shown, when its frame is known."""
    position, size = frame_fit(window.screen().availableGeometry(), window.frameGeometry(), window.size())
    window.resize(size)
    window.move(position)


def build_main_window() -> MainWindow:
    banner = QLabel(objectName="banner", wordWrap=True)
    shows = []
    window = MainWindow(banner, shows)
    choose, show_choices = project_picker(window)
    tabs = QTabWidget(documentMode=True)
    pages = (
        ("Home", home_page),
        ("Tokens", lambda: tokens_page(window.tracked)),
        ("Projects", lambda: projects_page(window.tracked, choose)),
    )
    for name, build in pages:
        page, page_shows = build()
        tabs.addTab(page, name)
        shows += page_shows
    shows.append(show_choices)

    central = QWidget()
    layout = QVBoxLayout(central)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(banner)
    layout.addWidget(tabs)

    window.setWindowTitle("Headroom")
    window.setCentralWidget(central)
    # AID-055: every page fits in less than the 920x640 from before AID-045, so that stays the floor. Within the
    # screen's free area, as before.
    window.resize(QSize(920, 640).boundedTo(QGuiApplication.primaryScreen().availableGeometry().size()))
    if QSystemTrayIcon.isSystemTrayAvailable():
        # The icon __main__.py loaded for the window, so headroom.ico is never read again (AID-049).
        window.tray = QSystemTrayIcon(QApplication.windowIcon(), window)
        window.tray.setContextMenu(tray_menu(window))
        # A click or double click on the icon does what the menu's Show Headroom does (AID-056).
        clicks = (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
        window.tray.activated.connect(lambda reason: bring_up(window) if reason in clicks else None)
        shows.append(tray_show(window.tray))
        window.tray.show()
    else:
        log.info("No system tray, so closing the window quits and no alerts are shown")
    now = datetime.now(UTC)
    for show in shows:
        show(None, now)  # the no-data state until the first refresh arrives
    set_text(banner, "")
    # Start with no tab focused, so the focus outline appears only after Tab is pressed.
    window.setFocus()
    # The tab bar keeps its own clicks, so they never reach MainWindow.
    tabs.tabBarClicked.connect(lambda: window.setFocus())
    return window
