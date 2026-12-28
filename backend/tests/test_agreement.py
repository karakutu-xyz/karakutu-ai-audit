"""Private agreement aggregates over fabricated archive articles and saved runs."""
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy.orm import Session

from audit.agreement import _alert, agreement_summary, upper_bound_95, weekly
from audit.db import ArchiveDecisionChange, ArticleRow, Store, insertion_order
from test_archive_decisions import item
from test_db import workflow


def stamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def saved(store, article_id, day, verdict="MOVED", *, category="live", status="succeeded",
          run_id=None, flags=None):
    # Use a normal saved-article submission, then set the fabricated lifecycle times.
    ref = f"ka-{article_id}"
    run = store.create_run(workflow_id="wf_test", category="live", origin="article",
                           input={}, article_ref=ref)
    values = {"finished_at": f"2026-12-{day:02}T00:00:00+00:00", "verdict": verdict,
              "category": category, "status": status}
    if flags is not None:
        values["output"] = {"verdict": verdict, "flags": flags}
        values["flags"] = flags
    if run_id:
        values["id"] = run_id
    store._update(run["id"], **values)


@pytest.fixture
def store(database_url):
    store = Store(database_url)
    workflow(store)
    store.import_articles([item(i, decision=decision) for i, decision in enumerate([
        "censored", "not_preserved", None, "relocated", "preservation", "censored",
        "censored", None], 1)])
    with Session(store.engine) as session, session.begin():
        for i in range(1, 9):
            session.get(ArticleRow, f"ka-{i}").content = "Invented private prose."
    yield store
    store.close()


def test_bounds_and_check_rule():
    assert upper_bound_95(0, 10) == pytest.approx(0.25886555)
    assert upper_bound_95(0, 0) is None
    assert upper_bound_95(3, 3) == 1.0
    assert upper_bound_95(1, 20) == pytest.approx(0.21610616)
    assert 0.49 < upper_bound_95(5000, 10000) < 0.52
    assert _alert("POSSIBLE_CENSORSHIP", None) and _alert("INCONCLUSIVE", [])
    assert not _alert("MOVED", None) and not _alert("MOVED", [])
    # The shared rule: any flag asks a person to check; an unknown verdict fails closed.
    assert _alert("MOVED", ["INVENTED_FLAG"]) and _alert("UNKNOWN_VERDICT", None)


def test_matrix_latest_runs_denominators_and_late_censorship(store):
    saved(store, 1, 1, "INCONCLUSIVE")
    saved(store, 1, 2, "MOVED", run_id="run_a")
    saved(store, 1, 2, "FOUND_ONLINE", run_id="run_z")
    saved(store, 1, 3, "INCONCLUSIVE", status="failed")
    saved(store, 2, 3, "POSSIBLE_CENSORSHIP")
    saved(store, 3, 4, "INCONCLUSIVE")
    saved(store, 4, 5, "MOVED")
    saved(store, 5, 6, "LIKELY_LOW_PUBLIC_INTEREST")
    saved(store, 6, 8, "MOVED")  # exclusive end
    saved(store, 7, 2, "POSSIBLE_CENSORSHIP", category="benchmark")
    with Session(store.engine) as session, session.begin():
        # The first local censorship observation follows the selected run.
        first = session.query(ArchiveDecisionChange).filter_by(article_ref="ka-1").one()
        first.archive_updated_at = "2026-12-03T00:00:00+00:00"
        first.observed_at = "2026-12-04T00:00:00+00:00"
    result = agreement_summary(store.engine, since=stamp("2026-12-01"), until=stamp("2026-12-08"))
    assert result["articles"] == 5
    assert result["matrix"] == {
        "FOUND_ONLINE": {"censored": 1}, "POSSIBLE_CENSORSHIP": {"not_preserved": 1},
        "INCONCLUSIVE": {"undecided": 1}, "MOVED": {"relocated": 1},
        "LIKELY_LOW_PUBLIC_INTEREST": {"preservation": 1}}
    assert result["by_check"] == {"alert": {"not_preserved": 1, "undecided": 1},
                                  "close": {"censored": 1, "relocated": 1, "preservation": 1}}
    assert result["missed"] == {"closes": 3, "decided_closes": 3, "censored": 1,
                                "rate": 1 / 3, "upper_95": upper_bound_95(1, 3),
                                "censored_after_run": 1}
    assert result["discarded_alerts"] == {"alerts": 2, "decided_alerts": 1, "discarded": 1,
                                          "rate": 1.0, "upper_95": 1.0}
    with Session(store.engine) as session, session.begin():
        first = session.query(ArchiveDecisionChange).filter_by(article_ref="ka-1").one()
        first.observed_at = "2026-12-01T00:00:00+00:00"
    assert agreement_summary(store.engine, since=stamp("2026-12-01"),
                             until=stamp("2026-12-08"))["missed"]["censored_after_run"] == 0


