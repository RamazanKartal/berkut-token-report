# Security

Berkut Token Report reads other applications' local records (transcripts that contain prompts, replies and tool output) and keeps a permanent archive. Its security goals:

- **No content leaves the source files.** Only counters, model names, pseudonymous ids and project folder names are stored. Tests for each provider check that message text and raw ids never reach the archive, the dashboard data, the backups or the logs. One exception: the path of a source file is stored, and the tools often put a session id in the file name.
- **Source files are never modified.** SQLite sources are opened read-only and immutable. File names are passed as percent-encoded URIs, so a crafted name cannot drop the read-only flags. A database with a live WAL is copied to a private folder before reading.
- **Hostile records cannot stop collection.** These are counted as bad and skipped:
  - impossible counters
  - invalid UTF-8
  - over-long lines (over 64 MiB, skipped unread)
  - Antigravity databases with views or triggers instead of tables (refused; `trusted_schema=OFF`, 120 s limit per file)

  A file that still fails only records its own error.
- **One local listener, only while the tray runs.** It lets the dashboard's settings page change settings. It is bound to `127.0.0.1` on a port the system picks, so other computers cannot reach it. A request needs a random key that is renewed at every start and stored beside the dashboard (`settings-link.js`), and the `Origin` and `Host` headers of the local page; a web site gets a refusal. It can read and change only the settings listed in the [user guide](docs/GUIDE.md#settings), with the offered values: no usage data, file paths or commands. A program that already runs under your account can read the key, but it can also edit `settings.json` directly.
- **No connection of its own.** The program contacts no server itself. For plan quota it starts installed command line tools, which do connect: Claude Code (`claude -p /usage`, on by default; no model runs, and a version that calls the model is not asked again), Codex (`codex app-server`, one `account/rateLimits/read` request, on by default) and `agy usage --json` (off by default). Each can be switched off in `settings.json`. The one exception is `claude_quota_model_fallback`, off by default: it sends one very small model request through Claude Code while Claude's usage endpoint refuses questions.
  - The tools use their own sign-in. Their credential files are not read, and no account identity is stored.
  - To learn how old Claude's value is, Claude Code is told to write a temporary debug log, which is deleted after the reading.
- **The dashboard is a static file.** It inserts data with `textContent`, never `innerHTML`.
- **Least privilege.** Scheduled tasks run as the signed-in user, without elevation, from a user-only runtime folder (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)).

The archive itself (`~/.berkut-token-report/archive.db`) contains behavioural metadata (when you worked, on which project folders, with which models) and source file paths. Treat it, its backups and the logs as private.

## Reporting a vulnerability

Please open a private security advisory on the repository instead of a public issue.
