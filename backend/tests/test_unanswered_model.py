"""A model server that lists its model but gives no usable answer; everything is invented."""
import json

import httpx
import pytest
from openai import InternalServerError

import audit.db as db
from audit.api import create_app
from audit.config import Settings
from audit.domain import Article, AuditRequest
from audit.engine import AuditEngine
from audit.search.base import SearchResult
from audit.search.fetch import LivePage
from audit.workflow import classification, related_removals, relevance, similarity, source
from relevance_helpers import decided
from test_api import await_run_tasks, settings
from test_model_profiles import client_for, completion
from test_retries import article, at

# Long enough for the original-address probe to measure the text.
PROSE = " ".join(
    f"The invented harbour council recorded permit {number} after clerk {number * 7} "
    f"compared ledger page {number * 13} with the fictional survey."
    for number in range(1, 25))
REQUEST = AuditRequest(removed_article=Article(
    url="https://fabricated.invalid/story", title="Invented permit question",
    content=PROSE))
FAILURE = "The analysis model gave no usable answer."


def listing():
    return httpx.Response(200, json={"object": "list", "data": [
        {"id": "fabricated", "object": "model", "created": 0, "owned_by": "fabricated"}]})


def answers(reply):
    """List the model; answer every chat call through `reply(body)`."""
    def handler(request):
        if request.method == "GET":
            return listing()
        return reply(json.loads(request.content))
    return handler


def refuse(_body):
    return httpx.Response(500, json={"error": {"message": "PRIVATE upstream echo"}})


@pytest.fixture(autouse=True)
def unreadable_original(monkeypatch):
    async def probe(*args, **kwargs):
        return None
    monkeypatch.setattr(source, "probe_removed_url", probe)


async def audit(reply):
    config = Settings(model_enabled=True, model_name="fabricated",
                      model_provider="openai_compatible", response_format="json_object")
    engine = AuditEngine(config.engine_config(), client=client_for(answers(reply)))
    await engine.start()
    try:
        assert await engine.available_models() == (["fabricated"], None)
        return await engine.run(REQUEST)
    finally:
        await engine.close()


def schema_of(body):
    """Which structured answer a call asks for, read from its own instructions."""
    text = body["messages"][0]["content"]
    return "source" if "attribution_quote" in text else "relevance"


@pytest.mark.parametrize("reply", [
    refuse,
    lambda body: completion(body, ["unexpected", "shape"]),
    lambda body: completion(body, {}),
    lambda body: completion(body, {"error": "not answering"}),
    lambda body: httpx.Response(200, json={
        "id": "fabricated", "object": "chat.completion", "created": 0, "model": body["model"],
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": ""}}]}),
], ids=["http_500", "wrong_shape", "no_field", "unrelated_field", "empty"])
async def test_no_usable_model_answer_is_a_failed_audit(reply):
    result = await audit(reply)
    calls = [call for step in result["steps"] for call in step["model_calls"]]
    if reply is refuse:
        assert calls and all(call["error_type"] for call in calls)
    assert result["response"]["verdict"] == "AUDIT_FAILED"
    assert FAILURE in result["response"]["findings"]
    assert "PRIVATE" not in result["response"]["findings"]
    assert result["response"]["flags"] == []
    assert len(result["steps"]) == len(result["response"]["stages"]) == 6


@pytest.mark.parametrize("answer", [
    {"source_kind": "unknown", "source_name": "", "source_url": "", "attribution_quote": ""},
    {"source_kind": "unknown"},
])
async def test_one_usable_answer_keeps_the_inconclusive_rule(answer):
    def reply(body):
        if schema_of(body) != "source":
            return refuse(body)
        return completion(body, answer)

    result = await audit(reply)
    calls = [call for step in result["steps"] for call in step["model_calls"]]
    assert sum(call["error_type"] is None for call in calls) == 1
    assert result["response"]["verdict"] == "INCONCLUSIVE"
    assert FAILURE not in result["response"]["findings"]


@pytest.mark.parametrize("text,failed", [("", True), ("  \n", True),
                                         ("I cannot tell", True), ("NONE", False)])
async def test_plain_text_reply_counts_only_when_the_step_used_it(monkeypatch, text, failed):
    """Related removals is the only plain-text call, so any text parses there."""
    async def related(article, agent, **kwargs):
        reply = await agent.run("Invented candidates")
        return related_removals.RelatedRemovalsEvidence(
            available=True, reason="Invented absence",
            model_failed=related_removals.parse_selection(str(reply.data), 1) is None)

    monkeypatch.setattr(related_removals, "run", related)

    def reply(body):
        if "response_format" in body:
            return refuse(body)
        return httpx.Response(200, json={
            "id": "fabricated", "object": "chat.completion", "created": 0,
            "model": body["model"], "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": text}}]})

    result = await audit(reply)
    assert result["response"]["verdict"] == ("AUDIT_FAILED" if failed else "INCONCLUSIVE")


