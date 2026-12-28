"""Automatic runs left without a task by a database outage; all articles are invented."""
import asyncio
import os

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError

import audit.api as api
from audit.api import create_app
from audit.config import database_backend
from test_api import FakeEngine, settings
from test_retries import article


class Outage:
    """Every statement on the store fails while `down` is set, on either database."""

    def __init__(self, store):
        self.down = False
        event.listen(store.engine, "before_cursor_execute", self.refuse)

    def refuse(self, *_args):
        if self.down:
            raise OperationalError("PRIVATE statement", {}, Exception("fabricated outage"))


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

        await app.state.recover_poll_runs()
        assert set(app.state.run_tasks) == set(ids)
        await drain(app)
        assert statuses(app, ids) == ["succeeded"] * 3
        assert engine.peak == 1 and len(engine.received_models) == 4
        assert store.active_poll_runs() == 0 and store.runs()["total"] == 3
        assert poller.consecutive_run_failures == 0
        # The interrupted attempt's saved step was cleared before the restart.
        assert len(store.run(ids[0])["steps"]) == 1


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
                raise OperationalError("PRIVATE statement", {}, Exception("fabricated outage"))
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
            raise OperationalError("PRIVATE statement", {}, Exception("fabricated outage"))

        monkeypatch.setattr(store, "run", unreadable)
        with pytest.raises(OperationalError):
            submit(app, 1)
        monkeypatch.setattr(store, "run", real)
        assert store.active_poll_runs() == 1 and not app.state.run_tasks
        await app.state.recover_poll_runs()
        await drain(app)
        assert store.active_poll_runs() == 0
        assert store.runs()["items"][0]["status"] == "succeeded"


async def test_result_that_can_never_be_saved_ends_after_three_restarts(service, monkeypatch):
    engine = FakeEngine()
    app = service(engine)
    async with app.router.lifespan_context(app):
        store = app.state.store

        def refuse(*_args):
            raise OperationalError("PRIVATE statement", {}, Exception("fabricated outage"))

        monkeypatch.setattr(store, "complete_run", refuse)
        run_id = submit(app, 1)
        for _ in range(6):
            await drain(app)
            await app.state.recover_poll_runs()
        assert statuses(app, [run_id]) == ["failed"]
        assert len(engine.received_models) == 4
        assert app.state.poller.consecutive_run_failures == 1
        assert store.article("ka-1")["retry"]["attempts"] == 1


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
