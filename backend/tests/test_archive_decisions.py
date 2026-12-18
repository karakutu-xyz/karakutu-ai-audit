"""Archive decision observations and refresh selection, with invented records."""
import sqlite3

import httpx
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

import audit.db as db
from audit.clients.karakutu import KarakutuClient
from audit.db import ArchiveDecisionChange, ArticleRow, Run, Store
from test_db import workflow


def item(article_id=1, **values):
    return {"article_id": article_id, "url": f"https://news.example/a{article_id}",
            "title": "Invented report", **values}


def changes(store):
    with Session(store.engine) as session:
        return list(session.scalars(select(ArchiveDecisionChange).order_by(
            db.insertion_order(ArchiveDecisionChange))))


def article(store, ref="ka-1"):
    with Session(store.engine) as session:
        return session.get(ArticleRow, ref)


def test_migration_from_eight(tmp_path):
    path = tmp_path / "decisions.sqlite3"
    url = f"sqlite:///{path}"
    store = Store(url)
    store.import_articles([item()])
    store.close()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE archive_decision_changes")
        for column in ("archive_audit_id", "archive_decision", "archive_decision_checked_at",
                       "archive_decision_updated_at"):
            connection.execute(f"ALTER TABLE articles DROP COLUMN {column}")
        connection.execute("PRAGMA user_version=8")
    for _ in range(2):
        store = Store(url)
        with store.engine.connect() as connection:
            assert db.get_version(connection) == db.SCHEMA_VERSION
        assert "archive_decision_changes" in inspect(store.engine).get_table_names()
        assert article(store).archive_decision is None
        assert article(store).title == "Invented report"
        store.close()


def test_listing_observations_and_unchanged_metadata(database_url, monkeypatch):
    store = Store(database_url)
    try:
        monkeypatch.setattr(db, "now", lambda: "2026-12-01T00:00:00+00:00")
        counts = store.import_articles([item(audit_id=11, decision=" censored ",
                                            updated_at=1796083200)])
        assert counts == {"imported": 1, "updated": 0, "skipped": 0, "decisions_changed": 1}
        row = article(store)
        assert row.archive_audit_id == "11" and row.archive_decision == "censored"
        assert row.archive_decision_checked_at == "2026-12-01T00:00:00+00:00"
        change = changes(store)[0]
        assert (change.previous, change.decision, change.source, change.audit_id) == (
            None, "censored", "listing", "11")
        assert change.archive_updated_at == db.archive_detection_time(1796083200)
        # Same value on updated metadata stamps a check but adds no history row.
        monkeypatch.setattr(db, "now", lambda: "2026-12-02T00:00:00+00:00")
        assert store.import_articles([item(title="Invented revision", decision="censored")])[
            "decisions_changed"] == 0
        assert len(changes(store)) == 1
        assert article(store).archive_decision_checked_at == "2026-12-02T00:00:00+00:00"
        assert store.import_articles([item(title="Invented next", decision="relocated",
                                            updated_at="2026-12-02T03:00:00Z")])[
            "decisions_changed"] == 1
        change = changes(store)[-1]
        assert (change.previous, change.decision, change.source) == (
            "censored", "relocated", "listing")
        assert change.archive_updated_at == "2026-12-02T03:00:00+00:00"
        # A caller without a decision key leaves the observation untouched.
        store.import_articles([item(title="Invented third")])
        assert article(store).archive_decision == "relocated"
        # Unchanged metadata still carries a new decision; a duplicate URL and invalid
        # input observe nothing.
        monkeypatch.setattr(db, "now", lambda: "2026-12-03T00:00:00+00:00")
        counts = store.import_articles([
            item(title="Invented third", decision="censored",
                 updated_at="2026-12-03T00:00:00Z"), item(decision="preservation"),
            item(2, url="invalid", decision="censored")])
        assert counts == {"imported": 0, "updated": 0, "skipped": 3, "decisions_changed": 1}
        assert article(store).archive_decision == "censored"
        assert article(store).archive_decision_checked_at == "2026-12-03T00:00:00+00:00"
        assert (changes(store)[-1].previous, changes(store)[-1].decision) == (
            "relocated", "censored")
        # The same unchanged listing again stamps the check but adds no history row.
        monkeypatch.setattr(db, "now", lambda: "2026-12-04T00:00:00+00:00")
        assert store.import_articles([item(title="Invented third", decision="censored")]) == {
            "imported": 0, "updated": 0, "skipped": 1, "decisions_changed": 0}
        assert len(changes(store)) == 3
        assert article(store).archive_decision_checked_at == "2026-12-04T00:00:00+00:00"
    finally:
        store.close()


