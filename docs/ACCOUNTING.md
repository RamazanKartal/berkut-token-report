# Accounting rules

How each source is counted, and the evidence behind each rule. The rules were established on real records (December 2026), reading counters and field names only. Every rule has a test in `tests/`. Agent record formats are not stable contracts: check the rules again after a major release of a tool.

## Why counting is not simple

Counting tokens from local agent records looks simple and is not. Each rule below was checked against real records and has a test:

| Pitfall | What goes wrong | How it is handled |
|---|---|---|
| **Codex forks replay their parent's history** | A forked rollout starts with copies of the parent's `token_count` events (new timestamps, same counters). Counting each file separately double-counts the whole shared history. | Copies are recognised only in the opening replay burst of a forked file, and only when they equal an earlier event of the same session family. A later genuine request with equal counters still counts. |
| **Claude transcripts repeat a request many times** | Streaming partial lines, resumed-session copies with zeroed counters, and sub-agent copies of the same request. | One request is one `message.id` + `requestId`. Partial copies are merged by the per-field maximum. Zeroed copies are read from `usage.iterations`. Fallback attempts are kept apart as uncertain. |
| **Antigravity protobuf field 1 is not a token count** | Some projects add it to input as "system prompt tokens". It is the model enum and equals the row's model id in every record. | Field 1 is used only as the model id. Thinking (field 9) + visible output (field 10) = output (field 3), so thinking is never added again. |
| **Antigravity keeps copies in several folders** | Desktop and IDE folders can hold the same conversation. | The response id is the identity. Two internal tables are cross-checked, and responses found in only one table are marked single-source. |
| **The tools delete their own history** | Claude Code removes transcripts after `cleanupPeriodDays`. | Usage is archived permanently: when a source file disappears, its events stay. |

## Common model

Every provider produces `UsageEvent` rows with the same counters:

| Field | Meaning |
|---|---|
| `input_tokens` | input not read from and not written to the prompt cache |
| `cache_read_tokens` | input served from the cache |
| `cache_write_5m_tokens`, `cache_write_1h_tokens` | input written to the cache, by TTL |
| `output_tokens` | all output, **thinking included** |
| `thinking_tokens` | the thinking part of `output_tokens`; never added on top. `NULL` when unknown |
| `unsplit_tokens` | a total with no input/output breakdown (shown as uncertain, never priced) |

Total processed tokens = input + cache read + cache writes + output + unsplit.

Each event has a confidence class:

- **verified**: read locally and passed the provider's own cross-checks
- **single_source**: read from one local table only (shown as an estimate)
- **recovered**: kept from a copy whose original is gone (shown as an estimate)
- **uncertain**: counters exist but their meaning or scope is not established; excluded from totals by default

## Claude Code (`~/.claude/projects/**/*.jsonl`)

- **Identity.** One API request = `message.id` + `requestId`; the two were one-to-one in every record surveyed. With only one of them, the key is scoped to the session. With neither, the event is uncertain.
- **Repeated lines.** A request appears once per content block, in resumed and forked transcripts, and in sub-agent files. Partial lines carry smaller output counts, so copies are merged by the per-field maximum and the earliest timestamp dates the request. A copy in the main transcript decides that it was not a sub-agent request.
- **Zeroed copies.** Resumed sessions copy old messages with top-level counters set to zero; the real values are in `usage.iterations`. A zeroed copy without iterations carries no usage and is skipped (`zeroed_copies`).
- **Fallbacks.** When `usage.iterations` ends with a `fallback_message`, the top-level usage describes only the final call. The final call is the request; earlier attempts are separate uncertain events, because whether they were billed is not established. The fallback is recognised from the iteration list, so the original and a zeroed copy produce the same events.
- **Cache writes.** `cache_creation.ephemeral_5m/1h_input_tokens` give the TTL. A flat `cache_creation_input_tokens` without a breakdown is stored as a 5-minute write and marked `cache_ttl_unknown`. Two copies of one request are never added together: the copy with the larger cache-write total wins, and with equal totals the copy that states the TTL wins.
- **Session and project of a copy.** A resumed or forked session writes earlier requests into its own file under its own `sessionId` and `cwd`. A copy that carries `requestSessionId` belongs to the session that made the request and states no project. Among unmarked copies nothing says which is the original, so the label is chosen by a fixed order (a known project first, then the smallest project and session), never by reading order. Counters are not affected.
- **Thinking.** `output_tokens_details.thinking_tokens` is a breakdown of `output_tokens`; it was never larger than output in any record.
- `<synthetic>` model lines are skipped.

## OpenAI Codex, desktop app and CLI (`~/.codex/sessions`, `~/.codex/archived_sessions`, `.jsonl` and `.jsonl.zst`)

