# Changelog

## 1.0.0b1 (2026-12-17)

First public beta, for Windows 10/11. macOS is experimental; it was tried on one Apple silicon Mac.

- Permanent local archive of token usage for Claude Code, OpenAI Codex and Google Antigravity, with every figure labelled verified, estimated or uncertain.
- Offline dashboard with usage by provider, model, project, agent and session, API-equivalent cost, quota and data health. The overview shows the 5-hour and weekly quota of every provider.
- Live plan quota through the installed Claude Code and Codex command line tools (on by default, can be switched off) and Antigravity (off by default). Claude's quota is read with `claude -p /usage`, which runs no model; this is checked on every reading. It needs Claude Code 2.1.347 or later.
- Providers are asked every 30 minutes. When Claude's usage endpoint refuses questions (HTTP 429), its waiting time is respected and shown. An optional fallback, off by default, reads the quota with one very small model request during that time.
- Background collection every 5 minutes, a daily verified backup, a daily check of the archive against a fresh full scan, and an optional tray icon.
- A damaged archive, a broken settings file or an unusable backup is named in a clear message with the way back; nothing is repaired or replaced without you.
- `collect` reports its result, and `collect --now` the reason of each failed quota query.
- Every command is listed in the Settings tab with its full path, ready to paste; `install` adds a launcher that stays in place across updates.
- `install`, the shortcuts and the tray work when the Windows user name has letters outside the system's code page, and a failed install removes the runtime it built.
- `doctor` names a tray that Windows blocks before its first start, and an install that was cut off.
- macOS (experimental): one Terminal command installs and updates the program (`install.sh`). `install` builds a private runtime and loads a launchd job, and puts the old job back when something fails; `uninstall` removes the job; `doctor` checks it; `~/.token-raporu/tokenraporu` starts every command. There is no menu bar icon. The Claude and Codex quota queries are on.
- A Claude command line tool that is not signed in is named as the reason when its quota cannot be read.
- Codex responses that get no `token_count` (context compaction, an interrupted response) are counted, and a counter that a guardian session inherits is not counted twice.
- Moved tool folders are followed (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, or `claude_dir` and `codex_dir` in the settings), and a chosen folder without records is reported.
- The daily shadow check says why it failed, `doctor` keeps showing how many damaged records were left out, and the quota tab says when a quota query is switched off.
- Common settings (how often tokens are counted and quota is asked, quota queries, notifications) can be changed on the dashboard's settings page (while the tray runs), in the tray menu or with the `settings` command, without a new install.
- The monthly subscription of each tool can be chosen on the settings page; $20 is assumed, and marked so, until then.
- A quota query that times out is tried once more by the next collection.
- The overview uses the provider colours in the quota bars and one quiet colour per headline figure.
- The interface and command line messages are in English or Turkish. The language of the system decides until you choose one in the settings.
- The program is called Berkut Token Report and has its own icon.
- One PowerShell command installs and updates the program (`install.ps1`). Both install scripts download one fixed release.
- A table export gives times as ISO dates and shares as percentages.

Known gaps are listed in the [list of limitations](docs/LIMITATIONS.md).