@pytest.mark.parametrize("decision", [None, "", "  ", 3, {}, False])
def test_first_null_and_refresh_failure_only_stamp(database_url, monkeypatch, decision):
    store = Store(database_url)
    try:
        store.import_articles([item(audit_id=12, decision=decision)])
        assert changes(store) == []
        before = article(store)
        monkeypatch.setattr(db, "now", lambda: "2026-12-04T00:00:00+00:00")
        assert not store.record_decision("ka-1", None)
        after = article(store)
        assert after.archive_decision_checked_at == "2026-12-04T00:00:00+00:00"
        assert after.archive_decision is None and after.archive_audit_id == "12"
        assert after.updated_at == before.updated_at
        assert store.record_decision("ka-1", {"id": 12, "decision": " preservation "})
        assert not store.record_decision("ka-1", {"id": 12, "decision": "preservation"})
        assert article(store).updated_at == before.updated_at
        assert changes(store)[0].source == "refresh"
        assert store.record_decision("ka-1", {"decision": None})
        assert changes(store)[-1].previous == "preservation"
        assert changes(store)[-1].decision is None
        assert not store.record_decision("missing", None)
    finally:
        store.close()


def test_refresh_candidate_eligibility_and_order(database_url):
    store = Store(database_url)
    workflow(store)
    try:
        store.import_articles([item(i, audit_id=i + 10, decision=None) for i in range(1, 10)])
        with Session(store.engine) as session, session.begin():
            for i in range(1, 10):
                row = session.get(ArticleRow, f"ka-{i}")
                row.content = "Invented article prose."
                row.archive_decision_checked_at = None
            session.get(ArticleRow, "ka-5").category = "benchmark"
        for i in range(1, 9):
            run = store.create_run(workflow_id="wf_test", category="live" if i != 5 else "benchmark",
                                   origin="article", input={}, article_ref=f"ka-{i}")
            if i == 6:
                store.fail_run(run["id"])
            elif i != 7:
                store.complete_run(run["id"], {"response": {"verdict": "MOVED"}})
        with Session(store.engine) as session, session.begin():
            session.get(ArticleRow, "ka-1").archive_decision_checked_at = "2026-12-01T00:00:00+00:00"
            session.get(ArticleRow, "ka-3").archive_decision = "relocated"
            session.get(ArticleRow, "ka-3").archive_decision_checked_at = "2026-12-01T00:00:00+00:00"
            session.get(ArticleRow, "ka-4").archive_decision_checked_at = "2026-12-03T00:00:00+00:00"
            session.get(ArticleRow, "ka-8").archive_id = None
            # An unexpected stored value is not a decision: it stays eligible.
            session.get(ArticleRow, "ka-2").archive_decision = "Invented odd value"
        cutoff = "2026-12-03T00:00:00+00:00"
        decided_cutoff = "2026-11-27T00:00:00+00:00"
        assert store.decision_refresh_candidates(
            older_than=cutoff, decided_older_than=decided_cutoff, limit=10) == [
            {"ref": "ka-2", "archive_id": "2", "archive_audit_id": "12", "checked_at": None},
            {"ref": "ka-1", "archive_id": "1", "archive_audit_id": "11",
             "checked_at": "2026-12-01T00:00:00+00:00"}]
        assert len(store.decision_refresh_candidates(
            older_than=cutoff, decided_older_than=decided_cutoff, limit=1)) == 1
        # A run-owned article linked to the archive by URL stays eligible.
        with Session(store.engine) as session, session.begin():
            session.get(ArticleRow, "ka-2").ref = "u-invented"
            session.execute(db.update(Run).where(Run.article_ref == "ka-2").values(
                article_ref="u-invented"))
        assert [x["ref"] for x in store.decision_refresh_candidates(
            older_than=cutoff, decided_older_than=decided_cutoff, limit=10)] == [
                "u-invented", "ka-1"]
    finally:
        store.close()


