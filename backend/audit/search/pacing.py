"""Shared paid-search admission: serial requests, breaker and per-run failure memory.

Only actual outbound attempts reserve monthly quota. The API supplies Store's durable
reservation method; standalone engines use the small in-memory implementation.
"""
import asyncio
from contextvars import ContextVar
from typing import Protocol

from audit.search.base import SearchState


# Created once around AuditEngine.run, inherited across graph nodes, reset on every exit.
# Mutable per-run mapping lets child tasks in one run share failures without leaking
# them to another run. Outside an audit there is deliberately no remembered run.
run_failures: ContextVar[dict[str, tuple[str, SearchState]] | None] = ContextVar(
    'search_run_failures', default=None)
# A mutable remaining count is shared by graph child tasks, just like failure memory.
# No run context means no audit query limit (for standalone provider use).
run_search_budget: ContextVar[list[int] | None] = ContextVar('search_run_budget', default=None)


def remaining_search_queries() -> int | None:
    budget = run_search_budget.get()
    return budget[0] if budget is not None else None


def consume_search_query() -> bool:
    budget = run_search_budget.get()
    if budget is None:
        return True
    if budget[0] <= 0:
        return False
    budget[0] -= 1
    return True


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
        # Failure memories (one per audit) already counted in this streak.
        self.refused_runs: list[dict] = []
        self.open_until = 0.0
        self.retry_until = 0.0

    async def wait(self):
        if self.last_start is not None:
            delay = self.interval - (self.clock() - self.last_start)
            if delay > 0:
                await self.sleep(delay)

    def refused(self, retry_after: str | None, run: dict | None = None):
        """Count one refusal, or one per audit when its failure memory is given."""
        # By identity: the memories of different audits are often equal (empty).
        if run is None or not any(run is counted for counted in self.refused_runs):
            self.refusals += 1
            # An open breaker needs no more names, so the list never outgrows the threshold.
            if run is not None and self.refusals <= self.threshold:
                self.refused_runs.append(run)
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

    def end_streak(self):
        self.refusals = 0
        self.refused_runs.clear()

    def reset(self):
        self.end_streak()
        self.retry_until = self.open_until = 0.0
