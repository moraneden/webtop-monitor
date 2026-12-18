"""Persistent 'already seen' store so each event notifies exactly once.

Stored as a flat JSON file: a set of event keys plus the last counter values
per account (counters are a level, not a discrete event, so we remember the
last value and only fire when it goes up).
"""

from __future__ import annotations

import json
import os


class State:
    def __init__(self, path: str):
        self.path = path
        self.seen_keys: set[str] = set()
        self.counters: dict[str, dict] = {}
        # Grade bells held while GetGrades has no value yet: key -> {since, event}.
        self.pending: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.seen_keys = set(data.get("seen_keys", []))
            self.counters = dict(data.get("counters", {}))
            self.pending = dict(data.get("pending", {}))
        except (ValueError, OSError):
            # Corrupt/unreadable state should not crash the monitor; start fresh.
            self.seen_keys = set()
            self.counters = {}
            self.pending = {}

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "seen_keys": sorted(self.seen_keys),
                    "counters": self.counters,
                    "pending": self.pending,
                },
                fh,
                ensure_ascii=False,
                indent=2,
            )
        os.replace(tmp, self.path)

    def is_seen(self, key: str) -> bool:
        return key in self.seen_keys

    def mark_seen(self, key: str) -> None:
        self.seen_keys.add(key)

    def has_prefix(self, prefix: str) -> bool:
        """True if any seen key starts with prefix (per-source baseline)."""
        return any(key.startswith(prefix) for key in self.seen_keys)

    def is_first_run(self) -> bool:
        return not self.seen_keys and not self.counters
