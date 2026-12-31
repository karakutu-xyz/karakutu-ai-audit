"""Durable automatic retries over fabricated articles and deterministic UTC times."""
import asyncio
from datetime import datetime, timedelta, timezone
import threading

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event

import audit.db as db
from audit.agreement import agreement_summary
from audit.api import create_app
from audit.db import ArticleStoreError, Store
from audit.retries import retry_state
from test_api import FakeEngine, await_run_tasks, settings
from test_articles import add_article
from test_db import workflow
from test_poller import service, runs


FIRST = datetime(2026, 12, 1, tzinfo=timezone.utc)


def at(hours):
    return (FIRST + timedelta(hours=hours)).isoformat()


def state(runs, **kwargs):
    return retry_state(runs, ref="ka-1", archive_id="1", **kwargs)


def failure(hours, *, finished=True):
    return ("poll", "failed", at(hours) if finished else None, at(hours))


@pytest.mark.parametrize("hours,expected", [([0], 1), ([0, 1], 24),
    ([0, 1, 24], 48), ([0, 30], 31), ([0, 1, 60], 61)])
def test_retry_schedule_and_late_floor(hours, expected):
    assert state([failure(hour) for hour in reversed(hours)]) == {
        "state": "scheduled", "attempts": len(hours), "max_attempts": 4,
        "next_retry_at": at(expected), "reason": None}
    assert state([failure(0, finished=False)])["next_retry_at"] == at(1)


def test_exhaustion():
    assert state([failure(hour) for hour in [0, 1, 24, 48]]) == {
        "state": "exhausted", "attempts": 4, "max_attempts": 4,
        "next_retry_at": None, "reason": "retries_exhausted"}


@pytest.mark.parametrize("origin,status", [("poll", "succeeded"), ("article", "failed"),
    ("api", "failed"), ("webhook", "failed"), ("benchmark", "failed"),
    ("poll", "cancelled"), ("poll", "queued"), ("poll", "running")])
def test_other_runs_stop_schedule(origin, status):
    assert state([failure(0), (origin, status, at(1), at(1))]) is None


def test_only_live_archive_articles_with_failures_qualify():
    assert state([]) is None
    assert state([failure(0)], category="benchmark") is None
    assert retry_state([failure(0)], ref="u-fiction", archive_id="1") is None
    assert retry_state([failure(0)], ref="ka-1") is None


def article(store, number, **extra):
    return add_article(store, ref=f"ka-{number}", archive_id=str(number),
                       category="live", url=f"https://paper.example/retry-{number}", **extra)


def failed(store, ref, hour, monkeypatch, *, origin="poll", code="audit_failed"):
    monkeypatch.setattr(db, "now", lambda: at(hour))
    run = store.create_run(workflow_id="wf_test", category="live", origin=origin,
                           input={}, article_ref=ref)
    store.fail_run(run["id"], code)
    return run["id"]


def test_failure_messages_state_only_the_fact(database_url, monkeypatch):
    # The saved text outlives the schedule (exhausted, manual runs), so it carries no advice.
    assert db.ERRORS["interrupted"] == "The service stopped before this audit completed."
    assert db.ERRORS["audit_failed"] == "The audit could not be completed."
    store = Store(database_url)
    workflow(store)
    article(store, 1)
    article(store, 2)
    for ref, code in (("ka-1", "audit_failed"), ("ka-2", "interrupted")):
        run = store.run(failed(store, ref, 0, monkeypatch, code=code))
        assert run["error"] == {"code": code, "message": db.ERRORS[code]}
        assert "retr" not in run["error"]["message"].lower()


