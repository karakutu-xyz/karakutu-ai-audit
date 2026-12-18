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
