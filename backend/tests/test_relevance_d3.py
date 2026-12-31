"""Measured d3 relevance decisions, using fabricated provider responses only."""

import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import httpx
from openai import AsyncOpenAI, BadRequestError
import pytest
from relevance_helpers import AnswerAgent, answer, logprobs_for

from audit.config import Settings
from audit.db import Store
from audit.domain import Article, AuditRequest
from audit.engine import AuditEngine
from audit.model import JSON_SCHEMA_INSTRUCTION, trace
from audit.provenance import build_workflow
from audit.workflow import classification, relevance, related_removals, similarity, source, web_search
from audit.workflow.prompt_registry import DEFAULTS, REGISTRY, validation_codes
from audit.workflow.relevance_lists import POWERFUL_PARTIES, SENSITIVE_SUBJECTS

ARTICLE = Article(url="https://fictional.example/story", title="Fictional council report",
                  content="A fabricated council's spending report.")
PROMPT_SHA256 = "f6285b9277988b0c5c00e9028bf25c774e70eadeafa1f17b9d685867f2293f43"
DETAIL_KEYS = {"answers", "subject", "exposure", "model_is_relevant", "p_out", "cutoff",
               "decision", "prompt_sha256", "reference", "method", "exposure_not_none",
               "exposure_route"}


def test_prompt_bytes_and_single_reviewable_lists():
    prompt = DEFAULTS["relevance"]
    assert hashlib.sha256(prompt.encode()).hexdigest() == PROMPT_SHA256
    assert validation_codes("relevance", prompt) == []
    assert REGISTRY["relevance"].required_tokens == (
        "domestic_powerful_party", "exposes_powerful_party", "sensitive_subject",
        "exposure", '"none"', "GUARDRAIL")
    assert "GUARDRAIL — this is absolute" in prompt
    assert prompt.count(POWERFUL_PARTIES) == prompt.count(SENSITIVE_SUBJECTS) == 1
    root = Path(relevance.__file__).parent
    for path in root.glob("*.py"):
        if path.name != "relevance_lists.py":
            assert POWERFUL_PARTIES not in path.read_text()
            assert SENSITIVE_SUBJECTS not in path.read_text()


def test_prompt_hash_matches_seeded_database(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'audit.sqlite3'}")
    try:
        store.sync_prompt_defaults(DEFAULTS)
        assert store.active_prompts()["relevance"]["sha256"] == PROMPT_SHA256
    finally:
        store.close()


@pytest.mark.parametrize("p_out, decision", [(0.90, "closed"), (0.899999, "kept"),
                                             (0.900001, "closed")])
async def test_cutoff_boundary_with_consistent_answers(p_out, decision):
    # pp is zero, so the sensitive-subject probability alone sets P(out).
    data = answer(False)
    result = await relevance.run(ARTICLE, AnswerAgent(data, (0, 0.75, 1 - p_out)))
    assert result.details["decision"] == decision
    assert result.is_relevant == (decision != "closed")
    assert result.details["model_is_relevant"] is False
    assert result.details["p_out"] == pytest.approx(p_out)
    assert result.confidence == pytest.approx(p_out if decision == "closed" else 1 - p_out)
    assert set(result.details) == DETAIL_KEYS
    assert result.details["method"] == "d3-code-rule-v3"
    assert result.details["prompt_sha256"] == PROMPT_SHA256
    assert result.details["reference"] == relevance.article_reference(ARTICLE.url)
    assert all(set(row) == {"answer", "p_true"} for row in result.details["answers"].values())


def test_probabilities_sum_boolean_alternatives_and_map_split_keys():
    stream = logprobs_for(answer(), (0.2, 0.4, 0.6))
    # Leading whitespace belongs to the boolean's token in some real streams.
    for token in stream["content"]:
        if token["token"] in {"true", "false"}:
            token["token"] = " " + token["token"]
            token["top_logprobs"].append({"token": "trueish", "logprob": -30})
    assert relevance.field_probabilities(stream) == pytest.approx({
        **dict(zip(relevance.PROBABILITY_FIELDS, (0.2, 0.4, 0.6))), "exposure_not_none": None})
    # SDK objects and serialized dictionaries have identical semantics.
    objects = SimpleNamespace(content=[SimpleNamespace(
        token=token["token"], logprob=token["logprob"], top_logprobs=[SimpleNamespace(**alt)
        for alt in token["top_logprobs"]]) for token in stream["content"]])
    assert relevance.field_probabilities(objects) == relevance.field_probabilities(stream)


@pytest.mark.parametrize("kind", ["missing_field", "zero_mass", "underflow_mass", "no_logprobs", "no_content"])
def test_missing_probability(kind):
    stream = logprobs_for(answer())
    if kind == "missing_field":
        stream = {"content": [{"token": '{"domestic_powerful_party":true,"exposes_powerful_party":false}',
                                "top_logprobs": [{"token": "true", "logprob": -0.5}]}]}
    elif kind == "zero_mass":
        for token in stream["content"]:
            token["top_logprobs"] = [{"token": "other", "logprob": 0}]
    elif kind == "underflow_mass":
        for token in stream["content"]:
            token["top_logprobs"] = [{"token": value, "logprob": -10000}
                                     for value in ("true", "false")]
    else:
        stream = None if kind == "no_logprobs" else {"content": None}
    probabilities = relevance.field_probabilities(stream)
    assert any(value is None for value in probabilities.values())
    result = relevance.decide(answer(False), probabilities)
    assert result.is_relevant and result.confidence is None
    assert result.details["p_out"] is None
    assert result.details["decision"] == "kept_no_confidence"


