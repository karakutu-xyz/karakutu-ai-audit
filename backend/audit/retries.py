"""Automatic retry schedules derived only from immutable run metadata."""
from collections.abc import Iterable
from datetime import datetime, timedelta


RETRY_OFFSETS = (timedelta(hours=1), timedelta(hours=24), timedelta(hours=48))
AUTOMATIC_ATTEMPTS = 4
RETRY_MIN_GAP = timedelta(hours=1)


def retry_state(runs: Iterable[tuple[str, str, str | None, str]], *,
                category="live", archive_id=None, ref="") -> dict | None:
    """Runs are (origin, status, finished_at, created_at) tuples.

    A late retry starts a new minimum gap, preventing catch-up bursts after downtime.
    Any manual, active, stopped or successful run ends the automatic schedule.
    """
    if category != "live" or archive_id is None or not ref.startswith("ka-"):
        return None
    runs = list(runs)
    if not runs or any(origin != "poll" or status != "failed"
                       for origin, status, _, _ in runs):
        return None
    attempts = len(runs)
    exhausted = attempts >= AUTOMATIC_ATTEMPTS
    next_retry = None
    if not exhausted:
        failures = [datetime.fromisoformat(finished or created)
                    for _, _, finished, created in runs]
        next_retry = max(min(failures) + RETRY_OFFSETS[attempts - 1],
                         max(failures) + RETRY_MIN_GAP).isoformat()
    return {"state": "exhausted" if exhausted else "scheduled",
            "attempts": attempts, "max_attempts": AUTOMATIC_ATTEMPTS,
            "next_retry_at": next_retry,
            "reason": "retries_exhausted" if exhausted else None}


def retry_due(retry: dict | None, at: str) -> bool:
    """Compare instants, never ISO strings, whose fraction and offset forms vary."""
    return bool(retry and retry["state"] == "scheduled"
                and datetime.fromisoformat(retry["next_retry_at"])
                <= datetime.fromisoformat(at))
