# Architecture

```
local agent records (read-only)          collector (every 5 min, single instance)       outputs (~/.berkut-token-report)
~/.claude/projects/**/*.jsonl     ─┐
~/.codex/{sessions,archived}/…    ─┼─► provider adapter ─► UsageEvent ─► SQLite archive ─► report-data.js + report.html
~/.gemini/antigravity*/…/*.db     ─┘   (incremental cursor)  (stable key)   (WAL, FULL)    └► status.json (tray)
```

The program opens no network connection itself. For live quota it starts the installed Claude Code and Codex command line tools (on by default) and, if enabled, `agy`; those tools connect. Neither query runs a model. Source files are never written.

## Modules (`src/berkut_token_report/`)

| Module | Responsibility |
|---|---|
| `providers/claude.py`, `codex.py`, `antigravity.py` | Source-specific reading and counting rules ([ACCOUNTING.md](ACCOUNTING.md)). Each implements the `Provider` protocol in `models.py`: `source_roots()`, `discover()` and `scan(path, cursor, full)`. A new provider is a new module plus one line in `collector.providers_for`. |
| `providers/discovery.py` | File discovery. A folder that cannot be read is reported (`unreadable_dirs`), never skipped silently. |
| `quotas.py` | Quota queries, their interval, and the rule for a full window ([ACCOUNTING.md](ACCOUNTING.md#plan-quota)). Measurements are stored as they came; "full" is derived on every report. |
| `claude_usage.py` | Runs `claude -p --output-format json /usage` without tools, hooks or a saved session. The time of the measurement comes from Claude's temporary debug log. If the log or the answer shows a model call, the reading is dropped and that installed version is not run again (`claude-usage-probe/version-that-called-a-model.txt`). The wait in a 429 answer is respected; with `claude_quota_model_fallback` on, `ask_model` then reads the `rate_limit_event` of one Haiku request. |
| `local_cli.py` | Finds, starts and stops the installed command line tools, without a window and with their child processes |
| `codex_usage.py` | Starts `codex app-server` and sends only `initialize`, `initialized` and `account/rateLimits/read`. On a timeout the process tree is closed. |
| `claude-quota.ps1` | Optional Claude Code status line wrapper: another way to receive Claude's quota. |
| `providers/jsonl.py` | Incremental JSONL reading: byte offset, file id, and SHA-256 of the first and last 64 KiB consumed. It detects truncation, in-place rewrites and same-size replacement. An unterminated last line is left for later, then accepted once the file has been stable for an hour and the line is complete JSON. Lines over 64 MiB are skipped unread. |
| `providers/protowire.py` | Minimal protobuf wire reader, no schema, no dependency |
| `core/deduplication.py` | Codex fork-copy resolution across files, recomputed from the archive on every run |
| `core/pricing.py`, `pricing/catalog.json` | Dated list prices with sources; user overrides in `prices.json`; unpriced stays `NULL` |
| `storage/db.py` | Schema and migrations (backup before a migration), event upsert and merge rules, conflict log, backup and restore |
| `collector.py` | Lock, the chosen pace (the task starts every 5 minutes and steps aside until `collect_minutes` have passed), per-provider batches, per-file failure isolation, post-processing, daily backup |
| `backups.py` | One verified backup per calendar day in a configurable folder; keeps the newest N |
| `dashboard/build.py`, `dashboard/template.html` | Data file and static page; aggregates are cached until an event changes |
| `scheduler.py` | Private runtime, Windows Task Scheduler tasks and the `berkut-token-report.cmd` launcher |
| `legacy.py` | Takes over an installation of 1.0.0b1 or 1.0.0b2, which had other folder, task and file names |
| `launchd.py` | macOS: the launchd job, its switch and way back, the `berkut-token-report` launcher, and what `doctor` says about the job |
| `i18n.py`, `locales/*.json` | Languages. The code holds the English texts; a JSON file per language translates them, for the program and for the page (`build.py` writes the chosen one into `report.html`). Quota errors are stored in English and translated when shown |
| `options.py` | The settings that the dashboard, the tray menu and the `settings` command can change; the rest of the file is kept |
| `settings_link.py` | Passes setting changes from the dashboard to the tray: loopback only, a port the system picks, a random key per start, page origin and Host checked, only the values in `options.py` |
| `tray.py` | pystray icon; reads `status.json` and the settings, never writes the archive |
| `shadow.py` | Daily check that the incremental archive equals a fresh full scan |
| `problems.py` | Explains a damaged archive, broken settings and unusable backups; every other error keeps its traceback |
| `diagnostics.py`, `cli.py` | `doctor` and the command line |

## Integrity decisions

- **Stable keys.** `UNIQUE(provider, event_key)`: processing the same data twice never changes a total.
- **Two merge kinds.** Claude events are partial copies of one request and are merged by `storage.db.merge_max_into`. That single function is used both inside a scan and against the archive, so an incremental archive equals a full scan. Codex and Antigravity events are immutable: a second copy with different counters is logged in `conflicts` and the event becomes uncertain. A verified observation supersedes a provisional one (single table, recovered copy).
- **One transaction per batch.** Events, file cursors and provider status commit together (`BEGIN IMMEDIATE`, up to 200 files per batch). If a batch fails, it is retried file by file, and only a file that still fails keeps its old cursor and records an error. A killed process loses nothing: the next run reads the batch again.
- **Never delete history.** When a source file disappears, its events stay and the source is marked missing.
- **Health is explicit.** A provider counts as successfully read only when every file was read and no source folder that used to hold files is missing, empty or unreadable. Otherwise the run is "partial", the provider keeps its last successful read time, and the dashboard and tray show the warning.
- **Change counter.** A SQLite trigger bumps `meta.events_rev` on every insert, update or delete of an event; the dashboard cache is keyed on it.
- **Full scans are staged.** File results are held on temporary disk until it is known which files could be read, then applied in batches. A full scan that was cut short is finished by the next run.
- **Time zones.** Events store UTC epoch seconds plus local day, hour and offset. When the configured zone changes, all events are rebucketed.
- **Privacy.** Session, request and response ids become 16-hex SHA-256 pseudonyms. Projects are stored as the last folder name only. Text fields are cleaned to valid UTF-8 and length-capped. Source file paths are kept in the `sources` table to resume reading, so the archive should be treated as private.

## Shadow check

Once a day `shadow` holds the collector lock and does three things:

1. runs an incremental update and takes the day's backup;
2. builds a fresh archive from scratch in a private folder;
3. compares the two, event by event, for everything older than 15 minutes: counters, thinking, time, local day and hour, model, project, session, speed, agent, cost and exclusion.

The check passes only when both archives agree in both directions. An event that only the live archive holds is accepted solely when the file it came from no longer exists. Seven distinct passing days are the suggested bar before relying on the archive alone. `shadow --report` counts them from the last failed or unreadable result. A run that broke off counts as failed. A day on which tracking was paused or the collector was busy is recorded as skipped ("ATLANDI") and not counted; days without any result are listed.

A session or project label may differ when the file it came from was deleted. Such rows are counted apart (`labels_from_gone_file`) and do not fail the check; any other difference does.

The shadow check cannot catch an error that both scans share. The hand-computed fixtures in `tests/` cover that.

## Background runtime (Windows)

Scheduled tasks never run code from the source tree. On Windows, data drives often grant Modify to Authenticated Users, and code that runs as the user every five minutes must not live where another local account could change it. `install` builds a fresh runtime under `~/.berkut-token-report/runtime-<timestamp>`, a user-only folder, with the package installed as a copy. It refuses to install when another account could change the data home, the base Python folder, or replace a folder above them. After a smoke test it marks the runtime complete and points the tasks at it. An update keeps the runtime before the new one and any that a task, a shortcut or a running program uses, and removes older ones. A running tray or collector therefore cannot break an install.

## macOS (experimental)

The collector, archive and dashboard use portable code (`pathlib`, an `fcntl` lock, `compression.zstd`), and `install` follows the Windows order with launchd:

1. Build a runtime under `~/.berkut-token-report/runtime-<timestamp>` from `uv.lock` with hashes, the package installed as a copy, and start it once. Until this works the old job is not touched.
2. Save the old plist and whether it was loaded (`install-backup-*`, named by `install.pending`).
3. Write `~/Library/LaunchAgents/com.berkuttokenreport.collector.plist`, remove the old job with `launchctl bootout`, wait until it is gone, and load the new one with `launchctl bootstrap`. Only a job that `launchctl print` shows counts as installed. The collector lock is held meanwhile, so no collection is cut off.
4. Mark the runtime with `READY`, write the launcher `~/.berkut-token-report/berkut-token-report`, and, when there was an archive, read everything again with the new version.

When step 2 or 3 fails or is stopped (Ctrl-C, a closed window), the saved job is put back. After a `kill -9` or a power cut in between, `doctor` reports the unfinished install and the next `install` puts the old job back before it starts. An answer of launchd other than "not found" is never taken for "no job". Runtimes that were never finished are removed by the next install; older complete ones are left, as on Windows.

The data folder is set to mode 700, because on macOS every local user belongs to the group `staff`. The install refuses when the data folder, the folder of the base Python or a folder above them can be written by others (the groups `wheel` and `admin` are trusted, like Administrators on Windows). The job and the launcher start Python with `-I`, so neither `PYTHONPATH` nor a file in the working folder replaces a module.

It was tried on one Apple silicon Mac (macOS 27): the install, counting, the dashboard, the Claude and Codex quota queries and the launchd job worked. The shadow task, the shortcut and the tray exist only on Windows. Unverified: the menu bar icon, the Antigravity quota, Intel Macs and the job after sleep or a restart.

## Measured cost (example)

One Windows 11 PC with a few thousand source files, rounded. Measure your own with `tools/bench.py`:

| Run | Wall time | Peak memory |
|---|---:|---:|
| Full scan | about 1 min | about 300 MB |
| Incremental scan | about 2 s | about 60 MB |
| Tray, idle | no measurable CPU | about 40 MB |
| Dashboard first render | under 0.1 s | – |