def test_pp_and_ex_are_multiplied_before_union_with_sensitive_subject():
    result = relevance.decide(answer(), dict(zip(relevance.PROBABILITY_FIELDS, (0.2, 0.4, 0.6))))
    assert result.details["p_out"] == pytest.approx((1 - 0.2 * 0.4) * (1 - 0.6))
    assert result.details["exposure_route"] == pytest.approx(0.08)
    assert result.details["exposure_not_none"] is None


async def test_uncertain_false_party_answer_bounds_the_unmeasured_exposure_route():
    result = await relevance.run(ARTICLE, AnswerAgent(answer(False), (0.45, 0.002, 0.05)))
    assert result.is_relevant
    assert result.details["decision"] == "kept"
    assert result.details["exposure_route"] == pytest.approx(0.45)
    assert result.details["p_out"] == pytest.approx(0.5225)


@pytest.mark.parametrize("q, decision", [(0.001, "closed"), (0.45, "kept")])
async def test_none_exposure_bounds_the_unmeasured_non_none_branch(q, decision):
    data = answer(False).model_copy(update={"domestic_powerful_party": True})
    agent = AnswerAgent(data, (0.99, 0.001, 0.001))
    agent.logprobs = logprobs_for(data, (0.99, 0.001, 0.001), exposure_not_none=q)
    result = await relevance.run(ARTICLE, agent)
    assert result.details["exposure_not_none"] == pytest.approx(q)
    route = 0.99 * (q + (1 - q) * 0.001)
    assert result.details["exposure_route"] == pytest.approx(route)
    assert result.details["p_out"] == pytest.approx((1 - route) * 0.999)
    assert result.details["decision"] == decision


@pytest.mark.parametrize("kind", ["syntax_merged", "chosen_not_listed"])
async def test_unreadable_none_exposure_keeps_without_confidence(kind):
    data = answer().model_copy(update={"exposure": "none"})
    agent = AnswerAgent(data, (0.99, 0.001, 0.001))
    tokens = agent.logprobs["content"]
    index = next(i for i, token in enumerate(tokens) if token["token"] == "none")
    if kind == "syntax_merged":
        tokens[index]["token"] = tokens[index - 1]["token"] + tokens[index]["token"]
        tokens[index]["top_logprobs"][0]["token"] = tokens[index]["token"]
        del tokens[index - 1]
    else:
        tokens[index]["top_logprobs"][0]["token"] = "None"
    result = await relevance.run(ARTICLE, agent)
    assert result.is_relevant and result.confidence is None
    assert result.details["decision"] == "kept_no_confidence"
    assert result.details["exposure_not_none"] is None
    assert result.details["exposure_route"] is result.details["p_out"] is None


async def test_a_none_split_over_tokens_is_measured_along_its_path():
    data = answer().model_copy(update={"exposure": "none"})
    agent = AnswerAgent(data, (0.99, 0.001, 0.001))
    tokens = agent.logprobs["content"]
    index = next(i for i, token in enumerate(tokens) if token["token"] == "none")
    tokens[index]["token"] = tokens[index]["top_logprobs"][0]["token"] = "no"
    tokens.insert(index + 1, {"token": "ne", "logprob": math.log(0.9),
                              "top_logprobs": [{"token": "ne", "logprob": math.log(0.9)}]})
    result = await relevance.run(ARTICLE, agent)
    # P(none) is the path: P("no") x P("ne") x the certain closing quote.
    assert result.details["exposure_not_none"] == pytest.approx(1 - 0.999 * 0.9)
    assert result.details["decision"] == "kept"


async def test_invalid_active_prompt_keeps_without_calling_the_model():
    class InvalidAgent:
        system_prompt = "Fictional obsolete prompt"

        async def run(self, *args, **kwargs):
            pytest.fail("An invalid relevance prompt must never reach the model")

    result = await relevance.run(ARTICLE, InvalidAgent())
    assert result.is_relevant and result.confidence is None
    assert result.details["p_out"] is result.details["exposure_route"] is None
    assert result.details["decision"] == "kept_prompt_invalid"
    assert result.details["prompt_codes"] == validation_codes(
        "relevance", InvalidAgent.system_prompt)
    assert result.reasoning == (
        "The active relevance prompt does not define the current questions; "
        "the article stays in the audit.")
    assert InvalidAgent.system_prompt not in str(result)


def _one_exposure(token_text, alternatives, prefix=' "'):
    # The key, separator, opening quote, value and trailing syntax can be separate tokens.
    # The value token's own log probability is its listed one; forced syntax is certain.
    head = ('{"subject":"Fictional","domestic_powerful_party":true,"exposure":')
    tail = '","exposes_powerful_party":false,"sensitive_subject":false,"is_relevant":false}'
    own = next((a["logprob"] for a in alternatives if a.get("token") == token_text), -0.01)
    return {"content": [
        {"token": head, "top_logprobs": []},
        {"token": prefix, "top_logprobs": []},
        {"token": token_text, "logprob": own, "top_logprobs": alternatives},
        {"token": tail, "logprob": 0.0, "top_logprobs": [{"token": tail, "logprob": 0.0}]},
    ]}


