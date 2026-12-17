# User guide

Back to the [README](../README.md). Contents: [Install by hand](#install-by-hand) · [What is installed](#what-is-installed) · [Coming from 1.0.0b1 or 1.0.0b2](#coming-from-100b1-or-100b2) · [Commands](#commands) · [Settings](#settings) · [Quota and network use](#quota-and-network-use) · [Data files](#data-files) · [Prices](#prices) · [Troubleshooting](#troubleshooting) · [Adding a language](#adding-a-language)

## Install by hand

### Windows

The same result as the install command, from a clone. It needs Python **3.14**, [uv](https://docs.astral.sh/uv/) and [Git](https://git-scm.com/download/win). Leave out what you already have, then close and reopen PowerShell:

```powershell
winget install --id Python.Python.3.14 -e
winget install --id astral-sh.uv -e
winget install --id Git.Git -e
```

```powershell
git clone https://github.com/RamazanKartal/berkut-token-report
cd berkut-token-report
uv sync --extra tray
.venv\Scripts\python.exe -m berkut_token_report install --tray
.venv\Scripts\python.exe -m berkut_token_report collect
.venv\Scripts\python.exe -m berkut_token_report open
```

Leave out `--tray` if you do not want the tray icon. To update, run `git pull`, `uv sync --extra tray` and `install --tray` again. Without `winget`, use the installers from [python.org](https://www.python.org/downloads/windows/), [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Git](https://git-scm.com/download/win).

### macOS

In a clone, `install.sh` uses the clone instead of downloading the source:

```bash
git clone https://github.com/RamazanKartal/berkut-token-report
cd berkut-token-report
./install.sh
```

Options: `--no-open` does not open the dashboard at the end, `--archive URL` downloads the source (`.tar.gz`) from another address. With the one-line command they are written as `curl … | sh -s -- --no-open`.

The script looks for uv and Python 3.14 and asks in the terminal before it installs one: with Homebrew if you have it, otherwise uv with its own installer into `~/.local/bin` and Python with `uv python install`. Without a terminal it installs nothing and stops with a message. It does not use `sudo` and refuses to run with it.

Python 3.14 is required because Codex archives are read with its `compression.zstd` module.

## What is installed

### On Windows

`install` builds a private runtime under `%USERPROFILE%\.berkut-token-report\runtime-<timestamp>` and points the tasks at it, so scheduled code never runs from a folder that other local accounts might be able to write. It then registers three per-user tasks and a desktop shortcut named "Berkut Token Report":

| Task | When | What |
|---|---|---|
| `BerkutTokenReport-Collector` | at logon and every 5 minutes | incremental collection, report refresh, daily backup |
| `BerkutTokenReport-Check` | daily at 13:30 (or the next chance) | daily backup + compares the incremental archive with a fresh full scan |
| `BerkutTokenReport-Tray` | at logon | tray icon (only with `--tray`): today/month usage, provider status, quota, refresh, pause |

A running tray does not block reinstalling. An update removes older `runtime-*` folders, except the one before it and any that a task or a desktop or startup shortcut still uses. A shortcut you made yourself (for example one pinned to the taskbar) is not checked: make it again after an update. If your Claude Code `statusLine` setting runs the script in the data folder, change that setting back before you delete the folder. uv keeps downloaded packages in a cache that your other uv projects share; `uv cache clean` empties it.

### On macOS

| File | What |
|---|---|
| `~/.berkut-token-report/runtime-<timestamp>` | the private runtime: a copy of the program, so the source folder can be deleted |
| `~/.berkut-token-report/berkut-token-report` | the launcher for every command; it keeps its place when you update |
| `~/Library/LaunchAgents/com.berkuttokenreport.collector.plist` | the launchd job: at sign-in and every 5 minutes, incremental collection, report refresh, daily backup |

macOS may show a notice about a new background item; it is this job. If you switch it off under **System Settings > General > Login Items & Extensions**, counting stops. An update removes older `runtime-*` folders and keeps the new one and the one before it. `uninstall` removes the job and its file and leaves the folder `~/.berkut-token-report` with your archive.

## Coming from 1.0.0b1 or 1.0.0b2

In 1.0.0b2 and before, the data folder, the tasks and the files had Turkish names. Run the install command again; it does the rest:

1. It copies the archive, the settings, your own prices, the pause state and the check results from `.token-raporu` (1.0.0b2) to `.berkut-token-report`, and checks the copy.
2. It registers the new background tasks. Only when they are active does it remove the old ones. If a step fails, the old version goes on counting; run the command again.
3. The old folder stays, with the backups in it. Delete it when the dashboard shows your whole history. Until then an old command still reaches the new program, if both folders are at their default place.

If you had chosen another folder for 1.0.0b2, it is found through its background task, and the data is copied from there. To choose another place for the new folder, set `BERKUT_TOKEN_REPORT_HOME` before you run the command. A backup folder you chose yourself stays in use; the older copies in it keep their names and are no longer cleaned up.

## Commands

The launcher works from any folder and keeps its place when you update:

```powershell
& "$HOME\.berkut-token-report\berkut-token-report.cmd" doctor
```

```bash
~/.berkut-token-report/berkut-token-report doctor
```

The **Settings** page of the dashboard lists every command with the full path for your computer, ready to paste.

| Command | Purpose |
|---|---|
| `collect` / `collect --full` | process what changed / re-read everything; prints the result, the time, the number of new records and any warning |
| `collect --now` | also ask for quota now instead of waiting for the query interval (the tray's "Update now" does this), and print why a query failed |
| `open` | open the dashboard |
| `report` | rebuild the dashboard from the archive |
| `settings` / `settings NAME VALUE` | show the [common settings](#settings) with their choices / change one |
| `status` | the summary the tray shows |
| `doctor` | diagnostics: lock, integrity, source freshness, tasks, backups, shadow results |
| `backup [--to FILE]` / `restore FILE` | verified backup / restore (the current archive is kept beside it) |
| `pause` / `pause --off` | pause / resume tracking |
| `shadow` / `shadow --report` | run the incremental-versus-full comparison / summarise the results |
| `tray` / `tray --check` | run the tray icon / test whether its packages load, without showing the icon |

Exit codes of `collect`: 0 complete, 1 partial (or, with `--now`, every quota query failed), 2 failed, 3 another run is active, 4 tracking is paused.

## Settings

Change them on the **Settings** page of the dashboard, in the tray icon's **Settings** menu or with the `settings` command, for example `settings collect_minutes 10`. No new install is needed; a change takes effect within 5 minutes.

The dashboard is a file and cannot write to disk, so its page needs the tray to be running. macOS has no tray: use the `settings` command there. The tray listens on `127.0.0.1` only, on a port the system picks, and accepts a change only with a random key that is renewed at every start and kept beside the dashboard (`settings-link.js`). Nothing but the settings below can be read or changed this way.

| Setting | Choices | Default |
|---|---|---|
| `language` | `system`, `en`, `tr` | `system` |
| `collect_minutes`: how often tokens are counted | 5, 10, 15, 30, 60 | 5 |
| `quota_minutes`: how often quota is asked | 30, 60, 120, 240 | 30 |
| `claude_quota_command`, `codex_quota_command` | `on`, `off` | on |
| `agy_quota_command`, `claude_quota_model_fallback` | `on`, `off` | off |
| `notifications.errors`, `notifications.quota` | `on`, `off` | off |
| `stale_after_minutes`: when data counts as out of date (page and command) | 15, 30, 60, 120 | 15 |
| `providers.claude`, `providers.codex`, `providers.antigravity`: count this tool (page and command) | `on`, `off` | on |
| `subscriptions.claude`, `subscriptions.codex`, `subscriptions.antigravity`: monthly subscription (page and command) | `none` or US dollars | 20 |

The subscription amount is only shown, on the **Cost and subscription** page. It does not change token counts, the API-equivalent cost or quota. Until you choose, $20 is assumed for each tool you use and marked "assumed". Changing the amount removes a plan name and start date written in `settings.json`, because they belong to the old amount.

Quota cannot be asked more often than every 30 minutes, because Claude's endpoint then refuses for about an hour. With a slower count the staleness threshold grows by itself.

## Quota and network use

Token counting uses local files only, and this program opens no connection itself. For live plan quota it starts command line tools that you already have installed and signed in to, and **those tools connect**:

| Provider | Default | What runs, about every 30 minutes by default | Who is contacted |
|---|---|---|---|
| Claude Code | **on** | `claude -p /usage`, without a window. Claude Code answers it from its usage endpoint: **no model runs** (checked with version 2.1.347) and no session is saved. Each reading checks this again; a version that does call the model is reported and not asked again. Claude Code also makes its usual start-up and telemetry connections. | Anthropic, and the telemetry services Claude Code uses |
| Codex | **on** | `codex app-server`, with the single request `account/rateLimits/read`. No session and no model turn is started. | OpenAI |
| Antigravity | off | `agy usage --json` | Google |

Claude's usage endpoint allows only a few questions and then refuses them (HTTP 429), for about an hour in our measurements. The program respects that wait and shows the reason. If you still want a value during it, set `"claude_quota_model_fallback": true` (**off** by default): while questions are refused, and only if Claude was used since the last reading, one very small request is sent to the Haiku model at most every 30 minutes, and also when you choose "Update now". The percentages come with its answer. **This request uses a little of your quota** (about 3,200 tokens, $0.0003 at list price, measured with 2.1.347). It is never sent when a limit is known to be reached, and it does not appear in the token totals, because Claude Code does not record it.

A query that times out is tried once more by the next collection; after that it waits for the usual interval.

To switch one off, use the **Settings** page or tray menu, or the [`settings` command](#settings), or set `"claude_quota_command": false`, `"codex_quota_command": false` or `"agy_quota_command": false` in `%USERPROFILE%\.berkut-token-report\settings.json`. Token counting is not affected. Nothing is asked while tracking is paused. The tools' credential files are never read and no account identity is stored.

## Data files

Everything lives in `%USERPROFILE%\.berkut-token-report\`, on macOS in `~/.berkut-token-report/` (override with `BERKUT_TOKEN_REPORT_HOME`):

- `archive.db`: the archive (SQLite, WAL, `synchronous=FULL`)
- `report.html` + `report-data.js`: the static dashboard. An open page re-reads its data every 60 s; this can be paused.
- `berkut-token-report.cmd` (macOS: `berkut-token-report`): the launcher that `install` writes
- `claude_dir`, `codex_dir` in `settings.json`: where Claude Code and Codex keep their records, if you moved them. `CLAUDE_CONFIG_DIR` and `CODEX_HOME` are followed too, and `install` stores their values here, because a scheduled task may not see them. If you move a folder later, change the setting as well; `doctor` reports a difference.
- `settings.json`: settings. Time zone, staleness threshold (default 15 min), subscriptions (shown next to, never mixed with, API-equivalent cost), notifications, providers on/off, quota queries on/off, backup folder (`backup_dir`; put it on another disk, and write each backslash twice: `"D:\\Backup"`) and how many backups to keep.
- `prices.json`: optional price additions or overrides (dated `from`/`to` entries supported). While it has a mistake, the built-in prices are used alone and `doctor` names the mistake

## Prices

`src/berkut_token_report/pricing/catalog.json` holds list prices with source URL and verification date. Rules:

- A model without a price is shown as unpriced, never $0.
- Tokens of a kind the model has no listed price for leave the request unpriced.
- Scaled rates are marked `~tahmini` (estimate).
- Antigravity model labels are deliberately not mapped to public API prices.

**Prices change: check them before relying on the cost figures.**

## Troubleshooting

Run `doctor` first; it lists problems at the end. Details are in `%USERPROFILE%\.berkut-token-report\logs\collector.log`.

| Message | Cause and fix |
|---|---|
| `uv was still not found` or `Python 3.14 was still not found` | The installer cannot see a program that was installed a moment ago. Close PowerShell, open it again and repeat the install command |
| `… is missing, and there is no terminal to ask you in` (macOS) | The install command was started without a terminal, for example by another program. Install uv or Python 3.14 as the message says, or run the command in Terminal |
| `the background task is installed but not loaded` (macOS) | launchd does not know the job, for example after an install that was cut off. Run the install command again |
| `the background task cannot run: … is missing` (macOS) | The runtime folder or the Python it links to was deleted. Run the install command again |
| `No interpreter found for Python 3.14` | Python 3.14 is missing, or PowerShell was not reopened after installing it. The project deliberately stops uv from downloading another Python. If Python is in an unusual folder: `uv sync --extra tray --python <path to python.exe>` |
| `THE TRAY DID NOT START: Windows blocked …` | Windows blocked the tray icon (it has an unsigned file; see [the README](../README.md#windows-warnings)). Reinstalling does not change it; collection and the dashboard work |
| `the tray package is not installed` | The tray packages are missing: run the install command again, or in a clone `uv sync --extra tray` and then `install --tray` |
| `Other accounts can write to the code …; nothing was installed` | Other accounts can write to a folder on the path of Python or of the data folder. The message names the folder and what to do: install Python for your own account (winget command above, then delete `.venv` and install again), keep the default data folder, or, for a folder such as `C:\` whose permissions are wider than the Windows default, have the administrator narrow them |
| `Archive damaged` | The archive is damaged. Nothing is deleted or restored by itself. The message names the newest valid backup and the command that restores it; the damaged file is kept beside the archive. Without a valid backup it says how to start again from the records the tools still have |
| `An Application Control policy has blocked this file` during `uv sync` | Windows Smart App Control blocks the unsigned Python that uv downloads by itself. Use a Python signed by the Python Software Foundation, put its folder first in `PATH`, and run `uv sync --extra tray` again. Tested with the [`python` package on nuget.org](https://www.nuget.org/packages/python) (a zip file; Python is in its `tools` folder) |
| `Invalid settings file` | `settings.json` has a mistake at the line and column in the message. Nothing is collected until it is corrected |
| `… folder could not be read` | A record folder cannot be read, so new usage in it is not counted. `doctor` prints its path |
| `update Claude Code` (Claude quota) | This version of Claude Code does not print the quota windows for `claude -p /usage`. Version 2.1.347 does; 2.1.346 does not. Update Claude Code |
| `called a model` (Claude quota) | This version of Claude Code called the model when it was asked for the quota. The reading was not stored, and this version is not asked again. It starts again by itself after Claude Code is updated |
| `asked too often (429)` (Claude quota) | Anthropic's usage endpoint refuses quota questions from this account for now; your use of Claude and the token counting are not affected. It is asked again after the time in the message. See `claude_quota_model_fallback` under [Quota and network use](#quota-and-network-use) |
| `Claude CLI is not signed in` (Claude quota) | Run `claude` in a terminal and type `/login`. The sign-in of the Claude desktop app does not count for the command line tool. Token counting needs no sign-in and continues |
| `the new reading could not be verified` (Claude quota) | Claude Code got no fresh value from the server. The last real value stays with its own time, and token counting continues. Check the connection |

## Adding a language

Copy `src/berkut_token_report/locales/tr.json` to a file named after the language, for example `de.json`, and translate the values; the keys are the English texts in the code. `name` is what the settings show, `locale` controls dates and numbers, `decimal` and `csv` are the decimal sign and the separator of exported tables. Keep every `{0}`; `[file|files]` may be dropped where the language needs no plural. A missing text is shown in English, and the tests name each one that is missing.
