# Known limitations

Back to the [README](../README.md).

- **No comparison with provider billing.** Correctness rests on cross-checks within the local records, so no accuracy percentage is claimed.
- **Agent record formats are not stable contracts** and can change with any release of the tools. `doctor` and the Data Health tab show read errors, and warn when the latest ten or more Claude Code or Codex replies have no usage that can be read. A change that affects only some replies or only some counters, or one in Antigravity, can still go unnoticed. The daily shadow check uses the same parser, so it tests incremental reading and cannot notice a changed format.
- **Only the records in the Windows user profile are read.** Sessions inside WSL keep theirs in the Linux file system and are not counted. Whether Claude's Cowork keeps usage records of its own is not known; none are read.
- **The client is not shown.** Desktop, editor and terminal use of one provider is one figure.
- **A changed Antigravity database is re-read in full.** Conversations with images can hold blobs of tens of MB.
- **Codex fork detection relies on timing.** The replay is written in one burst (under 0.2 s measured); a genuine request within 1 s of it that also equals an ancestor request exactly would be taken for a copy.
- **Quota readings depend on the tools' own output and interfaces.** Claude's value is read from the text of `claude -p /usage` and stored only when Claude Code's temporary debug log shows how old it is. Codex marks its interface as experimental; when the query fails, the `rate_limits` records in its sessions are used. A release of either tool can break the reading; the card then keeps the last value with its own time.
- **When Claude refuses a request because one limit is full**, the other Claude window can disappear from the card until the next query.
- **If the clock is set back**, a quota value measured "in the future" stays on display until the clock passes it.
- **Prices can be out of date.** The Claude and OpenAI prices were compared figure by figure with the official pages on 2026-12-16. The 1.1x price of Claude inference pinned to the US is not applied.
- **Rare cases that are known and not fixed** (shown with synthetic records):
  - A Codex usage record without a response id that is copied into a fork is counted twice.
  - If a Codex file is deleted and only a shorter copy or a fork of it remains, the totals are right but the daily shadow check can fail.
  - When copies of an Antigravity conversation with and without a time are read in separate runs, the confidence class of that request can depend on the order.
- **macOS is experimental.** It was tried on one Apple silicon Mac with macOS 27: the install, an update and the removal worked, token counting matched an independent count, and the dashboard, the Claude and Codex quotas and the launchd job worked. Intel Macs and older macOS versions are untested. Known gaps:
  - The Claude quota needs a sign-in in the command line tool (`claude`, then `/login`); the sign-in of the desktop app does not count.
  - The private runtime links to the Python 3.14 it was installed with. If you remove that Python, counting stops; `doctor` says so, and running the install command again repairs it.
  - Settings can be changed with the `settings` command only; the settings page is read-only, because it needs the tray.
  - There is no menu bar icon, no app and no shortcut; `install --tray` prints a warning.
  - There is no daily shadow task. `shadow` can be run by hand.
  - If an update is killed outright (`kill -9`, a power cut) in the fraction of a second in which the job is switched, no job runs until you run the install command again or sign in again. `doctor` says so. Any other failure, Ctrl-C included, puts the old job back.
  - The install needs a signed-in desktop session; over SSH without one, launchd refuses the job. This case was not tried.
  - `doctor` reads the text of `launchctl print`, whose format Apple does not promise. If it changes, `doctor` says that it could not read the result.
  - `install` refuses a folder that other accounts can write to by its Unix permissions. Extended ACLs are not read.
  - The Antigravity quota and the job after sleep or a restart are unverified.