def _set_tail(stream, logprob, *others):
    """Give the closing token its own probability, listed consistently, plus alternatives."""
    tail = stream["content"][3]
    tail["logprob"] = logprob
    tail["top_logprobs"] = [{"token": tail["token"], "logprob": logprob},
                            *({"token": token, "logprob": lp} for token, lp in others)]


def test_exposure_probability_counts_only_the_measured_path_and_complete_none_alternatives():
    # "None" alone could still continue ("Nonetheless"); 'None"' is complete. The quote is
    # already emitted, so ' "NONE",' here would be malformed JSON, not "none".
    alternatives = [{"token": token, "logprob": math.log(mass)} for token, mass in (
        ('none', 0.4), ('None"', 0.2), (' "NONE",', 0.1), ('None', 0.1),
        ('some', 0.05), ('local', 0.05), ('', 0.02), ('Some', 0.02), ('no', 0.01))]
    stream = _one_exposure('none', alternatives)
    assert relevance.field_probabilities(stream)["exposure_not_none"] == pytest.approx(0.4)


def test_a_quoted_complete_none_counts_only_when_the_emitted_token_carries_the_quote():
    after_quote = [{"token": "none", "logprob": math.log(0.55)},
                   {"token": '"none"', "logprob": math.log(0.45)}]
    assert relevance.field_probabilities(_one_exposure(
        "none", after_quote))["exposure_not_none"] == pytest.approx(0.45)
    with_quote = [{"token": ' "none', "logprob": math.log(0.55)},
                  {"token": ' "None",', "logprob": math.log(0.45)}]
    assert relevance.field_probabilities(_one_exposure(
        ' "none', with_quote, prefix=''))["exposure_not_none"] == pytest.approx(0.0, abs=1e-9)


def test_an_own_probability_that_disagrees_with_its_listed_one_is_unavailable():
    alternatives = [{"token": "none", "logprob": math.log(0.40)},
                    {"token": 'None"', "logprob": math.log(0.45)}]
    stream = _one_exposure("none", alternatives)
    stream["content"][2]["logprob"] = math.log(0.95)
    assert relevance.field_probabilities(stream)["exposure_not_none"] is None


def test_an_overfull_list_within_tolerance_is_normalized_before_q():
    alternatives = [{"token": "none", "logprob": math.log(0.6)},
                    {"token": 'None"', "logprob": math.log(0.35)},
                    {"token": "some", "logprob": math.log(0.0500005)}]
    stream = _one_exposure("none", alternatives)
    _set_tail(stream, math.log(0.5500001 / 0.6))
    q = relevance.field_probabilities(stream)["exposure_not_none"]
    assert q == pytest.approx(1 - (0.5500001 + 0.35) / 1.0000005, rel=1e-9)
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q})
    assert result.details["decision"] == "kept"


def test_answers_in_another_order_than_the_schema_leave_every_field_unavailable():
    # exposes_powerful_party written first, unsure (0.45), then party and the rest.
    data = answer(False)
    in_order = relevance.field_probabilities(logprobs_for(data, (0.001, 0.45, 0.001)), data)
    assert in_order["exposes_powerful_party"] == pytest.approx(0.45)
    fields = list(relevance.RelevanceAnswer.model_fields)
    order = [fields[3], *fields[:3], *fields[4:]]

    values = {key: getattr(data, key) for key in order}

    class Reordered:  # the same answer, serialized in another key order
        def model_dump(self):
            return values

        def model_dump_json(self):
            return json.dumps(values, separators=(",", ":"))

    stream = logprobs_for(Reordered(), (0.45, 0.001, 0.001))
    text = "".join(token["token"] for token in stream["content"])
    assert text.index("exposes_powerful_party") < text.index("domestic_powerful_party")
    probabilities = relevance.field_probabilities(stream, data)
    assert all(value is None for value in probabilities.values())


def test_an_own_probability_within_tolerance_never_erases_unlisted_mass():
    alternatives = [{"token": "none", "logprob": math.log(0.5499995)},
                    {"token": 'None"', "logprob": math.log(0.45)}]
    stream = _one_exposure("none", alternatives)
    stream["content"][2]["logprob"] = math.log(0.55)
    q = relevance.field_probabilities(stream)["exposure_not_none"]
    assert q > 0
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q}, cutoff=1.0)
    assert result.details["decision"] == "kept"


@pytest.mark.parametrize("alternatives", [
    [{"token": "none", "logprob": 0.0}],
    [{"token": "none", "logprob": math.log(0.75)}, {"token": 'None"', "logprob": math.log(0.25)}],
])
def test_a_tiny_continuation_doubt_never_rounds_to_a_certain_none(alternatives):
    stream = _one_exposure("none", alternatives)
    _set_tail(stream, -1e-20)
    q = relevance.field_probabilities(stream)["exposure_not_none"]
    assert q > 0
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q}, cutoff=1.0)
    assert result.details["decision"] == "kept"


@pytest.mark.parametrize("word", ["nonetheless", "nonexistent", "None2", "none_of",
                                  "none; allegation", 'none".'])
def test_words_that_only_start_with_none_count_as_possible_exposure(word):
    alternatives = [{"token": "none", "logprob": math.log(0.55)},
                    {"token": word, "logprob": math.log(0.45)}]
    q = relevance.field_probabilities(_one_exposure("none", alternatives))["exposure_not_none"]
    assert q == pytest.approx(0.45)


