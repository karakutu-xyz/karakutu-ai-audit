"""Review alerts use fabricated records and offline services only."""
import re
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from audit.api import create_app
from audit.db import Run, Store, get_version, set_version
from test_api import AUTH, FakeEngine, settings
from test_db import INPUT, workflow


def add_run(store, verdict=None, flags=None, *, status="succeeded", index=0):
    body = deepcopy(INPUT)
    body["removed_article"]["url"] = f"https://fictional.example/entry-{index}"
    run = store.create_run(workflow_id="wf_test", category="benchmark",
                           origin="benchmark", input=body)
    if status == "succeeded":
        store.complete_run(run["id"], {"response": {"verdict": verdict, "flags": flags or []}})
    elif status == "failed":
        store.fail_run(run["id"])
    elif status == "interrupted":
        store.fail_run(run["id"], "interrupted")
    elif status == "cancelled":
        store.cancel_run(run["id"])
    elif status == "running":
        store.start_run(run["id"])
    return store.run(run["id"])


@pytest.mark.parametrize("verdict,flags,status,reasons", [
    ("INCONCLUSIVE", [], "succeeded", ["INCONCLUSIVE"]),
    ("POSSIBLE_CENSORSHIP", ["RELATED_REMOVALS"], "succeeded",
     ["POSSIBLE_CENSORSHIP", "RELATED_REMOVALS"]),
    ("MOVED", ["SOURCE_DEAD"], "succeeded", ["SOURCE_DEAD"]),
    ("MOVED", [], "succeeded", []),
    (None, [], "failed", []),
    (None, [], "cancelled", []),
    (None, [], "queued", []),
    (None, [], "running", []),
    ("AUDIT_FAILED", ["SOURCE_DEAD"], "succeeded", []),
])
def test_list_alert_fields(database_url, verdict, flags, status, reasons):
    store = Store(database_url)
    try:
        workflow(store)
        run = add_run(store, verdict, flags, status=status)
        for item in (store.runs()["items"][0], store.articles()["items"][0],
                     store.article(run["article_ref"])):
            assert item["needs_human_check"] is bool(reasons)
            assert item["needs_human_check_reasons"] == reasons
    finally:
        store.close()


def test_reset_alerts(database_url):
    store = Store(database_url)
    try:
        workflow(store)
        run = add_run(store, status="queued")
        for action in (store.requeue_run, store.fail_run, store.cancel_run):
            with store.engine.begin() as connection:
                connection.execute(update(Run).where(Run.id == run["id"]).values(
                    status="running", output={"verdict": "INCONCLUSIVE"},
                    verdict="INCONCLUSIVE", flags=["SOURCE_DEAD"], needs_human_check=True))
            action(run["id"])
            reset = store.run(run["id"])
            assert reset["needs_human_check"] is False
            assert reset["needs_human_check_reasons"] == []
            if action != store.fail_run:
                assert reset["output"] is None
                assert reset["verdict"] is None
            with store.engine.connect() as connection:
                assert connection.scalar(select(Run.flags).where(Run.id == run["id"])) is None
    finally:
        store.close()


def test_migration_12_backfills_in_batches(database_url):
    store = Store(database_url)
    workflow(store)
    records = [add_run(store, "INCONCLUSIVE", ["SOURCE_DEAD"], index=0),
               add_run(store, "MOVED", ["RELATED_REMOVALS"], index=1),
               add_run(store, "MOVED", index=2),
               add_run(store, status="failed", index=3)]
    with store.engine.begin() as connection:
        template = dict(connection.execute(select(Run.__table__).where(
            Run.id == records[0]["id"])).mappings().one())
        connection.execute(insert(Run), [{**template, "id": f"run_batch_{i:04}"}
                                         for i in range(501)])
        connection.exec_driver_sql("DROP INDEX ix_runs_needs_human_check")
        connection.exec_driver_sql("ALTER TABLE runs DROP COLUMN needs_human_check")
        connection.exec_driver_sql("ALTER TABLE runs DROP COLUMN flags")
        set_version(connection, 11)
    store.close()
    for _ in range(2):
        store = Store(database_url)
        try:
            with store.engine.connect() as connection:
                assert get_version(connection) == 13
            alerts = store.runs(needs_human_check=True, limit=200)
            assert alerts["total"] == alerts["needs_human_check_count"] == 503
            for original in records:
                migrated = store.run(original["id"])
                for key in ("input", "output", "needs_human_check", "needs_human_check_reasons"):
                    assert migrated[key] == original[key]
        finally:
            store.close()


