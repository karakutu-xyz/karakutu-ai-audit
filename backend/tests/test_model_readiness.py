"""Offline startup, readiness and discovery recovery with fabricated model lists."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import audit.api as api
from audit.config import Settings
from audit.demo_engine import DemoEngine
from audit.engine import AuditEngine
from audit.workflow.prompt_registry import DEFAULTS
from test_api import AUTH, BODY, TOKEN, finished
from test_articles import add_article
from test_model_profiles import client_for


@pytest.mark.parametrize("failure", ["error", "empty"])
async def test_pending_startup_refuses_then_recovers(tmp_path, monkeypatch, failure):
    ready = False
    probes = []

    def handler(request):
        assert request.method == "GET" and request.url.path == "/v1/models"
        probes.append(request)
        if not ready and failure == "error":
            raise httpx.ConnectError("PRIVATE provider error", request=request)
        names = ["fabricated-chat", "fabricated-other"] if ready else []
        return httpx.Response(200, json={"data": [{"id": name} for name in names]})

    monkeypatch.setattr(api, "MODEL_DISCOVERY_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(api, "MODEL_DISCOVERY_MAX_RETRY_SECONDS", 0.004)
    config = Settings(data_dir=tmp_path, model_enabled=True, api_auth_token=TOKEN,
                      model_name_source="fabricated-other", model_name_relevance="fabricated-other")
    engine = AuditEngine(config.engine_config(), client=client_for(handler))
    app = api.create_app(config, engine)
    async with app.router.lifespan_context(app):
        # Keep accepted work queued; the test never calls a chat model.
        app.state.queue_paused = True
        app.state.queue_open.clear()
        tasks = list(app.state.tasks)
        assert len(tasks) == 1
        ref = add_article(app.state.store, category="live", content="", archive_id="1")
        archive_read = AsyncMock(side_effect=AssertionError("Unexpected archive read"))
        monkeypatch.setattr(engine.archive, "enabled", True)
        monkeypatch.setattr(engine.archive, "get_article", archive_read)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver", headers=AUTH) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/api/status")).json()["model_state"] == "unavailable"
            initial = (await client.get("/api/workflow")).json()
            assert initial["definition"]["models"]["default"] == "auto"
            assert set(initial["definition"]["models"]["steps"].values()) == {
                "auto", "fabricated-other"}
            assert (await client.post("/api/articles/missing/audit")).status_code == 404
            for path in (f"/api/articles/{ref}/audit", "/api/benchmarks/runs"):
                response = await client.post(path, json=BODY)
                assert response.status_code == 503
                assert response.json() == {"error": {"code": "model_unavailable"}}
            archive_read.assert_not_awaited()
            assert app.state.store.runs()["total"] == 0
            assert app.state.store.articles()["total"] == 1

            # Recovery uses the latest API assignments and prompts, even if changed
            # while discovery is pending, and leaves the old snapshot immutable.
            assigned = await client.post("/api/models/steps", json={
                "step": "source", "model": None, "author": "Reviewer"})
            assert assigned.status_code == 200
            text = DEFAULTS["source"] + "\nFabricated additional instruction."
            version = await client.post("/api/prompts/source/versions", json={
                "text": text, "author": "Reviewer"})
            assert version.status_code == 201
            activated = await client.post("/api/prompts/source/activate", json={
                "version": version.json()["version"], "author": "Reviewer"})
            assert activated.status_code == 200

            ready = True
            await asyncio.wait_for(tasks[0], timeout=5)
            assert len(probes) >= 2
            assert not engine.model_pending
            assert (await client.get("/api/status")).json()["model_state"] == "ready"
            recovered = (await client.get("/api/workflow")).json()
            models = recovered["definition"]["models"]
            assert models["default"] == "fabricated-chat"
            assert set(models["steps"].values()) == {"fabricated-chat", "fabricated-other"}
            assert models["steps"]["source"] == "fabricated-chat"
            assert models["steps"]["relevance"] == "fabricated-other"
            assert recovered["definition"]["settings"]["model_name"] == "fabricated-chat"
            assert recovered["definition"]["prompts"]["source"] == text
            assert (await client.get("/api/workflows/" + initial["id"])).json() == initial
            accepted = await client.post("/api/benchmarks/runs", json=BODY)
            assert accepted.status_code == 202
            assert accepted.json()["run"]["workflow_id"] == recovered["id"]
            assert app.state.store.runs()["total"] == 1


async def test_pending_auto_is_unavailable_even_if_auto_is_listed(tmp_path, monkeypatch):
    config = Settings(data_dir=tmp_path, model_enabled=True)
    engine = AuditEngine(config.engine_config(), client=client_for(
        lambda request: httpx.Response(500, json={"error": "PRIVATE failure"})))
    app = api.create_app(config, engine)
    monkeypatch.setattr(api, "MODEL_DISCOVERY_RETRY_SECONDS", 300)
    async with app.router.lifespan_context(app):
        tasks = list(app.state.tasks)
        engine.available_models = AsyncMock(return_value=(["auto"], None))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver") as client:
            assert (await client.get("/api/status")).json()["model_state"] == "unavailable"
            response = await client.post("/api/benchmarks/runs", json=BODY)
            assert response.status_code == 503
            assert app.state.store.runs()["total"] == 0
        engine.available_models.assert_not_awaited()
    assert tasks and all(task.cancelled() for task in tasks)


async def test_discovery_retry_doubles_delay_and_caps_it(tmp_path, monkeypatch):
    delays = []

    async def sleep(delay):
        delays.append(delay)
        await asyncio.sleep(0)

    # Replace only the API module's asyncio reference so other tasks keep real sleep.
    monkeypatch.setattr(api, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))

    def handler(request):
        return httpx.Response(200, json={"data": (
            [{"id": "fabricated-chat"}] if len(delays) == 7 else [])})

    config = Settings(data_dir=tmp_path, model_enabled=True)
    engine = AuditEngine(config.engine_config(), client=client_for(handler))
    app = api.create_app(config, engine)
    app.state.run_recovery_sleep = asyncio.sleep
    async with app.router.lifespan_context(app):
        task, = app.state.tasks
        await asyncio.wait_for(task, timeout=5)
        assert delays == [10, 20, 40, 80, 160, 300, 300]
        assert not engine.model_pending


async def test_discovery_retry_survives_a_failed_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "MODEL_DISCOVERY_RETRY_SECONDS", 0.001)
    ready = False

    def handler(request):
        return httpx.Response(200, json={"data": (
            [{"id": "fabricated-chat"}] if ready else [])})

    config = Settings(data_dir=tmp_path, model_enabled=True)
    engine = AuditEngine(config.engine_config(), client=client_for(handler))
    app = api.create_app(config, engine)
    async with app.router.lifespan_context(app):
        task, = app.state.tasks
        real_discover = engine.discover
        attempts = []

        async def flaky_discover():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("PRIVATE fabricated failure")
            return await real_discover()

        monkeypatch.setattr(engine, "discover", flaky_discover)
        ready = True
        await asyncio.wait_for(task, timeout=5)
        assert len(attempts) >= 2
        assert not engine.model_pending
        assert app.state.workflow["definition"]["models"]["default"] == "fabricated-chat"


@pytest.mark.parametrize("available,error", [([], "models_unavailable"),
                                           ([], None), (["fabricated-other"], None)])
async def test_resolved_model_still_requires_current_availability(tmp_path, available, error):
    config = Settings(data_dir=tmp_path, model_enabled=True, model_name="fabricated-chat")
    engine = AuditEngine(config.engine_config(), client=client_for(
        lambda request: pytest.fail("Explicit model startup must not probe")))
    engine.available_models = AsyncMock(return_value=(available, error))
    app = api.create_app(config, engine)
    async with app.router.lifespan_context(app):
        assert not engine.model_pending and not app.state.tasks
        ref = add_article(app.state.store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver") as client:
            assert (await client.get("/api/status")).json()["model_state"] == "unavailable"
            for path in (f"/api/articles/{ref}/audit", "/api/benchmarks/runs"):
                assert (await client.post(path, json=BODY)).status_code == 503
            assert app.state.store.runs()["total"] == 0
        assert engine.available_models.await_count == 3


def test_disabled_model_still_accepts_synthetic_benchmark(tmp_path):
    from fastapi.testclient import TestClient

    config = Settings(data_dir=tmp_path)
    engine = AuditEngine(config.engine_config(), client=client_for(
        lambda request: pytest.fail("Disabled model must stay offline")))
    with TestClient(api.create_app(config, engine)) as client:
        assert client.get("/api/status").json()["model_state"] == "disabled"
        assert not engine.model_pending and not client.app.state.tasks
        response = client.post("/api/benchmarks/runs", json=BODY)
        assert response.status_code == 202
        result = finished(client, response.json()["run"]["id"])
        assert result["synthetic"] and result["output"]["verdict"] == "AUDIT_FAILED"
        assert "disabled" in result["output"]["findings"].lower()


async def test_test_mode_readiness_remains_offline(tmp_path, monkeypatch):
    engine = DemoEngine(step_delay=0)
    engine.available_models = AsyncMock(side_effect=AssertionError("Test mode must stay offline"))
    monkeypatch.setattr(api, "seed_demo_data", lambda database_url: False)
    app = api.create_app(Settings(mode="test", data_dir=tmp_path), engine)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver") as client:
            assert (await client.get("/api/status")).json()["model_state"] == "disabled"
            assert (await client.post("/api/benchmarks/runs", json=BODY)).status_code == 202
        engine.available_models.assert_not_awaited()


async def test_snapshot_save_failure_keeps_model_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "MODEL_DISCOVERY_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(api, "MODEL_DISCOVERY_MAX_RETRY_SECONDS", 0.001)
    ready = False

    def handler(request):
        return httpx.Response(200, json={"data": (
            [{"id": "fabricated-chat"}] if ready else [])})

    config = Settings(data_dir=tmp_path, model_enabled=True, api_auth_token=TOKEN)
    engine = AuditEngine(config.engine_config(), client=client_for(handler))
    app = api.create_app(config, engine)
    async with app.router.lifespan_context(app):
        app.state.queue_paused = True
        app.state.queue_open.clear()
        task, = app.state.tasks
        store = app.state.store
        real_save = store.save_workflow
        failures = []
        allow_save = asyncio.Event()

        def save(snapshot):
            if not allow_save.is_set():
                failures.append(snapshot["definition"]["models"]["default"])
                raise RuntimeError("PRIVATE fabricated write failure")
            return real_save(snapshot)

        monkeypatch.setattr(store, "save_workflow", save)
        ready = True
        for _ in range(500):
            if failures:
                break
            await asyncio.sleep(0.002)
        assert failures and failures[0] == "fabricated-chat"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver", headers=AUTH) as client:
            assert engine.model_pending
            assert app.state.model_defaults["default"] == "auto"
            assert (await client.get("/api/status")).json()["model_state"] == "unavailable"
            refused = await client.post("/api/benchmarks/runs", json=BODY)
            assert refused.status_code == 503
            allow_save.set()
            await asyncio.wait_for(task, timeout=5)
            assert app.state.workflow["definition"]["models"]["default"] == "fabricated-chat"
            assert (await client.get("/api/status")).json()["model_state"] == "ready"
            assert (await client.post("/api/benchmarks/runs", json=BODY)).status_code == 202
        assert store.runs()["total"] == 1


@pytest.mark.parametrize("route", ["benchmark", "article"])
async def test_model_change_during_check_or_read_is_checked(tmp_path, monkeypatch, route):
    probes = []

    def handler(request):
        probes.append(1)
        if route == "benchmark" and len(probes) == 2:
            # An operator assigns an unlisted model while the first readiness probe runs.
            app.state.model_assignments = {**app.state.model_assignments,
                                           "source": "fabricated-missing"}
        return httpx.Response(200, json={"data": [{"id": "fabricated-chat"}]})

    config = Settings(data_dir=tmp_path, model_enabled=True, api_auth_token=TOKEN)
    engine = AuditEngine(config.engine_config(), client=client_for(handler))
    app = api.create_app(config, engine)
    async with app.router.lifespan_context(app):
        assert not engine.model_pending
        app.state.queue_paused = True
        app.state.queue_open.clear()
        ref = add_article(app.state.store, category="live", content="", archive_id="1",
                          ref="ka-1")
        reads = []

        async def read_and_reassign(_archive_id):
            reads.append(1)
            app.state.model_assignments = {**app.state.model_assignments,
                                           "source": "fabricated-missing"}
            return None

        monkeypatch.setattr(engine.archive, "enabled", True)
        monkeypatch.setattr(engine.archive, "get_article", read_and_reassign)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver", headers=AUTH) as client:
            path = ("/api/benchmarks/runs" if route == "benchmark"
                    else f"/api/articles/{ref}/audit")
            response = await client.post(path, json=BODY)
        assert response.status_code == 503
        assert response.json() == {"error": {"code": "model_unavailable"}}
        assert app.state.store.runs()["total"] == 0
        assert len(reads) == (route == "article")
        # Startup discovery, the first check, and for articles the re-check after the read.
        assert len(probes) == (3 if route == "article" else 2)


@pytest.mark.parametrize("operator_cancel", [False, True])
async def test_poll_waits_for_current_models_without_starting(
        tmp_path, monkeypatch, operator_cancel):
    from unittest.mock import Mock
    from test_api import ModelEngine

    engine = ModelEngine()
    app = api.create_app(Settings(data_dir=tmp_path, model_enabled=True), engine)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def sleep(seconds):
        assert seconds == api.POLL_MODEL_RETRY_SECONDS == 60
        waiting.set()
        await release.wait()

    async with app.router.lifespan_context(app):
        app.state.model_wait_sleep = sleep
        store = app.state.store
        start = Mock(wraps=store.start_run)
        monkeypatch.setattr(store, "start_run", start)
        ref = add_article(store, category="live")
        run_id = app.state.poller.submit(None, "live", "poll", article_ref=ref)["run"]["id"]
        engine.models_error = "models_unavailable"
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert store.run(run_id)["status"] == "queued"
        start.assert_not_called()
        assert app.state.poller.consecutive_run_failures == 0
        assert not app.state.semaphore.locked()
        if operator_cancel:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                         base_url="http://testserver") as client:
                response = await client.post(f"/api/runs/{run_id}/cancel")
            assert response.status_code == 200
            assert store.run(run_id)["status"] == "cancelled"
            assert app.state.poller.consecutive_run_failures == 0
        else:
            engine.models_error = None
            release.set()
            await asyncio.wait_for(app.state.run_tasks[run_id], timeout=5)
            assert store.run(run_id)["status"] == "succeeded"
            assert start.call_count == 1
            assert len(engine.received_models) == 1


@pytest.mark.parametrize("failure", ["verdict", "exception"])
@pytest.mark.parametrize("recover", [False, True])
async def test_poll_outage_requeues_partial_run_with_bounded_retries(
        tmp_path, failure, recover):
    from test_api import ModelEngine

    class OutageEngine(ModelEngine):
        async def run(self, *args, **kwargs):
            result = await super().run(*args, **kwargs)
            if not recover or len(self.received_models) == 1:
                self.models_error = "models_unavailable"
                if failure == "exception":
                    raise RuntimeError("PRIVATE fabricated model failure")
                result["response"]["verdict"] = "AUDIT_FAILED"
            return result

    engine = OutageEngine()
    app = api.create_app(Settings(data_dir=tmp_path, model_enabled=True), engine)
    delays = []

    async with app.router.lifespan_context(app):
        store = app.state.store
        ref = add_article(store, category="live")
        run_id = app.state.poller.submit(None, "live", "poll", article_ref=ref)["run"]["id"]
        original = store.run(run_id)

        async def sleep(seconds):
            delays.append(seconds)
            run = store.run(run_id)
            assert run["status"] == "queued" and run["steps"] == []
            assert run["model"] == {} and run["error"] is None
            assert run["finished_at"] is None and run["output"] is None
            assert run["verdict"] is None
            assert run["input"] == original["input"]
            assert run["workflow_id"] == original["workflow_id"]
            assert app.state.poller.consecutive_run_failures == 0
            assert not app.state.semaphore.locked()
            engine.models_error = None
            await asyncio.sleep(0)

        app.state.model_wait_sleep = sleep
        await asyncio.wait_for(app.state.run_tasks[run_id], timeout=5)
        run = store.run(run_id)
        assert delays == [60] * (1 if recover else 3)
        assert len(engine.received_models) == (2 if recover else 4)
        assert run["status"] == ("succeeded" if recover else "failed")
        assert app.state.poller.consecutive_run_failures == (0 if recover else 1)
        assert store.runs()["total"] == 1


async def test_waiting_poll_is_withdrawn_after_model_assignment(
        tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from test_api import ModelEngine

    engine = ModelEngine()
    app = api.create_app(Settings(
        data_dir=tmp_path, model_enabled=True, api_auth_token=TOKEN), engine)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def sleep(_seconds):
        waiting.set()
        await release.wait()
        release.clear()

    async with app.router.lifespan_context(app):
        app.state.model_wait_sleep = sleep
        store = app.state.store
        start = Mock(wraps=store.start_run)
        outcome = AsyncMock()
        monkeypatch.setattr(store, "start_run", start)
        monkeypatch.setattr(app.state.poller, "record_run_outcome", outcome)
        ref = add_article(store, category="live", archive_id="1", ref="ka-1")
        run_id = app.state.poller.submit(
            None, "live", "poll", article_ref=ref)["run"]["id"]
        engine.models_error = "models_unavailable"
        await asyncio.wait_for(waiting.wait(), timeout=5)
        workflow_id = store.run(run_id)["workflow_id"]
        engine.models_error = None
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://testserver", headers=AUTH) as client:
            response = await client.post("/api/models/steps", json={
                "step": "source", "model": "fabricated-screen",
                "author": "Invented reviewer"})
        assert response.status_code == 200
        assert app.state.workflow["id"] != workflow_id
        # The captured model is available, but the current model must be ready.
        original = engine.available_models

        async def missing_current():
            return ["fabricated"], None

        engine.available_models = missing_current
        waiting.clear()
        release.set()
        await asyncio.wait_for(waiting.wait(), timeout=5)
        release.clear()
        assert store.run(run_id)["status"] == "queued"
        engine.available_models = original
        task = app.state.run_tasks[run_id]
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert task.exception() is None
        assert store.run(run_id) is None
        assert ref in store.automatic_candidates()[1]
        assert engine.received_models == []
        start.assert_not_called()
        outcome.assert_not_awaited()


async def test_poll_outage_is_judged_by_the_captured_models(tmp_path, monkeypatch):
    """A failure while the run's own model is gone is an outage, even when the
    operator has already moved every step to an available model."""
    from test_api import ModelEngine

    started, release = asyncio.Event(), asyncio.Event()

    class SwapEngine(ModelEngine):
        available = ["fabricated", "fabricated-screen"]

        async def available_models(self):
            return list(self.available), None

        async def run(self, *args, **kwargs):
            result = await super().run(*args, **kwargs)
            started.set()
            await release.wait()
            result["response"]["verdict"] = "AUDIT_FAILED"
            return result

    engine = SwapEngine()
    app = api.create_app(Settings(
        data_dir=tmp_path, model_enabled=True, api_auth_token=TOKEN), engine)
    async with app.router.lifespan_context(app):
        app.state.model_wait_sleep = AsyncMock()
        store = app.state.store
        outcome = AsyncMock()
        monkeypatch.setattr(app.state.poller, "record_run_outcome", outcome)
        ref = add_article(store, category="live", archive_id="1", ref="ka-1")
        run_id = app.state.poller.submit(
            None, "live", "poll", article_ref=ref)["run"]["id"]
        task = app.state.run_tasks[run_id]
        await asyncio.wait_for(started.wait(), timeout=5)
        captured = store.workflow(store.run(run_id)["workflow_id"])
        steps = captured["definition"]["models"]["steps"]
        assert set(steps.values()) == {"fabricated"}
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app),
                base_url="http://testserver", headers=AUTH) as client:
            for step in steps:
                response = await client.post("/api/models/steps", json={
                    "step": step, "model": "fabricated-screen",
                    "author": "Invented reviewer"})
                assert response.status_code == 200
        engine.available = ["fabricated-screen"]
        release.set()
        await asyncio.wait_for(task, timeout=5)
        # Re-queued as an outage, then withdrawn because its workflow is stale.
        assert store.run(run_id) is None
        assert ref in store.automatic_candidates()[1]
        outcome.assert_not_awaited()


async def test_poll_readiness_probe_does_not_hold_a_slot(tmp_path):
    from test_api import ModelEngine

    probing, answer = asyncio.Event(), asyncio.Event()

    class SlowEngine(ModelEngine):
        slow = False

        async def available_models(self):
            if self.slow:
                probing.set()
                await answer.wait()
            return await super().available_models()

    engine = SlowEngine()
    app = api.create_app(Settings(
        data_dir=tmp_path, model_enabled=True, max_concurrent_runs=1), engine)
    async with app.router.lifespan_context(app):
        store = app.state.store
        ref = add_article(store, category="live")
        engine.slow = True
        run_id = app.state.poller.submit(
            None, "live", "poll", article_ref=ref)["run"]["id"]
        task = app.state.run_tasks[run_id]
        await asyncio.wait_for(probing.wait(), timeout=5)
        assert not app.state.semaphore.locked()
        assert store.run(run_id)["status"] == "queued"
        engine.slow = False
        answer.set()
        await asyncio.wait_for(task, timeout=5)
        assert store.run(run_id)["status"] == "succeeded"


async def test_poll_probes_again_after_a_long_wait_for_a_slot(
        tmp_path, monkeypatch):
    from unittest.mock import Mock
    from test_api import ModelEngine

    class CountingEngine(ModelEngine):
        probes = 0

        async def available_models(self):
            self.probes += 1
            return await super().available_models()

    engine = CountingEngine()
    app = api.create_app(Settings(
        data_dir=tmp_path, model_enabled=True, max_concurrent_runs=1), engine)
    now = [0.0]
    waiting, release = asyncio.Event(), asyncio.Event()

    async def sleep(_seconds):
        waiting.set()
        await release.wait()

    async with app.router.lifespan_context(app):
        app.state.model_ready_clock = lambda: now[0]
        app.state.model_wait_sleep = sleep
        store = app.state.store
        start = Mock(wraps=store.start_run)
        monkeypatch.setattr(store, "start_run", start)
        ref = add_article(store, category="live")
        await app.state.semaphore.acquire()  # Another audit holds the only slot.
        before = engine.probes
        run_id = app.state.poller.submit(
            None, "live", "poll", article_ref=ref)["run"]["id"]
        task = app.state.run_tasks[run_id]
        for _ in range(50):
            if engine.probes > before:
                break
            await asyncio.sleep(0)
        for _ in range(10):
            await asyncio.sleep(0)
        # The model goes down while the run waits for the slot.
        engine.models_error = "models_unavailable"
        now[0] += api.POLL_READY_MAX_AGE_SECONDS + 1
        app.state.semaphore.release()
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert store.run(run_id)["status"] == "queued"
        start.assert_not_called()
        assert not app.state.semaphore.locked()
        engine.models_error = None
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert store.run(run_id)["status"] == "succeeded"
        assert start.call_count == 1