def test_none_with_trailing_syntax_still_counts_as_none():
    alternatives = [{"token": "none", "logprob": math.log(0.9)},
                    {"token": 'none",', "logprob": math.log(0.05)},
                    {"token": "some", "logprob": math.log(0.05)}]
    q = relevance.field_probabilities(_one_exposure("none", alternatives))["exposure_not_none"]
    assert q == pytest.approx(0.05)


def test_an_unsure_continuation_after_a_sure_none_counts_as_possible_exposure():
    # "none" is certain, but the closing quote only 0.55 likely ("theless" could follow).
    stream = _one_exposure("none", [{"token": "none", "logprob": 0.0}])
    _set_tail(stream, math.log(0.55), ("theless", math.log(0.45)))
    q = relevance.field_probabilities(stream)["exposure_not_none"]
    assert q == pytest.approx(0.45)
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (0.99, 0.001, 0.001)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q})
    assert result.details["decision"] == "kept"


def test_a_continuation_whose_alternatives_contradict_its_own_probability_is_unavailable():
    # The closing token claims certainty but lists only 0.55 for itself.
    stream = _one_exposure("none", [{"token": "none", "logprob": 0.0}])
    tail = stream["content"][3]
    tail["top_logprobs"] = [{"token": tail["token"], "logprob": math.log(0.55)},
                            {"token": "theless", "logprob": math.log(0.45)}]
    assert relevance.field_probabilities(stream)["exposure_not_none"] is None


def test_an_own_and_listed_disagreement_below_rounding_still_leaves_doubt():
    alternatives = [{"token": "none", "logprob": math.log(0.5)},
                    {"token": 'None"', "logprob": math.log(0.5)}]
    stream = _one_exposure("none", alternatives)
    stream["content"][2]["logprob"] = math.nextafter(math.log(0.5), -math.inf)
    q = relevance.field_probabilities(stream)["exposure_not_none"]
    assert q > 0
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q}, cutoff=1.0)
    assert result.details["decision"] == "kept"


def test_complete_alternatives_that_round_to_one_never_prove_an_exact_none():
    alternatives = [{"token": "none", "logprob": math.log(0.51)},
                    {"token": 'None"', "logprob": math.log(0.01)},
                    {"token": 'NONE"', "logprob": math.log(0.48)}]
    q = relevance.field_probabilities(_one_exposure("none", alternatives))["exposure_not_none"]
    assert q > 0
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q}, cutoff=1.0)
    assert result.details["decision"] == "kept"


def test_a_continuation_without_listed_alternatives_is_unavailable():
    stream = _one_exposure("none", [{"token": "none", "logprob": 0.0}])
    stream["content"][3]["top_logprobs"] = []
    assert relevance.field_probabilities(stream)["exposure_not_none"] is None


def test_an_unmeasured_continuation_token_makes_the_exposure_unavailable():
    stream = _one_exposure("none", [{"token": "none", "logprob": 0.0}])
    del stream["content"][3]["logprob"]
    assert relevance.field_probabilities(stream)["exposure_not_none"] is None


def test_exposure_that_differs_from_the_validated_answer_leaves_every_field_unavailable():
    measured = answer(relevant=True).model_copy(update={"exposure": "none",
                                                         "exposes_powerful_party": False})
    stream = logprobs_for(measured, (0.99, 0.001, 0.001), exposure_not_none=0.45)
    validated = measured.model_copy(update={"exposure": "Fictional allegation."})
    probabilities = relevance.field_probabilities(stream, validated)
    assert all(value is None for value in probabilities.values())
    assert relevance.decide(validated, probabilities).details["decision"] == "kept_no_confidence"


def test_exposure_probability_accepts_an_opening_quote_in_the_value_token():
    alternatives = [{"token": ' "none', "logprob": math.log(0.95)},
                    {"token": ' "some', "logprob": math.log(0.05)}]
    stream = _one_exposure(' "none', alternatives, prefix='')
    assert relevance.field_probabilities(stream)["exposure_not_none"] == pytest.approx(0.05)


@pytest.mark.parametrize("alternatives", [
    [{"token": "none", "logprob": -0.01}, {"token": "some", "logprob": -0.5}],
    [{"token": "None", "logprob": -0.01}],
    [{"token": "none", "logprob": -10000.0}],
    *[[{"token": "none", "logprob": -0.01}, {"token": "some", "logprob": bad}]
      for bad in (float("nan"), float("inf"), float("-inf"), 0.5, None, "bad")],
])
def test_invalid_exposure_distribution_is_unavailable(alternatives):
    assert relevance.field_probabilities(_one_exposure(
        'none', alternatives))["exposure_not_none"] is None


@pytest.mark.parametrize("own", [float("nan"), float("inf"), float("-inf"), 0.3, None, "bad"])
def test_invalid_exposure_own_logprob_is_unavailable(own):
    stream = _one_exposure('none', [{"token": "none", "logprob": 0.0}])
    stream["content"][2]["logprob"] = own
    assert relevance.field_probabilities(stream)["exposure_not_none"] is None


@pytest.mark.parametrize("other", [-15.0, -2000.0])
def test_exposure_other_mass_keeps_a_positive_floor_when_none_mass_rounds_to_one(other):
    alternatives = [{"token": "none", "logprob": 0.0}, {"token": "some", "logprob": other}]
    q = relevance.field_probabilities(_one_exposure('none', alternatives))["exposure_not_none"]
    assert q > 0
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": "none"}),
                              {**probabilities, "exposure_not_none": q}, cutoff=1.0)
    assert result.details["decision"] == "kept"