def test_older_archive_revision_never_replaces_a_newer_decision(database_url):
    store = Store(database_url)
    try:
        store.import_articles([item(audit_id=11, decision=None)])
        # A refresh saw the newer revision first; a delayed listing then carries an older one.
        assert store.record_decision("ka-1", {"id": 11, "decision": "censored",
                                              "updated_at": "2026-12-02T00:00:00Z"})
        assert store.import_articles([item(audit_id=11, decision="preservation",
                                           updated_at="2026-12-01T00:00:00Z")])[
            "decisions_changed"] == 0
        assert article(store).archive_decision == "censored"
        assert not store.record_decision("ka-1", {"id": 11, "decision": "relocated",
                                                  "updated_at": 1796083200})
        assert article(store).archive_decision == "censored"
        # A newer revision applies.
        assert store.import_articles([item(audit_id=11, decision="relocated",
                                           updated_at="2026-12-03T00:00:00Z")])[
            "decisions_changed"] == 1
        assert [c.decision for c in changes(store)] == ["censored", "relocated"]
    finally:
        store.close()


@pytest.mark.parametrize("decision", ["censored", None])
def test_unchanged_newer_revision_still_blocks_an_older_one(database_url, decision):
    store = Store(database_url)
    try:
        store.import_articles([item(audit_id=11, decision=decision,
                                    updated_at="2026-12-01T00:00:00Z")])
        # The same decision again at a newer revision records no change, but the revision.
        store.import_articles([item(audit_id=11, decision=decision,
                                    updated_at="2026-12-03T00:00:00Z")])
        assert article(store).archive_decision_updated_at == "2026-12-03T00:00:00+00:00"
        assert not store.record_decision("ka-1", {"id": 11, "decision": "preservation",
                                                  "updated_at": "2026-12-02T00:00:00Z"})
        assert article(store).archive_decision == decision
        assert article(store).archive_decision_updated_at == "2026-12-03T00:00:00+00:00"
    finally:
        store.close()


def test_undated_answer_never_replaces_a_dated_decision(database_url):
    store = Store(database_url)
    try:
        store.import_articles([item(audit_id=11, decision="censored",
                                    updated_at="2026-12-03T00:00:00Z")])
        assert store.import_articles([item(audit_id=11, decision="preservation")])[
            "decisions_changed"] == 0
        assert not store.record_decision("ka-1", {"id": 11, "decision": "preservation",
                                                  "updated_at": "not a date"})
        assert article(store).archive_decision == "censored"
    finally:
        store.close()


def test_newer_dated_refresh_wins_over_an_import_made_while_in_flight(database_url,
                                                                      monkeypatch):
    store = Store(database_url)
    try:
        monkeypatch.setattr(db, "now", lambda: "2026-12-01T00:00:00+00:00")
        store.import_articles([item(audit_id=11, decision=None)])
        picked = article(store).archive_decision_checked_at
        monkeypatch.setattr(db, "now", lambda: "2026-12-02T00:00:00+00:00")
        store.import_articles([item(audit_id=11, decision="preservation",
                                    updated_at="2026-12-02T00:00:00Z")])
        assert store.record_decision("ka-1", {"id": 11, "decision": "censored",
                                              "updated_at": "2026-12-03T00:00:00Z"},
                                     checked_at=picked)
        assert article(store).archive_decision == "censored"
        # An older dated answer picked before the import still loses to it.
        assert not store.record_decision("ka-1", {"id": 11, "decision": "relocated",
                                                  "updated_at": "2026-12-01T00:00:00Z"},
                                         checked_at=picked)
        assert article(store).archive_decision == "censored"
    finally:
        store.close()


