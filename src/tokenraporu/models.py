"""The one record shape every provider adapter produces."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

# How far a number can be trusted. The dashboard never merges these silently.
VERIFIED = "verified"  # read from local records and passed the provider's checks
SINGLE_SOURCE = "single_source"  # read from one local table only, no cross-check available
RECOVERED = "recovered"  # kept from a copy; the original record is gone
UNCERTAIN = "uncertain"  # counters exist but their meaning or scope is not established
CONFIDENCES = (VERIFIED, SINGLE_SOURCE, RECOVERED, UNCERTAIN)

USAGE_RECORD = "codex_usage_record"  # data_source: a Codex response without a token_count
TIME_GUESSED = "time_from_conversation_start"  # note: the record has no time of its own
INHERITED = "inherited"  # note: a Codex session's first count repeats the last one of the session before it

MERGE_MAX = "max"  # several partial copies of one request: keep the per-field maximum
MERGE_STRICT = "strict"  # one immutable record: a different second copy is a conflict
# Providers whose events are MERGE_MAX copies (the archive does not store the merge mode per row).
MERGE_MAX_PROVIDERS = ("claude",)

# How directly a model name was observed; a better observation replaces a weaker one, never the reverse.
MODEL_RANK = {"unknown": 0, "enum": 1, "turn_context_later": 2, "turn_context": 3, "enum_map": 3, "iteration": 3,
              "record": 4, "response": 5}  # fmt: skip


def model_rank(source: str | None) -> int:
    return MODEL_RANK.get(source or "unknown", 0)


@dataclass(slots=True)
class UsageEvent:
    provider: str
    event_key: str
    ts: float  # epoch seconds, UTC
    model: str
    session_key: str
    input_tokens: int = 0  # not served from cache, not written to cache
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    output_tokens: int = 0  # includes thinking
    thinking_tokens: int | None = None  # subset of output; None when the source does not say
    unsplit_tokens: int = 0  # a total with no input/output breakdown
    confidence: str = VERIFIED
    data_source: str = ""
    model_source: str = "record"
    project: str | None = None
    agent: str | None = None
    is_subagent: bool = False
    speed: str | None = None
    note: str | None = None
    sig: str | None = None  # counter fingerprint used to recognise replayed history
    fork_burst: bool = False  # written in the replay burst of a forked session
    merge: str = MERGE_STRICT
    # Archive id of the file it was read from (set by the collector): the first one, or for MERGE_MAX the
    # one whose copy gave the session and project (storage.db.merge_max_into). When that file is gone and
    # another file still gives the same record (MERGE_STRICT) or the same labels (MERGE_MAX), that one.
    source_id: int | None = None
    replaces: bool = False  # authoritative: overwrites a stored value with the same key (no conflict)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
            + self.output_tokens
            + self.unsplit_tokens
        )


@dataclass
class ScanResult:
    """What one source file contributed in one scan."""

    events: list[UsageEvent] = field(default_factory=list)
    cursor: dict[str, Any] = field(default_factory=dict)
    stats: Counter[str] = field(default_factory=Counter)
    # provider specific side data (session lineage, quota snapshots, model names)
    extra: dict[str, Any] = field(default_factory=dict)


class Provider(Protocol):
    name: str
    unreadable_dirs: list[Path]  # folders the last discover() could not list: what they hold is unknown, not gone

    def source_roots(self) -> list[Path]:
        """Folders the provider reads; one that disappears is reported, never taken as "no usage"."""
        ...

    def discover(self) -> list[Path]:
        """Every source file that exists right now."""
        ...

    def scan(self, path: Path, cursor: dict[str, Any] | None, full: bool) -> ScanResult | None:
        """Read what is new since `cursor`. None means the file has not changed."""
        ...
