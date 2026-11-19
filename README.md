# usageapp

A personal Windows desktop app for tracking Claude usage. It shows 5-hour and weekly limit usage and Claude Code token counts, in total and per project, and keeps a local archive of Claude Code sessions.

## Status

Early development. The Home, Limits, Tokens, and Projects pages show real data. A background refresh archives sessions, stores token counts, and reads limits when the app starts and every minute after that. It has run on real sessions, and its token totals match a separate count. Version 0.1.0 is on the repo's Releases page as a single `usageapp.exe`.

## Requirements

- Windows
- To run from source or build the .exe: Python 3.13 and [uv](https://docs.astral.sh/uv/)

## Setup and run

```text
uv sync
uv run python -m usageapp
```

## Build the .exe

```text
uv run --with pyinstaller==6.22.3 pyinstaller --noconfirm --onefile --windowed --name usageapp --paths src --add-data "src/usageapp/style.qss;." src/usageapp/__main__.py
```

This writes `dist\usageapp.exe`, a single file that runs without Python or uv installed. PyInstaller is downloaded only for the build and is not a project dependency. The .exe is not signed, so Windows SmartScreen warns before the first start. It unpacks itself to a temporary folder on every start, so it opens a few seconds slower than `uv run`.

## Project layout

- `src/usageapp/window.py`: main window, the four pages, and how numbers, times, and empty states are shown
- `src/usageapp/style.qss`: all colors, fonts, and rounded corners
- `src/usageapp/paths.py`: where session files and app data live, and the link check
- `src/usageapp/archive.py`: copies Claude Code session files into the local archive, never deleting from it
- `src/usageapp/sessions.py`: turns archived session files into token rows
- `src/usageapp/store.py`: DuckDB tables, the queries behind the totals, and which archived files have been read, so a restart reads only new or changed ones
- `src/usageapp/limits.py`: reads the 5-hour and weekly limits from `statusline-last.json`
- `src/usageapp/worker.py`: the background refresh, which runs the steps above every minute off the interface thread
- `src/usageapp/__main__.py`: startup, the lock that stops a second copy, the log, and the link from the refresh to the window
- `tests/`: `unittest` tests that use only temporary folders and made-up data

## Tests

```text
uv run python -m unittest discover -s tests
```

To look at the pages without touching your real data, point `USERPROFILE` and `LOCALAPPDATA` at temporary folders that hold made-up `.claude` files, then run `.venv\Scripts\python.exe -m usageapp`. Use the venv's Python here, not `uv run`, because uv keeps its own cache under `LOCALAPPDATA`.

## Keyboard

Press Tab to focus the tab bar, then use the Left and Right arrow keys to switch tabs. On the Tokens and Projects pages, press Tab again to move into the table and use the Up and Down arrow keys to move through its rows. A mouse click clears the focus outline.

## Privacy

The app reads only `statusline-last.json` and the `projects/` folder under `~/.claude`. It never opens the Claude login credentials, and it uses no external services. All app data stays on your machine in `%LOCALAPPDATA%\usageapp\`: the session archive, the DuckDB file, the lock file, and a log that holds counts and file names only. The archive can contain secrets from past sessions, so keep that folder out of any Git repo or cloud-synced folder.