@pytest.mark.parametrize("endpoint", ["runs", "articles"])
def test_api_alert_filter_and_count(tmp_path, database_url, endpoint):
    app = create_app(settings(tmp_path, database_url=database_url), FakeEngine())
    with TestClient(app) as client:
        store = app.state.store
        workflow(store)
        add_run(store, "INCONCLUSIVE", index=0)
        add_run(store, "MOVED", ["SOURCE_DEAD"], index=1)
        add_run(store, "MOVED", index=2)
        add_run(store, status="failed", index=3)
        base = f"/api/{endpoint}"
        for value, total in ((None, 4), ("true", 2), ("false", 2)):
            params = {"limit": 1, "offset": 0}
            if value is not None:
                params["needs_human_check"] = value
            response = client.get(base, params=params, headers=AUTH)
            assert response.status_code == 200
            body = response.json()
            assert body["total"] == total
            assert body["needs_human_check_count"] == 2
            if value is not None:
                assert body["items"][0]["needs_human_check"] is (value == "true")
        filtered = client.get(base, params={"verdict": "MOVED", "needs_human_check": "false"},
                              headers=AUTH).json()
        assert filtered["total"] == filtered["needs_human_check_count"] == 1
        no_alerts = client.get(base, params={"status": "failed"}, headers=AUTH).json()
        assert no_alerts["total"] == 1
        assert no_alerts["needs_human_check_count"] == 0


@pytest.mark.parametrize("mode", ["test", "live"])
def test_status_always_includes_gaps(tmp_path, mode):
    config = settings(tmp_path, mode=mode)
    with TestClient(create_app(config, FakeEngine())) as client:
        response = client.get("/api/status", headers=AUTH)
        assert response.status_code == 200
        assert response.json()["polling"]["gaps"] == []
        assert client.app.state.store.poll_status()["gaps"] == []


def test_articles_use_the_latest_succeeded_run_alert(database_url):
    store = Store(database_url)
    try:
        workflow(store)
        earlier = add_run(store, "INCONCLUSIVE")
        add_run(store, status="failed")
        assert store.articles()["items"][0]["needs_human_check_reasons"] == ["INCONCLUSIVE"]
        succeeded = add_run(store, "MOVED")
        cleared = store.articles()["items"][0]
        assert cleared["latest_run_id"] == succeeded["id"]
        assert cleared["needs_human_check"] is False
        assert cleared["needs_human_check_reasons"] == []
        latest = add_run(store, status="failed")
        assert succeeded["article_ref"] == earlier["article_ref"]
        assert latest["article_ref"] == earlier["article_ref"]
        assert store.runs(needs_human_check=True)["total"] == 1
        assert store.articles(needs_human_check=True)["total"] == 0
        assert store.articles()["needs_human_check_count"] == 0
        item = store.articles()["items"][0]
        assert item["latest_run_id"] == latest["id"]
        assert item["needs_human_check_reasons"] == []
    finally:
        store.close()


