<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/headroom-wordmark-dark.svg">
  <img alt="Headroom" src="assets/headroom-wordmark.svg">
</picture>

# Headroom

Headroom is a personal Windows desktop app for tracking Claude usage. It shows Claude's and Codex's 5-hour and weekly limit usage and Claude Code and Pi Agent token counts, in total and per project, and keeps a local archive of both tools' sessions.

## Status

Early development. The Home, Tokens, and Projects pages show real data. A background refresh reads limits, archives sessions, and stores token counts when the app starts and every minute after that. It has run on real sessions, and its Claude Code token totals match a separate count. Pi Agent's totals, harness, and effort are not yet checked on real data. For published builds, see the [Releases page](https://github.com/DaHokeyPokey/headroom/releases). Version 0.1.0 was released before the app was named Headroom.

When session lines fail the format check, a strip above the tabs says how many, and `headroom.log` names their files. Lines of only zero (NUL) bytes, which a crash can leave in a session file, are skipped and logged with their file's name instead, so they never show in the strip. Zero bytes at either end of a line are removed before it is read, so a record next to them still counts.

## Requirements

- Windows
- To run from source or build the .exe: Python 3.13 and [uv](https://docs.astral.sh/uv/)

## Setup and run

```text
git clone https://github.com/DaHokeyPokey/headroom.git
cd headroom
uv sync
uv run python -m headroom
```

## Moving from usageapp (v0.1.0)

Headroom was called usageapp up to version 0.1.0. On its first start, Headroom moves your data from `%LOCALAPPDATA%\usageapp` to `%LOCALAPPDATA%\headroom` by renaming the folder, so nothing is copied or deleted. If both folders already exist, Headroom uses the new one and leaves the old one as it is. Close `usageapp.exe` before you start Headroom for the first time: while it is still running, Headroom moves nothing, asks you to close it, and does not start. Once Headroom has started, you can delete `usageapp.exe`.

## First start of a new version

The first start of Headroom, or of a new version, can take several minutes before the token numbers show. Headroom first copies every Claude Code and Pi Agent session file that is not yet in its archive. When the new version reads session files differently, it then reads every archived file again and rebuilds the token counts. The limit cards fill at once, because each refresh reads the two limit files before it copies anything. When a refresh is still running after a few seconds, the strip above the tabs says "Reading session files. Token numbers update when it finishes.", and the note goes when the refresh ends. Later refreshes read only new or changed files, so they are quick.

## Build the .exe

```text
uv run --with pyinstaller==6.22.3 pyinstaller --noconfirm --onefile --windowed --name Headroom --icon src/headroom/headroom.ico --paths src --add-data "src/headroom/style.qss;." --add-data "src/headroom/headroom.ico;." src/headroom/__main__.py
```

This writes `dist\Headroom.exe`, a single file that runs without Python or uv installed. PyInstaller is downloaded only for the build and is not a project dependency. The .exe is not signed, so Windows SmartScreen warns before the first start. It unpacks itself to a temporary folder on every start, so it opens a few seconds slower than `uv run`.

## Project layout

- `src/headroom/window.py`: main window, the three pages, the tray icon with its alerts and menu, the Settings window, Choose projects, and how numbers, times, and empty states are shown
- `src/headroom/style.qss`: colors, fonts, and rounded corners. Qt Charts ignores it, so the Tokens graph's colors are in `window.py`
- `src/headroom/headroom.ico`: the app icon for the window, the taskbar, and the .exe, made from `assets/headroom-icon.svg`
- `src/headroom/paths.py`: where session files and app data live, and the link check
- `src/headroom/archive.py`: copies Claude Code and Pi Agent session files into the local archive, never deleting from it
- `src/headroom/sessions.py`: turns archived session files into token rows, each with its tool (`claude-code` or `pi`) and its effort or thinking level
- `src/headroom/store.py`: DuckDB tables, the queries behind the totals, and which archived files have been read, so a restart reads only new or changed ones
- `src/headroom/limits.py`: reads the 5-hour and weekly limits from Claude Code's `statusline-last.json` and Codex's `codex-limit-last.json`
- `src/headroom/worker.py`: the background refresh, which runs the steps above every minute off the interface thread, and loads and saves the close choice and the tracked projects
- `src/headroom/__main__.py`: startup, the one-time move of v0.1.0's data, the lock that stops a second copy, the log, and the link from the refresh to the window
- `pi/codex-limit-file.js`: the Pi extension that saves Codex's limits for Headroom (see Codex limits from Pi). It is not part of the .exe
- `assets/`: the logo and the README banners, as SVG
- `tests/`: `unittest` tests that use only temporary folders and made-up data

## Tests

```text
uv run python -m unittest discover -s tests
```

To look at the pages without touching your real data, point `USERPROFILE` and `LOCALAPPDATA` at temporary folders that hold made-up `.claude` files, then run `.venv\Scripts\python.exe -m headroom`. Use the venv's Python here, not `uv run`, because uv keeps its own cache under `LOCALAPPDATA`.

The tests for `pi/codex-limit-file.js` run it under Node with a temporary home folder, and are skipped when `node` is not installed.

## Codex limits from Pi

Each Codex reply carries its 5-hour limit, its weekly limit, or both, and Pi Agent 1.10 or newer hands them to extensions. To let Headroom see them, copy `pi/codex-limit-file.js` from this repository into `~/.pi/agent/extensions/` and restart Pi. It needs no other plugin. The extension only listens: when a Codex reply brings new numbers, it saves them to `~/.pi/agent/codex-limit-last.json`, and Headroom reads that file on every refresh and stores the readings next to Claude's. The extension makes no network calls and never reads Pi's login, `auth.json`, your email, or your plan. The Codex numbers update only while you use Codex in Pi. Headroom keeps the last good reading for each window, so a reply that carries only one window leaves the other as it was, and between Codex sessions both stay at their last values. Home shows them in its Codex row.

## Home page

Home shows two rows of limit cards, Claude and Codex, each with a 5-hour card and a weekly card. The all-time token totals are on the Tokens page, and the projects you track are on the Projects page. Each limit card shows the percent used and its bar, when the limit resets and how long until then, and when the reading was last updated. Claude's cards read `statusline-last.json` and Codex's read `codex-limit-last.json`; a card says when its file is not found or can't be read, and keeps its last reading. Before the first reading, a card says how to get one. When a reset time passes with no new reading, the card keeps the last reading and its time and says when the limit reset. On a screen too short for all of Home, Home scrolls.

## Tray, alerts, and closing the window

While Headroom runs, its icon sits in the Windows system tray. Point at it to see how much of Claude's 5-hour and weekly limits is left, from the same readings as Home's Claude cards. Click or double-click it to open Headroom. Right-click it for Show Headroom, which also brings the window back, Settings, and Quit. Quitting hides the window and the tray icon at once. Headroom checks for a stop between files, so the file it is on can finish, and any work left undone is done again the next time Headroom starts.

Headroom sends a Windows notification when Claude's 5-hour limit is down to 75%, 50%, 25%, 10%, and 5% left, counted from the percent used that Home's Claude 5-hour card shows. Each one alerts once per 5-hour window, and the next window starts them over. When Headroom starts, or a reading arrives, already past several of them, it sends one alert, for the lowest, and skips the higher ones for that window. Headroom remembers which alerts it has sent only while it runs, so after a restart it can send the lowest alert that applies again. Alerts come from the readings the refresh already brings, so one can take up to a minute to show. After a 5-hour reset with no new reading, no alert is sent until a new reading arrives. Alerts cover Claude's 5-hour limit only, not the weekly limit or Codex.

The first time you close the window, Headroom asks whether to keep running in the tray or quit, and remembers your answer, also after a restart. Press Esc to keep the window open without answering. To change the answer later, choose Settings in the tray icon's menu. While the window is hidden, starting Headroom again only says that it is already running: click the tray icon instead. If Windows has no system tray, closing the window quits Headroom, and no alerts are shown.

## Tracked projects

Headroom archives and reads every Claude Code and Pi Agent session, but the Tokens and Projects pages count only the projects you track. Every project starts untracked, so until you choose some, both pages say "No projects tracked yet" and point to Choose projects. On the Projects page, Choose projects opens a list of every project Headroom has seen, each with a checkbox, its folder, and, once it has tokens, the last local day it was used, newest first. A project seen only in a Pi Agent session with no replies yet is listed without a day, and you can tick it before its first tokens arrive. Tick a project to add it to both pages, and untick it to take it off; the pages change at once. Headroom remembers your choice in `settings.json`, also after a restart. If that file or its list of projects can't be read, nothing is tracked, and `headroom.log` says so without quoting the file. The limit cards on Home, the tray, and the alerts do not depend on which projects you track.

## Tokens page

The Tokens page shows the tracked projects' all-time token totals and a line graph of tokens per day across one weekly limit window: the 7 days ending at Claude's weekly limit reset, so it lines up with Claude's weekly card on Home. Each day is the 24 hours that start at the reset's time of day, and its total counts input, output, cache read, and cache write tokens, like the total card. Group by draws one line per model and effort (the default), per harness (Claude Code or Pi), or per project, with the largest total first. Previous week and Next week step one week at a time, back to the week of the first token and forward to the current window. Before the app has a weekly limit reading, the graph shows the 7 days ending now. When the last weekly reset has passed with no new reading, the graph moves it forward by whole weeks. When an archive refresh fails, the graph keeps its last good week. In both cases its week can differ from Claude's weekly card.

## Projects page

The Projects page shows each tracked project with tokens and its all-time input, output, cache write, cache read, and total tokens, largest total first. Click a project to open it into one row per local calendar day with tokens, newest first, and click it again to close it. Model, Effort, and Harness narrow every row and total to the tokens that match all three. Each lists All and every value that has tokens in a tracked project, and goes back to All when a refresh no longer has its value.

A project is one real folder. For a Pi Agent session, that is the working folder in its session header. For a Claude Code session file, it is the first working folder its lines record whose path gives the name of the file's Claude Code project folder, where every character but letters and digits becomes `-` and letter case is ignored. Later lines can record a subfolder, which does not change the project, and when two recorded folders both give that name, the first one decides. Paths are compared ignoring letter case, as Windows does, so `D:\Work\App` and `d:\work\app` are one project, named by the path as most recently recorded. A session file that reaches the archive late, such as Pi Agent's sessions when they are copied for the first time, can name it instead, even if it was recorded earlier, until the token rows are next rebuilt in full from the archive. Totals are not affected. Folders that Claude Code gives the same project folder name, such as `D:\work\app` and `D:\work-app`, are two projects. The Tokens page's project lines use the same projects.

A Claude Code session file with no such working folder still counts, whether its lines record no folder at all or only folders that don't give its project folder's name, such as subfolders. When every other file in its Claude Code project folder that has one has the same folder, it counts under that folder. Otherwise, when they have different folders or none, it counts as a project of its own, named after the Claude Code project folder, such as `D--work-app`.

## Keyboard

Press Tab to focus the tab bar, then use the Left and Right arrow keys to switch between Home, Tokens, and Projects. On Home, press Tab again to reach the page, where the Up and Down arrow keys and Page Up and Page Down scroll it. On the Tokens page, press Tab again to reach Group by, where the Up and Down arrow keys change the grouping, then the week buttons, which Space presses, then the graph, whose name gives its week and grouping. On the Projects page, press Tab again to reach Model, Effort, and Harness, where the Up and Down arrow keys change the filter, then Choose projects, which Space opens, then the table, where the Up and Down arrow keys move through its rows. Right opens a project into its days and Left closes it, Enter does either, and Left on a day goes back to its project. When the first close asks whether to hide to the tray or quit, Esc keeps the window open without answering. In Settings, the Up and Down arrow keys change what closing the window does, and Esc closes it. In Choose projects, the Up and Down arrow keys move through the projects, Space ticks or unticks one, and Esc closes it. A mouse click clears the focus outline.

## Privacy

The app reads only `statusline-last.json` and the `projects/` folder under `~/.claude`, and only the `agent/sessions/` folder and `agent/codex-limit-last.json` under `~/.pi`. It never opens the Claude login credentials or Pi's `auth.json`, and it uses no external services. All app data stays on your machine in `%LOCALAPPDATA%\headroom\`: the session archive (Pi Agent's sessions are in its `pi\` folder), the DuckDB file, the lock file, `settings.json` with your close choice and tracked projects, and a log that holds counts and file names only. The archive can contain secrets from past Claude Code and Pi Agent sessions, so keep that folder out of any Git repo or cloud-synced folder.
