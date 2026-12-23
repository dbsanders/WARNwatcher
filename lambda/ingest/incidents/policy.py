"""Deployment switches and bounds. No user-supplied URLs, prompts or table names."""

from dataclasses import dataclass, field
from datetime import timezone
import json
import os

from collection import SOURCES

REPOSITORY = "dbsanders/WARNwatcher"
COLLECTORS = {"CA": ("ca_xlsx", "1"), "NC": ("nc_csv", "1")}


def stamp(value):
    if not value.tzinfo:
        raise ValueError("Expected a timezone-aware timestamp")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _codes(value):
    return frozenset(filter(None, value.split(",")))


@dataclass(frozen=True)
class Policy:
    states: frozenset = frozenset()
    notifications: bool = False
    repair: bool = False
    repair_states: frozenset = frozenset()
    dry_run: bool = True
    max_daily: int = 5
    max_attempts: int = 2
    concurrent: int = 2
    minutes: int = 20
    cooldown_hours: int = 6
    max_bytes: int = 4096
    thresholds: dict = field(default_factory=dict)

    def __post_init__(self):
        if any(type(value) is not bool for value in (self.notifications, self.repair, self.dry_run)):
            raise ValueError("Collector flags must be booleans")
        if not self.states <= SOURCES.keys() or not self.repair_states <= self.states:
            raise ValueError("Unsupported collector rollout")
        for value, low, high in ((self.max_daily, 1, 100), (self.max_attempts, 1, 10),
                                 (self.concurrent, 1, 10), (self.minutes, 10, 20),
                                 (self.cooldown_hours, 1, 168), (self.max_bytes, 256, 16384)):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Unsafe collector repair bound")
        for state, options in self.thresholds.items():
            if state not in {"default", *SOURCES} or not isinstance(options, dict):
                raise ValueError("Invalid state threshold group")
            for name in ("failures", "structural", "grace_minutes"):
                value = options.get(name, 1)
                if type(value) is not int or not 1 <= value <= (1440 if name == "grace_minutes" else 30):
                    raise ValueError("Invalid collector threshold")

    def rules(self, state):
        return {"failures": 3, "structural": 1, "grace_minutes": 120,
                **self.thresholds.get("default", {}), **self.thresholds.get(state, {})}

    def validation(self, state):
        return {k: v for k, v in self.rules(state).items() if k not in ("failures", "structural", "grace_minutes")}

    def enabled(self, state):
        return self.repair and state in self.repair_states and state in self.states

    @classmethod
    def environment(cls):
        # No configuration means no collection journal, notifications or dispatch.
        config = json.loads(os.environ.get("COLLECTOR_POLICY", "{}"))
        return cls(states=_codes(os.environ.get("MONITORED_STATES", "")),
                   repair_states=frozenset(config.pop("repair_states", [])), **config)
