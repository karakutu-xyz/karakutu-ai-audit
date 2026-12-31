"""Automatic runs left without a task by a database outage; all articles are invented."""
import asyncio
import json
import os
import types

import httpx
import pytest
from sqlalchemy import create_engine, event, exc, select
from sqlalchemy.exc import OperationalError

import audit.api as api
from audit.api import create_app
from audit.config import database_backend
from audit.db import Run, Store, storage_unavailable
from test_api import FakeEngine, ModelEngine, settings
from test_db import workflow
from test_retries import article


def outage_error():
    return OperationalError("PRIVATE statement", {}, Exception("fabricated outage"))


class Outage:
    """Every statement on the store fails while `down` is set, on either database."""

    def __init__(self, store):
        self.down = False
        event.listen(store.engine, "before_cursor_execute", self.refuse)

    def refuse(self, *_args):
        if self.down:
            raise outage_error()


@pytest.fixture
def service(tmp_path, database_url):
    """Recovery runs only when a test calls it."""
    def build(engine, **kwargs):
        app = create_app(settings(tmp_path, database_url=database_url, **kwargs), engine)
        app.state.run_recovery_sleep = lambda _seconds: asyncio.Event().wait()
        return app
    return build


def submit(app, number):
    article(app.state.store, number)
    return app.state.poller.submit(
        None, "live", "poll", article_ref=f"ka-{number}")["run"]["id"]


async def drain(app):
    """Let every run task end, whether or not its last write worked."""
    async with asyncio.timeout(5):
        while app.state.run_tasks:
            await asyncio.gather(*app.state.run_tasks.values(), return_exceptions=True)
            await asyncio.sleep(0)


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def statuses(app, ids):
    return [app.state.store.run(run_id)["status"] for run_id in ids]


async def test_outage_strands_nothing_and_costs_no_attempt(service):
    engine = FakeEngine(wait=True)
    app = service(engine)
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        outage = Outage(store)
        # Two real failures: an outage must neither add to the streak nor clear it.
        for ref in ("ka-8", "ka-9"):
            await poller.record_run_outcome(failed=True, article_ref=ref)
        ids = [submit(app, number) for number in (1, 2, 3)]
        await until(lambda: engine.active == 1)
        assert statuses(app, ids) == ["running", "queued", "queued"]
        outage.down = True
        engine.release.set()
        await drain(app)
        # Still down: recovery itself must neither fail nor start anything.
        await app.state.recover_poll_runs()
        assert not app.state.run_tasks
        outage.down = False
        assert statuses(app, ids) == ["running", "queued", "queued"]
        assert poller.consecutive_run_failures == 2
        assert poller.failure_article_refs == {"ka-8", "ka-9"}

        await app.state.recover_poll_runs()
        # No task has run yet: the lost attempt's saved step is gone before the restart.
        assert store.run(ids[0])["steps"] == []
        assert set(app.state.run_tasks) == set(ids)
        await drain(app)
        assert statuses(app, ids) == ["succeeded"] * 3
        assert engine.peak == 1 and len(engine.received_models) == 4
        assert store.active_poll_runs() == 0 and store.runs()["total"] == 3
        assert poller.consecutive_run_failures == 0


@pytest.mark.parametrize("method", ["start_run", "append_step", "complete_run"])
async def test_one_failed_write_is_not_a_failed_audit(service, monkeypatch, method):
    """The database is back before the task ends, so it could record a failure."""
    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        store = app.state.store
        real, failures = getattr(store, method), []

        def once(*args, **kwargs):
            if not failures:
                failures.append(1)
                raise outage_error()
            return real(*args, **kwargs)

        monkeypatch.setattr(store, method, once)
        run_id = submit(app, 1)
        await drain(app)
        assert failures and statuses(app, [run_id])[0] in {"queued", "running"}
        assert app.state.poller.consecutive_run_failures == 0
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, [run_id]) == ["succeeded"]
        assert store.runs()["total"] == 1