def test_store_due_order_guard_metadata_and_restart(database_url, monkeypatch):
    store = Store(database_url)
    workflow(store)
    for number in range(1, 8):
        article(store, number)
    failed(store, "ka-1", 0, monkeypatch)
    failed(store, "ka-2", .5, monkeypatch, code="interrupted")
    failed(store, "ka-3", 10, monkeypatch)
    for hour in [0, 1, 24, 48]:
        failed(store, "ka-4", hour, monkeypatch)
    failed(store, "ka-5", 0, monkeypatch)
    failed(store, "ka-5", 1, monkeypatch, origin="article")
    failed(store, "ka-7", 0, monkeypatch)
    monkeypatch.setattr(db, "now", lambda: at(1))
    queued = store.create_run(workflow_id="wf_test", category="live", origin="poll",
                              input={}, article_ref="ka-7")
    store.cancel_run(queued["id"])
    monkeypatch.setattr(db, "now", lambda: at(2))

    queries = []

    def record_sql(conn, cursor, statement, params, context, many):
        queries.append(statement)

    event.listen(store.engine, "before_cursor_execute", record_sql)
    assert store.automatic_candidates() == (["ka-1", "ka-2"], ["ka-6"])
    assert len(queries) == 1
    assert all(f"runs.{column}" not in queries[0]
               for column in ("input", "output", "steps", "error"))
    event.remove(store.engine, "before_cursor_execute", record_sql)
    for ref in ["ka-3", "ka-4", "ka-5", "ka-7"]:
        assert not store.automatic_attempt_allowed(ref)
        with pytest.raises(ArticleStoreError) as error:
            store.create_run(workflow_id="wf_test", category="live", origin="poll",
                             input={}, article_ref=ref)
        assert error.value.code == "article_has_run"
    before = store.article("ka-1")["retry"]
    assert before["next_retry_at"] == at(1)
    assert store.article("ka-4")["retry"]["reason"] == "retries_exhausted"
    assert store.article("ka-5")["retry"] is None
    store.close()
    store = Store(database_url)
    try:
        assert store.article("ka-1")["retry"] == before
        assert store.automatic_candidates() == (["ka-1", "ka-2"], ["ka-6"])
        accepted = store.create_run(workflow_id="wf_test", category="live", origin="poll",
                                    input={}, article_ref="ka-1")
        assert accepted["status"] == "queued"
        assert store.article("ka-1")["retry"] is None
    finally:
        store.close()


@pytest.mark.parametrize("enabled,due,expected", [(True, True, 1), (False, True, 0),
                                                (True, False, 0)])
async def test_poller_retries_normal_path_and_budget(
        tmp_path, database_url, monkeypatch, enabled, due, expected):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=enabled,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:2]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text("ka-1", store.article("ka-1"), refresh=True)
        original = failed(store, "ka-1", 0, monkeypatch)
        archive.version = 2
        monkeypatch.setattr(db, "now", lambda: at(2 if due else .5))
        # A due retry not read in this process must precede fresh work.
        poller.candidate_turns = {"ka-1": 1, "ka-2": 0}
        poller.read_turn = 1
        if not due:
            archive.items = archive.items[:1]
            # Stop the second article's fresh work to isolate the not-due assertion.
            await poller.fill_archive_text("ka-2", store.article("ka-2"), refresh=True)
            manual = store.create_run(workflow_id="wf_test", category="live", origin="article",
                                      input={}, article_ref="ka-2")
            store.cancel_run(manual["id"])
        archive.reads.clear()
        cycle = await poller.run_cycle()
        assert cycle["queued"] == expected
        queued = [row for row in runs(app) if row.status == "queued"]
        assert [row.article_ref for row in queued] == (["ka-1"] if expected else [])
        assert archive.reads == (["1"] if expected else [])
        if expected:
            assert queued[0].input["removed_article"]["content"] == "Invented prose version 2."
            assert store.run(original)["input"]["removed_article"]["content"] == (
                "Invented prose version 1.")


async def test_breaker_counts_distinct_articles_and_resets(tmp_path, database_url):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True) as (app, _, _):
        poller = app.state.poller
        for _ in range(4):
            await poller.record_run_outcome(failed=True, article_ref="ka-1")
        assert poller.consecutive_run_failures == 1
        assert poller.controls.effective.auto_audit_enabled
        await poller.record_run_outcome(failed=True, article_ref="ka-2")
        await poller.record_run_outcome(failed=False, article_ref="ka-3")
        assert poller.consecutive_run_failures == 0 and not poller.failure_article_refs
        for ref in ["ka-1", "ka-2", "ka-3"]:
            await poller.record_run_outcome(failed=True, article_ref=ref)
        assert not poller.controls.effective.auto_audit_enabled
        await poller.update_controls({"auto_audit_enabled": True})
        assert poller.consecutive_run_failures == 0 and not poller.failure_article_refs