def test_none_exposure_probability_requires_the_same_flat_object_validation():
    stream = _one_exposure('none', [{"token": "none", "logprob": -0.01}])
    stream["content"][-1]["token"] = stream["content"][-1]["token"][:-1] + ',"extra":{}}'
    assert set(relevance.field_probabilities(stream).values()) == {None}


@pytest.mark.parametrize("exposure", ['None', '"none".', "'none'."])
def test_exposure_none_decision_normalizes_case_quotes_and_periods(exposure):
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (0.99, 0.001, 0.001)))
    result = relevance.decide(answer().model_copy(update={"exposure": exposure}), probabilities)
    assert result.details["decision"] == "kept_no_confidence"


def test_false_party_needs_all_three_measurements_even_when_exposure_is_unmeasured():
    for missing in relevance.PROBABILITY_FIELDS:
        probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (0.001, 0.001, 0.001)))
        probabilities[missing] = None
        result = relevance.decide(answer(False), probabilities)
        assert result.details["decision"] == "kept_no_confidence"


@pytest.mark.parametrize("exposure", ["Fictional criticism.", "none"])
def test_cutoff_one_preserves_positive_exposure_route_when_product_underflows(exposure):
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1e-200, 1e-200, 0.0)))
    result = relevance.decide(answer().model_copy(update={"exposure": exposure}),
                              {**probabilities, "exposure_not_none": 0.0}, cutoff=1.0)
    assert result.details["exposure_route"] > 0
    assert result.details["decision"] == "kept"


def test_certain_none_exposure_can_close_at_cutoff_one():
    probabilities = dict(zip(relevance.PROBABILITY_FIELDS, (1.0, 0.0, 0.0)))
    result = relevance.decide(answer(False).model_copy(update={"domestic_powerful_party": True}),
                              {**probabilities, "exposure_not_none": 0.0}, cutoff=1.0)
    assert result.details["exposure_route"] == 0
    assert result.details["decision"] == "closed"


@pytest.mark.parametrize("value", ["0.5", "0.1", "1.00001", "nan", "inf", "-inf", "bad", ""])
def test_invalid_cutoff_rejected_at_startup(monkeypatch, tmp_path, value):
    monkeypatch.setattr("audit.config.load_dotenv", lambda **kw: None)
    monkeypatch.setenv("RUN_MODE", "live")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RELEVANCE_CLOSE_CUTOFF", value)
    with pytest.raises(ValueError, match="RELEVANCE_CLOSE_CUTOFF"):
        Settings.from_env()


@pytest.mark.parametrize("value", [0.50001, 0.90, 1.0])
def test_valid_cutoff_reaches_engine_config(monkeypatch, tmp_path, value):
    monkeypatch.setattr("audit.config.load_dotenv", lambda **kw: None)
    monkeypatch.setenv("RUN_MODE", "live")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RELEVANCE_CLOSE_CUTOFF", str(value))
    config = Settings.from_env()
    assert config.relevance_close_cutoff == config.engine_config()["relevance_close_cutoff"] == value


@pytest.mark.parametrize("mode", [
    "success", "no_logprobs", "model_error", "invalid_json", "probability_error"])