@pytest.mark.parametrize("route", ["engine_raises", "engine_hides_a_failed_step"])
async def test_outage_seen_only_inside_the_engine_is_not_a_failed_audit(
        service, monkeypatch, route):
    """The engine has its own database calls, and a graph may hide a callback's error."""
    class Engine(FakeEngine):
        async def run(self, request, on_step=None, **kwargs):
            if self.received_models:
                return await super().run(request, on_step=on_step, **kwargs)
            self.received_models.append(None)
            if route == "engine_raises":
                raise outage_error()
            try:
                await on_step({"name": "classification"})
            except OperationalError:
                return {"response": {"verdict": "AUDIT_FAILED"}}
            pytest.fail("The step write did not fail")

    app = service(Engine())
    async with app.router.lifespan_context(app):
        store = app.state.store
        if route == "engine_hides_a_failed_step":
            real, failures = store.append_step, []

            def once(*args):
                if not failures:
                    failures.append(1)
                    raise outage_error()
                return real(*args)

            monkeypatch.setattr(store, "append_step", once)
        run_id = submit(app, 1)
        await drain(app)
        assert statuses(app, [run_id]) == ["running"]
        assert app.state.poller.consecutive_run_failures == 0
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, [run_id]) == ["succeeded"]


async def test_a_waiting_run_is_restarted_without_a_growing_wait(service, monkeypatch):
    """Only a restart of a run that had started makes the next one wait."""
    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        store = app.state.store
        real, failures = store.complete_run, []

        def once(*args):
            if not failures:
                failures.append(1)
                raise outage_error()
            return real(*args)

        monkeypatch.setattr(store, "complete_run", once)
        app.state.queue_open.clear()
        run_id = submit(app, 1)
        for _ in range(5):
            app.state.run_tasks[run_id].cancel()
            await drain(app)
            assert statuses(app, [run_id]) == ["queued"]
            await app.state.recover_poll_runs()
        app.state.queue_open.set()
        await drain(app)
        assert statuses(app, [run_id]) == ["running"]
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, [run_id]) == ["succeeded"]


def test_only_an_unusable_database_counts_as_an_outage():
    def server(sqlstate, kind=exc.OperationalError, **kwargs):
        error = Exception("fabricated")
        error.sqlstate = sqlstate
        return kind("PRIVATE statement", {}, error, **kwargs)

    database = create_engine("sqlite://")
    with pytest.raises(exc.OperationalError) as unknown_column, database.connect() as connection:
        connection.exec_driver_sql("SELECT invented")
    database.dispose()
    args = ("PRIVATE statement", {}, Exception("fabricated"))
    assert all(map(storage_unavailable, [
        exc.OperationalError(*args), exc.InterfaceError(*args), exc.TimeoutError(),
        server("25006", exc.InternalError), server("08006"), server("40P01"),
        server("53100"), server("55P03"), server("57P01"), server("58030"),
        exc.ProgrammingError(*args, connection_invalidated=True)]))
    assert not any(map(storage_unavailable, [
        exc.DataError(*args), exc.IntegrityError(*args), exc.ProgrammingError(*args),
        exc.InternalError(*args), unknown_column.value,
        server("54001"), server("2F005"), server("28P01", exc.ProgrammingError),
        server("08P01"), server("40002", exc.IntegrityError),
        server("08P01", connection_invalidated=True),
        server("40002", exc.IntegrityError, connection_invalidated=True),
        ValueError("fabricated"), TimeoutError()]))


async def test_recovery_never_starts_a_second_task(service):
    engine = FakeEngine(wait=True)
    app = service(engine)
    async with app.router.lifespan_context(app):
        ids = [submit(app, number) for number in (1, 2)]
        await until(lambda: engine.active == 1)
        tasks = dict(app.state.run_tasks)
        await asyncio.gather(*(app.state.recover_poll_runs() for _ in range(3)))
        assert app.state.run_tasks == tasks
        assert statuses(app, ids) == ["running", "queued"]
        engine.release.set()
        await drain(app)
        assert len(engine.received_models) == 2 and engine.peak == 1

        # Overlapping recoveries of one lost row still start it only once.
        lost = submit(app, 3)
        app.state.run_tasks[lost].cancel()
        await drain(app)
        assert statuses(app, [lost]) == ["queued"]
        await asyncio.gather(*(app.state.recover_poll_runs() for _ in range(3)))
        await drain(app)
        assert statuses(app, [lost]) == ["succeeded"]
        assert len(engine.received_models) == 3


async def test_row_saved_by_a_submission_that_failed_is_picked_up(service, monkeypatch):
    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        store = app.state.store
        real = store.run

        def unreadable(_run_id):
            raise outage_error()

        monkeypatch.setattr(store, "run", unreadable)
        with pytest.raises(OperationalError):
            submit(app, 1)
        monkeypatch.setattr(store, "run", real)
        assert store.active_poll_runs() == 1 and not app.state.run_tasks
        await app.state.recover_poll_runs()
        await drain(app)
        assert store.active_poll_runs() == 0
        assert store.runs()["items"][0]["status"] == "succeeded"