def test_agreement_unaudited_and_decision_refresh(database_url, monkeypatch):
    store = Store(database_url)
    workflow(store)
    try:
        for number, decision in enumerate(["censored", "relocated", None, "preservation"], 1):
            article(store, number, archive_decision=decision)
            failed(store, f"ka-{number}", 0, monkeypatch)
        for hour in [1, 24, 48]:
            failed(store, "ka-2", hour, monkeypatch)
        failed(store, "ka-3", 1, monkeypatch, origin="article")
        monkeypatch.setattr(db, "now", lambda: at(3))
        success = store.create_run(workflow_id="wf_test", category="live", origin="article",
                                   input={}, article_ref="ka-4")
        store.complete_run(success["id"], {"response": {"verdict": "MOVED"}})
        result = agreement_summary(store.engine, since=FIRST, until=FIRST + timedelta(days=3))
        assert result["unaudited"] == {"articles": 3, "by_state": {
            "retrying": {"censored": 1}, "retries_exhausted": {"relocated": 1},
            "stopped": {"undecided": 1}}, "censored": 1}
        refresh = store.decision_refresh_candidates(
            older_than=at(100), decided_older_than=at(100), limit=10)
        assert {item["ref"] for item in refresh} == {"ka-2", "ka-3", "ka-4"}
        # A queued automatic retry stays "retrying"; a queued manual audit does not.
        monkeypatch.setattr(db, "now", lambda: at(4))
        store.create_run(workflow_id="wf_test", category="live", origin="poll",
                         input={}, article_ref="ka-1")
        article(store, 5)
        failed(store, "ka-5", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(5))
        store.create_run(workflow_id="wf_test", category="live", origin="article",
                         input={}, article_ref="ka-5")
        result = agreement_summary(store.engine, since=FIRST, until=FIRST + timedelta(days=3))
        assert result["unaudited"]["by_state"] == {
            "retrying": {"censored": 1}, "retries_exhausted": {"relocated": 1},
            "stopped": {"undecided": 2}}
        outside = agreement_summary(store.engine, since=FIRST + timedelta(hours=49),
                                    until=FIRST + timedelta(days=3))
        assert outside["unaudited"]["articles"] == 0
    finally:
        store.close()


def test_article_api_retry_and_lineage_skips_failures(tmp_path, database_url, monkeypatch):
    config = settings(tmp_path, database_url=database_url)
    with TestClient(create_app(config, FakeEngine())) as client:
        store = client.app.state.store
        workflow(store)
        article(store, 1)
        run_id = failed(store, "ka-1", 0, monkeypatch, code="interrupted")
        result = client.get(f"/api/runs/{run_id}").json()
        assert result["error"]["code"] == "interrupted"
        assert result["record_id"] is result["lineage"] is None
        retry = client.get("/api/articles/ka-1").json()["retry"]
        assert retry["attempts"] == 1 and retry["next_retry_at"] == at(1)
        assert client.get("/api/articles").json()["items"][0]["retry"] == retry
        for hour in [1, 24, 48]:
            failed(store, "ka-1", hour, monkeypatch)
        exhausted = client.get("/api/articles/ka-1").json()["retry"]
        assert exhausted["state"] == "exhausted" and exhausted["reason"] == "retries_exhausted"
        assert client.get("/api/articles").json()["items"][0]["retry"] == exhausted
        # A failed audit carries no result, so it never raises the needs-a-person alert:
        # its row says so through `retry`, and the alert filter leaves it out.
        row = client.get("/api/articles").json()
        assert row["items"][0]["needs_human_check"] is False
        assert row["items"][0]["needs_human_check_reasons"] == []
        assert row["needs_human_check_count"] == 0
        assert client.get("/api/articles", params={"needs_human_check": True}).json()[
            "total"] == 0
        assert client.get("/api/articles", params={"needs_human_check": False}).json()[
            "items"][0]["retry"] == exhausted
        monkeypatch.setattr(db, "now", lambda: at(49))
        success = store.create_run(workflow_id="wf_test", category="live", origin="article",
                                   input={}, article_ref="ka-1")
        store.complete_run(success["id"], {"response": {"verdict": "MOVED"}})
        assert store.previous_record_run_id(store.run(success["id"])) is None
        failed(store, "ka-1", 50, monkeypatch, origin="article")
        monkeypatch.setattr(db, "now", lambda: at(51))
        second = store.create_run(workflow_id="wf_test", category="live", origin="article",
                                  input={}, article_ref="ka-1")
        store.complete_run(second["id"], {"response": {"verdict": "MOVED"}})
        assert store.previous_record_run_id(store.run(second["id"])) == success["id"]


