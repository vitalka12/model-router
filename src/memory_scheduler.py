"""Trusted memory retention scheduler. Tick-based, no background threads."""

from __future__ import annotations

from datetime import datetime, timezone

from src.memory_lifecycle import apply, plan


class MemoryRetentionScheduler:
    def __init__(self, memory, *, policy=None, clock=None):
        self.memory = memory
        self.policy = policy
        self._clock = clock if callable(clock) else (
            lambda: datetime.now(timezone.utc).replace(microsecond=0)
        )
        self.last_run = None
        self.last_result = None
        self.last_error = None

    @staticmethod
    def _stamp(value):
        if isinstance(value, str):
            return value
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("timezone required")
            return value.astimezone(timezone.utc).replace(microsecond=0).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        raise ValueError("invalid clock value")

    def tick(self):
        stamp = self._stamp(self._clock())
        try:
            value = plan(self.memory, policy=self.policy, now_utc=stamp)
            result = apply(self.memory, value)
        except Exception as error:
            self.last_error = type(error).__name__
            raise
        self.last_error = None
        self.last_run = stamp
        self.last_result = {**result, "planned": value["count"], "scopes": value["scopes"]}
        return self.last_result

    def status(self):
        return {"last_run": self.last_run, "last_result": self.last_result,
                "last_error": self.last_error}
