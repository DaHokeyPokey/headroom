from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QMainWindow,
    QProgressBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

# Made-up numbers so the owner can judge the look. Story 003 replaces them.
SAMPLE_USAGE = {
    "5-hour usage": (62, "Resets in 2h 14m"),
    "Weekly usage": (38, "Resets Monday 9:00 AM"),
}
SAMPLE_LIMITS_UPDATED = "Last Updated: 14:41 (2026-11-10)"
SAMPLE_TOKENS_UPDATED = "Last Updated: 14:35 (2026-11-10)"
SAMPLE_TOKEN_TOTAL = "22.4M"
SAMPLE_TOKENS = {
    "Input": "1.2M",
    "Output": "384K",
    "Cache read": "18.6M",
    "Cache write": "2.2M",
}
SAMPLE_PROJECTS = {
    "project-alpha": "11.9M",
    "project-beta": "7.3M",
    "project-gamma": "3.2M",
}


def new_card(title: str) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame(objectName="card", accessibleName=title)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(10)
    layout.addWidget(QLabel(title, objectName="cardTitle"))
    return card, layout


def add_updated(layout: QVBoxLayout, updated: str) -> None:
    layout.addStretch()
    layout.addWidget(QLabel(updated, objectName="updated"))


def usage_card(title: str, percent: int, note: str, updated: str) -> QFrame:
    card, layout = new_card(title)
    layout.addWidget(QLabel(f"{percent}%", objectName="bigValue"))
    layout.addWidget(
        QProgressBar(
            value=percent,
            textVisible=False,
            accessibleName=f"{title}, percent used",
        )
    )
    layout.addWidget(QLabel(note, objectName="muted"))
    add_updated(layout, updated)
    return card


def add_rows(layout: QVBoxLayout, rows: dict[str, str]) -> None:
    grid = QGridLayout()
    grid.setColumnStretch(0, 1)
    for index, (name, value) in enumerate(rows.items()):
        grid.addWidget(QLabel(name, objectName="muted"), index, 0)
        grid.addWidget(QLabel(value), index, 1, Qt.AlignmentFlag.AlignRight)
    layout.addLayout(grid)


def home_page() -> QWidget:
    page = QWidget()
    grid = QGridLayout(page)
    grid.setContentsMargins(20, 8, 20, 20)
    grid.setSpacing(16)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    grid.setRowStretch(1, 1)

    for column, (title, (percent, note)) in enumerate(SAMPLE_USAGE.items()):
        grid.addWidget(
            usage_card(title, percent, note, SAMPLE_LIMITS_UPDATED), 0, column
        )

    tokens, layout = new_card("Token totals")
    layout.addWidget(QLabel(SAMPLE_TOKEN_TOTAL, objectName="bigValue"))
    add_rows(layout, SAMPLE_TOKENS)
    add_updated(layout, SAMPLE_TOKENS_UPDATED)
    grid.addWidget(tokens, 1, 0)

    projects, layout = new_card("Top projects")
    add_rows(layout, SAMPLE_PROJECTS)
    add_updated(layout, SAMPLE_TOKENS_UPDATED)
    grid.addWidget(projects, 1, 1)
    return page


def placeholder_page(name: str) -> QLabel:
    return QLabel(
        f"{name} details will appear here.",
        objectName="muted",
        alignment=Qt.AlignmentFlag.AlignCenter,
    )


class MainWindow(QMainWindow):
    # Pages, cards, and labels ignore clicks, so a click on any of them lands here.
    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()


def build_main_window() -> QMainWindow:
    tabs = QTabWidget(documentMode=True)
    tabs.addTab(home_page(), "Home")
    for name in ("Limits", "Tokens", "Projects"):
        tabs.addTab(placeholder_page(name), name)

    window = MainWindow()
    window.setWindowTitle("usageapp")
    window.setCentralWidget(tabs)
    window.resize(920, 640)
    # Start with no tab focused, so the focus outline appears only after Tab is pressed.
    window.setFocus()
    # The tab bar keeps its own clicks, so they never reach MainWindow.
    tabs.tabBarClicked.connect(lambda: window.setFocus())
    return window
