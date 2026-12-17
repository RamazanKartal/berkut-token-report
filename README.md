<img src="docs/images/logo.png" width="120" alt="Berkut Vision eagle logo">

# Berkut Token Report

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE) ![Windows 10/11](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4) ![Python 3.14](https://img.shields.io/badge/python-3.14-3776AB) ![Status: beta](https://img.shields.io/badge/status-beta-orange)

**English** · [Türkçe](README.tr.md)

A permanent token history for your AI coding agents. Claude Code deletes its records after 30 days by default; the counts taken from them stay. The program reads the records that **Claude Code**, **OpenAI Codex** and **Google Antigravity** already keep on your PC, stores the counters in a local archive, and shows them in an offline dashboard.

Coding sessions in the desktop apps, the editors and the Windows terminal are counted together for each provider. Ordinary chats in ChatGPT, Claude or Gemini, cloud sessions and sessions inside WSL are not counted.

![Overview in the dark theme: total tokens, cache hit rate, quota bars and daily usage by provider](docs/images/overview-dark.png)

![The same overview in the light theme](docs/images/overview-light.png)

*All pictures show invented sample data.*

## Install

### Windows 10 or 11

Open PowerShell and paste:

```powershell
irm https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.ps1 | iex
```

It needs no administrator rights for the program itself. If [uv](https://docs.astral.sh/uv/) or Python 3.14 is missing, it asks before installing it with winget; Windows may then ask for permission once, for a Microsoft runtime that uv needs. At the end the dashboard opens; later, use the desktop shortcut **Berkut Token Report**. There is also a tray icon; Windows [can block it](#windows-warnings), and everything else works without it.

### macOS (experimental)

Open Terminal and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh | sh
```

It never uses `sudo`. If [uv](https://docs.astral.sh/uv/) or Python 3.14 is missing, it says how it would install it (with Homebrew if you have it) and asks first. At the end the dashboard opens; there is no icon, so open it later with `~/.berkut-token-report/berkut-token-report open`.

Both scripts install one fixed release, named in the script, not the latest state of the code. You can also [install from a clone by hand](docs/GUIDE.md#install-by-hand).

<details>
<summary><b>Download, read, then run</b></summary>

Windows, one line at a time:

```powershell
irm https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.ps1 -OutFile berkut-install.ps1
notepad berkut-install.ps1
powershell -ExecutionPolicy Bypass -File .\berkut-install.ps1
```

macOS (close the text with <kbd>q</kbd>):

```bash
curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh -o berkut-install.sh
less berkut-install.sh
sh berkut-install.sh
```

</details>

### Update and uninstall

| | |
|---|---|
| **Update** | Run the same command again. From 1.0.0b1 or 1.0.0b2 it also [moves to the new folder](docs/GUIDE.md#coming-from-100b1-or-100b2). |
| **Uninstall on Windows** | `& "$HOME\.berkut-token-report\berkut-token-report.cmd" uninstall` removes the tasks and the shortcut. Your archive stays; to delete it too, delete the folder `%USERPROFILE%\.berkut-token-report`. |
| **Uninstall on macOS** | `~/.berkut-token-report/berkut-token-report uninstall` removes the background job. Your archive stays; to delete it too, delete the folder `~/.berkut-token-report`. |

> **Beta.** Windows is tested. macOS is experimental: the install, token counting, the dashboard, the Claude and Codex quotas and the background job worked on one Apple silicon Mac (macOS 27), but there is no menu bar icon, settings are changed with a command only, and the Claude quota needs a separate `/login` in the `claude` command line tool.

## What you get

- **A permanent history.** Claude Code deletes old transcripts; the counters taken from them stay in your archive.
- **One dashboard for three tools.** Usage by day, model, project, agent and session, with export.
- **Your quota.** The 5-hour and weekly limits of each plan, with the time they reset. A live reading needs the [command line tool](#privacy) of that provider.
- **Labelled numbers.** Every figure is verified, estimated or uncertain. What cannot be computed is never shown as zero.
- **Cost at API list price**, clearly separate from what you pay for a subscription.
- **No upkeep.** A background task counts every 5 minutes, without a window. The tray icon is optional.
- **English and Turkish.** [Another language](docs/GUIDE.md#adding-a-language) is one file.

### Usage by model

![Table of models with requests, tokens by kind and API list price, dark theme](docs/images/models-dark.png)

### Quota

![5-hour and weekly quota of each provider with reset times, dark theme](docs/images/quota-dark.png)

### Projects

![Projects ranked by tokens, light theme](docs/images/projects-light.png)

### Cost and subscription

![Cost at API list price beside the subscription, and by day, light theme](docs/images/cost-light.png)

## Privacy

Prompts, replies, tool output and credentials are never stored, and your usage is not uploaded. The archive does hold model names, project folder names, file paths and times, so treat it as private.

Tokens are counted from local files only. **Quota is the exception:** this program opens no connection itself, but it starts the command line tools you are already signed in to, and they connect.

| Provider | Default | What runs, about every 30 minutes | Who is contacted |
|---|---|---|---|
| Claude Code | on | `claude -p /usage` (no model runs) | Anthropic, and Claude Code's usual telemetry services |
| Codex | on | `codex app-server`, one rate-limit request | OpenAI |
| Antigravity | off | `agy usage --json` | Google |

- **Claude's quota needs Claude Code 2.1.347 or later.** Version 2.1.346 does not print it. Tokens are counted either way.
- **An optional fallback uses a little of your quota.** If you switch on `claude_quota_model_fallback` (off by default), one very small request goes to the Haiku model, at most every 30 minutes and when you choose "Update now", while Claude refuses quota questions.

If you use only the desktop app and the command line tool is missing, tokens are still counted, but the quota can stay empty. Codex is the exception: it also writes its quota to its session records when you use it.

Switch each one on or off on the **Settings** page. More: [Quota and network use](docs/GUIDE.md#quota-and-network-use), [SECURITY.md](SECURITY.md).

**What it writes to your PC:** the folder `%USERPROFILE%\.berkut-token-report` (archive, dashboard, settings, backups, program), scheduled tasks named `BerkutTokenReport-…` for your account, and the desktop shortcut.

## Windows warnings

- **The tray icon does not open on every PC.** It uses the Pillow package, which contains an unsigned file that Smart App Control or a company policy can block. The installer then says `THE TRAY DID NOT START`. Counting and the dashboard still work; use the desktop shortcut.
- **`Other accounts can write to the code`** means that a folder on the path of Python or of the data is open to other users. Nothing is installed; the message names the folder and the fix.

More messages and fixes: [Troubleshooting](docs/GUIDE.md#troubleshooting).

## Commands

Most things are on the dashboard. The same from PowerShell:

```powershell
& "$HOME\.berkut-token-report\berkut-token-report.cmd" doctor
```

| Command | Purpose |
|---|---|
| `open` | open the dashboard |
| `collect --now` | count and ask for quota now |
| `doctor` | find problems |
| `settings` | show or change settings |
| `backup`, `restore FILE` | verified backup and restore |
| `pause`, `pause --off` | pause and resume |

All commands, settings and files: [User guide](docs/GUIDE.md).

## Known limitations

- The totals are not compared with provider billing, so no accuracy percentage is claimed.
- The tools can change their record formats with any release. `doctor` and the **Data health** page show read errors.
- Prices can be out of date. The Claude and OpenAI prices were checked on 2026-12-16; a model without a price is shown as unpriced.

The full list: [LIMITATIONS.md](docs/LIMITATIONS.md).

## Development

```powershell
uv sync --extra tray
uv run pytest -o addopts=""
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

[How it is built](docs/ARCHITECTURE.md) · [How tokens are counted](docs/ACCOUNTING.md) · [Changelog](CHANGELOG.md)

Bug reports and pull requests are welcome. Do not paste real transcripts or your archive into an issue. Report a security problem [privately](SECURITY.md#reporting-a-vulnerability).

## Use at your own risk

- The program is free and comes **as is, without any warranty**. The [license](LICENSE) also excludes liability for damages.
- It is a beta. Read the code, or try it on a test computer first, and decide yourself whether it suits you. On a work computer, ask whether you may install it.
- Token counts, quotas and costs are for your own information. Do not use them for billing, accounting or a claim against a provider; the provider's own figures are the ones that count.
- The quota queries run the command line tools with your own accounts. Following the terms of those providers is up to you; you can switch the queries off.
- Keep your own backups of anything you cannot lose.

## License

[MIT](LICENSE) for the code. The Berkut Vision name and logo are not part of that license. An independent project, not affiliated with or endorsed by Anthropic, OpenAI or Google; product names belong to their owners.
