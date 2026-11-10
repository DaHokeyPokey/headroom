import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication

from usageapp.window import build_main_window


def main() -> int:
    app = QApplication(sys.argv)
    # Owner-approved exception to the off-UI-thread rule: read once, before the event loop starts.
    app.setStyleSheet(Path(__file__).with_name("style.qss").read_text(encoding="utf-8"))
    window = build_main_window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
