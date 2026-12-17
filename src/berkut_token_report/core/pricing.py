"""API-equivalent list-price cost. Never the amount actually paid on a subscription.

A model without a catalogue entry has no cost (NULL), which the dashboard shows as
"unpriced", never as zero dollars. Antigravity's own model labels are not mapped
to public API prices on purpose: the mapping is not established.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from berkut_token_report.i18n import tr

RATE_KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")


@dataclass(frozen=True)
class Quote:
    cost: float
    price_id: str


class Catalog:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.entries: list[dict[str, Any]] = []
        for document in documents:
            for entry in document.get("entries", []):
                self._check(entry)
                self.entries.append(entry)
        blob = json.dumps(self.entries, sort_keys=True).encode("utf-8")
        self.version = hashlib.sha256(blob).hexdigest()[:12]
        self.label = documents[0].get("version", "") if documents else ""
        self.problem: str | None = None  # why the user's own price file is not used

    @staticmethod
    def _check(entry: dict[str, Any]) -> None:
        """Everything `find` and `quote` rely on, so a mistake shows here and not in the middle of a run."""
        for key in ("id", "provider", "input", "output"):
            if key not in entry:
                raise ValueError(tr("price entry without '{0}': {1}", key, entry.get("id", entry)))
        if not entry.get("models") and not entry.get("prefixes"):
            raise ValueError(tr("price entry without a model pattern: {0}", entry["id"]))

        def wrong(key: str) -> ValueError:
            return ValueError(tr("price entry {0}: the value of {1} cannot be used", entry["id"], key))

        for key in ("id", "provider"):
            if not isinstance(entry[key], str):
                raise wrong(key)
        for key in ("models", "prefixes"):
            names = entry.get(key) or []
            if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
                raise wrong(key)
        for key in ("from", "to"):
            if entry.get(key) and not (isinstance(entry[key], str) and re.fullmatch(r"\d{4}-\d\d-\d\d", entry[key])):
                raise wrong(key)
        needed = {"": ("input", "output"), "long": ("over_prompt_tokens", "input"), "fast": ("input", "output")}
        for name, required in needed.items():
            tier = entry.get(name) if name else entry
            if name and not tier:
                continue
            if not isinstance(tier, dict):
                raise wrong(name)
            for key in (*RATE_KEYS, "over_prompt_tokens"):
                value = tier.get(key)
                if value is None and key not in required:
                    continue
                # The comparison also refuses NaN, and a number too large for a float before it is one.
                number = isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1e12
                # The other tiers are scaled by the ratio to the normal price, which must not be zero.
                if not number or (name and not (entry["input"] and entry["output"])):
                    raise wrong(f"{name}.{key}" if name else key)

    @classmethod
    def load(cls, override: Path | None = None) -> Catalog:
        """The built-in prices and the user's own file. A mistake in that file must not stop the counting:
        the built-in prices are used alone and `problem` says why."""
        text = resources.files("berkut_token_report.pricing").joinpath("catalog.json").read_text(encoding="utf-8")
        built_in = json.loads(text)
        if override is None or not override.exists():
            return cls([built_in])
        try:
            # utf-8-sig: some editors put a byte order mark at the start of the file.
            return cls([built_in, json.loads(override.read_text(encoding="utf-8-sig"))])
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            catalog = cls([built_in])
            catalog.problem = tr(
                "{0} is not used, the built-in prices apply until it is corrected: {1}", override.name, exc
            )
            return catalog

    def find(self, provider: str, model: str, day: str) -> dict[str, Any] | None:
        """The last matching entry wins, so an override file can replace a built-in price."""
        entry: dict[str, Any]
        for entry in reversed(self.entries):
            if entry["provider"] != provider:
                continue
            if model not in entry.get("models", ()) and not any(model.startswith(p) for p in entry.get("prefixes", ())):
                continue
            if entry.get("from") and day < entry["from"]:
                continue
            if entry.get("to") and day > entry["to"]:
                continue
            return entry
        return None

    def quote(
        self, provider: str, model: str, day: str, *, input_tokens: int, cache_read: int, write_5m: int, write_1h: int,
        output: int, speed: str | None = None,
    ) -> Quote | None:  # fmt: skip
        entry = self.find(provider, model, day)
        if entry is None:
            return None
        rates = _rates(entry)
        price_id = entry["id"]
        estimated = False
        long = entry.get("long")
        if long and input_tokens + cache_read + write_5m + write_1h > long["over_prompt_tokens"]:
            # The whole request is billed at the long-context rate. A rate the vendor does not list for
            # this tier is scaled by the input-price ratio, and the price is marked as an estimate.
            factor = long["input"] / entry["input"]
            for key in RATE_KEYS:
                if key in long:
                    rates[key] = float(long[key])
                else:
                    value = rates[key]
                    rates[key] = value * factor if value is not None else None
                    used = {"cache_read": cache_read, "cache_write_5m": write_5m, "cache_write_1h": write_1h}
                    estimated = estimated or bool(used.get(key))
            price_id += "+long"
        if speed == "fast":
            if "fast" not in entry:
                return None  # a fast-mode request on a model whose fast price we do not know
            factor = entry["fast"]["input"] / entry["input"]  # applied after the long tier, so both premiums hold
            for key in ("cache_read", "cache_write_5m", "cache_write_1h"):
                value = rates[key]
                rates[key] = value * factor if value is not None else None
            rates["input"] = float(entry["fast"]["input"]) * (rates["input"] or 0) / float(entry["input"])
            rates["output"] = float(entry["fast"]["output"]) * (rates["output"] or 0) / float(entry["output"])
            estimated = estimated or bool(cache_read or write_5m or write_1h)  # cache rates scaled, not listed
            price_id += "+fast"
        amounts = {
            "input": input_tokens,
            "output": output,
            "cache_read": cache_read,
            "cache_write_5m": write_5m,
            "cache_write_1h": write_1h,
        }
        cost = 0.0
        for key, tokens in amounts.items():
            if not tokens:
                continue
            rate = rates[key]
            if rate is None:
                return None  # tokens of a kind this model has no listed price for: no price, not a guess
            cost += tokens * rate
        return Quote(cost / 1e6, price_id + ("~tahmini" if estimated else ""))


def _rates(entry: dict[str, Any]) -> dict[str, float | None]:
    def rate(key: str) -> float | None:
        return float(entry[key]) if entry.get(key) is not None else None

    return {
        "input": float(entry["input"]),
        "output": float(entry["output"]),
        "cache_read": rate("cache_read"),
        "cache_write_5m": rate("cache_write_5m"),
        "cache_write_1h": rate("cache_write_1h"),
    }


def apply(conn: sqlite3.Connection, catalog: Catalog) -> int:
    """(Re)price every event whose stored price version differs from the catalogue. Returns rows touched."""
    rows = conn.execute(
        """SELECT id, provider, model, local_day, input_tokens, cache_read_tokens, cache_write_5m_tokens,
                  cache_write_1h_tokens, output_tokens, unsplit_tokens, speed, note
           FROM events WHERE price_ver IS NOT ?""",
        (catalog.version,),
    ).fetchall()
    updates = []
    for row in rows:
        quote = None
        if not row["unsplit_tokens"]:  # a total without a breakdown cannot be priced
            quote = catalog.quote(
                row["provider"], row["model"], row["local_day"],
                input_tokens=row["input_tokens"], cache_read=row["cache_read_tokens"], write_5m=row["cache_write_5m_tokens"],
                write_1h=row["cache_write_1h_tokens"], output=row["output_tokens"], speed=row["speed"],
            )  # fmt: skip
        if quote and row["cache_write_5m_tokens"] and "cache_ttl_unknown" in (row["note"] or ""):
            # Priced as the cheaper 5-minute write, but the record does not say so (storage.db.TTL_UNKNOWN).
            quote = Quote(quote.cost, quote.price_id.removesuffix("~tahmini") + "~tahmini")
        updates.append((quote.cost if quote else None, quote.price_id if quote else None, catalog.version, row["id"]))
    conn.executemany("UPDATE events SET cost_usd=?, price_id=?, price_ver=? WHERE id=?", updates)
    return len(updates)
