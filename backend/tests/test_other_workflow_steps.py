"""Saved workflows with fabricated steps stay readable without changing execution."""
from copy import deepcopy
import json
from pathlib import Path

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
import pytest
from sqlalchemy import text

from audit.api import create_app
from audit.db import Store
from audit.domain import AuditResponse
from audit.record import RecordError, build_record
from audit.run_summary import summarize_run
from test_api import BODY, FakeEngine, settings

STEPS = [
    {"name": "web_search", "title": "Find independent evidence", "description": "Invented search."},
    {"name": "photo_check", "title": "Compare photos", "description": "Invented photo comparison."},
    {"name": "classification", "title": "Classify", "description": "Invented classification."},
]
NAMES = [step["name"] for step in STEPS] + ["caption_check"]
TITLES = [step["title"] for step in STEPS] + ["Caption check"]
RECORDED = ["classification", "photo_check", "caption_check", "web_search"]


@pytest.fixture
def saved_run(tmp_path):
    app = create_app(settings(tmp_path), FakeEngine())
    with TestClient(app) as client:
        store = app.state.store
        workflow = store.save_workflow({
            "id": "wf_other_steps", "created_at": "2026-12-01T10:00:00Z",
            "definition": {"format_version": 3, "steps": STEPS,
                           "edges": [[a["name"], b["name"]] for a, b in zip(STEPS, STEPS[1:])],
                           "settings": {}, "sources": {}, "dependencies": {},
                           "decision": "Invented saved workflow."},
        })
        run = store.create_run(workflow_id=workflow["id"], category="live", origin="article",
                               input={key: deepcopy(BODY[key])
                                      for key in ("removed_article", "similar_articles")})
        stages = [{"stage": name, "outcome": "match" if name == "photo_check" else "pass",
                   "explanation": "Invented saved check."} for name in RECORDED]
        steps = [{"name": stage["stage"], "status": "completed", "input": {},
                  "output": stage, "duration_ms": 1, "model_calls": [], "evidence": []}
                 for stage in stages]
        store.complete_run(run["id"], {
            "response": {"verdict": "INCONCLUSIVE", "stages": stages,
                         "short_circuited_at": "photo_check", "findings": "Invented findings.",
                         "flags": []}, "steps": steps,
        })
        yield client, store.run(run["id"]), workflow


def assert_story(story):
    assert [step["name"] for step in story["steps"]] == NAMES
    assert [step["title"] for step in story["steps"]] == TITLES
    assert [step["status"] for step in story["steps"]] == ["completed"] * 4
    assert story["steps"][1]["outcome"] == "match"


def test_summary_uses_saved_steps_and_appends_recorded_steps(saved_run):
    _, run, _ = saved_run
    original = deepcopy(run)
    assert_story(summarize_run(run, STEPS))
    assert run == original
    # Output-only older runs keep the same names, titles and status.
    assert_story(summarize_run({**run, "steps": []}, STEPS))
    assert_story(summarize_run({**run, "steps": run["steps"][:2]}, STEPS))
    # Without a saved step list, the run's own records name the steps, in their order.
    assert [(step["name"], step["title"]) for step in summarize_run(run, [])["steps"]] == [
        ("classification", "Classification"), ("photo_check", "Photo check"),
        ("caption_check", "Caption check"), ("web_search", "Web search")]
    parsed = AuditResponse.model_validate(run["output"])
    assert parsed.short_circuited_at == "photo_check"
    assert parsed.stages[1].outcome == "match"


@pytest.mark.parametrize("route", ["details", "export", "article"])
def test_saved_story_routes_keep_workflow_titles_and_order(saved_run, route):
    client, run, _ = saved_run
    path = (f'/api/articles/{run["article_ref"]}' if route == "article"
            else f'/api/runs/{run["id"]}/{route}')
    response = client.get(path)
    assert response.status_code == 200
    body = response.json()
    if route == "article":
        assert body["runs"][0]["id"] == run["id"]
        assert_story(body["runs"][0]["summary"])
    else:
        assert [step["name"] for step in body["steps"]] == RECORDED
        assert [stage["stage"] for stage in body["output"]["stages"]] == RECORDED
        assert body["output"]["stages"][1]["outcome"] == "match"
        assert_story(body["summary"])


@pytest.mark.parametrize("snapshot", [
    "{broken", "null", "{}", '{"definition": {"steps": null}}', '{"definition": {"steps": [{}]}}',
    '{"definition": {"steps": [{"name": [], "title": "Test", "description": ""}]}}'])
def test_story_falls_back_when_the_saved_workflow_is_damaged(saved_run, snapshot):
    client, run, workflow = saved_run
    with client.app.state.store.engine.begin() as connection:
        connection.execute(text("UPDATE workflows SET snapshot = :snapshot WHERE id = :id"),
                           {"id": workflow["id"], "snapshot": snapshot})
    details = client.get(f'/api/runs/{run["id"]}/details')
    article = client.get(f'/api/articles/{run["article_ref"]}')
    assert (details.status_code, article.status_code) == (200, 200)
    for story in (details.json()["summary"], article.json()["runs"][0]["summary"]):
        assert [step["name"] for step in story["steps"]] == RECORDED


def test_list_result_and_saved_workflow_routes(saved_run):
    client, run, workflow = saved_run
    response = client.get("/api/runs")
    assert response.status_code == 200
    assert [(item["id"], item["workflow_id"]) for item in response.json()["items"]] == [
        (run["id"], workflow["id"])]
    response = client.get(f'/api/workflows/{workflow["id"]}')
    assert response.status_code == 200
    definition = response.json()["definition"]
    assert definition["steps"] == STEPS
    assert definition["edges"] == workflow["definition"]["edges"]
    response = client.get(f'/api/runs/{run["id"]}')
    assert response.status_code == 200
    result = response.json()
    assert [step["stage"] for step in result["stages"]] == RECORDED
    assert result["stages"][1]["outcome"] == "match"


def test_record_keeps_output_steps_and_validates_v3_schema(saved_run):
    _, run, workflow = saved_run
    original = deepcopy(run)
    record = build_record(run, workflow)
    assert run == original
    assert record["schema_version"] == "3.0"
    assert [step["stage"] for step in record["stages"]] == RECORDED
    assert record["stages"][1]["outcome"] == "match"
    schema = Path(__file__).resolve().parents[2] / "docs/audit-record.v3.schema.json"
    validator = Draft202012Validator(json.loads(schema.read_text()))
    validator.validate(record)
    run["output"]["stages"] *= 2
    record = build_record(run, workflow)
    assert len(record["stages"]) == 8
    validator.validate(record)
    run["output"]["stages"] *= 100
    with pytest.raises(RecordError, match="^too_large$"):
        build_record(run, workflow)


def test_store_reads_the_saved_steps_on_both_databases(database_url):
    store = Store(database_url)
    try:
        for name, steps in (("wf_named", STEPS), ("wf_unnamed", None)):
            store.save_workflow({"id": name, "created_at": "2026-12-01T10:00:00Z",
                                 "definition": {"steps": steps} if steps else {}})
        run_ids = [store.create_run(workflow_id=name, category="live", origin="article",
                                    input={"removed_article": BODY["removed_article"]})["id"]
                   for name in ("wf_named", "wf_unnamed")]
        stories = [store.run(run_id)["summary"]["steps"] for run_id in run_ids]
        assert [[step["title"] for step in story] for story in stories] == [TITLES[:3], []]
    finally:
        store.close()