def test_unknown_decisions_are_bucketed_and_not_decided(store):
    with Session(store.engine) as session, session.begin():
        session.get(ArticleRow, "ka-4").archive_decision = "Invented free text"
    saved(store, 4, 2, "MOVED")
    saved(store, 5, 2, "LIKELY_LOW_PUBLIC_INTEREST")
    result = agreement_summary(store.engine, since=stamp("2026-12-01"), until=stamp("2026-12-08"))
    assert result["by_check"]["close"] == {"unknown": 1, "preservation": 1}
    assert result["missed"]["decided_closes"] == 1 and result["missed"]["closes"] == 2
    assert "Invented free text" not in json.dumps(result)


def test_censorship_withdrawn_then_given_again_after_the_run_is_late(store):
    saved(store, 1, 3, "MOVED")
    store.record_decision("ka-1", {"decision": None})
    store.record_decision("ka-1", {"decision": "censored"})
    with Session(store.engine) as session, session.begin():
        times = iter(["2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00",
                      "2026-12-04T00:00:00+00:00"])
        for change in session.query(ArchiveDecisionChange).filter_by(
                article_ref="ka-1").order_by(insertion_order(ArchiveDecisionChange)):
            change.observed_at = next(times)
    result = agreement_summary(store.engine, since=stamp("2026-12-01"), until=stamp("2026-12-08"))
    assert result["missed"]["censored"] == 1 and result["missed"]["censored_after_run"] == 1


def test_any_flag_makes_a_close_verdict_an_alert(store):
    saved(store, 4, 2, "MOVED", flags=["SOURCE_DEAD"])
    saved(store, 5, 2, "LIKELY_LOW_PUBLIC_INTEREST", flags=[])
    result = agreement_summary(store.engine, since=stamp("2026-12-01"), until=stamp("2026-12-08"))
    assert result["by_check"] == {"alert": {"relocated": 1}, "close": {"preservation": 1}}


def test_weekly_utc_monday_and_total(store):
    saved(store, 1, 6)
    saved(store, 1, 7, "INCONCLUSIVE")
    saved(store, 2, 14)
    result = weekly(store.engine, weeks=3, now=stamp("2026-12-16"))
    assert [r["since"] for r in result["weeks"]] == [
        "2026-12-14T00:00:00+00:00", "2026-12-07T00:00:00+00:00", "2026-11-30T00:00:00+00:00"]
    assert [r["articles"] for r in result["weeks"]] == [1, 1, 1]
    assert result["total"]["articles"] == 2
    assert result["total"]["matrix"] == {"MOVED": {"not_preserved": 1},
                                          "INCONCLUSIVE": {"censored": 1}}
    empty = agreement_summary(store.engine, since=stamp("2025-01-01"), until=stamp("2025-02-01"))
    assert empty["articles"] == 0 and empty["missed"]["rate"] is None
    assert empty["missed"]["upper_95"] is None
    assert empty["discarded_alerts"]["upper_95"] is None