async def test_real_adapter_and_graph_contract(monkeypatch, tmp_path, mode):
    requests = []
    prompt = DEFAULTS["relevance"] + "\nFictional active revision."
    data = answer(False)

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if mode == "model_error":
            raise RuntimeError("Private failure body must never be retained")
        choice = {"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": "{invalid" if mode == "invalid_json" else data.model_dump_json()}}
        if mode != "no_logprobs":
            choice["logprobs"] = logprobs_for(data, (0, 0.5, 0.2))
        return httpx.Response(200, json={"id": "fictional", "object": "chat.completion",
                                       "created": 0, "model": body["model"], "choices": [choice]})

    client = AsyncOpenAI(base_url="https://model.example/v1", api_key="fictional",
                         max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    config = Settings(data_dir=tmp_path, model_enabled=True, model_name="fictional",
                      temperature=1.2, relevance_close_cutoff=0.75, model_provider="openai_compatible",
                      response_format="json_schema").engine_config()
    engine = AuditEngine(config, client=client)
    reached = []

    async def cls(*args, **kwargs):
        return classification.ClassificationOutcome(explanation="Fictional classification")

    async def sim(*args, **kwargs):
        return similarity.SimilarityEvidence(reason="No fictional relocation")

    async def related(*args, **kwargs):
        return related_removals.RelatedRemovalsEvidence(flag=mode == "success", reason="Fictional pattern")

    async def src(*args, **kwargs):
        reached.append("source")
        return source.SourceEvidence(reasoning="Fictional source")

    async def web(*args, **kwargs):
        reached.append("web_search")
        return web_search.WebSearchEvidence(reasoning="No fictional match")

    for module, fn in ((classification, cls), (similarity, sim), (related_removals, related),
                       (source, src), (web_search, web)):
        monkeypatch.setattr(module, "run", fn)
    if mode == "probability_error":
        # An exception escaping relevance.run reaches the engine's own fallback.
        def broken(*args, **kwargs):
            raise ValueError("Fictional unreadable probabilities")
        monkeypatch.setattr(relevance, "field_probabilities", broken)
    engine.agents = SimpleNamespace(
        classification=None, relevance=relevance.build_agent(engine.model_descriptor("fictional"), prompt),
        related_removals=None, source=None, web_search=None)
    try:
        result = await engine.run(AuditRequest(removed_article=ARTICLE))
    finally:
        await engine.close()
    # Relevance is the only step here that calls the model: without its answer there is none.
    assert result["response"]["verdict"] == (
        "AUDIT_FAILED" if mode in {"model_error", "invalid_json"} else "INCONCLUSIVE")
    assert reached == ["source", "web_search"]
    assert all(step["status"] == "completed" for step in result["steps"])
    step = result["steps"][2]
    details = step["output"]["details"]
    assert set(details) == DETAIL_KEYS
    assert details["prompt_sha256"] == relevance.prompt_sha256(prompt)
    assert details["cutoff"] == step["input"]["cutoff"] == 0.75
    assert step["input"]["prompt_sha256"] == details["prompt_sha256"]
    reference = hashlib.sha256(ARTICLE.url.encode("utf-8")).hexdigest()[:16]
    assert details["reference"] == step["input"]["reference"] == reference
    workflow = build_workflow(engine.public_config)
    assert workflow["definition"]["settings"]["relevance_close_cutoff"] == 0.75
    body = requests[0]
    assert body["messages"][0] == {
        "role": "system", "content": f"Reference: {reference}\n\n{prompt}"}
    assert (body["temperature"], body["logprobs"], body["top_logprobs"], body["max_tokens"]) == (
        0, True, 10, relevance.RELEVANCE_MAX_TOKENS)
    schema = body["response_format"]["json_schema"]
    assert schema["name"] == "RelevanceAnswer"
    assert schema["schema"] == relevance.RelevanceAnswer.model_json_schema()
    assert list(schema["schema"]["properties"]) == [
        "subject", "domestic_powerful_party", "exposure", "exposes_powerful_party",
        "sensitive_subject", "is_relevant"]
    assert "Private failure body" not in str(result)
    if mode == "success":
        assert details["p_out"] == pytest.approx(0.8)
        assert details["decision"] == "closed"  # Configured .75, rather than default .90.
        assert result["steps"][3]["output"]["details"]["kept_in_scope"] is True
        assert step["output"]["outcome"] == "fail"
    else:
        assert step["output"]["outcome"] == "inconclusive"
        assert step["output"]["confidence"] is None
        assert details["p_out"] is None
        assert result["steps"][3]["output"]["details"]["kept_in_scope"] is False
        assert details["decision"] == ("kept_no_confidence" if mode == "no_logprobs" else "kept_model_failed")
    if mode in {"success", "invalid_json"}:
        assert step["model_calls"][0]["raw_completion"]["choices"][0]["logprobs"] == "omitted"
    assert "top_logprobs" not in str(step["model_calls"][0]["raw_completion"])


@pytest.mark.parametrize("mode", ["json_schema", "json_object", "auto"])
@pytest.mark.parametrize("override", [None, "", "Reference: fabricated\n\nPer-call rules"])
async def test_adapter_system_override_is_call_local_and_survives_fallback(mode, override):
    calls = []
    data = answer()
    response = SimpleNamespace(
        model="fictional", usage=None,
        choices=[SimpleNamespace(message=SimpleNamespace(content=data.model_dump_json()))],
        model_dump=lambda **kw: {})

    async def create(**kwargs):
        calls.append(kwargs)
        if mode == "auto" and len(calls) == 1:
            rejected = httpx.Response(
                400, request=httpx.Request("POST", "https://model.example/v1"))
            raise BadRequestError("Unsupported schema", response=rejected, body=None)
        return response

    model = SimpleNamespace(
        name="fictional", max_tokens=1000, temperature=1, thinking_control="none",
        response_format=mode, client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    agent = relevance.build_agent(model, "Template rules")
    kwargs = {} if override is None else {"system_prompt": override}
    await agent.run("Fictional article", **kwargs)
    system = "Template rules" if override is None else override
    instruction = JSON_SCHEMA_INSTRUCTION + json.dumps(
        relevance.RelevanceAnswer.model_json_schema(), sort_keys=True)
    assert len(calls) == (2 if mode == "auto" else 1)
    for call in calls:
        suffix = instruction if call["response_format"]["type"] == "json_object" else ""
        assert call["messages"] == [
            {"role": "system", "content": system + suffix},
            {"role": "user", "content": "Fictional article"}]
    await agent.run("Next fictional article")
    suffix = instruction if mode in {"json_object", "auto"} else ""
    assert calls[-1]["messages"][0]["content"] == "Template rules" + suffix
    assert agent.system_prompt == "Template rules"


async def test_adapter_returns_logprobs_without_retaining_them_in_trace():
    # Graph contract above exercises SDK objects; this also checks the adapter return value.
    data = answer()
    probs = logprobs_for(data)
    response = SimpleNamespace(
        model="fictional", usage=None,
        choices=[SimpleNamespace(message=SimpleNamespace(content=data.model_dump_json()), logprobs=probs)],
        model_dump=lambda **kw: {"choices": [{"logprobs": probs}]})

    async def create(**kwargs):
        return response

    model = SimpleNamespace(name="fictional", max_tokens=1000, temperature=1,
                            thinking_control="none", client=SimpleNamespace(
                                chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    events = []
    token = trace.set(events)
    try:
        result = await relevance.build_agent(model).run("Fictional article", model_settings={"logprobs": True})
    finally:
        trace.reset(token)
    assert result.logprobs is probs
    assert events[0]["raw_completion"]["choices"][0]["logprobs"] == "omitted"


def _one_field(token_text, alternatives, key_close='":'):
    """A fabricated, complete answer whose sensitive_subject value is one real stream token."""
    head = ('{"subject":"Fictional","domestic_powerful_party":false,"exposure":"none",'
            '"exposes_powerful_party":false,"sensitive_subject' + key_close)
    return {"content": [{"token": head, "top_logprobs": []},
                        {"token": token_text, "logprob": -0.01, "top_logprobs": alternatives},
                        {"token": ',"is_relevant":false}', "top_logprobs": []}]}


def test_everything_not_clearly_false_counts_as_possibly_true():
    import math
    alternatives = [{"token": " false", "logprob": math.log(0.9)},
                    {"token": "false", "logprob": math.log(0.05)},
                    {"token": " null", "logprob": math.log(0.01)}]
    p = relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"]
    # Only the two false variants are certain: the 0.01 null and the 0.04 unlisted may be true.
    assert p == pytest.approx(0.05)


def test_syntax_bearing_true_alternative_is_not_ignored():
    import math
    alternatives = [{"token": " false", "logprob": math.log(0.9)},
                    {"token": "true,", "logprob": math.log(0.1)}]
    p = relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"]
    assert p == pytest.approx(0.1)


@pytest.mark.parametrize("alternatives", [
    [{"token": " false", "logprob": -0.01}, {"token": " true", "logprob": -0.5}],  # mass above one
    [{"token": "false", "logprob": -0.01}],                                        # chosen not listed
    [{"token": " false", "logprob": -10000.0}],                                   # chosen has no mass
])
def test_inconsistent_distribution_is_unavailable(alternatives):
    assert relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"] is None


def test_cutoff_one_closes_only_on_exactly_zero_in_scope_probability():
    tiny = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, 1e-17)))  # rounds P(out) to 1.0
    assert relevance.decide(answer(False), tiny, cutoff=1.0).details["decision"] == "kept"
    zero = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, 0.0)))
    assert relevance.decide(answer(False), zero, cutoff=1.0).details["decision"] == "closed"


