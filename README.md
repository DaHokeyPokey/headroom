# usageapp

A personal Windows desktop app for tracking Claude usage. It is planned to show 5-hour and weekly limit usage and Claude Code token counts, in total and per project, and to keep a local archive of Claude Code sessions.

## Status

Early development. The main window and a styled Home page are built, but every number on screen is a hard-coded sample. The app does not read any real usage data yet.

## Requirements

- Windows
- Python 3.13
- [uv](https://docs.astral.sh/uv/)

## Setup and run

```text
uv sync
uv run python -m usageapp
```

## Project layout

- `src/usageapp/window.py`: main window, pages, and the sample numbers
- `src/usageapp/style.qss`: all colors, fonts, and rounded corners
- `tests/`: tests, none yet

## Keyboard

Press Tab to focus the tab bar, then use the Left and Right arrow keys to switch tabs. A mouse click clears the focus outline.

## Privacy

Once real data is connected, the app will read only `statusline-last.json` and the `projects/` folder under `~/.claude`. It will never open the Claude login credentials, and it uses no external services. All app data stays on your machine in `%LOCALAPPDATA%\usageapp\`.
