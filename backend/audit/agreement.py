"""Private aggregate comparison of live results with archive human decisions."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import math

from sqlalchemy import func, select
from sqlalchemy.engine import Connection

from audit.db import ARCHIVE_DECISIONS, ArchiveDecisionChange, ArticleRow, Run
from audit.domain import needs_human_check


# The archive's known human decisions. Anything else is reported as "unknown", never
# verbatim, and is left out of decided denominators like "undecided".
DECISIONS = ARCHIVE_DECISIONS


def _decision_label(decision) -> str:
    if decision is None:
        return "undecided"
    return decision if decision in DECISIONS else "unknown"


def _alert(verdict, flags) -> bool:
    """The shared result rule; an unknown saved verdict fails closed as an alert."""
    try:
        return needs_human_check(verdict, flags if isinstance(flags, list) else [])
    except ValueError:
        return True


def upper_bound_95(k, n) -> float | None:
    """One-sided 95% Clopper-Pearson upper bound for a binomial rate."""
    if not 0 <= k <= n:
        raise ValueError("Expected 0 <= k <= n")
    if n == 0:
        return None
    if k == n:
        return 1.0
    if k == 0:
        return 1 - 0.05 ** (1 / n)
    # Log-space avoids overflowing combinations and underflowing individual terms.
    coefficients = [math.lgamma(n + 1) - math.lgamma(j + 1)
                    - math.lgamma(n - j + 1) for j in range(k + 1)]
    low, high = k / n, 1.0
    for _ in range(60):
        p = (low + high) / 2
        terms = [c + j * math.log(p) + (n - j) * math.log1p(-p)
                 for j, c in enumerate(coefficients)]
        peak = max(terms)
        cdf = math.exp(peak) * math.fsum(math.exp(t - peak) for t in terms)
        if cdf > 0.05:
            low = p
        else:
            high = p
    return (low + high) / 2


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Expected a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def agreement_summary(engine, *, since: datetime, until: datetime) -> dict:
    """Count each article's latest succeeded live run within [since, until).

    Compare against current archive decisions. Late censorship uses the latest
    local observation of a change to censored.
    No article identity or content is returned or loaded.
    """
    latest = select(
        Run.article_ref, Run.verdict, Run.finished_at, Run.output["flags"].label("flags"),
        func.row_number().over(partition_by=Run.article_ref, order_by=(
            Run.finished_at.desc(), Run.id.desc())).label("position"),
    ).where(Run.status == "succeeded", Run.category == "live",
            Run.finished_at >= _utc(since).isoformat(),
            Run.finished_at < _utc(until).isoformat()).subquery()
    last_censored = select(
        ArchiveDecisionChange.article_ref,
        # The latest change to censored: one after the run is a late censorship even
        # when an earlier censored decision was withdrawn before it.
        func.max(ArchiveDecisionChange.observed_at).label("censored_at"),
    ).where(ArchiveDecisionChange.decision == "censored").group_by(
        ArchiveDecisionChange.article_ref).subquery()
    query = select(latest.c.verdict, latest.c.flags, latest.c.finished_at,
                   ArticleRow.archive_decision, last_censored.c.censored_at).join(
        ArticleRow, ArticleRow.ref == latest.c.article_ref).outerjoin(
        last_censored, last_censored.c.article_ref == latest.c.article_ref).where(
            latest.c.position == 1)
    matrix, by_check = {}, {"alert": {}, "close": {}}
    articles = late = 0
    context = nullcontext(engine) if isinstance(engine, Connection) else engine.connect()
    with context as connection:
        for verdict, flags, finished, decision, censored_at in connection.execute(query):
            articles += 1
            label = _decision_label(decision)
            counts = matrix.setdefault(verdict, {})
            counts[label] = counts.get(label, 0) + 1
            group = "alert" if _alert(verdict, flags) else "close"
            counts = by_check[group]
            counts[label] = counts.get(label, 0) + 1
            if (group == "close" and decision == "censored" and censored_at
                    and datetime.fromisoformat(censored_at) > datetime.fromisoformat(finished)):
                late += 1
    closes, alerts = by_check["close"], by_check["alert"]

    def rates(counts, target):
        decided = sum(value for key, value in counts.items() if key in DECISIONS)
        count = counts.get(target, 0)
        return decided, count, count / decided if decided else None, upper_bound_95(count, decided)

    decided_closes, censored, missed_rate, missed_upper = rates(closes, "censored")
    decided_alerts, discarded, discard_rate, discard_upper = rates(alerts, "not_preserved")
    return {
        "articles": articles, "matrix": matrix, "by_check": by_check,
        "missed": {"closes": sum(closes.values()), "decided_closes": decided_closes,
                   "censored": censored, "rate": missed_rate, "upper_95": missed_upper,
                   "censored_after_run": late},
        "discarded_alerts": {"alerts": sum(alerts.values()), "decided_alerts": decided_alerts,
                             "discarded": discarded, "rate": discard_rate,
                             "upper_95": discard_upper},
    }


def weekly(engine, *, weeks: int, now: datetime) -> dict:
    """Newest ISO week first, including this week, plus an all-time total."""
    if weeks < 1:
        raise ValueError("Expected at least one week")
    now = _utc(now)
    monday = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=now.weekday())
    summaries = []
    for index in range(weeks):
        start = monday - timedelta(weeks=index)
        end = start + timedelta(weeks=1)
        summaries.append({"since": start.isoformat(), "until": end.isoformat(),
                          **agreement_summary(engine, since=start, until=end)})
    return {"weeks": summaries, "total": agreement_summary(
        engine, since=datetime.min.replace(tzinfo=timezone.utc),
        until=datetime.max.replace(tzinfo=timezone.utc))}
