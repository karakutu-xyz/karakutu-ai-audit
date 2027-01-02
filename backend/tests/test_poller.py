"""Offline polling, bounded automatic work and safe public diagnostics."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import threading

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from audit.api import create_app
from audit.poller import ARCHIVE_TEXT_RETRY_SECONDS
from audit.clients.karakutu import KarakutuClient
from audit.clients.models import ArticleRecord
from audit.config import Settings
import audit.db as db
from audit.db import IMPORT_BATCH_SIZE, ArticleRow, Run, Store
from test_api import FakeEngine, ModelEngine
from test_workflow_archive_auth import wallet_jwk as wallet_jwk


class Archive:
    enabled = True
    state = "ok"

    def __init__(self):
        self.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}",
                       "title": f"Invented report {i}"} for i in range(1, 9)]
        self.windows = []
        self.reads = []
        self.failure = None
        self.empty = False
        self.read_failure = False
        self.version = 1

    async def audits_created_between(self, start, end, *, require_complete=False,
                                     continue_past_cap=False):
        assert continue_past_cap
        self.windows.append((start, end))
        if self.failure == "exception":
            raise RuntimeError("PRIVATE upstream text must never escape")
        return None if self.failure == "none" else self.items

    async def get_article(self, article_id):
        self.reads.append(article_id)
        if self.read_failure:
            return None
        return ArticleRecord(id=int(article_id),
            url=f"https://paper.example/fiction-{article_id}", versions=[{
                "title": f"Invented report version {self.version}",
                "news_text": "" if self.empty else f"Invented prose version {self.version}.",
                "check_date": self.version, "content_hash": f"fiction-{self.version}"}])


@asynccontextmanager
async def service(tmp_path, *, archive=None, **kwargs):
    archive = archive or Archive()
    engine = ModelEngine(wait=True)
    engine.archive = archive
    config = Settings(data_dir=tmp_path, **{"model_enabled": True, **kwargs})
    app = create_app(config, engine)
    async with app.router.lifespan_context(app):
        # Exercise cycles directly, without racing the startup delay or sleeping.
        tasks = list(app.state.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        yield app, archive, tasks


def runs(app):
    with Session(app.state.store.engine) as session:
        return list(session.scalars(select(Run).order_by(Run.created_at, Run.id)))


@pytest.mark.parametrize("change", ["unlisted", "listed", "auto_audit_off", "paused"])
async def test_model_change_during_reads_is_checked_before_submit(tmp_path, change):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        poller, probes = app.state.poller, []
        # This test checks submission; leave execution behind the queue gate.
        app.state.queue_open.clear()

        async def available_models():
            probes.append(dict(app.state.model_assignments))
            if len(probes) == 2 and change == "auto_audit_off":
                # Controls change while the second probe is in flight.
                await poller.update_controls({"auto_audit_enabled": False})
            if len(probes) == 2 and change == "paused":
                app.state.queue_paused = True
            return ["fabricated", *([] if change == "unlisted" else ["new-fabricated"])], None

        app.state.audit_engine.available_models = available_models
        read = poller.fill_archive_text

        async def fill_and_reassign(*args, **kwargs):
            # A person changes a step's model while the archive read is in flight.
            app.state.model_assignments = {"relevance": "new-fabricated"}
            return await read(*args, **kwargs)

        poller.fill_archive_text = fill_and_reassign
        cycle = await poller.run_cycle()
        assert len(probes) == 2 and probes[1] == {"relevance": "new-fabricated"}
        assert cycle["reason"] == {"unlisted": "model_unavailable", "listed": None,
                                   "auto_audit_off": None, "paused": "queue_paused"}[change]
        assert cycle["queued"] == len(runs(app)) == (1 if change == "listed" else 0)


async def test_empty_newest_version_keeps_saved_text_as_audit_input(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        store = app.state.store
        store.import_articles(archive.items)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            # A first read saves the body; then the archive's newest snapshot is empty.
            assert (await client.get("/api/articles/ka-1")).json()["content"] == (
                "Invented prose version 1.")
        archive.empty, archive.version = True, 2
        cycle = await app.state.poller.run_cycle()
        assert (cycle["queued"], cycle["unreadable"]) == (1, 0)
        assert [run.article_ref for run in runs(app)] == ["ka-1"]
        article = store.article("ka-1")
        assert article["content"] == "Invented prose version 1."
        assert article["snapshot"]["versions"][-1]["content_hash"] == "fiction-2"


@pytest.mark.parametrize("model", ["disabled", "unavailable", "exception", "empty",
                                   "missing_default", "missing_override", "ready"])
async def test_model_readiness_keeps_import_but_gates_queue(tmp_path, caplog, model):
    caplog.set_level("INFO", logger="audit.poller")
    async with service(tmp_path, auto_audit_enabled=True,
                       model_enabled=model != "disabled") as (app, archive, _):
        calls = []
        # Isolate intake readiness from the execution-time probe on queued runs.
        app.state.queue_open.clear()

        async def available_models():
            calls.append(True)
            if model == "exception":
                raise RuntimeError("PRIVATE model failure")
            if model == "empty":
                return [], None
            if model == "missing_default":
                return ["other-fabricated"], None
            return ["fabricated"], "unreachable" if model == "unavailable" else None

        app.state.audit_engine.available_models = available_models
        if model == "missing_override":
            # One step's override is gone from the server while the default remains.
            app.state.model_assignments = {"relevance": "unlisted-fabricated"}
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        cycle = await poller.run_cycle()
        reason = (None if model == "ready" else "model_disabled" if model == "disabled"
                  else "model_unavailable")
        assert cycle["reason"] == reason
        assert cycle["outcome"] == ("ok" if model == "ready" else "skipped")
        assert cycle["new"] == 8 and app.state.store.articles()["total"] == 8
        assert cycle["queued"] == len(runs(app)) == (5 if model == "ready" else 0)
        assert len(archive.reads) == (5 if model == "ready" else 0)
        assert len(calls) == (0 if model == "disabled" else 1)
        assert poller.archive_skips == 0 and poller.next_wait == 300
        assert app.state.store.poll_status()["last_success_at"] == cycle["started_at"]
        assert poller.queue_stop == (reason or "batch_queued")
        assert f"queue_stop={reason or 'batch_queued'} " in caplog.records[-1].message
        assert "PRIVATE" not in caplog.text
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            status = (await client.get("/api/status")).json()
        assert status["polling"]["last"]["reason"] == reason
        assert status["model_state"] == {None: "ready", "model_disabled": "disabled",
                                         "model_unavailable": "unavailable"}[reason]


async def test_register_only_and_status_and_windows(tmp_path):
    async with service(tmp_path) as (app, archive, tasks):
        assert len(tasks) == 1
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        cycle = await poller.run_cycle()
        assert cycle == {"started_at": stamp.isoformat(), "finished_at": stamp.isoformat(),
                         "outcome": "ok", "reason": None, "found": 8, "new": 8,
                         "queued": 0, "unreadable": 0, "history_error": False, "gap": None}
        assert archive.windows == [
            (int((stamp - timedelta(days=7)).timestamp()), int(stamp.timestamp()))]
        assert runs(app) == [] and archive.reads == []
        assert app.state.store.article("ka-1")["content"] == ""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            status = (await client.get("/api/status")).json()["polling"]
        assert status == {"enabled": True, "interval_minutes": 5, "auto_audit_enabled": False,
                          "auto_audit_pause_reason": None,
                          "auto_audit_max_per_poll": 5, "last": cycle,
                          "lookback_days": 7, "last_success_at": stamp.isoformat(),
                          "history": [{**cycle, "updated": 0}], "gaps": [],
                          "polling_enabled": True, "paused": False, "running": False,
                          "reason": None,
                          "next_poll_at": (stamp + timedelta(minutes=5)).isoformat(),
                          "source": {name: "env" for name in poller.controls.defaults}}
        stamp += timedelta(minutes=5)
        assert (await poller.run_cycle())["new"] == 0
        assert archive.windows[-1][0] == int((stamp - timedelta(days=2)).timestamp())
        stamp += timedelta(days=5)
        await poller.run_cycle()
        assert archive.windows[-1][0] == int((stamp - timedelta(days=6)).timestamp())
        stamp += timedelta(days=50)
        await poller.run_cycle()
        assert archive.windows[-1][0] == int((stamp - timedelta(days=7)).timestamp())


async def test_auto_audit_oldest_no_previous_attempt_and_budget(tmp_path):
    async with service(
        tmp_path, auto_audit_enabled=True, auto_audit_max_per_poll=2,
    ) as (app, archive, _):
        store = app.state.store
        store.import_articles(archive.items)
        for ref, status, origin in [("ka-3", "failed", "api"), ("ka-4", "cancelled", "article")]:
            await app.state.poller.fill_archive_text(ref, store.article(ref))
            run = store.create_run(workflow_id=app.state.workflow["id"], category="live",
                                   origin=origin, input={}, article_ref=ref)
            if status == "failed":
                store.fail_run(run["id"], "interrupted")
            else:
                store.cancel_run(run["id"])
        cycle = await app.state.poller.run_cycle()
        assert cycle["queued"] == 2
        automatic = [r for r in runs(app) if r.origin == "poll"]
        assert [r.article_ref for r in automatic] == ["ka-1", "ka-2"]
        assert all(r.category == "live" for r in automatic)
        assert store.active_poll_runs() == 2
        assert (await app.state.poller.run_cycle())["queued"] == 0
        assert len(runs(app)) == 4
        # Once one slot finishes, exactly one new attempt is allowed.
        store.cancel_run(automatic[0].id)
        assert (await app.state.poller.run_cycle())["queued"] == 1
        assert [r.article_ref for r in runs(app) if r.origin == "poll"] == ["ka-1", "ka-2", "ka-5"]


async def test_one_listing_is_audited_in_numeric_archive_order(tmp_path):
    async with service(
        tmp_path, auto_audit_enabled=True, auto_audit_max_per_poll=3,
    ) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}",
                          "title": f"Invented report {i}"} for i in (100, 10, 9)]
        assert (await app.state.poller.run_cycle())["queued"] == 3
        assert [r.article_ref for r in runs(app)] == ["ka-9", "ka-10", "ka-100"]
        assert archive.reads == ["9", "10", "100"]


async def test_overlapping_cycles_and_manual_audit_race(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:1]
        poller = app.state.poller
        filled, release = asyncio.Event(), asyncio.Event()
        original_fill = poller.fill_archive_text

        async def delayed_fill(ref, article, **kwargs):
            result = await original_fill(ref, article, **kwargs)
            filled.set()
            await release.wait()
            return result

        poller.fill_archive_text = delayed_fill
        first = asyncio.create_task(poller.run_cycle())
        await filled.wait()
        second = asyncio.create_task(poller.run_cycle())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.post("/api/articles/ka-1/audit")
            assert response.status_code == 202
        release.set()
        assert (await first)["queued"] == 0
        assert (await second)["queued"] == 0
        assert len(runs(app)) == 1 and runs(app)[0].origin == "article"


@pytest.mark.parametrize("timing", ["query", "read"])
async def test_manual_run_before_refresh_keeps_audited_article(tmp_path, monkeypatch, timing):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        archive.items = archive.items[:1]
        store, poller = app.state.store, app.state.poller
        store.import_articles(archive.items)
        await poller.fill_archive_text("ka-1", store.article("ka-1"), refresh=True)
        audited = None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            async def manual_audit():
                nonlocal audited
                assert (await client.post("/api/articles/ka-1/audit")).status_code == 202
                audited = store.article("ka-1")
                archive.version = 2

            if timing == "query":
                query = store.automatic_candidates
                loop = asyncio.get_running_loop()

                def query_then_audit():
                    candidates = query()
                    asyncio.run_coroutine_threadsafe(manual_audit(), loop).result(timeout=5)
                    return candidates

                monkeypatch.setattr(store, "automatic_candidates", query_then_audit)
            else:
                fill = poller.fill_archive_text

                async def audit_then_fill(*args, **kwargs):
                    await manual_audit()
                    return await fill(*args, **kwargs)

                monkeypatch.setattr(poller, "fill_archive_text", audit_then_fill)
            cycle = await poller.run_cycle()
        assert cycle["queued"] == cycle["unreadable"] == 0
        assert archive.reads == (["1"] if timing == "query" else ["1", "1"])
        article = store.article("ka-1")
        manual, = runs(app)
        assert manual.origin == "article"
        for field in ("title", "content", "snapshot"):
            assert article[field] == audited[field]
        for field in ("title", "content"):
            assert article[field] == manual.input["removed_article"][field]
        assert app.state.article_fill_attempts[("ka-1", article["url"])] is None


async def test_import_merge_before_poll_submit_skips_without_cooldown(tmp_path, monkeypatch):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        archive.items = archive.items[:1]
        store, poller = app.state.store, app.state.poller
        store.import_articles(archive.items)
        url = "https://paper.example/fiction-2"
        historical = store.create_run(
            workflow_id=app.state.workflow["id"], category="live", origin="api",
            input={"removed_article": {"url": url, "title": "Invented old report",
                                       "content": "Invented old prose."}})
        store.fail_run(historical["id"])
        submit = poller.submit

        def merge_then_submit(*args, **kwargs):
            assert store.automatic_attempt_allowed("ka-1")
            assert store.import_articles([{**archive.items[0], "url": url}])["updated"] == 1
            return submit(*args, **kwargs)

        monkeypatch.setattr(poller, "submit", merge_then_submit)
        cycle = await poller.run_cycle()
        assert cycle["outcome"] == "ok"
        assert cycle["queued"] == cycle["unreadable"] == 0
        saved, = runs(app)
        assert saved.id == historical["id"] and saved.article_ref == "ka-1"
        assert saved.input == historical["input"]
        assert not app.state.article_fill_failures
        assert all(deadline is None for deadline in app.state.article_fill_attempts.values())
        assert ("ka-1", url) not in app.state.article_fill_attempts


@pytest.mark.parametrize("failure,state,reason", [
    ("none", "unreachable", "unreachable"), ("exception", "rejected", "rejected"),
    ("exception", "unchecked", "archive_error"), ("none", "ok", "archive_page_failed"),
])
async def test_archive_failure_is_safe(tmp_path, caplog, failure, state, reason):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.failure, archive.state = failure, state
        cycle = await app.state.poller.run_cycle()
        assert cycle["outcome"] == "skipped" and cycle["reason"] == reason
        assert cycle["found"] == cycle["new"] == cycle["queued"] == 0
        assert app.state.store.articles()["total"] == 0 and runs(app) == []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            status = (await client.get("/api/status")).json()
        assert status["polling"]["last"] == cycle
        assert "PRIVATE" not in str(status) + caplog.text


async def test_import_in_progress_and_queue_paused_and_missing_text(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        poller = app.state.poller
        async with app.state.article_import_lock:
            cycle = await poller.run_cycle()
        assert cycle["reason"] == "import_in_progress" and archive.windows == []
        app.state.queue_paused = True
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "queue_paused" and cycle["new"] == 8
        assert runs(app) == [] and archive.reads == []
        app.state.queue_paused = False
        archive.empty = True
        cycle = await poller.run_cycle()
        assert cycle["queued"] == 0 and cycle["unreadable"] == 5
        assert runs(app) == []


async def test_cycle_crash_recovers_on_next_interval(tmp_path, monkeypatch, caplog):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        original = app.state.store.import_articles

        def fail(_items):
            raise RuntimeError("PRIVATE database error")

        monkeypatch.setattr(app.state.store, "import_articles", fail)
        delays = []

        async def advance(seconds):
            delays.append(seconds)
            if len(delays) == 2:
                assert poller.last["reason"] == "poll_error"
                monkeypatch.setattr(app.state.store, "import_articles", original)
            if len(delays) == 3:
                raise asyncio.CancelledError

        poller.clock = lambda: datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.sleep = advance
        with pytest.raises(asyncio.CancelledError):
            await poller.run()
        assert delays == [1, 300, 300]
        assert poller.last["outcome"] == "ok" and poller.last["new"] == 8
        assert "PRIVATE" not in str(poller.status()) + caplog.text


@pytest.mark.parametrize("case", ["off", "missing", "disabled", "test"])
async def test_dormant_task_when_off_and_no_task_when_unavailable(tmp_path, case):
    engine = FakeEngine()
    engine.archive = Archive() if case != "missing" else None
    if case == "disabled":
        engine.archive.enabled = False
    config = Settings(data_dir=tmp_path, mode="test" if case == "test" else "live",
                      poll_interval_minutes=0 if case == "off" else 5,
                      auto_audit_enabled=True)
    app = create_app(config, engine)
    async with app.router.lifespan_context(app):
        assert len(app.state.tasks) == (1 if case == "off" else 0)
        poller = app.state.poller
        assert poller.status() == {
            "enabled": False, "interval_minutes": 0, "auto_audit_enabled": False,
            "auto_audit_pause_reason": None,
            "auto_audit_max_per_poll": 5, "last": None,
            "lookback_days": 7, "history": [], "last_success_at": None, "gaps": [],
            "polling_enabled": case != "off", "paused": case == "off", "running": False,
            "next_poll_at": None,
            "reason": ("test_mode" if case == "test" else
                       None if case == "off" else "archive_disabled"),
            "source": {name: "env" for name in poller.controls.defaults}}


async def test_lifespan_cancels_polling_task_without_startup_wait(tmp_path):
    engine = FakeEngine()
    engine.archive = Archive()
    app = create_app(Settings(data_dir=tmp_path), engine)
    entered = asyncio.Event()

    async def hold(_seconds):
        entered.set()
        await asyncio.Event().wait()

    async with app.router.lifespan_context(app):
        task, = app.state.tasks
        app.state.poller.sleep = hold
        await entered.wait()
        assert not task.done() and engine.archive.windows == []
    assert task.cancelled() and engine.closed


async def test_pause_while_filling_prevents_submission(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:1]
        poller = app.state.poller
        original_fill = poller.fill_archive_text

        async def pause_during_fill(ref, article, **kwargs):
            result = await original_fill(ref, article, **kwargs)
            app.state.queue_paused = True
            return result

        poller.fill_archive_text = pause_during_fill
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "queue_paused" and cycle["queued"] == 0
        assert runs(app) == []


async def test_query_excludes_non_archive_and_benchmark_articles(tmp_path):
    async with service(tmp_path) as (app, archive, _):
        store = app.state.store
        store.import_articles(archive.items[:3])
        with Session(store.engine) as session, session.begin():
            session.get(ArticleRow, "ka-1").category = "benchmark"
            # A run-owned ref does not become an archive ref when import attaches an id.
            session.get(ArticleRow, "ka-2").ref = "u-fictional"
        assert store.automatic_candidates() == ([], ["ka-3"])


@pytest.mark.parametrize("failed_page", [1, 2])
async def test_incomplete_listing_retries_full_window(tmp_path, failed_page):
    incomplete, requests = True, []

    def handle(request):
        if request.url.path != "/audits":
            return httpx.Response(200, json={"id": 1, "url": "https://paper.example/fiction-1",
                                            "news_text": "Invented prose."})
        params = request.url.params
        status, page = int(params["status"]), int(params["page"])
        requests.append((status, page, int(params["date_from"])))
        if incomplete and status == 0 and page == failed_page:
            return httpx.Response(503)
        ids = range(1, 101) if status == 0 and page == 1 else [101 + status]
        return httpx.Response(200, json={"items": [
            {"id": i, "article": {"id": i, "link": f"https://paper.example/fiction-{i}"}}
            for i in ids]})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        async with service(tmp_path, archive=archive, auto_audit_enabled=True,
                           auto_audit_max_per_poll=1) as (app, _, _):
            poller = app.state.poller
            stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
            poller.clock = lambda: stamp
            # Preserve the Import button's existing partial-list contract.
            assert await archive.audits_created_between(0, 1)
            cycle = await poller.run_cycle()
            assert archive.state == "ok"  # Later successful statuses mask the first failure.
            assert cycle["reason"] == "unreachable"
            assert cycle["found"] == cycle["new"] == cycle["queued"] == 0
            assert poller.last_success is None and runs(app) == []
            assert app.state.store.articles()["total"] == 0
            incomplete = False
            stamp += timedelta(minutes=5)
            cycle = await poller.run_cycle()
            assert cycle["new"] == 105 and cycle["queued"] == 1
            assert poller.last_success == stamp
            assert requests[-1][2] == int((stamp - timedelta(days=7)).timestamp())
            # A later incomplete listing must also preserve the previous successful window.
            app.state.store.cancel_run(runs(app)[0].id)
            previous_success = poller.last_success
            incomplete = True
            stamp += timedelta(days=5)
            assert (await poller.run_cycle())["reason"] == "unreachable"
            assert poller.last_success == previous_success
            assert len(runs(app)) == 1
            incomplete = False
            stamp += timedelta(minutes=5)
            await poller.run_cycle()
            assert requests[-1][2] == int((previous_success - timedelta(days=1)).timestamp())
    finally:
        await archive.close()


@pytest.mark.parametrize("cached", [False, True])
async def test_failed_text_read_retries_after_cooldown(tmp_path, cached):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:1]
        if cached:
            app.state.store.import_articles(archive.items)
            await app.state.poller.fill_archive_text("ka-1", app.state.store.article("ka-1"))
        archive.reads.clear()
        archive.read_failure = True
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        cycle = await poller.run_cycle()
        assert cycle["queued"] == 0 and cycle["unreadable"] == 1
        assert runs(app) == [] and archive.reads == ["1"]
        archive.read_failure = False
        archive.version = 2
        clock = ARCHIVE_TEXT_RETRY_SECONDS - 1
        cycle = await poller.run_cycle()
        assert cycle["queued"] == 0 and cycle["unreadable"] == 1
        assert archive.reads == ["1"]
        clock += 1
        cycle = await poller.run_cycle()
        assert cycle["queued"] == 1 and cycle["unreadable"] == 0
        assert archive.reads == ["1", "1"]
        assert runs(app)[0].input["removed_article"]["content"] == "Invented prose version 2."


@pytest.mark.parametrize("entrypoint", ["detail", "audit"])
async def test_manual_reads_retry_after_cooldown(tmp_path, entrypoint):
    async with service(tmp_path) as (app, archive, _):
        app.state.store.import_articles(archive.items[:1])
        clock = 0
        app.state.article_fill_clock = lambda: clock
        archive.read_failure = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            async def read():
                return (await client.get("/api/articles/ka-1") if entrypoint == "detail"
                        else await client.post("/api/articles/ka-1/audit"))

            for _ in range(2):
                response = await read()
                assert response.status_code == (200 if entrypoint == "detail" else 422)
            assert archive.reads == ["1"] and runs(app) == []
            archive.read_failure = False
            clock = ARCHIVE_TEXT_RETRY_SECONDS
            response = await read()
            assert response.status_code == (200 if entrypoint == "detail" else 202)
            clock += ARCHIVE_TEXT_RETRY_SECONDS
            await read()
            assert archive.reads == ["1", "1"]  # Successful lazy reads still happen once.


async def test_auto_audit_refreshes_cached_version_and_preserves_run_inputs(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:2]
        store = app.state.store
        store.import_articles(archive.items)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            for ref in ("ka-1", "ka-2"):
                assert (await client.get(f"/api/articles/{ref}")).json()["content"] == (
                    "Invented prose version 1.")
            # Cached manual audits keep their existing behavior, even after upstream changes.
            archive.version = 2
            assert (await client.post("/api/articles/ka-2/audit")).status_code == 202
        historical = runs(app)[0]
        original_input = historical.input
        assert original_input["removed_article"]["content"] == "Invented prose version 1."
        assert (await app.state.poller.run_cycle())["queued"] == 1
        automatic, = [run for run in runs(app) if run.origin == "poll"]
        assert automatic.input["removed_article"]["content"] == "Invented prose version 2."
        assert automatic.input["removed_article"]["title"] == "Invented report version 2"
        article = store.article("ka-1")
        assert article["snapshot"]["versions"] == [{
            "title": "Invented report version 2", "check_date": 2, "content_hash": "fiction-2"}]
        assert store.run(historical.id)["input"] == original_input
        assert archive.reads == ["1", "2", "1"]
        # Later refreshes of the same article cannot rewrite the automatic run's input.
        archive.version = 3
        await app.state.poller.fill_archive_text("ka-1", article, refresh=True)
        assert store.article("ka-1")["content"] == "Invented prose version 2."
        assert store.run(automatic.id)["input"] == automatic.input


@pytest.mark.parametrize("entrypoint", ["poll", "import"])
@pytest.mark.parametrize("memory", [False, True])
async def test_import_and_candidate_query_run_in_worker_threads(
    tmp_path, database_url, monkeypatch, entrypoint, memory,
):
    async with service(tmp_path, database_url="sqlite:///:memory:" if memory else database_url,
                       auto_audit_enabled=True) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, 2001)]
        main_thread = threading.get_ident()
        store = app.state.store
        original_import, original_query = store.import_articles, store.automatic_candidates
        called = []

        def import_in_worker(items):
            assert threading.get_ident() != main_thread
            assert app.state.article_import_lock.locked()
            called.append("import")
            return original_import(items)

        def query_in_worker():
            assert threading.get_ident() != main_thread
            called.append("query")
            return original_query()

        monkeypatch.setattr(store, "import_articles", import_in_worker)
        monkeypatch.setattr(store, "automatic_candidates", query_in_worker)
        if entrypoint == "poll":
            assert (await app.state.poller.run_cycle())["new"] == 2000
            assert called == ["import", "query"]
        else:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://testserver",
            ) as client:
                response = await client.post("/api/articles/import")
            assert response.status_code == 200 and response.json()["imported"] == 2000
            assert called == ["import"]
        assert store.articles()["total"] == 2000


@pytest.mark.parametrize("fails", [False, True])
async def test_cancelled_import_holds_lock_until_worker_finishes(tmp_path, monkeypatch, fails):
    async with service(tmp_path) as (app, archive, _):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        store = app.state.store
        original = store.import_articles

        def held_import(items):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)
            if fails:
                raise RuntimeError("PRIVATE persistence failure")
            return original(items)

        monkeypatch.setattr(store, "import_articles", held_import)
        task = asyncio.create_task(app.state.poller.run_cycle())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and app.state.article_import_lock.locked()
            task.cancel()  # Repeated cancellation must also drain the worker.
            await asyncio.sleep(0)
            assert not task.done() and app.state.article_import_lock.locked()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled() and app.state.poller.last is None
        assert not app.state.article_import_lock.locked()
        assert store.articles()["total"] == (0 if fails else len(archive.items))
        monkeypatch.setattr(store, "import_articles", original)
        assert (await app.state.poller.run_cycle())["new"] == (len(archive.items) if fails else 0)


async def test_listing_page_cap_is_incomplete():
    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
        httpx.Response(200, json={"items": [{"article": {"id": i,
            "link": f"https://paper.example/fiction-{i}"}} for i in range(100)]})))
    try:
        assert len(await archive.audits_created_between(0, 1, statuses=(0,))) == 3000
        assert await archive.audits_created_between(
            0, 1, statuses=(0,), require_complete=True) is None
        assert archive.listing_reason == "archive_page_cap"
        assert archive.listing_covered_from is None
    finally:
        await archive.close()


async def test_lifespan_shutdown_drains_failing_import(tmp_path, monkeypatch):
    engine = FakeEngine()
    engine.archive = Archive()
    app = create_app(Settings(data_dir=tmp_path), engine)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def fail_import(_items):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        raise RuntimeError("PRIVATE persistence failure")

    context = app.router.lifespan_context(app)
    await context.__aenter__()
    task, = app.state.tasks
    app.state.poller.startup_delay = 0
    monkeypatch.setattr(app.state.store, "import_articles", fail_import)
    shutdown = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        shutdown = asyncio.create_task(context.__aexit__(None, None, None))
        await asyncio.sleep(0)
        assert task.cancelling() and not shutdown.done()
        release.set()
        await asyncio.wait_for(asyncio.shield(shutdown), timeout=5)
        assert task.cancelled() and engine.closed
        assert app.state.poller.last is None
    finally:
        release.set()
        if shutdown is None:
            await context.__aexit__(None, None, None)
        elif not shutdown.done():
            task.cancel()
            await shutdown


async def test_lifespan_shutdown_drains_cancelled_manual_import(tmp_path, monkeypatch):
    engine = FakeEngine()
    engine.archive = Archive()
    app = create_app(Settings(data_dir=tmp_path), engine)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    written = threading.Event()
    shutdown_waiting = asyncio.Event()
    context = app.router.lifespan_context(app)
    await context.__aenter__()
    tasks = list(app.state.tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    store = app.state.store
    original = store.import_articles
    lock = app.state.article_import_lock

    class ObservedLock:
        locked = lock.locked

        async def __aenter__(self):
            if lock.locked():
                shutdown_waiting.set()
            return await lock.__aenter__()

        async def __aexit__(self, *args):
            return await lock.__aexit__(*args)

    app.state.article_import_lock = ObservedLock()

    def held_import(items):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        result = original(items)
        assert store.articles()["total"] == len(engine.archive.items)
        written.set()
        return result

    monkeypatch.setattr(store, "import_articles", held_import)
    shutdown = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://testserver",
    ) as client:
        request = asyncio.create_task(client.post("/api/articles/import"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            request.cancel()
            shutdown = asyncio.create_task(context.__aexit__(None, None, None))
            await asyncio.wait_for(shutdown_waiting.wait(), timeout=5)
            assert not shutdown.done() and not engine.closed
            assert app.state.article_import_lock.locked() and not written.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, timeout=5)
            await asyncio.wait_for(asyncio.shield(shutdown), timeout=5)
            assert engine.closed and written.is_set()
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)
            if shutdown is None:
                await context.__aexit__(None, None, None)
            else:
                await shutdown


@pytest.mark.parametrize("memory", [False, True])
async def test_large_import_releases_connection_and_writer_between_batches(
    tmp_path, database_url, monkeypatch, memory,
):
    store = Store("sqlite:///:memory:" if memory else database_url)
    items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
             for i in range(1, 3001)]
    # Duplicates straddle batches, including a normalized spelling of the same URL.
    items += [items[0], {**items[0], "url": items[0]["url"] + "#duplicate"}]
    loop = asyncio.get_running_loop()
    committed, release = asyncio.Event(), threading.Event()
    original = store._import_article_batch
    batches = []

    def batch(batch_items, seen, counts):
        original(batch_items, seen, counts)
        batches.append(len(batch_items))
        if len(batches) == 1:
            loop.call_soon_threadsafe(committed.set)
            assert release.wait(timeout=5)

    monkeypatch.setattr(store, "_import_article_batch", batch)
    task = asyncio.create_task(asyncio.to_thread(store.import_articles, items))
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        # The import worker is still running, but the first transaction is committed.
        # These foreground calls must finish before we allow the second batch.
        assert not task.done()
        assert store.articles()["total"] == IMPORT_BATCH_SIZE
        foreground = [{"article_id": 4000, "url": "https://paper.example/foreground"}]
        assert store.import_articles(foreground) == {"imported": 1, "updated": 0, "skipped": 0, "decisions_changed": 0}
        assert store.article("ka-4000") is not None
        release.set()
        assert await task == {"imported": 3000, "updated": 0, "skipped": 2, "decisions_changed": 0}
        assert max(batches) == IMPORT_BATCH_SIZE
        assert sum(batches) == len(items) + 1
        assert len(batches) == 32  # 31 import transactions, plus the foreground write.
        assert store.articles()["total"] == 3001
        assert store.import_articles(items) == {"imported": 0, "updated": 0, "skipped": 3002, "decisions_changed": 0}
        changed = [{**item, "title": "Invented updated title"} for item in items]
        assert store.import_articles(changed) == {"imported": 0, "updated": 3000, "skipped": 2, "decisions_changed": 0}
    finally:
        release.set()
        await task
        store.close()


async def test_memory_import_connection_is_exclusive_until_batch_commit(monkeypatch):
    create_engine = db.create_engine

    def no_wait_engine(*args, **kwargs):
        # A zero checkout timeout makes contention observable without timing a wait.
        return create_engine(*args, **kwargs, pool_timeout=0)

    monkeypatch.setattr(db, "create_engine", no_wait_engine)
    store = Store("sqlite:///:memory:")
    begin_write = db.begin_write
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def held_write(connection):
        begin_write(connection)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)

    monkeypatch.setattr(db, "begin_write", held_write)
    task = asyncio.create_task(asyncio.to_thread(store.import_articles, [
        {"article_id": 1, "url": "https://paper.example/fiction-1"}]))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        # A shared StaticPool connection would let this session interfere with the
        # worker's active transaction. QueuePool waits for its exclusive checkout.
        with pytest.raises(PoolTimeout):
            store.articles()
        release.set()
        assert (await task)["imported"] == 1
        assert store.articles()["total"] == 1
    finally:
        release.set()
        await task
        store.close()


@pytest.mark.parametrize("empty", [False, True])
async def test_unreadable_sweep_bounds_reads_and_skips_cooldown(tmp_path, empty):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, 101)]
        archive.empty, archive.read_failure = empty, not empty
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        cycle = await poller.run_cycle()
        assert cycle["new"] == 100 and cycle["queued"] == 0 and cycle["unreadable"] == 5
        assert archive.reads == [str(i) for i in range(1, 6)]
        # Cooling candidates consume no reads and cannot starve later candidates.
        await poller.run_cycle()
        assert archive.reads == [str(i) for i in range(1, 11)]
        clock = ARCHIVE_TEXT_RETRY_SECONDS
        archive.empty = archive.read_failure = False
        # The sweep resumes after where the last bounded sweep stopped.
        assert (await poller.run_cycle())["queued"] == 5
        assert archive.reads[-5:] == [str(i) for i in range(11, 16)]


async def test_unreadable_older_articles_cannot_starve_a_readable_one(tmp_path):
    # Ten unreadable older articles and one readable newer one, with cool-downs expiring
    # between cycles: the readable one must be reached instead of the sweep alternating
    # between the first and second five forever.
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, 12)]
        original = archive.get_article

        async def get_article(article_id):
            record = await original(article_id)
            if int(article_id) <= 10:
                record.versions[-1].news_text = ""
            return record

        archive.get_article = get_article
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        queued = []
        for _ in range(4):
            queued.append((await poller.run_cycle())["queued"])
            clock += ARCHIVE_TEXT_RETRY_SECONDS
        assert sum(queued) == 1
        assert [r.article_ref for r in runs(app) if r.origin == "poll"] == ["ka-11"]


@pytest.mark.parametrize("unreadable", [0, 10])
async def test_budget_filled_sweeps_keep_progress_across_cycles(tmp_path, unreadable):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        total = unreadable + 20
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, total + 1)]
        original = archive.get_article

        async def get_article(article_id):
            record = await original(article_id)
            if int(article_id) <= unreadable:
                record.versions[-1].news_text = ""
            return record

        archive.get_article = get_article
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        for cycle_index in range(unreadable // 5 + 4):
            cycle = await poller.run_cycle()
            expected = 0 if cycle_index < unreadable // 5 else 5
            assert cycle["queued"] == expected
            assert poller.queue_stop == ("read_limit" if expected == 0 else "batch_queued")
            assert poller.read_turn == (cycle_index + 1) * 5
            for run in runs(app):
                app.state.store.cancel_run(run.id)
            clock += ARCHIVE_TEXT_RETRY_SECONDS
        assert sorted((int(run.article_ref[3:]) for run in runs(app))) == list(
            range(unreadable + 1, total + 1))
        # A completed sweep prunes candidates that already have a run.
        await poller.run_cycle()
        if unreadable == 0:
            assert poller.queue_stop == "no_more_candidates" and not poller.candidate_turns


@pytest.mark.parametrize("failure", ["read", "empty", "submit"])
async def test_article_failures_double_cooldown_cap_and_clear_on_success(tmp_path, failure):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        archive.items = archive.items[:1]
        archive.read_failure = failure == "read"
        archive.empty = failure == "empty"
        poller = app.state.poller
        submit = poller.submit

        def fail_submit(*args, **kwargs):
            raise ValueError("PRIVATE unusable input")

        if failure == "submit":
            poller.submit = fail_submit
        clock = 0
        app.state.article_fill_clock = lambda: clock
        identity = ("ka-1", archive.items[0]["url"])
        for count in range(1, 12):
            cycle = await poller.run_cycle()
            assert cycle["queued"] == 0 and cycle["unreadable"] == 1
            assert app.state.article_fill_failures[identity] == count
            deadline = clock + min(600 * 2 ** (count - 1), 86400)
            assert app.state.article_fill_attempts[identity] == deadline
            reads = len(archive.reads)
            clock = deadline - 1
            await poller.run_cycle()
            assert len(archive.reads) == reads
            assert app.state.article_fill_failures[identity] == count
            clock = deadline
        assert runs(app) == []
        archive.read_failure = archive.empty = False
        poller.submit = submit
        # A readable response clears failure state before any run is created.
        await poller.fill_archive_text("ka-1", app.state.store.article("ka-1"), refresh=True)
        assert app.state.article_fill_attempts[identity] is None
        assert identity not in app.state.article_fill_failures
        archive.read_failure = True
        await poller.fill_archive_text("ka-1", app.state.store.article("ka-1"), refresh=True)
        assert app.state.article_fill_failures[identity] == 1
        assert app.state.article_fill_attempts[identity] == clock + 600
        clock += 600
        archive.read_failure = False
        assert (await poller.run_cycle())["queued"] == 1
        assert identity not in app.state.article_fill_failures


async def test_an_article_that_cannot_be_submitted_does_not_block_later_ones(tmp_path):
    # Readable text but saved data the run cannot be created from (an unusable date):
    # no run, counted, cooled down, and the sweep goes on to the next article.
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        archive.items = [
            {"article_id": 1, "url": "https://paper.example/fiction-1", "publish_date": "not-a-date"},
            {"article_id": 2, "url": "https://paper.example/fiction-2"},
        ]
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        cycle = await poller.run_cycle()
        assert cycle["reason"] is None and cycle["queued"] == 1 and cycle["unreadable"] == 1
        assert [r.article_ref for r in runs(app)] == ["ka-2"]
        # Cooling down: the next cycle does not read it again.
        reads = len(archive.reads)
        await poller.run_cycle()
        assert len(archive.reads) == reads and len(runs(app)) == 1


async def test_refused_article_reads_cannot_starve_a_readable_one(tmp_path):
    # The archive refuses the two oldest articles (the client then reports a failure
    # state and the cycle stops); the next cycles must still move on to the third.
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, 4)]
        original = archive.get_article

        async def get_article(article_id):
            if int(article_id) <= 2:
                archive.reads.append(article_id)
                archive.state = "rejected"
                return None
            archive.state = "ok"
            return await original(article_id)

        archive.get_article = get_article
        clock = 0
        app.state.article_fill_clock = lambda: clock
        poller = app.state.poller
        outcomes = []
        for _ in range(4):
            cycle = await poller.run_cycle()
            outcomes.append((cycle["reason"], cycle["queued"]))
            clock += ARCHIVE_TEXT_RETRY_SECONDS
        assert ("rejected", 0) in outcomes
        assert [r.article_ref for r in runs(app) if r.origin == "poll"] == ["ka-3"]


@pytest.mark.parametrize("failure", ["timeout", "unavailable", "rejected"])
async def test_text_outage_stops_sweep_preserving_metadata(tmp_path, failure):
    def handle(request):
        if request.url.path == "/audits":
            return httpx.Response(200, json={"items": [{"article": {
                "id": i, "link": f"https://paper.example/fiction-{i}"}}
                for i in range(1, 21)]})
        reads.append(request.url.path)
        if failure == "timeout":
            raise httpx.ReadTimeout("PRIVATE upstream failure")
        return httpx.Response(503 if failure == "unavailable" else 403)

    reads = []
    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        async with service(tmp_path, archive=archive, auto_audit_enabled=True) as (app, _, _):
            cycle = await app.state.poller.run_cycle()
            assert reads == ["/articles/1"]
            assert cycle["new"] == 20 and cycle["unreadable"] == 1
            assert cycle["outcome"] == "skipped"
            assert cycle["reason"] == ("rejected" if failure == "rejected" else "unreachable")
            assert app.state.store.articles()["total"] == 20
            assert app.state.poller.last_success is not None and runs(app) == []
    finally:
        await archive.close()


@pytest.mark.parametrize("status,state", [
    (404, "ok"), (410, "ok"), (500, "unreachable"), (401, "rejected"), (403, "rejected"),
])
async def test_article_http_status_distinguishes_missing_text_from_outage(tmp_path, status, state):
    reads = []

    def handle(request):
        if request.url.path == "/audits" and request.url.params["status"] == "9":
            return httpx.Response(404)
        if request.url.path == "/audits":
            return httpx.Response(200, json={"items": [{"article": {
                "id": i, "link": f"https://paper.example/fiction-{i}"}}
                for i in (1, 2)]})
        reads.append(request.url.path)
        if request.url.path == "/articles/1" or request.url.path.endswith("/similar"):
            return httpx.Response(status)
        return httpx.Response(200, json={"id": 2, "url": "https://paper.example/fiction-2",
                                         "news_text": "Invented readable prose."})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        async with service(tmp_path, archive=archive, auto_audit_enabled=True) as (app, _, _):
            # Inspect the state at the actual failed read, before a later success replaces it.
            assert await archive.get_article(1) is None
            assert archive.state == state
            reads.clear()
            cycle = await app.state.poller.run_cycle()
            assert cycle["new"] == 2 and cycle["unreadable"] == 1
            assert cycle["reason"] == (None if state == "ok" else state)
            assert cycle["queued"] == (1 if state == "ok" else 0)
            assert reads == (["/articles/1", "/articles/2"] if state == "ok"
                             else ["/articles/1"])
            assert app.state.poller.archive_skips == (0 if state == "ok" else 1)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://testserver",
            ) as client:
                assert (await client.get("/api/status")).json()["archive"] == state
            if status == 404:
                # A missing listing endpoint is a failure, not a missing article.
                assert await archive.audits_created_between(0, 1, statuses=(9,)) is None
                assert archive.state == "unreachable"
                # So is a missing nested article endpoint.
                assert await archive.find_similar_by_url(
                    "https://paper.example/fiction-2") == []
                assert archive.state == "unreachable"
    finally:
        await archive.close()


@pytest.mark.parametrize("status,other_status", [(200, 503), (503, 200), (404, 503)])
async def test_article_sweep_uses_own_read_state(tmp_path, monkeypatch, status, other_status):
    def handle(request):
        if request.url.path == "/audits":
            return httpx.Response(200, json={"items": [{"article": {
                "id": 1, "link": "https://paper.example/fiction-1"}}]})
        article_id = 99 if request.url.path == "/articles/99" else 1
        return httpx.Response(other_status if article_id == 99 else status, json={
            "id": article_id, "url": f"https://paper.example/fiction-{article_id}",
            "news_text": "Invented readable prose."})

    archive = KarakutuClient("https://archive.example")
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    own_done, other_done = asyncio.Event(), asyncio.Event()

    async def other_read():
        await own_done.wait()
        await archive.get_article(99)
        other_done.set()

    # Created outside the poller's context, like an already running audit.
    other = asyncio.create_task(other_read())
    try:
        async with service(tmp_path, archive=archive, auto_audit_enabled=True,
                           auto_audit_max_per_poll=1) as (app, _, _):
            fill = app.state.poller.fill_archive_text

            async def fill_then_interleave(*args, **kwargs):
                result = await fill(*args, **kwargs)
                own_done.set()
                await asyncio.wait_for(other_done.wait(), timeout=5)
                return result

            monkeypatch.setattr(app.state.poller, "fill_archive_text", fill_then_interleave)
            cycle = await app.state.poller.run_cycle()
            assert archive.state == ("ok" if other_status == 200 else "unreachable")
            assert cycle["reason"] == ("unreachable" if status == 503 else None)
            assert cycle["outcome"] == ("skipped" if status == 503 else "ok")
            assert cycle["queued"] == len(runs(app)) == (1 if status == 200 else 0)
            assert cycle["unreadable"] == (0 if status == 200 else 1)
    finally:
        other.cancel()
        await asyncio.gather(other, return_exceptions=True)
        await archive.close()


async def test_sweep_without_a_read_ignores_shared_failure(tmp_path, monkeypatch):
    def handle(request):
        if request.url.path == "/audits":
            return httpx.Response(200, json={"items": [{"article": {
                "id": 1, "link": "https://paper.example/fiction-1"}}]})
        return httpx.Response(503)

    archive = KarakutuClient("https://archive.example")
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    own_done, other_done = asyncio.Event(), asyncio.Event()

    async def other_read():
        await own_done.wait()
        await archive.get_article(99)
        other_done.set()

    other = asyncio.create_task(other_read())
    try:
        async with service(tmp_path, archive=archive,
                           auto_audit_enabled=True) as (app, _, _):
            async def no_read(*args, **kwargs):
                own_done.set()
                await asyncio.wait_for(other_done.wait(), timeout=5)
                return None

            monkeypatch.setattr(app.state.poller, "fill_archive_text", no_read)
            cycle = await app.state.poller.run_cycle()
            assert archive.state == "unreachable"
            assert cycle["outcome"] == "ok" and cycle["reason"] is None
            assert cycle["unreadable"] == 1 and cycle["queued"] == 0
    finally:
        other.cancel()
        await asyncio.gather(other, return_exceptions=True)
        await archive.close()


@pytest.mark.parametrize("status,other_status,reason", [
    (503, 200, "unreachable"), (200, 503, "archive_page_failed"),
])
async def test_listing_failure_uses_own_page_outcome(
    tmp_path, monkeypatch, status, other_status, reason,
):
    def handle(request):
        if request.url.path == "/audits":
            if request.url.params["status"] == "0":
                return httpx.Response(status, content=b"null")
            return httpx.Response(200, json={"items": []})
        return httpx.Response(other_status, json={"id": 99,
            "url": "https://paper.example/fiction-99", "news_text": "Invented prose."})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    get = archive._get

    async def get_then_interleave(path, params=None, outcome=None, **options):
        result = await get(path, params, outcome, **options)
        if path == "/audits":
            await asyncio.create_task(archive.get_article(99))
        return result

    monkeypatch.setattr(archive, "_get", get_then_interleave)
    try:
        async with service(tmp_path, archive=archive) as (app, _, _):
            cycle = await app.state.poller.run_cycle()
            assert archive.state == ("ok" if other_status == 200 else "unreachable")
            assert archive.listing_reason == cycle["reason"] == reason
            assert cycle["outcome"] == "skipped" and cycle["found"] == 0
    finally:
        await archive.close()


async def test_listing_exception_ignores_another_callers_state(tmp_path, monkeypatch):
    archive = KarakutuClient("https://archive.example")
    await archive.http.aclose()

    async def broken_listing(*args, **kwargs):
        # Another caller's read failed meanwhile; this listing has no outcome.
        archive.state = "rejected"
        raise ValueError("PRIVATE invented decoding detail")

    monkeypatch.setattr(archive, "audits_created_between", broken_listing)
    async with service(tmp_path, archive=archive) as (app, _, _):
        cycle = await app.state.poller.run_cycle()
        assert cycle["outcome"] == "skipped" and cycle["reason"] == "archive_error"
        assert "PRIVATE" not in str(app.state.poller.status())


@pytest.mark.parametrize("complete", [False, True])
async def test_listing_fallback_failure_uses_final_attempt_state(complete):
    def handle(request):
        return httpx.Response(422 if "status" in request.url.params else 403)

    archive = KarakutuClient("https://archive.example")
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        assert await archive.audits_created_between(
            0, 1, statuses=(0,), require_complete=complete) is None
        assert archive.listing_reason == "rejected"
    finally:
        await archive.close()


@pytest.mark.parametrize("status,other_status", [(503, 200), (200, 503)])
async def test_decision_refresh_uses_own_read_state(tmp_path, monkeypatch, status, other_status):
    reads = []

    def handle(request):
        if request.url.path == "/audits":
            return httpx.Response(200, json={"items": []})
        if request.url.path.startswith("/audits/by-article/"):
            reads.append(request.url.path)
            return httpx.Response(status, content=b"null")
        return httpx.Response(other_status, json={"id": 99,
            "url": "https://paper.example/fiction-99", "news_text": "Invented prose."})

    archive = KarakutuClient("https://archive.example")
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    interleave = asyncio.Queue()

    async def other_reads():
        while True:
            done = await interleave.get()
            await archive.get_article(99)
            done.set_result(None)

    other = asyncio.create_task(other_reads())
    read = archive.audit_for_article

    async def read_then_interleave(*args):
        result = await read(*args)
        done = asyncio.get_running_loop().create_future()
        interleave.put_nowait(done)
        await asyncio.wait_for(done, timeout=5)
        return result

    monkeypatch.setattr(archive, "audit_for_article", read_then_interleave)
    try:
        async with service(tmp_path, archive=archive) as (app, _, _):
            store, poller = app.state.store, app.state.poller
            for article_id in (1, 2):
                url = f"https://paper.example/fiction-{article_id}"
                ref = f"ka-{article_id}"
                store.import_articles([{"article_id": article_id, "url": url}])
                store.fill_article(ref, ArticleRecord(id=article_id, url=url,
                    news_text="Invented saved prose."), expected_url=url,
                    expected_archive_id=str(article_id))
                run = store.create_run(workflow_id=app.state.workflow["id"],
                    category="live", origin="article", input={}, article_ref=ref)
                store.complete_run(run["id"], {"response": {"verdict": "MOVED"}})

            async def no_wait(_seconds):
                await asyncio.sleep(0)

            poller.sleep = no_wait
            cycle = await poller.run_cycle()
            expected = 1 if status == 503 else 2
            assert poller.decisions_checked == len(reads) == expected
            assert archive.state == ("ok" if other_status == 200 else "unreachable")
            assert cycle["outcome"] == "ok" and cycle["reason"] is None
    finally:
        other.cancel()
        await asyncio.gather(other, return_exceptions=True)
        await archive.close()


@pytest.mark.parametrize("malformed,readable", [
    ([], 0), ("invalid", 0), ({}, 0), ({"items": None}, 0),
    ({"items": {}}, 0), ({"items": "invalid"}, 0), ({"items": [None, "invalid", []]}, 0),
    ({"items": [None, {"article": {"id": 2, "link": "https://paper.example/fiction-2"}}]}, 1),
])
async def test_malformed_listing_page_is_incomplete_but_import_keeps_readable_rows(
    malformed, readable,
):
    def handle(request):
        if request.url.params["status"] == "0":
            return httpx.Response(200, json=malformed)
        return httpx.Response(200, json={"items": [{"article": {
            "id": 1, "link": "https://paper.example/fiction-1"}}]})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        assert await archive.audits_created_between(
            0, 1, statuses=(0, 1), require_complete=True) is None
        assert archive.listing_reason == "archive_page_malformed"
        rows = await archive.audits_created_between(0, 1, statuses=(0, 1))
        assert len(rows) == 1 + readable and rows[-1]["article_id"] == 1
        partial = await archive.audits_created_between(0, 1, statuses=(0,))
        assert len(partial) == readable
    finally:
        await archive.close()


@pytest.mark.parametrize("lookback", [1, 7, 30])
async def test_lookback_bounds_first_and_later_windows(tmp_path, lookback):
    async with service(tmp_path, poll_lookback_days=lookback) as (app, archive, _):
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller = app.state.poller
        poller.clock = lambda: stamp
        await poller.run_cycle()
        assert archive.windows[-1][0] == int((stamp - timedelta(days=lookback)).timestamp())
        for elapsed in (timedelta(minutes=5), timedelta(days=3), timedelta(days=60)):
            previous = poller.last_success
            stamp += elapsed
            await poller.run_cycle()
            expected = max(stamp - timedelta(days=lookback),
                           min(previous - timedelta(days=1), stamp - timedelta(days=2)))
            assert archive.windows[-1] == (int(expected.timestamp()), int(stamp.timestamp()))


async def test_restart_resumes_position_and_keeps_history_ring(tmp_path, caplog):
    stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
    caplog.set_level("INFO", logger="audit.poller")
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        poller.clock = lambda: stamp
        for i in range(23):
            archive.items[0]["title"] = f"Invented revision {i}"
            await poller.run_cycle()
            stamp += timedelta(minutes=5)
        saved = poller.status()
        assert len(saved["history"]) == 20
        with Session(app.state.store.engine) as session:
            assert len(session.scalars(select(db.PollCycleRow.id)).all()) == 20
        assert saved["history"][0]["updated"] == 1
        assert saved["history"][-1]["started_at"] == (
            stamp - timedelta(minutes=100)).isoformat()
        assert len(caplog.records) == 23
        assert all("updated=" in record.message and "window_days=" in record.message
                   for record in caplog.records)
        assert "Invented" not in caplog.text and "https://" not in caplog.text
    # Lifespan creates a new Store and poller and loads state before serving status.
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        poller.clock = lambda: stamp
        assert poller.status()["history"] == saved["history"]
        assert poller.status()["last_success_at"] == saved["last_success_at"]
        assert poller.status()["last"] is None
        await poller.run_cycle()
        assert archive.windows == [
            (int((stamp - timedelta(days=2)).timestamp()), int(stamp.timestamp()))]
        assert len(poller.history) == 20
        assert poller.history[0]["started_at"] == stamp.isoformat()


async def test_single_page_failure_retried_once_then_success(tmp_path):
    requests = []

    def handle(request):
        params = dict(request.url.params)
        requests.append(params)
        if len(requests) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"items": []})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    async with service(tmp_path, archive=archive) as (app, _, _):
        cycle = await app.state.poller.run_cycle()
        assert cycle["outcome"] == "ok" and cycle["reason"] is None
        assert requests[0] == requests[1]
        assert len(requests) == 6
        assert archive.listing_reason is None


@pytest.mark.parametrize("reason", [
    "archive_page_failed", "archive_page_malformed", "archive_page_cap",
])
async def test_incomplete_reason_reaches_poller(tmp_path, reason):
    def handle(request):
        if request.url.params["status"] != "0":
            body = {"items": []}
        elif reason == "archive_page_failed":
            return httpx.Response(503)
        elif reason == "archive_page_malformed":
            body = {"items": [None]}
        else:
            body = {"items": [{"article": {"id": 1}}] * 100}
        return httpx.Response(200, json=body)

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    async with service(tmp_path, archive=archive) as (app, _, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        position = stamp - timedelta(days=4)
        app.state.store.save_poll_position(position.isoformat())
        poller.last_success = position
        expected_reason = "unreachable" if reason == "archive_page_failed" else reason
        for wait in (600, 1200, 2400, 3600):
            cycle = await poller.run_cycle()
            assert cycle["reason"] == expected_reason
            assert cycle["found"] == cycle["new"] == cycle["queued"] == 0
            assert poller.history[0]["reason"] == expected_reason
            assert poller.last_success == position
            assert app.state.store.poll_status()["last_success_at"] == position.isoformat()
            assert poller.next_wait == wait
            assert poller.next_poll_at == stamp + timedelta(seconds=wait)
            stamp += timedelta(seconds=wait)
        assert app.state.store.articles()["total"] == 0


async def test_archive_backoff_doubles_caps_and_resets(tmp_path):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        archive.failure = "none"
        delays = []

        async def advance(seconds):
            delays.append(seconds)
            if len(delays) == 7:
                archive.failure = None
            if len(delays) == 8:
                assert poller.last["outcome"] == "ok"
                archive.failure = "none"
            if len(delays) == 9:
                raise asyncio.CancelledError

        poller.clock = lambda: datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.sleep = advance
        with pytest.raises(asyncio.CancelledError):
            await poller.run()
        assert delays == [1, 600, 1200, 2400, 3600, 3600, 3600, 300, 600]
        assert all(end - start <= 7 * 86400 for start, end in archive.windows)


@pytest.mark.parametrize("method", ["poll_status", "save_poll_position"])
async def test_poll_persistence_failures_are_safe(tmp_path, monkeypatch, caplog, method):
    async with service(tmp_path) as (app, _, _):
        poller = app.state.poller

        def fail(*_args):
            raise RuntimeError("PRIVATE persistence failure")

        monkeypatch.setattr(app.state.store, method, fail)
        if method == "poll_status":
            poller.loaded = False
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "poll_error"
        assert "PRIVATE" not in str(poller.status()) + caplog.text


async def test_concurrent_partial_read_cannot_clear_poll_incomplete_reason(monkeypatch):
    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    waiting, release = asyncio.Event(), asyncio.Event()

    async def get(_path, params, outcome):
        outcome["status"] = 200
        if params["date_from"] == 0:
            if params["status"] == 0:
                return {"items": [None]}
            waiting.set()
            await release.wait()
        return {"items": []}

    monkeypatch.setattr(archive, "_get", get)
    try:
        poll = asyncio.create_task(archive.audits_created_between(
            0, 1, statuses=(0, 1), require_complete=True))
        await asyncio.wait_for(waiting.wait(), 2)
        assert await archive.audits_created_between(2, 3, statuses=(0,)) == []
        release.set()
        assert await poll is None
        assert archive.listing_reason == "archive_page_malformed"
    finally:
        release.set()
        await asyncio.gather(poll, return_exceptions=True)
        await archive.close()


async def test_partial_read_does_not_retry_failed_page(monkeypatch):
    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    calls = []

    async def get(_path, params, outcome):
        calls.append((params["status"], params["page"]))
        if params["status"] == 0:
            return None
        outcome["status"] = 200
        return {"items": [{"article": {"id": 2}}]}

    monkeypatch.setattr(archive, "_get", get)
    try:
        rows = await archive.audits_created_between(0, 1, statuses=(0, 1))
        assert [row["article_id"] for row in rows] == [2]
        assert calls == [(0, 1), (1, 1)]
        assert archive.listing_reason == "archive_page_failed"
    finally:
        await archive.close()


@pytest.mark.parametrize("failure,reason", [
    ("listing", "unreachable"), ("sign_in", "rejected"), ("wallet", "wallet_missing"),
])
async def test_real_client_failure_reasons_reach_poller(
    tmp_path, monkeypatch, caplog, wallet_jwk, failure, reason,
):
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path == "/login":
            return httpx.Response(200, json={"challenge": "invented challenge"})
        if request.url.path == "/authenticate":
            return httpx.Response(403, json={"detail": "PRIVATE sign-in response"})
        return httpx.Response(503, text="PRIVATE listing response")

    real_client = httpx.AsyncClient

    def fake_client(*args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handle))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", fake_client)
    options = {}
    if failure == "sign_in":
        options["wallet_json"] = json.dumps(wallet_jwk)
    elif failure == "wallet":
        options["wallet_path"] = str(tmp_path / "absent-wallet.json")
    archive = KarakutuClient("https://archive.example", **options)
    async with service(tmp_path, archive=archive) as (app, _, _):
        cycle = await app.state.poller.run_cycle()
        assert archive.state == reason
        assert cycle["outcome"] == "skipped" and cycle["reason"] == reason
        assert cycle["found"] == cycle["new"] == cycle["queued"] == 0
        assert app.state.store.articles()["total"] == 0 and runs(app) == []
        async with fake_client(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.get("/api/status")
        assert response.status_code == 200
        assert response.json()["polling"]["last"] == cycle
        assert "PRIVATE" not in response.text + caplog.text
        if failure == "listing":
            assert requests == ["/audits"] * 10
        elif failure == "sign_in":
            assert requests == ["/login", "/authenticate"]
        else:
            assert requests == []


@pytest.mark.parametrize("interval", [60, 120, 1440])
async def test_archive_backoff_never_shortens_long_interval(tmp_path, interval):
    async with service(tmp_path, poll_interval_minutes=interval) as (app, archive, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        archive.failure = "none"
        for _ in range(4):
            assert (await poller.run_cycle())["reason"] == "archive_page_failed"
            assert poller.next_wait == interval * 60
            assert poller.next_poll_at == stamp + timedelta(minutes=interval)
            stamp += timedelta(minutes=interval)


async def test_successful_listing_resets_skips_when_queue_paused(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, archive, _):
        poller = app.state.poller
        archive.failure = "none"
        for _ in range(2):
            await poller.run_cycle()
        assert poller.archive_skips == 2
        archive.failure = None
        app.state.queue_paused = True
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "queue_paused" and cycle["new"] == 8
        assert poller.archive_skips == 0 and poller.next_wait == 300
        archive.failure = "none"
        await poller.run_cycle()
        assert poller.archive_skips == 1 and poller.next_wait == 600


async def test_pause_during_state_retry_is_not_archive_skip(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, _, _):
        poller = app.state.poller
        original = app.state.store.poll_status
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def held():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2)
            return original()

        monkeypatch.setattr(app.state.store, "poll_status", held)
        poller.loaded = False
        poller.archive_skips = 2
        task = asyncio.create_task(poller.run_cycle())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await poller.update_controls({"polling_enabled": False})
        finally:
            release.set()
        assert (await task)["reason"] == "disabled"
        assert poller.archive_skips == 2 and poller.next_wait == 300
        assert poller.next_poll_at is None


@pytest.mark.parametrize("archive_failure", [False, True])
async def test_history_failure_preserves_outcome_and_memory(
    tmp_path, monkeypatch, caplog, archive_failure,
):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        if archive_failure:
            archive.failure, archive.state = "none", "wallet_missing"

        def fail(_cycle):
            raise RuntimeError("PRIVATE history write failure")

        monkeypatch.setattr(app.state.store, "save_poll_cycle", fail)
        cycle = await poller.run_cycle()
        assert cycle["history_error"] is True
        assert cycle["outcome"] == ("skipped" if archive_failure else "ok")
        assert cycle["reason"] == ("wallet_missing" if archive_failure else None)
        assert cycle["new"] == (0 if archive_failure else 8)
        assert poller.history == [{**cycle, "updated": 0}]
        assert app.state.store.poll_status()["history"] == []
        assert bool(poller.last_success) is not archive_failure
        assert poller.next_wait == (600 if archive_failure else 300)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.get("/api/status")
        assert response.status_code == 200
        status = response.json()["polling"]
        assert status["last"] == cycle and status["history"] == poller.history
        assert "PRIVATE" not in response.text + caplog.text


async def test_failed_position_save_keeps_next_window_at_saved_position(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        await poller.run_cycle()
        position = stamp
        original = app.state.store.save_poll_position

        def fail(_stamp):
            raise RuntimeError("PRIVATE position write failure")

        monkeypatch.setattr(app.state.store, "save_poll_position", fail)
        stamp += timedelta(days=3)
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "poll_error"
        assert poller.last_success == position
        assert app.state.store.poll_status()["last_success_at"] == position.isoformat()
        monkeypatch.setattr(app.state.store, "save_poll_position", original)
        stamp += timedelta(minutes=5)
        cycle = await poller.run_cycle()
        assert cycle["outcome"] == "ok"
        expected_start = int((position - timedelta(days=1)).timestamp())
        assert archive.windows[-2][0] == archive.windows[-1][0] == expected_start
        assert poller.last_success == stamp
        assert app.state.store.poll_status()["last_success_at"] == stamp.isoformat()


@pytest.mark.parametrize("reason,expected", [
    ("archive_incomplete", "archive_incomplete"), ("future_saved_label", "unknown_reason"),
])
async def test_saved_history_reason_is_safe_on_status(tmp_path, reason, expected):
    async with service(tmp_path) as (app, _, _):
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc).isoformat()
        old_cycle = {"started_at": stamp, "finished_at": stamp, "outcome": "skipped",
                     "reason": reason, "found": 0, "new": 0, "updated": 0,
                     "queued": 0, "unreadable": 0}
        app.state.store.save_poll_cycle(old_cycle)
    async with service(tmp_path) as (app, _, _):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.get("/api/status")
        assert response.status_code == 200
        assert response.json()["polling"]["history"] == [
            {**old_cycle, "reason": expected, "history_error": False, "gap": None}]
        assert app.state.store.poll_status()["history"] == [old_cycle]


async def test_startup_state_load_failure_recovers_on_later_cycle(tmp_path, monkeypatch, caplog):
    stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
    async with service(tmp_path) as (app, _, _):
        app.state.poller.clock = lambda: stamp
        await app.state.poller.run_cycle()
    original = Store.poll_status
    calls = 0

    def flaky(store):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("PRIVATE state read failure")
        return original(store)

    monkeypatch.setattr(Store, "poll_status", flaky)
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        assert calls == 1 and not poller.loaded  # Startup could not load state.
        stamp += timedelta(days=3)
        poller.clock = lambda: stamp
        assert (await poller.run_cycle())["reason"] == "poll_error"
        assert not poller.loaded and archive.windows == []
        assert (await poller.run_cycle())["outcome"] == "ok"
        assert poller.loaded and calls == 3
        assert archive.windows == [
            (int((stamp - timedelta(days=4)).timestamp()), int(stamp.timestamp()))]
        assert poller.last_success == stamp
        assert "PRIVATE" not in str(poller.status()) + caplog.text


async def test_unsaved_cycle_survives_a_later_state_load(tmp_path, monkeypatch):
    stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
    async with service(tmp_path) as (app, _, _):
        app.state.poller.clock = lambda: stamp
        await app.state.poller.run_cycle()
    original_status, original_save = Store.poll_status, Store.save_poll_cycle
    reads = saves = 0

    def flaky_status(store):
        nonlocal reads
        reads += 1
        if reads <= 2:
            raise RuntimeError("PRIVATE state read failure")
        return original_status(store)

    def flaky_save(store, cycle):
        nonlocal saves
        saves += 1
        if saves == 1:
            raise RuntimeError("PRIVATE history write failure")
        return original_save(store, cycle)

    monkeypatch.setattr(Store, "poll_status", flaky_status)
    monkeypatch.setattr(Store, "save_poll_cycle", flaky_save)
    async with service(tmp_path) as (app, _, _):
        poller = app.state.poller
        stamp += timedelta(days=1)
        poller.clock = lambda: stamp
        unsaved = await poller.run_cycle()
        assert unsaved["reason"] == "poll_error" and poller.history[0]["history_error"]
        stamp += timedelta(minutes=5)
        assert (await poller.run_cycle())["outcome"] == "ok" and poller.loaded
        # The unsaved cycle is still shown, newest first, beside the saved ones.
        assert [cycle["history_error"] for cycle in poller.history[:2]] == [False, True]
        assert poller.history[1]["started_at"] == unsaved["started_at"]
        assert len(poller.history) == 3


async def decision_candidates(app, archive, count=12):
    """Saved successful runs, without executing a model or archive text read."""
    store = app.state.store
    archive.items = [{"article_id": i, "url": f"https://news.example/a{i}",
                      "title": "Invented report"} for i in range(1, count + 1)]
    store.import_articles(archive.items)
    with Session(store.engine) as session, session.begin():
        for row in session.scalars(select(ArticleRow)):
            row.content = "Invented report prose."
    for i in range(1, count + 1):
        run = store.create_run(workflow_id=app.state.workflow["id"], category="live",
                               origin="article", input={}, article_ref=f"ka-{i}")
        store.complete_run(run["id"], {"response": {"verdict": "MOVED"}})


async def test_decision_refresh_paced_bounded_and_auto_audit_off(tmp_path, caplog):
    async with service(tmp_path) as (app, archive, _):
        await decision_candidates(app, archive)
        poller, events = app.state.poller, []
        active = 0

        async def read(article_id):
            nonlocal active
            assert not app.state.article_import_lock.locked()
            active += 1
            assert active == 1
            events.append(("read", article_id))
            await asyncio.sleep(0)
            active -= 1
            return {"id": int(article_id) + 10, "article": {"id": article_id},
                    "decision": "censored"}

        async def sleep(seconds):
            events.append(("sleep", seconds))

        archive.audit_for_article = read
        poller.sleep = sleep
        caplog.set_level("INFO", logger="audit.poller")
        cycle = await poller.run_cycle()
        assert cycle["outcome"] == "ok" and cycle["queued"] == 0
        expected = sorted(str(i) for i in range(1, 13))[:10]
        assert events == [entry for i, key in enumerate(expected)
                          for entry in (([("sleep", 1.0)] if i else []) + [("read", key)])]
        assert "decisions_checked=10 decisions_changed=10" in caplog.text
        assert "decisions_checked" not in cycle
        events.clear()
        await poller.run_cycle()
        assert [x for x in events if x[0] == "read"] == [("read", "8"), ("read", "9")]
        assert not archive.reads


@pytest.mark.parametrize("failure", ["state", "exception", "store"])
async def test_decision_refresh_failure_keeps_success_and_backoff(tmp_path, monkeypatch, failure):
    async with service(tmp_path) as (app, archive, _):
        await decision_candidates(app, archive, count=3)
        poller, reads = app.state.poller, []

        async def read(article_id):
            reads.append(article_id)
            if failure == "exception":
                raise RuntimeError("PRIVATE invented upstream detail")
            archive.state = "unreachable"
            return None

        def fail(*args, **kwargs):
            raise RuntimeError("PRIVATE invented database detail")

        archive.audit_for_article = read
        if failure == "store":
            monkeypatch.setattr(app.state.store, "decision_refresh_candidates", fail)
        poller.archive_skips = 3
        cycle = await poller.run_cycle()
        assert cycle["outcome"] == "ok" and cycle["reason"] is None
        assert poller.archive_skips == 0 and poller.next_wait == 300
        assert reads == ([] if failure == "store" else ["1"])
        if failure == "state":
            with Session(app.state.store.engine) as session:
                assert session.get(ArticleRow, "ka-1").archive_decision_checked_at
                assert session.get(ArticleRow, "ka-2").archive_decision_checked_at is None


async def test_decision_refresh_null_checks_rotate_daily_and_cancellation(tmp_path):
    async with service(tmp_path) as (app, archive, _):
        await decision_candidates(app, archive, count=2)
        poller, reads = app.state.poller, []

        async def read(article_id):
            reads.append(article_id)
            return None

        async def sleep(seconds):
            pass

        archive.audit_for_article = read
        poller.sleep = sleep
        poller.clock = lambda: datetime.now(timezone.utc)
        await poller.run_cycle()
        await poller.run_cycle()
        assert reads == ["1", "2"]
        current = poller.clock()
        poller.clock = lambda: current + timedelta(days=2)

        async def cancel(article_id):
            raise asyncio.CancelledError

        archive.audit_for_article = cancel
        with pytest.raises(asyncio.CancelledError):
            await poller.run_cycle()


async def test_trial_pattern_empty_cycle_is_the_read_bound_and_is_logged(tmp_path, caplog):
    # The auto-audit trial: a first batch queued and finished, the next poll queued
    # nothing, the one after queued again. Reproduced with fabricated archive answers:
    # the five next candidates have no text, the read bound stops that cycle, and the
    # following cycle resumes after them. Finished runs never use up the budget.
    caplog.set_level("INFO", logger="audit.poller")
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, 16)]
        original = archive.get_article

        async def get_article(article_id):
            record = await original(article_id)
            if 6 <= int(article_id) <= 10:
                record.versions[-1].news_text = ""
            return record

        archive.get_article = get_article
        store, poller = app.state.store, app.state.poller
        first = await poller.run_cycle()
        assert first["queued"] == 5 and poller.queue_stop == "batch_queued"
        # While the first batch is still queued or running, the budget is used.
        assert (await poller.run_cycle())["queued"] == 0
        assert poller.queue_stop == "batch_running"
        for run in runs(app):
            store.complete_run(run.id, {"response": {"verdict": "INCONCLUSIVE"}})
        assert store.active_poll_runs() == 0
        second = await poller.run_cycle()
        assert (second["outcome"], second["queued"], second["unreadable"]) == ("ok", 0, 5)
        assert poller.queue_stop == "read_limit"
        third = await poller.run_cycle()
        assert third["queued"] == 5 and poller.queue_stop == "batch_queued"
        assert [r.article_ref for r in runs(app)][-5:] == [f"ka-{i}" for i in range(11, 16)]
        lines = [r.message for r in caplog.records]
        assert any("queued=0 unreadable=5 waiting=0 queue_stop=read_limit" in line
                   for line in lines)
        assert any("queued=0 unreadable=0 waiting=0 queue_stop=batch_running" in line
                   for line in lines)
        assert "Invented" not in caplog.text and "https://" not in caplog.text


async def test_cycle_log_names_skips_and_auto_audit_off(tmp_path, caplog):
    caplog.set_level("INFO", logger="audit.poller")
    async with service(tmp_path) as (app, archive, _):
        await app.state.poller.run_cycle()
        archive.failure = "exception"
        await app.state.poller.run_cycle()
    first, second = (r.message for r in caplog.records)
    assert "outcome=ok" in first and "queue_stop=auto_audit_off" in first
    assert "outcome=skipped" in second and "queue_stop=" in second
    assert "queue_stop=None" not in second and "PRIVATE" not in caplog.text


@pytest.mark.parametrize("case", ["last_fills", "none_left", "paused", "auto_off", "error"])
async def test_queue_stop_label_matches_each_exit(tmp_path, caplog, case):
    caplog.set_level("INFO", logger="audit.poller")
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        count = 5 if case == "last_fills" else 3
        archive.items = [{"article_id": i, "url": f"https://paper.example/fiction-{i}"}
                         for i in range(1, count + 1)]
        poller = app.state.poller
        original = archive.get_article

        async def get_article(article_id):
            # Stop the sweep while the second candidate is being read.
            if int(article_id) == 2:
                if case == "paused":
                    # As the pause endpoint does: close the queue, then flag it.
                    app.state.queue_open.clear()
                    app.state.queue_paused = True
                elif case == "auto_off":
                    # In memory only: a saved-settings write here would wait on the store.
                    poller.controls.apply({"auto_audit_enabled": False}, None)
                elif case == "error":
                    raise RuntimeError("PRIVATE upstream text must never escape")
            return await original(article_id)

        archive.get_article = get_article
        cycle = await poller.run_cycle()
        # Unpause so shutdown does not wait on the run left in the paused queue.
        app.state.queue_paused = False
        app.state.queue_open.set()
        expected = {"last_fills": "batch_queued", "none_left": "no_more_candidates",
                    "paused": "queue_paused", "auto_off": "auto_audit_off",
                    "error": "no_more_candidates"}[case]
        line = caplog.records[-1].message
        assert f"queue_stop={expected} " in line
        assert cycle["queued"] == {"last_fills": 5, "none_left": 3, "paused": 1,
                                   "auto_off": 1, "error": 2}[case]
        assert "PRIVATE" not in caplog.text and "https://" not in caplog.text


@pytest.mark.parametrize("date_kind", ["int", "float", "numeric", "iso"])
async def test_listing_continues_chunks_with_overlap_and_audit_dedup(date_kind):
    def encoded(stamp):
        if date_kind == "iso":
            return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
        return str(stamp) if date_kind == "numeric" else (
            float(stamp) if date_kind == "float" else stamp)

    requests = []

    def handle(request):
        params = request.url.params
        upper, page = float(params["date_to"]), int(params["page"])
        requests.append((upper, page))
        available = [i for i in range(3105) if 10000 - i <= upper]
        items = [{"id": i, "created_at": encoded(10000 - i),
                  "article": {"id": i, "link": f"https://paper.example/fiction-{i}"}}
                 for i in available[(page - 1) * 100:page * 100]]
        return httpx.Response(200, json={"items": items})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        rows = await archive.audits_created_between(
            0, 10001, statuses=(0,), require_complete=True, continue_past_cap=True)
        assert requests[30] == (7002, 1)  # Oldest of chunk one is 7001.
        assert len(rows) == len({row["audit_id"] for row in rows}) == 3105
        assert archive.listing_reason is archive.listing_covered_from is None
    finally:
        await archive.close()


async def test_listing_continuation_budget_per_status_and_coverage():
    requests, chunk_oldest = {0: [], 1: []}, {}

    def handle(request):
        params = request.url.params
        status, page = int(params["status"]), int(params["page"])
        upper = float(params["date_to"])
        requests[status].append((upper, page))
        oldest = upper - page * 100 - status * 10
        chunk_oldest[status] = oldest
        return httpx.Response(200, json={"items": [
            {"id": f"{status}-{upper}-{page}-{i}", "created_at": oldest + i,
             "article": {"id": i}} for i in range(100)]})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        rows = await archive.audits_created_between(
            0, 100000, statuses=(0, 1), require_complete=True, continue_past_cap=True)
        assert len(rows) == 60000
        assert [len(calls) for calls in requests.values()] == [300, 300]
        assert requests[0][30] == (97001, 1)
        assert archive.listing_reason == "archive_page_cap"
        assert archive.listing_covered_from == max(chunk_oldest.values()) + 1
    finally:
        await archive.close()


@pytest.mark.parametrize("created_at", [None, "unusable", "2026-11-20"])
async def test_listing_continuation_without_usable_progress_fails_closed(created_at):
    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
        httpx.Response(200, json={"items": [
            {"id": i, "created_at": created_at, "article": {"id": i}}
            for i in range(100)]})))
    try:
        assert await archive.audits_created_between(
            0, 1000, statuses=(0,), require_complete=True, continue_past_cap=True) is None
        assert archive.listing_reason == "archive_page_cap"
        assert archive.listing_covered_from is None
    finally:
        await archive.close()


async def test_listing_stall_after_progress_keeps_earlier_coverage():
    top, stalled = 1_000_000, 997_000

    archive_dates = []

    def handle(request):
        params = request.url.params
        archive_dates.append(params["date_to"])
        upper, page = int(params["date_to"]), int(params["page"])
        return httpx.Response(200, json={"items": [
            {"id": f"{upper}-{page}-{i}",
             "created_at": top - (page - 1) * 100 - i - 1 if upper == top else stalled,
             "article": {}} for i in range(100)]})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        rows = await archive.audits_created_between(
            0, top, statuses=(0,), require_complete=True, continue_past_cap=True)
        assert all(float(param) == int(param) for param in archive_dates)
        # The first chunk proves everything from one second after its oldest row.
        assert rows is not None and len(rows) == 6000
        assert archive.listing_reason == "archive_page_cap"
        assert archive.listing_covered_from == stalled + 1
    finally:
        await archive.close()


@pytest.mark.parametrize("failure", ["failed", "malformed"])
async def test_listing_failure_overrides_cap_coverage(failure):
    def handle(request):
        params = request.url.params
        if params["status"] == "1":
            return httpx.Response(503) if failure == "failed" else httpx.Response(
                200, json={"items": [None]})
        upper, page = float(params["date_to"]), int(params["page"])
        return httpx.Response(200, json={"items": [
            {"id": f"{upper}-{page}-{i}", "created_at": upper - page * 100 + i,
             "article": {}} for i in range(100)]})

    archive = KarakutuClient("https://archive.example")
    archive.audit_contract = "legacy"  # These fakes exercise legacy paging.
    await archive.http.aclose()
    archive.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        assert await archive.audits_created_between(
            0, 100000, statuses=(0, 1), require_complete=True, continue_past_cap=True) is None
        assert archive.listing_reason == (
            "unreachable" if failure == "failed" else "archive_page_malformed")
    finally:
        await archive.close()


async def test_capped_cycles_advance_import_and_record_gap_then_reload(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        archive.listing_reason = "archive_page_cap"
        for days in (0, 3):
            previous = poller.last_success
            stamp += timedelta(days=days)
            archive.listing_covered_from = (stamp - timedelta(days=1)).timestamp()
            cycle = await poller.run_cycle()
            # The first sync has no position; later gaps start at the saved position.
            unread = previous or datetime.fromtimestamp(archive.windows[-1][0], timezone.utc)
            gap = {"from": unread.isoformat(),
                   "to": (stamp - timedelta(days=1)).isoformat(), "causes": ["page_cap"]}
            assert cycle["outcome"] == "ok" and cycle["reason"] is None
            assert cycle["found"] == 8 and cycle["gap"] == gap
            assert cycle["queued"] == (1 if days == 0 else 0)
            assert poller.last_success == stamp
            assert poller.status()["gaps"][0] == {**gap, "detected_at": stamp.isoformat()}
            assert app.state.store.poll_status()["last_success_at"] == stamp.isoformat()
        assert app.state.store.articles()["total"] == 8
    async with service(tmp_path) as (app, _, _):
        assert len(app.state.poller.status()["gaps"]) == 2
        assert app.state.poller.status()["gaps"] == app.state.store.poll_status()["gaps"]


async def test_capped_listing_inside_the_resume_overlap_opens_no_gap(tmp_path):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        synced = datetime(2026, 11, 19, 23, 55, tzinfo=timezone.utc)
        poller.clock = lambda: synced
        assert (await poller.run_cycle())["gap"] is None
        now = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: now
        archive.listing_reason = "archive_page_cap"
        # Covered from the day before: everything after the saved position is covered.
        archive.listing_covered_from = (now - timedelta(days=1)).timestamp()
        assert (await poller.run_cycle())["gap"] is None
        assert app.state.store.poll_status()["gaps"] == []
        # Coverage that stops short of the saved position leaves only that part unread.
        later = now + timedelta(hours=1)
        poller.clock = lambda: later
        archive.listing_covered_from = (now + timedelta(minutes=30)).timestamp()
        gap = {"from": now.isoformat(),
               "to": (now + timedelta(minutes=30)).isoformat(), "causes": ["page_cap"]}
        assert (await poller.run_cycle())["gap"] == gap
        assert app.state.store.poll_status()["gaps"] == [
            {**gap, "detected_at": later.isoformat()}]


@pytest.mark.parametrize("capped", [False, True])
async def test_lookback_gap_only_saved_on_success_and_merged_with_cap(tmp_path, capped):
    async with service(tmp_path) as (app, archive, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        position = stamp - timedelta(days=30)
        app.state.store.save_poll_position(position.isoformat())
        await poller.load_state()
        archive.failure = "none"
        assert (await poller.run_cycle())["gap"] is None
        assert app.state.store.poll_status()["gaps"] == []
        assert poller.last_success == position
        archive.failure = None
        if capped:
            archive.listing_reason = "archive_page_cap"
            archive.listing_covered_from = (stamp - timedelta(days=2)).timestamp()
        cycle = await poller.run_cycle()
        gap = {"from": position.isoformat(),
               "to": (stamp - timedelta(days=2 if capped else 7)).isoformat(),
               "causes": ["lookback", "page_cap"] if capped else ["lookback"]}
        assert cycle["gap"] == gap
        assert app.state.store.poll_status()["gaps"] == [
            {**gap, "detected_at": stamp.isoformat()}]
        assert archive.windows[0] == archive.windows[1]
        next_cycle = await poller.run_cycle()
        assert next_cycle["gap"] is None  # Coverage begins exactly at the resumed start.


async def test_short_lookback_overlap_never_opens_a_gap(tmp_path):
    async with service(tmp_path, poll_lookback_days=1) as (app, archive, _):
        poller = app.state.poller
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        for minutes in (0, 5, 10):
            poller.clock = lambda minutes=minutes: stamp + timedelta(minutes=minutes)
            assert (await poller.run_cycle())["gap"] is None
        assert app.state.store.poll_status()["gaps"] == [] and poller.gaps == []


async def test_failed_gap_reload_retries_on_later_cycles(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, archive, _):
        poller, store = app.state.poller, app.state.store
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc)
        poller.clock = lambda: stamp
        store.save_poll_position((stamp - timedelta(days=30)).isoformat())
        await poller.load_state()
        saved_status = store.poll_status

        def fail():
            raise RuntimeError("PRIVATE persistence failure")

        monkeypatch.setattr(store, "poll_status", fail)
        assert (await poller.run_cycle())["gap"] is not None
        assert poller.gaps == [] and poller.gaps_stale
        monkeypatch.setattr(store, "poll_status", saved_status)
        assert (await poller.run_cycle())["gap"] is None
        assert len(poller.gaps) == 1 and not poller.gaps_stale


async def test_import_fills_gaps_and_refresh_failure_keeps_memory(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, archive, _):
        # Import uses this fixed UTC clock; every boundary is exact Unix seconds.
        end = datetime(2026, 11, 20, tzinfo=timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return end

        monkeypatch.setattr("audit.api.datetime", Clock)
        store, poller = app.state.store, app.state.poller
        def iso(days):
            return (end - timedelta(days=days)).isoformat()

        for lower, upper in [(10, 8), (9, 3), (2, 1)]:
            store.save_poll_position(end.isoformat(), {
                "from": iso(lower), "to": iso(upper), "causes": ["page_cap"]})
        await poller.refresh_gaps()
        archive.listing_reason = "archive_page_cap"
        archive.listing_covered_from = (end - timedelta(days=4)).timestamp()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            assert (await client.post("/api/articles/import?days=12")).status_code == 200
            gaps = (await client.get("/api/status")).json()["polling"]["gaps"]
            assert [(gap["from"], gap["to"]) for gap in gaps] == [
                (iso(9), iso(4)), (iso(10), iso(8))]
            archive.listing_reason = None
            assert (await client.post("/api/articles/import?days=9")).status_code == 200
            gaps = (await client.get("/api/status")).json()["polling"]["gaps"]
            assert [(gap["from"], gap["to"]) for gap in gaps] == [(iso(10), iso(9))]
            assert (await client.post("/api/articles/import?days=12")).status_code == 200
            assert (await client.get("/api/status")).json()["polling"]["gaps"] == []
        old = [{"from": iso(10), "to": iso(8), "causes": ["lookback"],
                "detected_at": end.isoformat()}]
        poller.gaps = old

        def fail():
            raise RuntimeError("PRIVATE persistence failure")

        monkeypatch.setattr(store, "poll_status", fail)
        await poller.refresh_gaps()
        assert poller.gaps == old
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            assert (await client.post("/api/articles/import?days=12")).status_code == 200
        assert poller.gaps == old


@pytest.mark.parametrize("causes,expected", [
    (["lookback", "future_cause"], ["lookback"]), (["future_cause"], []),
])
async def test_saved_history_gap_unknown_causes_keep_interval(tmp_path, causes, expected):
    async with service(tmp_path) as (app, _, _):
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc).isoformat()
        gap = {"from": stamp, "to": stamp, "causes": causes}
        cycle = {"started_at": stamp, "finished_at": stamp, "outcome": "ok",
                 "reason": None, "found": 0, "new": 0, "updated": 0,
                 "queued": 0, "unreadable": 0, "gap": gap}
        app.state.store.save_poll_cycle(cycle)
        await app.state.poller.load_state()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.get("/api/status")
        assert response.status_code == 200
        assert response.json()["polling"]["history"][0]["gap"] == {
            **gap, "causes": expected}
        assert app.state.store.poll_status()["history"][0] == cycle


@pytest.mark.parametrize("reason,coverage", [
    ("archive_page_malformed", None), ("archive_page_failed", None),
    ("archive_page_cap", None),
])
async def test_partial_import_never_fills_unknown_coverage(tmp_path, reason, coverage):
    async with service(tmp_path) as (app, archive, _):
        stamp = datetime(2026, 11, 20, tzinfo=timezone.utc).isoformat()
        app.state.store.save_poll_position(stamp, {
            "from": "2026-11-01T00:00:00+00:00", "to": stamp, "causes": ["page_cap"]})
        await app.state.poller.refresh_gaps()
        before = app.state.poller.status()["gaps"]
        archive.listing_reason, archive.listing_covered_from = reason, coverage
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver",
        ) as client:
            response = await client.post("/api/articles/import?days=90")
        assert response.status_code == 200 and response.json()["imported"] == 8
        assert app.state.poller.status()["gaps"] == before
        assert app.state.store.poll_status()["gaps"] == before


@pytest.mark.parametrize("save_fails", [False, True])
async def test_cancelled_cycle_records_shutdown_history(tmp_path, monkeypatch, save_fails):
    async with service(tmp_path) as (app, archive, _):
        entered = asyncio.Event()

        async def listing(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        archive.audits_created_between = listing
        store = app.state.store
        if save_fails:
            def fail(*args):
                raise RuntimeError("PRIVATE history write failure")
            monkeypatch.setattr(store, "save_poll_cycle", fail)
        task = asyncio.create_task(app.state.poller.run_cycle())
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cycle = app.state.poller.history[0]
        assert cycle["outcome"] == "skipped" and cycle["reason"] == "shutdown"
        assert cycle["finished_at"] is not None
        assert cycle["history_error"] == save_fails
        if not save_fails:
            assert store.poll_status()["history"][0] == cycle
            # The typed response preserves the shutdown label.
            from audit.schemas import PollHistoryCycle
            assert PollHistoryCycle.model_validate(cycle).reason == "shutdown"


@pytest.mark.parametrize("exit_at", ["before_read", "after_read"])
async def test_sweep_keeps_position_on_queue_pause(tmp_path, monkeypatch, exit_at):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        poller = app.state.poller
        poller.candidate_turns = {f"ka-{i}": 0 for i in range(1, 9)}
        poller.candidate_turns.update({f"ka-{i}": i for i in range(1, 4)})
        poller.read_turn = 3
        original = app.state.store.automatic_candidates
        if exit_at == "before_read":
            def candidates():
                refs = original()
                app.state.queue_paused = True
                return refs
            monkeypatch.setattr(app.state.store, "automatic_candidates", candidates)
        else:
            read = archive.get_article

            async def pause_during_read(article_id):
                app.state.queue_paused = True
                return await read(article_id)
            archive.get_article = pause_during_read
        cycle = await poller.run_cycle()
        assert cycle["reason"] == "queue_paused"
        assert poller.read_turn == (3 if exit_at == "before_read" else 4)
        assert poller.candidate_turns["ka-1"] == 1
        assert cycle["queued"] == 0
        assert archive.reads == ([] if exit_at == "before_read" else ["4"])


async def test_enable_resets_pending_failure_pause(tmp_path, monkeypatch):
    async with service(tmp_path, auto_audit_enabled=True) as (app, _, _):
        poller = app.state.poller
        await poller.record_run_outcome(failed=True)
        await poller.record_run_outcome(failed=True)
        entered, release = asyncio.Event(), asyncio.Event()
        write = poller._write_controls

        async def hold_enable(values, reset=None):
            assert poller.controls_lock.locked()
            entered.set()
            await release.wait()
            return await write(values, reset)

        monkeypatch.setattr(poller, "_write_controls", hold_enable)
        enable = asyncio.create_task(poller.update_controls({
            "auto_audit_enabled": True}))
        await asyncio.wait_for(entered.wait(), timeout=5)
        failure = asyncio.create_task(poller.record_run_outcome(failed=True))
        try:
            await asyncio.sleep(0)
            assert poller.consecutive_run_failures == 3
            assert not failure.done()
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(enable, failure), timeout=5)
        assert poller.controls.effective.auto_audit_enabled
        assert app.state.store.poll_overrides()["auto_audit_enabled"] is True
        assert poller.consecutive_run_failures == 0
        assert poller.auto_audit_pause_reason is None


async def test_failure_pause_does_not_write_when_already_off(tmp_path, monkeypatch):
    from unittest.mock import Mock

    async with service(tmp_path) as (app, _, _):
        poller = app.state.poller
        write = Mock(side_effect=AssertionError("unexpected control write"))
        monkeypatch.setattr(app.state.store, "update_poll_overrides", write)
        for _ in range(4):
            await poller.record_run_outcome(failed=True)
        assert poller.consecutive_run_failures == 4
        assert not poller.controls.effective.auto_audit_enabled
        assert poller.auto_audit_pause_reason is None
        write.assert_not_called()


async def test_outcome_cancellation_propagates_and_releases_locks(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True) as (app, _, _):
        poller = app.state.poller
        async with poller.controls_lock:
            task = asyncio.create_task(poller.record_run_outcome(failed=True))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not poller.run_outcome_lock.locked()
        assert not poller.controls_lock.locked()


@pytest.mark.parametrize("after_read", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_sweep_keeps_position_on_exception(
        tmp_path, monkeypatch, after_read, cancelled):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=5) as (app, archive, _):
        poller, store = app.state.poller, app.state.store
        poller.candidate_turns = {f"ka-{i}": 0 for i in range(1, 9)}
        poller.candidate_turns.update({f"ka-{i}": i for i in range(1, 4)})
        poller.read_turn = 3
        archive.empty = True
        article = store.article_for_polling

        def fail_candidate(ref):
            if ref == ("ka-5" if after_read else "ka-4"):
                if cancelled:
                    raise asyncio.CancelledError()
                raise RuntimeError("PRIVATE store failure")
            return article(ref)

        monkeypatch.setattr(store, "article_for_polling", fail_candidate)
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await poller.run_cycle()
        else:
            cycle = await poller.run_cycle()
            assert cycle["reason"] == "poll_error"
        assert poller.read_turn == (4 if after_read else 3)
        assert poller.candidate_turns["ka-4"] == (4 if after_read else 0)
        assert archive.reads == (["4"] if after_read else [])
        monkeypatch.setattr(store, "article_for_polling", article)
        archive.empty = False
        app.state.queue_open.clear()
        await poller.run_cycle()
        # Interrupted-before-read work keeps its key; completed reads go back.
        assert archive.reads[1 if after_read else 0] == ("5" if after_read else "4")


async def test_changed_archive_stops_poll_and_import_before_reads(tmp_path, monkeypatch):
    from audit.clients.karakutu import archive_address_key
    from audit.db import ArchiveDecisionChange
    async with service(tmp_path, archive_base_url='https://archive.example/api',
                       auto_audit_enabled=True) as (app, archive, _):
        store, poller = app.state.store, app.state.poller
        await decision_candidates(app, archive, count=1)
        store.record_decision('ka-1', {'id': 11, 'decision': 'not_preserved',
                                     'updated_at': '2026-11-01T00:00:00Z'})
        stamp = '2026-11-20T00:00:00+00:00'
        store.save_poll_position(stamp)
        await poller.load_state()
        assert store.claim_archive_address(archive_address_key('https://other.example/api'))
        before = store.article('ka-1')
        with Session(store.engine) as session:
            decisions = list(session.scalars(select(ArchiveDecisionChange.id)))

        def unexpected(*args, **kwargs):
            raise AssertionError('Changed archive must not reach refresh or sweep')

        monkeypatch.setattr(poller, '_refresh_decisions', unexpected)
        monkeypatch.setattr(store, 'automatic_candidates', unexpected)
        poller.candidate_turns = {'ka-1': 1}
        cycle = await poller.run_cycle()
        assert cycle['reason'] == 'archive_changed'
        assert cycle['found'] == cycle['new'] == cycle['queued'] == 0
        assert store.poll_status()['last_success_at'] == stamp
        assert poller.candidate_turns == {'ka-1': 1}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url='http://testserver') as client:
            response = await client.post('/api/articles/import')
            assert response.status_code == 409
            assert response.json() == {'error': {'code': 'archive_changed'}}
            status = (await client.get('/api/status')).json()
            assert status['polling']['last']['reason'] == 'archive_changed'
        assert archive.windows == archive.reads == []
        assert store.article('ka-1') == before
        with Session(store.engine) as session:
            assert list(session.scalars(select(ArchiveDecisionChange.id))) == decisions
        assert len(runs(app)) == 1


@pytest.mark.parametrize('same_address', [False, True])
@pytest.mark.parametrize('action', ['detail', 'audit', 'refresh'])
async def test_article_reads_and_audits_require_archive_binding(
        tmp_path, monkeypatch, same_address, action):
    from audit.clients.karakutu import archive_address_key
    async with service(tmp_path, archive_base_url='https://archive.example/api') as (
            app, archive, _):
        store = app.state.store
        store.import_articles(archive.items[:1])
        address = 'https://archive.example/api' if same_address else 'https://other.example/api'
        assert store.claim_archive_address(archive_address_key(address))
        before = store.article('ka-1')
        assert before['content'] == ''
        app.state.queue_paused = True
        app.state.queue_open.clear()

        async def unexpected_models():
            raise AssertionError('Changed archive must be refused before model readiness')

        if not same_address:
            monkeypatch.setattr(app.state.audit_engine, 'available_models', unexpected_models)
        if action == 'refresh':
            result = await app.state.poller.fill_archive_text('ka-1', before, refresh=True)
            assert (result is not None) == same_address
        else:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                         base_url='http://testserver') as client:
                if action == 'detail':
                    response = await client.get('/api/articles/ka-1')
                    assert response.status_code == 200
                    assert response.json()['content'] == (
                        'Invented prose version 1.' if same_address else '')
                else:
                    # Missing articles still take precedence over the binding refusal.
                    assert (await client.post('/api/articles/missing/audit')).status_code == 404
                    response = await client.post('/api/articles/ka-1/audit')
                    assert response.status_code == (202 if same_address else 409)
                    if not same_address:
                        assert response.json() == {'error': {'code': 'archive_changed'}}
        if same_address:
            assert archive.reads == ['1']
            assert store.article('ka-1')['content'] == 'Invented prose version 1.'
            assert len(runs(app)) == (1 if action == 'audit' else 0)
        else:
            assert store.article('ka-1') == before
            assert archive.reads == []
            assert runs(app) == []
            assert app.state.article_fill_attempts == app.state.article_fill_failures == {}


async def test_archive_binding_retries_refusals_and_shares_success(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, archive, _):
        store = app.state.store
        store.import_articles(archive.items[:1])
        claim, calls = store.claim_archive_address, []

        def claim_after_two_refusals(key):
            calls.append(key)
            return len(calls) > 2 and claim(key)

        monkeypatch.setattr(store, 'claim_archive_address', claim_after_two_refusals)
        fill = app.state.poller.fill_archive_text
        before = store.article('ka-1')
        assert await fill('ka-1', before) == before
        assert await fill('ka-1', before, refresh=True) is None
        assert await fill('ka-1', before, refresh=True) is not None
        # Polling uses the same successful claim, without touching the store again.
        assert (await app.state.poller.run_cycle())['outcome'] == 'ok'
        assert len(calls) == 3


async def test_existing_database_migrates_and_first_poll_adopts_archive(tmp_path):
    from audit.clients.karakutu import archive_address_key
    from audit.db import ArchiveIdentity
    url = f'sqlite:///{tmp_path / "audit.sqlite3"}'
    store = Store(url)
    store.import_articles([{'article_id': 99, 'url': 'https://news.example/retained',
                            'decision': 'not_preserved'}])
    stamp = datetime.now(timezone.utc) - timedelta(days=1)
    store.save_poll_position(stamp.isoformat())
    with store.engine.begin() as connection:
        db.begin_write(connection)
        ArchiveIdentity.__table__.drop(connection)
        db.set_version(connection, 10)
    store.close()
    async with service(tmp_path, archive_base_url='https://archive.example/api') as (app, _, _):
        store, poller = app.state.store, app.state.poller
        assert store.poll_status()['last_success_at'] == stamp.isoformat()
        with Session(store.engine) as session:
            assert session.get(ArchiveIdentity, 1) is None
        assert (await poller.run_cycle())['outcome'] == 'ok'
        assert store.article('ka-99') is not None
        with Session(store.engine) as session:
            assert session.get(ArticleRow, 'ka-99').archive_decision == 'not_preserved'
            identity = session.get(ArchiveIdentity, 1)
            assert identity.address_key == archive_address_key('https://archive.example/api')
            assert identity.adopted_at
        with store.engine.connect() as connection:
            assert db.get_version(connection) == 13


async def test_archive_claim_exception_uses_poll_error(tmp_path, monkeypatch, caplog):
    async with service(tmp_path) as (app, archive, _):
        def fail(_key):
            raise RuntimeError('PRIVATE invented claim failure')
        monkeypatch.setattr(app.state.store, 'claim_archive_address', fail)
        assert (await app.state.poller.run_cycle())['reason'] == 'poll_error'
        assert archive.windows == []
        assert app.state.store.poll_status()['last_success_at'] is None
        assert 'PRIVATE' not in caplog.text


async def test_weekly_decision_refresh_records_later_censorship(tmp_path, monkeypatch):
    async with service(tmp_path) as (app, archive, _):
        await decision_candidates(app, archive, count=1)
        stamp = datetime(2026, 12, 12, tzinfo=timezone.utc)
        app.state.poller.clock = lambda: stamp
        monkeypatch.setattr(db, 'now', lambda: (stamp - timedelta(days=8)).isoformat())
        app.state.store.record_decision('ka-1', {
            'id': 11, 'decision': 'not_preserved',
            'updated_at': (stamp - timedelta(days=8)).isoformat()})
        archive.items = []
        reads = []

        async def read(article_id):
            reads.append(article_id)
            return {'id': 11, 'decision': 'censored', 'updated_at': stamp.isoformat()}

        archive.audit_for_article = read
        monkeypatch.setattr(db, 'now', lambda: stamp.isoformat())
        assert (await app.state.poller.run_cycle())['outcome'] == 'ok'
        assert reads == ['1']
        with Session(app.state.store.engine) as session:
            assert session.get(ArticleRow, 'ka-1').archive_decision == 'censored'
            change = session.scalar(select(db.ArchiveDecisionChange).where(
                db.ArchiveDecisionChange.previous == 'not_preserved'))
            assert change.decision == 'censored' and change.source == 'refresh'
        await app.state.poller.run_cycle()
        assert reads == ['1']


async def test_first_import_adopts_archive_with_polling_paused(tmp_path):
    from audit.clients.karakutu import archive_address_key
    from audit.db import ArchiveIdentity
    async with service(tmp_path, archive_base_url='https://archive.example/api',
                       poll_interval_minutes=0) as (app, archive, _):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url='http://testserver') as client:
            assert (await client.post('/api/articles/import')).status_code == 200
        assert len(archive.windows) == 1
        with Session(app.state.store.engine) as session:
            assert session.get(ArchiveIdentity, 1).address_key == archive_address_key(
                'https://archive.example/api')


@pytest.mark.parametrize('empty', [False, True])
@pytest.mark.parametrize('due_retry', [False, True])
async def test_pending_removal_waits_then_queues_without_cooldown(
    tmp_path, empty, due_retry, caplog, monkeypatch,
):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        archive.items = archive.items[:1]
        original = archive.get_article
        availability = 'removal_pending'
        if due_retry:
            store = app.state.store
            store.import_articles(archive.items)
            await app.state.poller.fill_archive_text(
                'ka-1', store.article('ka-1'), refresh=True)
            archive.reads.clear()
            stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
            monkeypatch.setattr(db, 'now', lambda: stamp.isoformat())
            run = store.create_run(workflow_id=app.state.workflow['id'], category='live',
                                   origin='poll', input={}, article_ref='ka-1')
            store.fail_run(run['id'], 'audit_failed')
            stamp += timedelta(hours=2)
            monkeypatch.setattr(db, 'now', lambda: stamp.isoformat())
            before = store.article('ka-1')['retry']

        async def read(article_id):
            record = await original(article_id)
            return record.model_copy(update={'availability': availability})

        archive.get_article = read
        archive.empty = empty
        poller = app.state.poller
        with caplog.at_level('INFO'):
            cycle = await poller.run_cycle()
        assert cycle['queued'] == cycle['unreadable'] == 0
        assert poller.waiting == 1
        assert len(runs(app)) == int(due_retry)
        if due_retry:
            assert store.article('ka-1')['retry'] == before
        assert 'unreadable=0 waiting=1' in caplog.text
        assert 'waiting' not in cycle
        identity = ('ka-1', 'https://paper.example/fiction-1')
        # Without text nothing is remembered, so a person's audit reads the archive again.
        remembered = {} if empty and not due_retry else {identity: None}
        assert app.state.article_fill_attempts == remembered
        assert identity not in app.state.article_fill_failures
        availability = 'removed'
        archive.empty = False
        assert (await poller.run_cycle())['queued'] == 1
        assert poller.waiting == 0
        assert archive.reads == ['1', '1']


async def test_missing_availability_queues_normally(tmp_path):
    async with service(tmp_path, auto_audit_enabled=True,
                       auto_audit_max_per_poll=1) as (app, archive, _):
        archive.items = archive.items[:1]
        assert (await app.state.poller.run_cycle())['queued'] == 1