async def test_executed_retries_share_one_breaker_article(tmp_path, database_url, monkeypatch):
    config = settings(tmp_path, database_url=database_url, auto_audit_enabled=True)
    app = create_app(config, FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        article(store, 1)
        for hour in [0, 1, 24, 48]:
            monkeypatch.setattr(db, "now", lambda hour=hour: at(hour))
            run_id = poller.submit(None, "live", "poll", article_ref="ka-1")["run"]["id"]
            await await_run_tasks(app)
            assert store.run(run_id)["status"] == "failed"
            assert poller.controls.effective.auto_audit_enabled
            assert poller.consecutive_run_failures == 1
            assert poller.failure_article_refs == {"ka-1"}
        assert store.article("ka-1")["retry"]["state"] == "exhausted"


@pytest.mark.parametrize("failure_mode", ["read", "submit"])
async def test_unreadable_due_retry_cannot_starve_retries_or_fresh(
        tmp_path, database_url, monkeypatch, failure_mode):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1,
                       poll_interval_minutes=1440) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:3]
        store.import_articles(archive.items)
        workflow(store)
        for number in (1, 2):
            await poller.fill_archive_text(
                f"ka-{number}", store.article_for_polling(f"ka-{number}"), refresh=True)
            failed(store, f"ka-{number}", number - 1, monkeypatch)
        read, submit = archive.get_article, poller.submit

        async def unreadable(article_id):
            if article_id == "1" and failure_mode == "read":
                archive.reads.append(article_id)
                return None
            return await read(article_id)

        def submit_or_fail(*args, **kwargs):
            if kwargs["article_ref"] == "ka-1" and failure_mode == "submit":
                raise ValueError("fabricated unusable metadata")
            return submit(*args, **kwargs)

        archive.get_article = unreadable
        poller.submit = submit_or_fail
        archive.reads.clear()
        queued = []
        # No polling/refresh check may load API detail or historical run JSON.
        monkeypatch.setattr(store, "article", lambda ref: pytest.fail("loaded detail"))
        for cycle in range(5):
            monkeypatch.setattr(db, "now", lambda cycle=cycle: at(24 * (cycle + 1)))
            app.state.article_fill_clock = lambda cycle=cycle: 86400 * (cycle + 1)
            await poller.run_cycle()
            for run in runs(app):
                if run.status == "queued":
                    queued.append(run.article_ref)
                    store.cancel_run(run.id)  # Free the next cycle's budget.
        assert set(archive.reads) == {"1", "2", "3"}
        assert archive.reads[:3] == ["1", "2", "3"]
        assert queued == ["ka-2", "ka-3"]
        assert "ka-1" in poller.tried_refs
        failed(store, "ka-1", 100, monkeypatch, origin="article")
        monkeypatch.setattr(db, "now", lambda: at(101))
        await poller.run_cycle()
        assert "ka-1" not in poller.candidate_turns