def script():
    path = Path(__file__).resolve().parents[2] / "scripts/decision_agreement.py"
    spec = importlib.util.spec_from_file_location("decision_agreement", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("json_output", [False, True])
def test_script_read_only_counts_only(tmp_path, monkeypatch, capsys, json_output):
    path = tmp_path / "agreement.sqlite3"
    store = Store(f"sqlite:///{path}")
    workflow(store)
    store.import_articles([item(1, decision="censored")])
    with Session(store.engine) as session, session.begin():
        session.get(ArticleRow, "ka-1").content = "Invented private prose."
    saved(store, 1, 1)
    store.close()
    before = path.read_bytes()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv("RUN_MODE", "live")
    assert script().main(["--weeks", "2", *(["--json"] if json_output else [])]) == 0
    output = capsys.readouterr()
    assert not output.err
    assert "news.example" not in output.out and "Invented" not in output.out
    assert "ka-1" not in output.out and "private prose" not in output.out
    if json_output:
        assert json.loads(output.out)["total"]["articles"] == 1
    else:
        assert "Total: articles=1" in output.out
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=7")
    before = path.read_bytes()
    assert script().main([]) == 2
    output = capsys.readouterr()
    assert "restart the service on this version first" in output.err.lower()
    assert not output.out
    assert path.read_bytes() == before


def test_success_query_uses_persisted_flags_without_json_operators(store, monkeypatch):
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.engine import Connection

    saved(store, 4, 2, "MOVED", flags=["SOURCE_DEAD"])
    # PostgreSQL plain JSON accepts this escape, but extracting any JSON field
    # would decode it and fail. Persisted flags are independent of this payload.
    from audit.db import Run
    with store.engine.begin() as connection:
        connection.execute(Run.__table__.update().values(
            output={"flags": ["SOURCE_DEAD"], "evidence": "Fictional\x00evidence"}))
    execute = Connection.execute
    statements = []

    def capture(connection, statement, *args, **kwargs):
        statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return execute(connection, statement, *args, **kwargs)

    monkeypatch.setattr(Connection, "execute", capture)
    result = agreement_summary(store.engine, since=stamp("2026-12-01"),
                               until=stamp("2026-12-08"))
    assert result["by_check"]["alert"] == {"relocated": 1}
    assert "runs.flags" in statements[0]
    assert all("->" not in sql and "runs.output" not in sql for sql in statements)


@pytest.mark.parametrize("existing_connection", [False, True])
def test_success_and_unaudited_share_sqlite_snapshot(tmp_path, monkeypatch, existing_connection):
    import audit.agreement as agreement
    import audit.db as db
    from test_retries import FIRST, article, at, failed
    from contextlib import nullcontext

    store = Store(f"sqlite:///{tmp_path / 'snapshot.sqlite3'}")
    workflow(store)
    try:
        article(store, 1, archive_decision="censored")
        failed(store, "ka-1", 0, monkeypatch)
        monkeypatch.setattr(db, "now", lambda: at(2))
        retry = store.create_run(workflow_id="wf_test", category="live", origin="poll",
                                 input={}, article_ref="ka-1")
        unaudited = agreement._unaudited

        def complete_between_queries(connection, **kwargs):
            # This commits on a different connection after the success SELECT.
            store.complete_run(retry["id"], {"response": {"verdict": "MOVED"}})
            return unaudited(connection, **kwargs)

        monkeypatch.setattr(agreement, "_unaudited", complete_between_queries)
        context = store.engine.connect() if existing_connection else nullcontext(store.engine)
        with context as source:
            if existing_connection:
                # SQLAlchemy autobegin alone does not start SQLite's snapshot.
                source.exec_driver_sql("SELECT 1")
            result = agreement_summary(source, since=FIRST, until=stamp("2026-12-08"))
        assert result["articles"] == 0
        assert result["unaudited"]["articles"] == 1
        monkeypatch.setattr(agreement, "_unaudited", unaudited)
        after = agreement_summary(store.engine, since=FIRST, until=stamp("2026-12-08"))
        assert after["articles"] == 1
        assert after["unaudited"]["articles"] == 0
    finally:
        store.close()