async def test_repeated_outages_wait_longer_and_never_fail_the_audit(service, monkeypatch):
    engine = FakeEngine()
    app = service(engine)
    clock = [0]
    app.state.run_recovery_clock = lambda: clock[0]
    async with app.router.lifespan_context(app):
        store = app.state.store
        real = store.complete_run

        def refuse(*_args):
            raise outage_error()

        monkeypatch.setattr(store, "complete_run", refuse)
        run_id = submit(app, 1)
        await drain(app)
        await app.state.recover_poll_runs()  # The first restart is immediate.
        await drain(app)
        for runs, wait in enumerate([120, 240, 480, 960, 1920, 3600, 3600], start=2):
            clock[0] += wait - 1
            await app.state.recover_poll_runs()
            assert not app.state.run_tasks and len(engine.received_models) == runs
            clock[0] += 1
            await app.state.recover_poll_runs()
            await drain(app)
            assert len(engine.received_models) == runs + 1
        assert statuses(app, [run_id]) == ["running"]
        assert app.state.poller.consecutive_run_failures == 0
        monkeypatch.setattr(store, "complete_run", real)
        clock[0] += 3600
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, [run_id]) == ["succeeded"]
        await app.state.recover_poll_runs()
        assert not app.state.poll_restarts


async def test_recovery_keeps_the_limit_on_model_outage_retries(service, monkeypatch):
    class Outages(ModelEngine):
        async def run(self, *args, **kwargs):
            result = await super().run(*args, **kwargs)
            self.models_error = "models_unavailable"
            return {**result, "response": {"verdict": "AUDIT_FAILED"}}

    engine, delays = Outages(), []
    app = service(engine, model_enabled=True)

    async def models_return(seconds):
        delays.append(seconds)
        engine.models_error = None

    app.state.model_wait_sleep = models_return
    async with app.router.lifespan_context(app):
        store = app.state.store
        real, failures = store.complete_run, []

        def once(*args):
            if not failures:
                failures.append(1)
                raise outage_error()
            return real(*args)

        monkeypatch.setattr(store, "complete_run", once)
        run_id = submit(app, 1)
        await drain(app)
        assert len(delays) == 3 and statuses(app, [run_id]) == ["running"]
        engine.models_error = None
        await app.state.recover_poll_runs()
        await drain(app)
        assert len(delays) == 3 and len(engine.received_models) == 5
        assert statuses(app, [run_id]) == ["failed"]
        assert app.state.poller.consecutive_run_failures == 1


async def test_shutdown_keeps_a_lost_run_for_the_next_start(
        tmp_path, database_url, service, monkeypatch):
    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        store = app.state.store

        def refuse(*_args):
            raise outage_error()

        monkeypatch.setattr(store, "complete_run", refuse)
        ids = [submit(app, number) for number in (1, 2)]
        await drain(app)
        assert statuses(app, ids) == ["running"] * 2
        real, failures = store.requeue_run, []

        def once(run_id):
            if not failures:
                failures.append(1)
                raise outage_error()
            return real(run_id)

        # One failed write at shutdown costs neither run its attempt.
        monkeypatch.setattr(store, "requeue_run", once)
    assert failures
    restarted = create_app(settings(tmp_path, database_url=database_url), FakeEngine())
    async with restarted.router.lifespan_context(restarted):
        await drain(restarted)
        assert statuses(restarted, ids) == ["succeeded"] * 2


async def test_scan_that_is_out_of_date_restarts_nothing(service, monkeypatch):
    """The row can start and be lost again while its list is still being read."""
    engine = FakeEngine()
    app = service(engine)
    async with app.router.lifespan_context(app):
        store = app.state.store
        real = store.complete_run

        def refuse(*_args):
            raise outage_error()

        monkeypatch.setattr(store, "complete_run", refuse)
        run_id = submit(app, 1)
        await drain(app)
        monkeypatch.setattr(store, "unfinished_poll_runs", lambda: [(run_id, "queued")])
        await app.state.recover_poll_runs()
        assert not app.state.run_tasks and statuses(app, [run_id]) == ["running"]
        monkeypatch.setattr(store, "unfinished_poll_runs", lambda: [(run_id, "running")])
        monkeypatch.setattr(store, "complete_run", real)
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, [run_id]) == ["succeeded"]