async def test_readable_retry_leaves_candidates(tmp_path, database_url, monkeypatch):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text(
            "ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        archive.read_failure = True
        await poller.run_cycle()
        assert "ka-1" in poller.tried_refs
        archive.read_failure = False
        # The completed missing read consumed attempt two; the next is due at +24 h.
        monkeypatch.setattr(db, "now", lambda: at(24))
        app.state.article_fill_clock = lambda: float("inf")
        cycle = await poller.run_cycle()
        assert cycle["queued"] == 1
        for run in runs(app):
            store.cancel_run(run.id)
        await poller.run_cycle()
        assert "ka-1" not in poller.candidate_turns


@pytest.mark.parametrize("failure_mode", ["read", "submit"])
async def test_deferred_retry_progresses_under_continuous_intake(
        tmp_path, database_url, monkeypatch, failure_mode):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        incoming = list(archive.items)
        archive.items = incoming[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text(
            "ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        read, submit = archive.get_article, poller.submit
        readable = False

        async def read_or_fail(article_id):
            if article_id == "1" and not readable and failure_mode == "read":
                archive.reads.append(article_id)
                return None
            return await read(article_id)

        def submit_or_fail(*args, **kwargs):
            if kwargs["article_ref"] == "ka-1" and not readable and failure_mode == "submit":
                raise ValueError("Fabricated metadata failure")
            return submit(*args, **kwargs)

        archive.get_article, poller.submit = read_or_fail, submit_or_fail
        archive.reads.clear()
        queued = []
        for cycle in range(6):
            monkeypatch.setattr(db, "now", lambda cycle=cycle: at(2 + 24 * cycle))
            app.state.article_fill_clock = lambda cycle=cycle: 86400 * (cycle + 1)
            archive.items = incoming[:cycle + 2]  # One newer article every cycle.
            if cycle == 3:
                readable = True
            await poller.run_cycle()
            for run in runs(app):
                if run.status == "queued":
                    queued.append((cycle, run.article_ref))
                    store.cancel_run(run.id)
        assert archive.reads[:4] == ["1", "2", "1", "3"]
        assert any(cycle >= 3 and ref == "ka-1" for cycle, ref in queued)
        assert any(ref != "ka-1" for _, ref in queued)
        await poller.run_cycle()
        assert "ka-1" not in poller.candidate_turns


@pytest.mark.parametrize("output,error,code", [
    ({}, None, "invalid_verdict"),
    ({"verdict": "MOVED"}, {"code": "interrupted", "message": "Fixed error."}, "run_error"),
])
def test_api_record_identity_and_predecessor_skip_rejected_success(
        tmp_path, database_url, monkeypatch, output, error, code):
    from audit.record import RecordError, build_record

    config = settings(tmp_path, database_url=database_url)
    with TestClient(create_app(config, FakeEngine())) as client:
        store = client.app.state.store
        workflow(store)
        article(store, 1)

        def complete(hour, response):
            monkeypatch.setattr(db, "now", lambda: at(hour))
            run = store.create_run(workflow_id="wf_test", category="live", origin="article",
                                   input={}, article_ref="ka-1")
            store.complete_run(run["id"], {"response": response})
            return run["id"]

        first = complete(0, {"verdict": "MOVED"})
        rejected = complete(1, output)
        if error is not None:
            store._update(rejected, statuses=("succeeded",), error=error)
        response = client.get(f"/api/runs/{rejected}")
        assert response.status_code == 200
        result = response.json()
        assert result["verdict"] == output.get("verdict")
        assert result["record_id"] is result["lineage"] is None
        with pytest.raises(RecordError, match=f"^{code}$"):
            build_record(store.run(rejected), store.workflow("wf_test"))
        following = complete(2, {"verdict": "MOVED"})
        result = client.get(f"/api/runs/{following}").json()
        assert result["lineage"] == {"kind": "re_audit", "previous_record_id": first + ".r0"}


async def test_read_order_bounds_wait_for_multiple_unreadable_retries(
        tmp_path, database_url, monkeypatch):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        incoming = list(archive.items)
        archive.items = incoming[:2]
        store.import_articles(archive.items)
        workflow(store)
        for number in (1, 2):
            await poller.fill_archive_text(
                f"ka-{number}", store.article_for_polling(f"ka-{number}"), refresh=True)
            failed(store, f"ka-{number}", 0, monkeypatch)
        read = archive.get_article

        async def unreadable(article_id):
            if article_id in {"1", "2"}:
                archive.reads.append(article_id)
                return None
            return await read(article_id)

        archive.get_article = unreadable
        archive.reads.clear()
        for cycle in range(8):
            monkeypatch.setattr(db, "now", lambda cycle=cycle: at(2 + 24 * cycle))
            app.state.article_fill_clock = lambda cycle=cycle: 86400 * (cycle + 1)
            archive.items = incoming[:cycle + 3]
            await poller.run_cycle()
            for run in runs(app):
                if run.status == "queued":
                    store.cancel_run(run.id)
        assert archive.reads == ["1", "2", "3", "1", "4", "2", "5", "6"]
        assert poller.candidate_turns["ka-1"] < poller.candidate_turns["ka-2"]


async def test_untried_due_retries_take_priority_over_tried_work(
        tmp_path, database_url, monkeypatch):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        incoming = [{"article_id": i, "url": f"https://paper.example/fiction-{i}",
                     "title": f"Invented report {i}"} for i in range(1, 15)]
        archive.items = incoming[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text(
            "ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        archive.read_failure = True
        await poller.run_cycle()
        assert "ka-1" in poller.tried_refs
        archive.read_failure = False
        archive.reads.clear()
        for cycle in range(12):
            archive.items = incoming[:cycle + 3]
            store.import_articles(archive.items)
            ref = f"ka-{cycle + 2}"
            await poller.fill_archive_text(
                ref, store.article_for_polling(ref), refresh=True)
            archive.reads.pop()  # Fixture setup is outside the polling budget.
            failed(store, ref, cycle, monkeypatch)
            monkeypatch.setattr(db, "now", lambda cycle=cycle: at(25 + cycle))
            app.state.article_fill_clock = lambda: float("inf")
            await poller.run_cycle()
            for run in runs(app):
                if run.status == "queued":
                    store.cancel_run(run.id)
        assert archive.reads == [str(i) for i in range(2, 14)]
        assert "ka-1" in poller.candidate_turns
        # When untried due arrivals end, the oldest tried retry is next.
        await poller.run_cycle()
        assert archive.reads[-1] == "1"


@pytest.mark.parametrize("previously_tried", [True, False])
async def test_locked_cooldown_does_not_spend_read_or_change_key(
        tmp_path, database_url, monkeypatch, previously_tried):
    import asyncio

    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:2]
        store.import_articles(archive.items)
        workflow(store)
        for number in (1, 2):
            await poller.fill_archive_text(
                f"ka-{number}", store.article_for_polling(f"ka-{number}"), refresh=True)
            failed(store, f"ka-{number}", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        poller.candidate_turns = {"ka-1": 0, "ka-2": 0}
        poller.tried_refs = {"ka-1", "ka-2"} if previously_tried else set()
        foreground_reading, finish_foreground = asyncio.Event(), asyncio.Event()
        poller_waiting = asyncio.Event()
        fill = poller.fill_archive_text

        async def unreadable(article_id):
            archive.reads.append(article_id)
            if article_id == "1":
                foreground_reading.set()
                await finish_foreground.wait()
            return None

        async def waiting_fill(*args, **kwargs):
            poller_waiting.set()
            return await fill(*args, **kwargs)

        archive.reads.clear()
        archive.get_article = unreadable
        poller.fill_archive_text = waiting_fill
        foreground = asyncio.create_task(fill("ka-1", store.article("ka-1"), refresh=True))
        await asyncio.wait_for(foreground_reading.wait(), 5)
        cycle_task = asyncio.create_task(poller.run_cycle())
        try:
            await asyncio.wait_for(poller_waiting.wait(), 5)
            finish_foreground.set()
            await foreground
            cycle = await asyncio.wait_for(cycle_task, 5)
        finally:
            finish_foreground.set()
            foreground.cancel()
            cycle_task.cancel()
            await asyncio.gather(foreground, cycle_task, return_exceptions=True)
        assert archive.reads == ["1", "2"]
        assert cycle["queued"] == 0
        assert poller.read_turn == 1
        assert poller.candidate_turns == {"ka-1": 0, "ka-2": 1}


@pytest.mark.parametrize("unreadable_count", [1, 2, 4])
async def test_least_recently_tried_bounds_fresh_wait_with_daily_arrivals(
        tmp_path, database_url, monkeypatch, unreadable_count):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1,
                       poll_interval_minutes=720) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        incoming = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                    for i in range(1, 70)]
        archive.items = incoming[:unreadable_count + 1]
        store.import_articles(archive.items)
        workflow(store)
        for number in range(1, unreadable_count + 1):
            await poller.fill_archive_text(
                f"ka-{number}", store.article_for_polling(f"ka-{number}"), refresh=True)
            failed(store, f"ka-{number}", 0, monkeypatch)
        read = archive.get_article
        target = str(unreadable_count + 1)
        target_failed = False

        async def unreadable(article_id):
            nonlocal target_failed
            if int(article_id) <= unreadable_count or (article_id == target and not target_failed):
                archive.reads.append(article_id)
                target_failed |= article_id == target
                return None
            return await read(article_id)

        archive.get_article = unreadable
        archive.reads.clear()
        target_reads = []
        for cycle in range(64):
            monkeypatch.setattr(db, "now", lambda cycle=cycle: at(2 + 12 * cycle))
            app.state.article_fill_clock = lambda cycle=cycle: 86400 * (cycle + 1)
            arrival_offset = unreadable_count if unreadable_count > 1 else 0
            archive.items = incoming[:unreadable_count + 1
                                     + max(0, cycle - arrival_offset) // 2]
            before = len(archive.reads)
            await poller.run_cycle()
            if target in archive.reads[before:]:
                target_reads.append(cycle)
            assert len(archive.reads) - before <= 1
            for run in runs(app):
                if run.status == "queued":
                    store.cancel_run(run.id)
        assert len(target_reads) == 2
        assert target_reads[0] <= unreadable_count
        assert target_reads[1] - target_reads[0] <= unreadable_count + 1
        assert any(run.article_ref == f"ka-{target}" and run.status == "cancelled"
                   for run in runs(app))


async def test_returning_due_retry_already_read_has_no_untried_priority(
        tmp_path, database_url, monkeypatch):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        app.state.queue_open.clear()
        store, poller = app.state.store, app.state.poller
        incoming = list(archive.items)
        archive.items = incoming[:2]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text("ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        await poller.run_cycle()
        retry = next(run for run in runs(app) if run.status == "queued")
        store.fail_run(retry.id, "audit_failed")
        monkeypatch.setattr(db, "now", lambda: at(3))
        archive.items = incoming[:3]
        await poller.run_cycle()  # Retry is not due; fresh article 3 arrives behind 2.
        assert "ka-1" not in poller.candidate_turns
        for run in runs(app):
            if run.status == "queued":
                store.cancel_run(run.id)
        monkeypatch.setattr(db, "now", lambda: at(25))
        archive.reads.clear()
        await poller.run_cycle()
        assert archive.reads == ["3"]  # Waiting fresh work precedes the returning retry.


async def test_three_executed_first_attempts_disable_auto_audit(tmp_path, database_url, monkeypatch):
    app = create_app(settings(tmp_path, database_url=database_url, auto_audit_enabled=True), FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        monkeypatch.setattr(db, "now", lambda: at(0))
        for number in range(1, 4):
            article(store, number)
            poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
            await await_run_tasks(app)
        assert poller.consecutive_run_failures == 3
        assert not poller.controls.effective.auto_audit_enabled


@pytest.mark.parametrize("queued", [False, True])
async def test_restarted_retry_failures_keep_auto_audit_on(
        tmp_path, database_url, monkeypatch, queued):
    config = settings(tmp_path, database_url=database_url, auto_audit_enabled=True)
    app = create_app(config, FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        store = app.state.store
        workflow(store)
        for number in range(1, 5):
            article(store, number)
            failed(store, f"ka-{number}", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        if queued:
            app.state.queue_open.clear()
            for number in range(1, 5):
                app.state.poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
    app = create_app(config, FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        poller = app.state.poller
        if not queued:
            for number in range(1, 5):
                poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
                await await_run_tasks(app)
        if queued:
            await await_run_tasks(app)
        assert all(row.status == "failed" for row in runs(app))
        assert len(runs(app)) == 8
        assert poller.consecutive_run_failures == 4
        assert poller.controls.effective.auto_audit_enabled


@pytest.mark.parametrize("first_position", [0, 1, 2])
async def test_mixed_executed_failures_disable_at_third(tmp_path, database_url, monkeypatch, first_position):
    app = create_app(settings(tmp_path, database_url=database_url, auto_audit_enabled=True), FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        workflow(store)
        for number in range(1, 4):
            article(store, number)
            if number - 1 != first_position:
                failed(store, f"ka-{number}", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        for number in range(1, 4):
            poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
            await await_run_tasks(app)
            assert poller.controls.effective.auto_audit_enabled == (number < 3)


@pytest.mark.parametrize("reset", ["success", "enable"])
async def test_breaker_reset_forgets_first_attempt(tmp_path, database_url, monkeypatch, reset):
    app = create_app(settings(tmp_path, database_url=database_url, auto_audit_enabled=True), FakeEngine(fail=True))
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        workflow(store)
        article(store, 1)
        poller.submit(None, "live", "poll", article_ref="ka-1")
        await await_run_tasks(app)
        if reset == "success":
            await poller.record_run_outcome(failed=False)
        else:
            await poller.update_controls({"auto_audit_enabled": True})
        assert poller.consecutive_run_failures == 0
        for number in range(2, 5):
            article(store, number)
            failed(store, f"ka-{number}", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        for number in range(2, 5):
            poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
            await await_run_tasks(app)
        assert poller.consecutive_run_failures == 3
        assert poller.controls.effective.auto_audit_enabled


async def test_enabling_during_the_attempt_lookup_leaves_no_first_attempt(
        tmp_path, database_url, monkeypatch):
    app = create_app(settings(tmp_path, database_url=database_url, auto_audit_enabled=True),
                     FakeEngine())
    async with app.router.lifespan_context(app):
        poller = app.state.poller
        looking, release = threading.Event(), threading.Event()

        def lookup(_ref):
            looking.set()
            assert release.wait(5)
            return True

        monkeypatch.setattr(app.state.store, "first_automatic_attempt", lookup)
        failure = asyncio.create_task(
            poller.record_run_outcome(failed=True, article_ref="ka-1"))
        assert await asyncio.to_thread(looking.wait, 5)
        await poller.update_controls({"auto_audit_enabled": True})
        release.set()
        await failure
        monkeypatch.setattr(app.state.store, "first_automatic_attempt", lambda _ref: False)
        for ref in ("ka-2", "ka-3", "ka-4"):
            await poller.record_run_outcome(failed=True, article_ref=ref)
        assert poller.consecutive_run_failures == 3
        assert poller.controls.effective.auto_audit_enabled


def test_first_automatic_attempt_reads_count_only(database_url, monkeypatch):
    store = Store(database_url)
    workflow(store)
    article(store, 1)
    failed(store, "ka-1", 0, monkeypatch)
    queries = []

    def record_sql(conn, cursor, statement, params, context, many):
        queries.append(statement)

    event.listen(store.engine, "before_cursor_execute", record_sql)
    try:
        assert store.first_automatic_attempt("ka-1")
        assert len(queries) == 1 and "count(" in queries[0].lower()
        assert all(f"runs.{column}" not in queries[0]
                   for column in ("input", "output", "steps", "error"))
    finally:
        event.remove(store.engine, "before_cursor_execute", record_sql)
    failed(store, "ka-1", 1, monkeypatch)
    assert not store.first_automatic_attempt("ka-1")
    store.close()


@pytest.mark.parametrize("missing,saved_empty", [
    ("empty", True), ("gone", False), ("gone", True),
])
async def test_missing_retry_text_exhausts_attempts(
        tmp_path, database_url, monkeypatch, missing, saved_empty):
    import httpx
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True) as (app, archive, _):
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text("ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        if saved_empty:
            with Session(store.engine) as session, session.begin():
                session.execute(update(db.ArticleRow).where(db.ArticleRow.ref == "ka-1")
                                .values(content=""))
        archive.empty = missing == "empty"
        archive.read_failure = missing == "gone"
        for attempt, hour in enumerate((1, 24, 48), 2):
            monkeypatch.setattr(db, "now", lambda hour=hour: at(hour))
            app.state.article_fill_attempts.clear()
            cycle = await poller.run_cycle()
            assert cycle["queued"] == 0
            assert len(runs(app)) == attempt
            run = store.run(runs(app)[-1].id)
            assert run["error"] == {"code": "archive_text_missing", "message": (
                "The archive did not return this article's text, so this attempt could not audit it.")}
            assert run["status"] == "failed" and run["origin"] == "poll"
            assert run["category"] == "live" and not run["synthetic"]
            assert run["created_at"] == run["finished_at"] == at(hour)
            assert run["workflow_id"] == app.state.workflow["id"]
            assert run["steps"] == [] and run["model"] == {}
            assert run["output"] is run["verdict"] is None
            assert runs(app)[-1].flags is None
            assert not run["needs_human_check"]
            assert run["input"]["removed_article"]["content"] == (
                store.article_for_polling("ka-1")["content"])
            assert store.article("ka-1")["retry"]["attempts"] == attempt
        assert store.article("ka-1")["retry"]["state"] == "exhausted"
        monkeypatch.setattr(db, "now", lambda: at(100))
        app.state.article_fill_attempts.clear()
        await poller.run_cycle()
        assert len(runs(app)) == 4
        assert poller.consecutive_run_failures == 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as client:
            assert (await client.get(f"/api/runs/{run['id']}")).status_code == 200
            assert (await client.get("/api/articles/ka-1")).status_code == 200


@pytest.mark.parametrize("read_state", ["unreachable", "rejected", "auth_unavailable"])
async def test_missing_retry_text_archive_failure_preserves_schedule(
        tmp_path, database_url, monkeypatch, read_state):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True) as (app, archive, _):
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text("ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        before = store.article("ka-1")["retry"]

        async def unavailable(article_id):
            archive.state = read_state
            return None

        archive.get_article = unavailable
        monkeypatch.setattr(db, "now", lambda: at(1))
        app.state.article_fill_attempts.clear()
        await poller.run_cycle()
        assert len(runs(app)) == 1
        assert store.article("ka-1")["retry"] == before
        assert poller.consecutive_run_failures == 0


async def test_missing_fresh_text_saves_no_run(tmp_path, database_url):
    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:1]
        archive.empty = True
        await app.state.poller.run_cycle()
        assert runs(app) == []
        assert app.state.poller.consecutive_run_failures == 0


@pytest.mark.parametrize("race", ["manual", "url", "archive_id", "stop", "off", "pause",
                                   "exception"])
async def test_missing_retry_text_races_save_no_extra_run(tmp_path, database_url, monkeypatch, race):
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    async with service(tmp_path, database_url=database_url, auto_audit_enabled=True) as (app, archive, _):
        store, poller = app.state.store, app.state.poller
        archive.items = archive.items[:1]
        store.import_articles(archive.items)
        workflow(store)
        await poller.fill_archive_text("ka-1", store.article_for_polling("ka-1"), refresh=True)
        failed(store, "ka-1", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(1))
        app.state.article_fill_attempts.clear()

        async def interleaved(article_id):
            if race in {"manual", "stop"}:
                run = store.create_run(workflow_id="wf_test", category="live",
                    origin="article" if race == "manual" else "poll", input={},
                    article_ref="ka-1")
                if race == "stop":
                    store.cancel_run(run["id"])
            elif race in {"url", "archive_id"}:
                values = ({"url": "https://paper.example/replaced"} if race == "url"
                          else {"archive_id": "999"})
                with Session(store.engine) as session, session.begin():
                    session.execute(update(db.ArticleRow).where(db.ArticleRow.ref == "ka-1")
                                    .values(**values))
            elif race == "off":
                await poller.update_controls({"auto_audit_enabled": False})
            elif race == "pause":
                app.state.queue_paused = True
            elif race == "exception":
                raise RuntimeError("Fabricated read failure")
            return None

        archive.get_article = interleaved
        await poller.run_cycle()
        assert len(runs(app)) == (2 if race in {"manual", "stop"} else 1)
        assert not any(row.error and row.error["code"] == "archive_text_missing"
                       for row in runs(app))
        assert poller.consecutive_run_failures == 0
