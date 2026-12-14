"""Shared paid-search admission: serial requests, breaker and per-run failure memory.

Only actual outbound attempts reserve monthly quota. The API supplies Store's durable
reservation method; standalone engines use the small in-memory implementation.
"""
import asyncio
from contextvars import ContextVar
from typing import Protocol


# Created once around AuditEngine.run, inherited across graph nodes, reset on every exit.
# Mutable per-run mapping lets child tasks in one run share failures without leaking
# them to another run. Outside an audit there is deliberately no remembered run.
run_failures: ContextVar[dict[str, str] | None] = ContextVar('search_run_failures', default=None)


class SearchUsageStore(Protocol):
    def reserve_search(self, provider: str, month: str, cap: int) -> bool: ...


class MemorySearchUsageStore:
    def __init__(self):
        self.counts: dict[tuple[str, str], int] = {}

    def reserve_search(self, provider: str, month: str, cap: int) -> bool:
        key = (provider, month)
        count = self.counts.get(key, 0)
        if count >= cap:
            return False
        self.counts[key] = count + 1
        return True


class Pacing:
    def __init__(self, *, interval, threshold, cooldown, clock, sleep):
        self.lock = asyncio.Lock()
        self.interval = interval
        self.threshold = threshold
        self.cooldown = cooldown
        self.clock = clock
        self.sleep = sleep
        self.last_start: float | None = None
        self.refusals = 0
        self.open_until = 0.0
        self.retry_until = 0.0

    async def wait(self):
        if self.last_start is not None:
            delay = self.interval - (self.clock() - self.last_start)
            if delay > 0:
                await self.sleep(delay)

    def refused(self, retry_after: str | None):
        self.refusals += 1
        if retry_after:
            try:
                seconds = float(retry_after)
                # Numeric seconds only; no HTTP-date parsing or upstream text recording.
                if seconds > 0:
                    self.retry_until = max(self.retry_until,
                                           self.clock() + min(seconds, 86400))
            except ValueError:
                pass
        if self.refusals >= self.threshold:
            self.open_until = max(self.clock() + self.cooldown, self.retry_until)

    def reset(self):
        self.refusals = 0
        self.retry_until = self.open_until = 0.0