def test_no_false_alternative_means_certain_true():
    p = relevance.field_probabilities(_one_field(" true", [{"token": " true", "logprob": -0.01}]))
    assert p["sensitive_subject"] == 1.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0.5])
def test_non_finite_or_positive_logprob_makes_the_field_unavailable(bad):
    alternatives = [{"token": " false", "logprob": -0.01}, {"token": " true", "logprob": bad}]
    assert relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"] is None


def test_value_token_holding_json_syntax_is_unavailable():
    # Alternatives to '":false' replace the separator too, so they are not the other boolean.
    stream = _one_field('":false', [{"token": '":false', "logprob": -0.01},
                                     {"token": "true", "logprob": -5}],
                        key_close="")
    assert relevance.field_probabilities(stream)["sensitive_subject"] is None


def test_repeated_field_in_a_nested_object_is_unavailable():
    alternatives = [{"token": " false", "logprob": -0.01}, {"token": " true", "logprob": -5}]
    stream = {"content": [
        {"token": '{"sensitive_subject":', "top_logprobs": []},
        {"token": " true", "top_logprobs": [{"token": " true", "logprob": -0.01}]},
        {"token": ',"extra":{"sensitive_subject":', "top_logprobs": []},
        {"token": " false", "top_logprobs": alternatives},
        {"token": "}}", "top_logprobs": []}]}
    assert relevance.field_probabilities(stream)["sensitive_subject"] is None


def test_emitted_value_must_match_the_validated_answer():
    stream = logprobs_for(answer(), (0.2, 0.4, 0.6))
    validated = answer()
    flipped = validated.model_copy(update={"sensitive_subject": not validated.sensitive_subject})
    assert relevance.field_probabilities(stream, validated)["sensitive_subject"] == pytest.approx(0.6)
    assert relevance.field_probabilities(stream, flipped)["sensitive_subject"] is None


def test_listed_non_false_mass_is_a_floor_even_when_the_list_rounds_above_one():
    alternatives = [{"token": " false", "logprob": 0.0}, {"token": " true", "logprob": -15}]
    p = relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"]
    assert p > 0
    zero = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, p)))
    assert relevance.decide(answer(False), zero, cutoff=1.0).details["decision"] == "kept"


async def test_quoted_booleans_are_a_model_error_not_probabilities_from_a_nested_object():
    raw = ('{"subject":"Fictional","domestic_powerful_party":"false","exposure":"none",'
           '"exposes_powerful_party":"false","sensitive_subject":"false","is_relevant":"false",'
           '"extra":{"domestic_powerful_party": false,"exposes_powerful_party": false,'
           '"sensitive_subject": false}}')
    with pytest.raises(Exception):
        relevance.RelevanceAnswer.model_validate_json(raw)


def test_extra_or_escaped_keys_leave_every_field_unavailable():
    base = answer()
    stream = logprobs_for(base, (0.2, 0.4, 0.6))
    stream["content"][-1]["token"] = stream["content"][-1]["token"][:-1] + ',"extra":{}}'
    assert set(relevance.field_probabilities(stream, base).values()) == {None}
    escaped = logprobs_for(base, (0.2, 0.4, 0.6))
    for token in escaped["content"]:
        token["token"] = token["token"].replace("domestic_", "\\u0064omestic_")
    assert set(relevance.field_probabilities(escaped, base).values()) == {None}