async def test_a_confirmed_flag_is_never_hidden_by_a_failure(monkeypatch):
    """A cut-off reply can still confirm a pattern although the step calls it unusable."""
    async def related(article, agent, **kwargs):
        with pytest.raises(Exception):
            await agent.run("Invented candidates")
        return related_removals.RelatedRemovalsEvidence(
            available=True, flag=True, model_failed=True, reason="Invented cut-off pattern")

    monkeypatch.setattr(related_removals, "run", related)
    response = (await audit(refuse))["response"]
    assert response["verdict"] == "INCONCLUSIVE"
    assert response["flags"] == ["RELATED_REMOVALS"]
    assert FAILURE not in response["findings"]
    assert "This is a pointer for the reviewer" in response["findings"]


async def test_run_that_never_called_the_model_keeps_the_inconclusive_rule(monkeypatch):
    async def undecided(*args, **kwargs):
        return decided(True)

    async def unknown(*args, **kwargs):
        return source.SourceEvidence(reasoning="Invented unknown source")

    monkeypatch.setattr(relevance, "run", undecided)
    monkeypatch.setattr(source, "run", unknown)
    result = await audit(lambda body: pytest.fail("Unexpected model call"))
    assert not any(step["model_calls"] for step in result["steps"])
    assert result["response"]["verdict"] == "INCONCLUSIVE"


async def test_answers_measured_without_the_model_stand(monkeypatch):
    async def moved(*args, **kwargs):
        copy = SearchResult(url="https://fabricated.invalid/new", title="Invented", snippet="",
                            source="archive")
        return similarity.SimilarityEvidence(
            relocated_to=copy, relocation_old_in_new=0.99, relocation_new_in_old=0.99,
            reason="Invented measured copy")

    async def unclassified(_article, agents, _catalog):
        with pytest.raises(InternalServerError):
            await agents.coarse.run("Invented text")
        return classification.ClassificationOutcome(explanation="Invented failure")

    async def live(url, title=""):
        return LivePage(url=url, final_url=url, status=200, title=title, text=PROSE)

    monkeypatch.setattr(source, "probe_removed_url", live)
    monkeypatch.setattr(classification, "run", unclassified)
    for verdict in ("NOT_REMOVED", "MOVED"):
        result = await audit(refuse)
        assert result["response"]["verdict"] == verdict
        calls = [call for step in result["steps"] for call in step["model_calls"]]
        assert calls and all(call["error_type"] for call in calls)
        monkeypatch.setattr(similarity, "run", moved)


async def test_failed_automatic_runs_retry_pause_and_leave_no_record(
        tmp_path, database_url, monkeypatch):
    config = settings(tmp_path, database_url=database_url, auto_audit_enabled=True,
                      model_enabled=True, model_name="fabricated",
                      model_provider="openai_compatible", response_format="json_object")
    engine = AuditEngine(config.engine_config(), client=client_for(answers(refuse)))
    app = create_app(config, engine)
    async with app.router.lifespan_context(app):
        store, poller = app.state.store, app.state.poller
        monkeypatch.setattr(db, "now", lambda: at(0))
        for number in (1, 2, 3):
            assert poller.controls.effective.auto_audit_enabled
            article(store, number)
            result = poller.submit(None, "live", "poll", article_ref=f"ka-{number}")
            run_id = result["run"]["id"]
            await await_run_tasks(app)
            run = store.run(run_id)
            assert (run["status"], run["verdict"]) == ("failed", "AUDIT_FAILED")
            assert run["error"]["code"] == "audit_failed" and not run["needs_human_check"]
            assert store.article(f"ka-{number}")["retry"] == {
                "state": "scheduled", "attempts": 1, "max_attempts": 4,
                "next_retry_at": at(1), "reason": None}
            transport = httpx.ASGITransport(app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://testserver") as client:
                public = (await client.get(f"/api/runs/{run_id}")).json()
            assert public["record_id"] is None
            assert poller.consecutive_run_failures == number
        # Three different articles in a row: automatic audits switch themselves off.
        assert not poller.controls.effective.auto_audit_enabled
        assert poller.auto_audit_pause_reason == "repeated_run_failures"
        assert store.automatic_candidates(at(2))[0] == ["ka-1", "ka-2", "ka-3"]