@pytest.mark.parametrize("endpoint", ["runs", "articles"])
def test_run_lists_never_load_output_json(database_url, endpoint):
    from sqlalchemy import event

    store = Store(database_url)
    try:
        workflow(store)
        add_run(store, "INCONCLUSIVE")
        add_run(store, status="failed")
        statements = []

        def capture(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(store.engine, "before_cursor_execute", capture)
        result = getattr(store, endpoint)(needs_human_check=True)
        assert result["needs_human_check_count"] == 1
        assert statements
        # Joined aliases are named runs_1, runs_2 and so on.
        assert not any(re.search(r"\bruns(_\d+)?\.(input|output|steps)\b", statement)
                       for statement in statements)
    finally:
        store.close()


@pytest.mark.parametrize("status", [
    "queued", "running", "failed", "interrupted", "cancelled", "result_failure",
])
def test_articles_keep_alert_during_unsuccessful_rerun(database_url, status):
    store = Store(database_url)
    try:
        workflow(store)
        earlier = add_run(store, "POSSIBLE_CENSORSHIP", ["RELATED_REMOVALS"])
        if status == "result_failure":
            latest = add_run(store, "AUDIT_FAILED", ["SOURCE_DEAD"])
        else:
            latest = add_run(store, status=status)
        result = store.articles(needs_human_check=True)
        assert result["total"] == result["needs_human_check_count"] == 1
        item = result["items"][0]
        assert item["ref"] == earlier["article_ref"]
        assert item["needs_human_check"] is True
        assert item["needs_human_check_reasons"] == [
            "POSSIBLE_CENSORSHIP", "RELATED_REMOVALS"]
        for key, run_key in (("latest_run_id", "id"), ("latest_run_status", "status"),
                             ("latest_verdict", "verdict"), ("latest_run_at", "created_at")):
            assert item[key] == latest[run_key]
        expected_status = ("in_progress" if status in {"queued", "running"}
                           else "cancelled" if status == "cancelled" else "failed")
        assert item["status"] == expected_status
        assert item["run_count"] == 2
        assert "alert_verdict" not in item
        assert "flags" not in item
        assert store.articles()["needs_human_check_count"] == 1
        assert store.articles(needs_human_check=False)["total"] == 0
        assert store.articles(status=expected_status)["total"] == 1
        assert store.articles(verdict=latest["verdict"])["total"] == 1
        detail = store.article(item["ref"])
        assert detail["latest_run_id"] == latest["id"]
        assert detail["needs_human_check"] is False
        assert detail["needs_human_check_reasons"] == []
        assert detail["earlier_alert"] == {
            "run_id": earlier["id"], "created_at": earlier["created_at"],
            "reasons": ["POSSIBLE_CENSORSHIP", "RELATED_REMOVALS"]}
        assert "alert_verdict" not in detail
        assert "flags" not in detail
    finally:
        store.close()


@pytest.mark.parametrize(("runs", "open_alert"), [
    ([("INCONCLUSIVE", "succeeded")], None),
    ([("INCONCLUSIVE", "succeeded"), ("MOVED", "succeeded")], None),
    ([("INCONCLUSIVE", "succeeded"), ("MOVED", "succeeded"), (None, "failed")], None),
    ([(None, "failed"), (None, "queued")], None),
    ([("INCONCLUSIVE", "succeeded"), (None, "failed"), (None, "cancelled")], 0),
])
def test_article_detail_names_the_earlier_audit_until_a_newer_result(
        database_url, runs, open_alert):
    store = Store(database_url)
    try:
        workflow(store)
        added = [add_run(store, verdict, [], status=status) if verdict
                 else add_run(store, status=status) for verdict, status in runs]
        earlier = store.article(added[0]["article_ref"])["earlier_alert"]
        assert (earlier and earlier["run_id"]) == (
            None if open_alert is None else added[open_alert]["id"])
    finally:
        store.close()


def test_new_succeeded_alert_replaces_all_earlier_reasons(database_url):
    store = Store(database_url)
    try:
        workflow(store)
        add_run(store, "POSSIBLE_CENSORSHIP", ["RELATED_REMOVALS"])
        add_run(store, "MOVED", ["SOURCE_DEAD"])
        latest = add_run(store, status="failed")
        item = store.articles()["items"][0]
        assert item["latest_run_id"] == latest["id"]
        assert item["needs_human_check"] is True
        assert item["needs_human_check_reasons"] == ["SOURCE_DEAD"]
    finally:
        store.close()


def test_articles_without_succeeded_runs_have_no_alert(database_url):
    from test_articles import add_article

    store = Store(database_url)
    try:
        workflow(store)
        add_run(store, status="failed")
        add_run(store, status="queued")
        add_article(store)
        result = store.articles(needs_human_check=False)
        assert result["total"] == 2
        assert result["needs_human_check_count"] == 0
        assert store.articles(needs_human_check=True)["total"] == 0
        for item in result["items"]:
            assert item["needs_human_check"] is False
            assert item["needs_human_check_reasons"] == []
            detail = store.article(item["ref"])
            assert detail["needs_human_check"] is False
            assert detail["needs_human_check_reasons"] == []
            assert "alert_verdict" not in detail
    finally:
        store.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_article_run_and_alert_ties_use_descending_ids(database_url, reverse):
    store = Store(database_url)
    try:
        workflow(store)
        runs = [add_run(store, "POSSIBLE_CENSORSHIP", ["RELATED_REMOVALS"]),
                add_run(store, "MOVED", ["SOURCE_DEAD"]),
                add_run(store, status="failed"), add_run(store, status="queued")]
        ids = ["run_tie_a", "run_tie_b", "run_tie_c", "run_tie_d"]
        if reverse:
            ids = ["run_tie_b", "run_tie_a", "run_tie_d", "run_tie_c"]
        with store.engine.begin() as connection:
            for run, run_id in zip(runs, ids):
                connection.execute(update(Run).where(Run.id == run["id"]).values(
                    id=run_id, created_at="2026-12-01T00:00:00+00:00"))
        item = store.articles()["items"][0]
        assert item["latest_run_id"] == "run_tie_d"
        assert item["latest_run_status"] == ("failed" if reverse else "queued")
        assert item["latest_verdict"] is None
        assert item["latest_run_at"] == "2026-12-01T00:00:00+00:00"
        assert item["run_count"] == 4
        assert item["needs_human_check_reasons"] == (
            ["POSSIBLE_CENSORSHIP", "RELATED_REMOVALS"] if reverse else ["SOURCE_DEAD"])
        detail = store.article(item["ref"])
        assert detail["needs_human_check_reasons"] == []
    finally:
        store.close()


@pytest.mark.parametrize("needs", [True, False, None])
@pytest.mark.parametrize("status", ["failed", "in_progress", None])
def test_article_alert_filter_count_and_pagination_agree(database_url, needs, status):
    store = Store(database_url)
    try:
        workflow(store)
        expected = []
        for index, (alert, state) in enumerate([
            (True, "failed"), (False, "failed"), (True, "queued"),
            (False, "queued"), (True, "failed"), (False, "failed"),
        ]):
            add_run(store, "INCONCLUSIVE" if alert else "MOVED", index=index)
            run = add_run(store, status=state, index=index)
            expected.append((run["article_ref"], alert,
                             "in_progress" if state == "queued" else "failed"))
        matching = [(ref, alert) for ref, alert, state in expected
                    if status is None or state == status]
        alert_count = sum(alert for _, alert in matching)
        filtered = {ref: alert for ref, alert in matching if needs is None or alert == needs}
        seen = set()
        for offset in range(len(filtered) + 1):
            result = store.articles(status=status, needs_human_check=needs,
                                    limit=1, offset=offset)
            assert result["total"] == len(filtered)
            assert result["needs_human_check_count"] == alert_count
            assert len(result["items"]) == (1 if offset < len(filtered) else 0)
            for item in result["items"]:
                assert item["ref"] not in seen
                seen.add(item["ref"])
                assert item["needs_human_check"] is filtered[item["ref"]]
                assert item["needs_human_check_reasons"] == (
                    ["INCONCLUSIVE"] if filtered[item["ref"]] else [])
        assert seen == set(filtered)
    finally:
        store.close()


def test_article_detail_reads_latest_run_and_alert_together(database_url):
    """A run that succeeds while the detail loads must not lend its alert to a queued row."""
    from sqlalchemy import event

    store = Store(database_url)
    try:
        workflow(store)
        run = add_run(store, status="queued")
        finished = []

        def finish(_conn, _cursor, statement, _params, _context, _many):
            if "row_number()" in statement and not finished:
                finished.append(run["id"])
                store.complete_run(run["id"], {"response": {
                    "verdict": "INCONCLUSIVE", "flags": ["SOURCE_DEAD"]}})

        event.listen(store.engine, "after_cursor_execute", finish)
        detail = store.article(run["article_ref"])
        assert finished == [run["id"]]
        assert detail["latest_run_status"] == "queued"
        assert detail["needs_human_check"] is False
        assert detail["needs_human_check_reasons"] == []
        event.remove(store.engine, "after_cursor_execute", finish)
        detail = store.article(run["article_ref"])
        assert detail["latest_run_status"] == "succeeded"
        assert detail["needs_human_check_reasons"] == ["INCONCLUSIVE", "SOURCE_DEAD"]
    finally:
        store.close()