def test_cutoff_one_needs_each_route_exactly_zero_even_when_products_underflow():
    tiny = dict(zip(relevance.PROBABILITY_FIELDS, (1e-200, 1e-200, 0.0)))
    assert relevance.decide(answer(False), tiny, cutoff=1.0).details["decision"] == "kept"


def test_underflowed_non_false_mass_still_counts():
    alternatives = [{"token": " false", "logprob": 0.0}, {"token": " true", "logprob": -2000.0}]
    p = relevance.field_probabilities(_one_field(" false", alternatives))["sensitive_subject"]
    assert p > 0


def test_escaped_duplicate_key_leaves_every_field_unavailable():
    alternatives = [{"token": " false", "logprob": -0.001}, {"token": " true", "logprob": -7}]
    stream = _one_field(" false", alternatives)
    stream["content"][-1]["token"] = ',"sensitive_\\u0073ubject": false}'
    assert set(relevance.field_probabilities(stream).values()) == {None}


def test_explanations_agree_with_the_decision_at_the_edges():
    near = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, 0.1000001)))  # P(out) 0.8999999
    kept = relevance.decide(answer(False), near, cutoff=0.90)
    assert kept.details["decision"] == "kept" and "0.899 is below the 0.9 cutoff" in kept.reasoning
    tiny = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, 1e-17)))
    edge = relevance.decide(answer(False), tiny, cutoff=1.0)
    assert edge.details["decision"] == "kept" and "only at exactly zero" in edge.reasoning
    assert "below" not in edge.reasoning


@pytest.mark.parametrize("cutoff, p_out", [(0.904, 0.903), (0.9045, 0.9044), (0.9000001, 0.9),
                                           (0.95, 0.9499999), (0.904, 0.904), (0.99, 0.991),
                                           (0.90000000004, 0.9)])
def test_explanation_matches_the_comparison_at_non_default_cutoffs(cutoff, p_out):
    import re
    probs = dict(zip(relevance.PROBABILITY_FIELDS, (0.0, 0.0, 1 - p_out)))
    result = relevance.decide(answer(False), probs, cutoff=cutoff)
    shown, limit = (float(x) for x in re.search(r"([\d.]+) is .*?([\d.]+) cutoff", result.reasoning).groups())
    if result.details["decision"] == "closed":
        assert shown >= limit
    else:
        assert shown < limit


@pytest.mark.parametrize("own", [float("nan"), float("inf"), float("-inf"), 0.3, "bad", None])
def test_invalid_chosen_token_logprob_makes_the_field_unavailable(own):
    alternatives = [{"token": " false", "logprob": -0.01}, {"token": " true", "logprob": -6}]
    stream = _one_field(" false", alternatives)
    stream["content"][1]["logprob"] = own
    assert relevance.field_probabilities(stream)["sensitive_subject"] is None


def test_missing_chosen_token_logprob_makes_the_field_unavailable():
    stream = _one_field(" false", [{"token": " false", "logprob": 0.0}])
    del stream["content"][1]["logprob"]
    assert relevance.field_probabilities(stream)["sensitive_subject"] is None


@pytest.mark.parametrize("updates,decision", [
    ({"exposes_powerful_party": True}, "kept_contradiction"),
    ({"sensitive_subject": True}, "kept_contradiction"),
    ({"is_relevant": True}, "kept_contradiction"),
    ({"exposure": "none (routine report)"}, "kept_exposure_text"),
    ({"exposure": "yok"}, "kept_exposure_text"),
    ({"exposure": "None"}, "kept_exposure_text"),
    ({"exposure": "none."}, "kept_exposure_text"),
    ({"exposure": "No allegation stated"}, "kept_exposure_text"),
    ({}, "closed"),
])
async def test_written_answers_can_only_veto_a_close(updates, decision):
    data = answer(False).model_copy(update=updates)
    agent = AnswerAgent(data, (0.03, 0.02, 0.01))
    measured = relevance.field_probabilities(agent.logprobs, data)
    direct = relevance.decide(data, measured)
    called = await relevance.run(ARTICLE, agent)
    for result in (direct, called):
        assert result.details["decision"] == decision
        assert result.details["p_out"] == pytest.approx(0.9603)
        assert result.details["exposure_route"] == pytest.approx(0.03)
        assert result.is_relevant is (decision != "closed")
        if decision != "closed":
            assert result.confidence is None
            assert "Not closed" in result.reasoning
        if decision == "kept_contradiction":
            assert f"contradict a close ({next(iter(updates))})" in result.reasoning
        if decision == "kept_exposure_text":
            assert f'only the exact word "none" can close, not "{updates["exposure"]}"' in (
                result.reasoning)


def test_prompt_requires_the_quoted_none_word():
    changed = DEFAULTS["relevance"].replace('"none"', '"yok"')
    assert validation_codes("relevance", changed) == ['missing_token:"none"']


def test_a_token_stream_with_another_is_relevant_supplies_no_probabilities():
    data = answer(False)
    stream = logprobs_for(data.model_copy(update={"is_relevant": True}), (0.03, 0.02, 0.01))
    assert set(relevance.field_probabilities(stream, data).values()) == {None}