async def test_scan_during_a_stop_request_starts_nothing(service, monkeypatch):
    """The stopped task is gone before the stop request has saved its result."""
    engine = FakeEngine(wait=True)
    app = service(engine)
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        await poller.record_run_outcome(failed=True, article_ref="ka-9")
        run_id = submit(app, 1)
        await until(lambda: engine.active == 1)
        real, failures, listed = store.cancel_run, [], []

        def once(key):
            if not failures:
                failures.append(1)
                raise outage_error()
            return real(key)

        @types.coroutine
        def held(function):
            rows = function()
            yield
            return rows

        def finish_scan(_task):
            listed.append((run_id in app.state.run_tasks, statuses(app, [run_id])))
            with pytest.raises(StopIteration):
                scan.send(None)

        monkeypatch.setattr(store, "cancel_run", once)
        monkeypatch.setattr(api, "store_in_thread", held)
        scan = app.state.recover_poll_runs()
        scan.send(None)
        app.state.run_tasks[run_id].add_done_callback(finish_scan)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url="http://testserver") as http:
            reply = await http.post(f"/api/runs/{run_id}/cancel")
        assert reply.status_code == 200
        assert failures and listed == [(False, ["running"])]
        await asyncio.sleep(0.05)
        assert not app.state.run_tasks and engine.active == 0
        assert len(engine.received_models) == 1
        assert statuses(app, [run_id]) == ["cancelled"]
        assert poller.consecutive_run_failures == 1


@pytest.mark.parametrize("snapshot", [
    {"id": "wf_test"}, ["fabricated"], "fabricated", {"definition": ["fabricated"]},
    json.JSONDecodeError("fabricated", "", 0)])
async def test_lost_run_without_a_usable_workflow_is_closed(service, monkeypatch, snapshot):
    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        lost, other = submit(app, 1), submit(app, 2)
        for run_id in (lost, other):
            app.state.run_tasks[run_id].cancel()
        await drain(app)
        store = app.state.store
        real, damaged = store.workflow, [snapshot]

        def read(key):
            found = damaged.pop() if damaged else real(key)
            if isinstance(found, Exception):  # The saved text is no JSON at all.
                raise found
            return found

        monkeypatch.setattr(store, "workflow", read)
        poller = app.state.poller
        await poller.record_run_outcome(failed=True, article_ref="ka-9")
        await app.state.recover_poll_runs()
        # Before the other run succeeds, which would reset the streak.
        assert store.run(lost)["error"]["code"] == "interrupted"
        assert poller.consecutive_run_failures == 1 and set(app.state.run_tasks) == {other}
        await drain(app)
        assert statuses(app, [lost, other]) == ["failed", "succeeded"]


@pytest.mark.parametrize("damage", [
    "'\"fabricated\"'",  # Valid JSON of the wrong shape: the only one PostgreSQL accepts.
    "'{'",
    "CAST(X'22FF22' AS TEXT)",  # No UTF-8: the driver itself refuses to read it.
    "replace(hex(zeroblob(50000)), '0', '[')",  # Too deeply nested to decode.
], ids=["shape", "json", "utf8", "nested"])
@pytest.mark.parametrize("route", ["recovery", "startup"])
async def test_lost_run_with_unreadable_input_is_closed(
        tmp_path, database_url, service, route, damage):
    def saved(store):
        with store.engine.connect() as connection:
            return [connection.execute(select(Run.status, Run.error)
                                       .where(Run.id == run_id)).one()
                    for run_id in (lost, healthy)]

    app = service(FakeEngine())
    async with app.router.lifespan_context(app):
        store = app.state.store
        if "fabricated" not in damage and store.engine.dialect.name != "sqlite":
            pytest.skip("PostgreSQL refuses to save this text")
        lost, healthy = submit(app, 1), submit(app, 2)
        for run_id in (lost, healthy):
            app.state.run_tasks[run_id].cancel()
        await drain(app)
        with store.engine.begin() as connection:
            connection.exec_driver_sql(
                f"UPDATE runs SET input = {damage} WHERE id = '{lost}'")
        if route == "recovery":
            await app.state.recover_poll_runs()
            # The damaged row comes first and must not hold back the next one.
            assert set(app.state.run_tasks) == {healthy}
            await drain(app)
            assert [row.status for row in saved(store)] == ["failed", "succeeded"]
    restarted = create_app(settings(tmp_path, database_url=database_url), FakeEngine())
    async with restarted.router.lifespan_context(restarted):
        await drain(restarted)
        damaged, other = saved(restarted.state.store)
        assert damaged.status == "failed" and damaged.error["code"] == "interrupted"
        assert other.status == "succeeded"