def test_stale_refresh_never_replaces_a_newer_observation(database_url, monkeypatch):
    store = Store(database_url)
    try:
        monkeypatch.setattr(db, "now", lambda: "2026-12-01T00:00:00+00:00")
        store.import_articles([item(audit_id=11, decision=None)])
        picked = article(store).archive_decision_checked_at
        # An import observes a newer decision while the refresh read is in flight.
        monkeypatch.setattr(db, "now", lambda: "2026-12-02T00:00:00+00:00")
        store.import_articles([item(audit_id=11, decision="censored")])
        assert not store.record_decision("ka-1", {"id": 11, "decision": "preservation"},
                                         checked_at=picked)
        assert not store.record_decision("ka-1", None, checked_at=picked)
        row = article(store)
        assert row.archive_decision == "censored"
        assert row.archive_decision_checked_at == "2026-12-02T00:00:00+00:00"
        assert [change.decision for change in changes(store)] == ["censored"]
        # With an unchanged check time the read applies.
        assert store.record_decision("ka-1", {"id": 11, "decision": "relocated"},
                                     checked_at="2026-12-02T00:00:00+00:00")
        assert article(store).archive_decision == "relocated"
    finally:
        store.close()


@pytest.mark.parametrize("body,expected", [
    ({"id": 10, "article": {"id": 7}}, True),
    ({"article": {"id": "7"}}, True), ({"article": {"id": 8}}, False),
    ({"article": None}, False), ({}, False), ([], False), (None, False),
])
async def test_client_audit_path_and_identity(body, expected):
    client = KarakutuClient("https://archive.example")
    await client.http.aclose()
    paths = []

    def reply(request):
        assert request.method == "GET"
        paths.append(request.url.path)
        return httpx.Response(200, json=body)

    client.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    try:
        assert (await client.audit_for_article("7")) == (
            {**body, "status": body.get("status")} if expected else None)
        assert paths == ["/audits/by-article/7"]
        for invalid in ("bad", None, "7.2", 7.2):
            assert await client.audit_for_article(invalid) is None
        assert len(paths) == 1
    finally:
        await client.close()


async def test_listing_copies_decision_updated_at():
    client = KarakutuClient("https://archive.example")
    client.audit_contract = "legacy"

    async def get(path, params, outcome):
        outcome["status"] = 200
        return {"items": [{"id": 12, "decision": "censored", "updated_at": 123,
                           "article": {"id": 7, "link": "https://news.example/a7"}}]}

    client._get = get
    try:
        rows = await client.audits_created_between(0, 100, statuses=(0,))
        assert rows[0]["decision"] == "censored" and rows[0]["updated_at"] == 123
    finally:
        await client.close()


def test_refresh_combines_daily_and_weekly_groups_in_check_order(database_url):
    store = Store(database_url)
    workflow(store)
    try:
        store.import_articles([item(i) for i in range(1, 15)])
        with Session(store.engine) as session, session.begin():
            for i in range(1, 15):
                row = session.get(ArticleRow, f'ka-{i}')
                row.content = 'Invented prose.'
                row.archive_decision = 'not_preserved' if i % 2 else None
                row.archive_decision_checked_at = f'2026-11-{i:02d}T00:00:00+00:00'
            session.get(ArticleRow, 'ka-2').archive_decision = 'unknown invented decision'
            session.get(ArticleRow, 'ka-3').archive_decision = 'censored'
            session.get(ArticleRow, 'ka-5').archive_decision_checked_at = (
                '2026-12-06T00:00:00+00:00')  # Weekly cutoff is exclusive.
            session.get(ArticleRow, 'ka-7').archive_decision_checked_at = (
                '2026-12-08T00:00:00+00:00')
            session.get(ArticleRow, 'ka-9').archive_decision_checked_at = None
        for i in range(1, 15):
            run = store.create_run(workflow_id='wf_test', category='live',
                                   origin='article', input={}, article_ref=f'ka-{i}')
            store.complete_run(run['id'], {'response': {'verdict': 'MOVED'}})
        candidates = store.decision_refresh_candidates(
            older_than='2026-12-12T00:00:00+00:00',
            decided_older_than='2026-12-06T00:00:00+00:00', limit=10)
        assert [row['ref'] for row in candidates] == [
            'ka-9', 'ka-1', 'ka-2', 'ka-4', 'ka-6', 'ka-8', 'ka-10',
            'ka-11', 'ka-12', 'ka-13']
        assert candidates[0]['checked_at'] is None
        assert len(store.decision_refresh_candidates(
            older_than='2026-12-12T00:00:00+00:00',
            decided_older_than='2026-12-06T00:00:00+00:00', limit=1)) == 1
    finally:
        store.close()