- **Events.** A `token_count` event carries the last response's usage and a running total. An event whose running total did not move is a rate-limit refresh, not a request.
- **Subsets.** `input_tokens` includes `cached_input_tokens`, and `output_tokens` includes `reasoning_output_tokens`: `total = input + output` held for every event with reasoning.
- **Identity.** The event key is (session, running total + last usage, occurrence), not a line number, so a rewritten or re-ordered file maps to the same keys.
- **Forks.** A forked session (`forked_from_id`) starts by replaying its parent's history: same counters, new timestamps, all in one burst. In the records surveyed, the latest copy came 168 ms after the first line and the earliest genuine request of a fork 5.5 s after it. Within a session family, an event of a forked session is a copy only if both hold:
  1. it lies in the opening burst, with each event at most 1 s after the previous one;
  2. its (running total, last usage) pair equals an earlier event of the family.

  A copy whose original is not in the archive (the parent file is gone) is kept once and marked recovered. The resolution is recomputed from the whole archive on every run: if a missing parent file returns, its copies become excluded and nothing is counted twice.
- **Carried-over totals.** An event with a total but no input/output breakdown, and a running total that jumps further than the reported usage explains, are kept as uncertain.
- **Responses without a `token_count`.** Context compaction and an interrupted response write only a `token_usage_record`, and the running total never includes them. Such a record is an event of its own, keyed by its response id. When its `token_count` comes later or stands in another copy of the session, that event counts and the record's row is removed (`codex_paired`).
- **Inherited counters.** A guardian session can start from a compacted state and repeat the last `token_count` of the session before it, without `forked_from_id`. That first counter is excluded when its original is in the archive, and otherwise kept and marked recovered.
- **Archives.** Every copy of a session is read (plain, `.zst`, `archived_sessions`). The same event maps to the same key in each, so it is counted once.
- **Model.** Taken from `turn_context` or, when present, from a per-response `token_usage_record`. A better observation replaces a weaker one later, including across scans.

## Google Antigravity (`~/.gemini/antigravity{,-cli,-ide}/conversations/*.db`)

Each conversation is a SQLite file with protobuf blobs, decoded without a schema (`providers/protowire.py`).

- **Usage message.** It sits at `gen_metadata.data` #1.#4 (per model call: #1.#17[].#2) and at `steps.metadata` #9. Fields:

  | Field | Meaning |
  |---|---|
  | 1 | model enum; always ≥ 1000 and equal to the row's model id. **Not a token count.** |
  | 2 | input not served from cache |
  | 3 | total output |
  | 4 | cache write; did not occur in the records surveyed |
  | 5 | cache read |
  | 9 | thinking |
  | 10 | visible response |
  | 11 | response id |

  Field 9 + field 10 = field 3 in every record. Cache read exceeds field 2 in most records, so the two are disjoint.
- **Identity.** The response id: the same id in the Desktop and IDE folders is one response.
- **Cross-check.** A response present in both tables with equal counters is verified. One present in a single table is single_source. With different counters it is uncertain.
- **Split generations.** A generation whose per-call records (#1.#17) sum to the generation total is stored call by call. The steps table may hold the whole generation under the primary id; that entry is not counted again. A whole-generation row stored earlier is excluded (`split_generation`), or overwritten when a call reuses its id.
- **Time.** Taken from the step row, never from the file's modification time.
- **Read safety.** Databases are opened read-only and immutable. A database with a non-empty WAL is copied (database + WAL) to a private folder under the data home and read from the copy. A read is accepted only if the files did not change while they were read or copied. Views, triggers and missing tables are refused, and a single file may take at most 120 s.

## Plan quota

Quota percentages are the providers' own figures. They are stored apart from token events and never change a token total.

- **Sources.** Claude: the answer of the installed Claude Code to `claude -p /usage`, or optionally its status line; with `claude_quota_model_fallback` on, also the limits that come with one small model answer while its usage endpoint refuses questions. Codex: `account/rateLimits/read` from `codex app-server`, and the `rate_limits` field of its session records; the newest measurement is shown. Antigravity: `agy usage --json`, with the Gemini and the Claude/GPT limits kept apart.
- **Age.** A Claude value is stored only when Claude Code's own log shows that the server answered, or how old the cached value is. A reading that cannot be dated is not a new measurement: the last one stays with its own time.
- **Full windows.** A refused request outranks a later percentage, because providers round and lag. A full window stays full until its reset time, unless the provider says that usage is allowed again, the percentage falls below 95, the reset time moves more than 10 minutes ahead, or the length of the window changes.
- **After a reset** the old percentage is not shown as current on the Quota tab; the value is unknown until the next measurement.

## What cannot be measured

- Usage never written to local files: other machines, chat apps, web UIs.
- History the tools deleted before it was archived. A total in Claude Code's own `stats-cache.json` is not used, because its scope is undocumented.
- Agreement with provider billing: no billing export is read, so no accuracy percentage is claimed.