async def test_failed_startup_does_not_hide_a_crash(
        tmp_path, database_url, service, monkeypatch):
    """A crash still uses its attempt, also when the next start stops half-way."""
    store = Store(database_url)
    workflow(store)
    article(store, 1)
    run_id = store.create_run(workflow_id="wf_test", category="live", origin="poll",
                              input={}, article_ref="ka-1")["id"]
    store.start_run(run_id)
    app = service(FakeEngine())
    with monkeypatch.context() as patch:
        def refuse(*_args):
            raise RuntimeError("fabricated startup failure")
        patch.setattr(Store, "sync_prompt_defaults", refuse)
        with pytest.raises(RuntimeError):
            async with app.router.lifespan_context(app):
                pass
    assert store.run(run_id)["status"] == "running"
    store.close()


async def test_only_unfinished_automatic_runs_are_restarted(service):
    engine = FakeEngine(wait=True)
    app = service(engine)
    async with app.router.lifespan_context(app):
        store, outage = app.state.store, Outage(app.state.store)
        article(store, 1)
        manual = app.state.poller.submit(None, "live", "article", article_ref="ka-1")["run"]["id"]
        stopped = submit(app, 2)
        await until(lambda: engine.active == 1)
        app.state.operator_cancels.add(stopped)
        app.state.run_tasks[stopped].cancel()
        await until(lambda: stopped not in app.state.run_tasks)
        store.cancel_run(stopped)
        outage.down = True
        engine.release.set()
        await drain(app)
        outage.down = False
        await app.state.recover_poll_runs()
        assert not app.state.run_tasks
        # A manual audit is never repeated by the service; a person decides.
        assert statuses(app, [manual, stopped]) == ["running", "cancelled"]


async def test_recovery_loop_survives_an_outage_and_ends_at_shutdown(tmp_path, database_url):
    app = create_app(settings(tmp_path, database_url=database_url), FakeEngine())
    ticks: asyncio.Queue = asyncio.Queue()

    async def sleep(seconds):
        assert seconds == api.RUN_RECOVERY_SECONDS == 60
        await ticks.get()

    app.state.run_recovery_sleep = sleep
    async with app.router.lifespan_context(app):
        store, outage = app.state.store, Outage(app.state.store)
        run_id = submit(app, 1)
        app.state.run_tasks[run_id].cancel()
        await drain(app)
        outage.down = True
        ticks.put_nowait(1)
        await until(ticks.empty)
        await asyncio.sleep(0.05)
        outage.down = False
        assert statuses(app, [run_id]) == ["queued"]
        ticks.put_nowait(1)
        await until(lambda: store.active_poll_runs() == 0)
        assert statuses(app, [run_id]) == ["succeeded"]
        loop_task = app.state.recovery_task
        assert not loop_task.done()
    assert loop_task.cancelled()


@pytest.mark.skipif(not os.environ.get("TEST_POSTGRES_URL"), reason="needs a real server")
async def test_real_postgres_disconnect_is_recovered(service, database_url):
    engine = FakeEngine(wait=True)
    app = service(engine)
    async with app.router.lifespan_context(app):
        ids = [submit(app, number) for number in (1, 2)]
        await until(lambda: engine.active == 1)
        name = database_backend(database_url).database
        admin = create_engine(database_backend(os.environ["TEST_POSTGRES_URL"]),
                              isolation_level="AUTOCOMMIT", hide_parameters=True)
        try:
            with admin.connect() as connection:
                connection.exec_driver_sql(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false')
                connection.exec_driver_sql(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    f"WHERE datname = '{name}'")
                engine.release.set()
                await drain(app)
                await app.state.recover_poll_runs()
                assert not app.state.run_tasks
                connection.exec_driver_sql(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true')
        finally:
            admin.dispose()
        assert statuses(app, ids) == ["running", "queued"]
        await app.state.recover_poll_runs()
        await drain(app)
        assert statuses(app, ids) == ["succeeded"] * 2
        assert app.state.poller.consecutive_run_failures == 0
