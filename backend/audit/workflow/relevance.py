"""Stage 3 — measured d3 screening; uncertainty keeps the article in the audit.

Step details record answers (each answer and normalized p_true), subject, exposure,
model_is_relevant (reference only), p_out, cutoff, decision, prompt_sha256 and method.
Missing answers after model failure are null, never invented booleans. Token logprobs
are used transiently; only the computed field probabilities belong in step details.
"""

import hashlib
import math
import re

from pydantic import BaseModel, Field

from audit.domain import Article
from audit.model import Agent, Model
from audit.search.fetch import prose_of
from audit.workflow import prompts

PLACEHOLDER_RELEVANCE_PROMPT = prompts.RELEVANCE_PROMPT
# Bound the prose head, rather than raw HTML that can start with navigation or scripts.
MAX_RELEVANCE_CHARS = 2000
# Keep looping or malformed answers within the existing per-call output budget.
RELEVANCE_MAX_TOKENS = 400
PROBABILITY_FIELDS = (
    "domestic_powerful_party", "exposes_powerful_party", "sensitive_subject",
)
METHOD = "d3-code-rule-v1"


class RelevanceAnswer(BaseModel):
    subject: str
    domestic_powerful_party: bool
    exposure: str
    exposes_powerful_party: bool
    sensitive_subject: bool
    is_relevant: bool


class RelevanceResult(BaseModel):
    """Code's decided scope, separate from the model's reference-only answer."""

    is_relevant: bool
    confidence: float | None = None
    reasoning: str
    details: dict = Field(default_factory=dict)


def prompt_sha256(system_prompt: str) -> str:
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()


def build_agent(
    model: Model, system_prompt: str = PLACEHOLDER_RELEVANCE_PROMPT,
) -> Agent[None, RelevanceAnswer]:
    return Agent(model, result_type=RelevanceAnswer, system_prompt=system_prompt)


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def field_probabilities(logprobs) -> dict[str, float | None]:
    """Map each boolean's character start to its token, then normalize true/false mass."""
    probabilities = dict.fromkeys(PROBABILITY_FIELDS)
    tokens = _get(logprobs, "content") or []
    text = "".join(_get(token, "token", "") for token in tokens)
    spans = []
    offset = 0
    for token in tokens:
        end = offset + len(_get(token, "token", ""))
        spans.append((offset, end, token))
        offset = end
    for match in re.finditer(r'"(\w+)"\s*:\s*(true|false)', text):
        field = match.group(1)
        if field not in probabilities:
            continue
        token = next((token for start, end, token in spans
                      if start <= match.start(2) < end), None)
        masses = {"true": 0.0, "false": 0.0}
        for alternative in _get(token, "top_logprobs", []) or []:
            value = _get(alternative, "token", "").strip()
            lp = _get(alternative, "logprob")
            if value in masses and isinstance(lp, (int, float)) and math.isfinite(lp) and lp <= 0:
                masses[value] += math.exp(lp)
        total = sum(masses.values())
        probabilities[field] = masses["true"] / total if total else None
    return probabilities


def decide(
    answer: RelevanceAnswer | None, probabilities: dict, *, cutoff: float = 0.90,
    system_prompt: str = PLACEHOLDER_RELEVANCE_PROMPT,
) -> RelevanceResult:
    """Only a complete set of measured probabilities can close the article."""
    p_out = None
    confidence = None
    if answer is None:
        decision = "kept_model_failed"
        explanation = "The relevance model failed; the article stays in the audit."
    elif any(probabilities.get(field) is None for field in PROBABILITY_FIELDS):
        decision = "kept_no_confidence"
        explanation = "Relevance confidence unavailable; the article stays in the audit."
    else:
        pp, ex, se = (probabilities[field] for field in PROBABILITY_FIELDS)
        p_in = 1 - (1 - pp * ex) * (1 - se)
        p_out = 1 - p_in
        closed = p_out >= cutoff
        decision = "closed" if closed else "kept"
        confidence = p_out if closed else p_in
        subject = answer.subject.rstrip(". ")
        explanation = (
            f"{'Closed' if closed else 'Not closed'}: P(out) {p_out:.2f} "
            f"is {'at or above' if closed else 'below'} the {cutoff:.0%} cutoff; "
            f"subject: {subject}; "
            f"exposure: {answer.exposure}"
        ).rstrip(". ") + "."
    details = {
        "answers": {field: {"answer": getattr(answer, field) if answer else None,
                            "p_true": probabilities.get(field)}
                    for field in PROBABILITY_FIELDS},
        "subject": answer.subject if answer else None,
        "exposure": answer.exposure if answer else None,
        "model_is_relevant": answer.is_relevant if answer else None,
        "p_out": p_out, "cutoff": cutoff, "decision": decision,
        "prompt_sha256": prompt_sha256(system_prompt), "method": METHOD,
    }
    return RelevanceResult(is_relevant=decision != "closed", confidence=confidence,
                           reasoning=explanation, details=details)


async def run(
    article: Article, agent: Agent[None, RelevanceAnswer], *, cutoff: float = 0.90,
) -> RelevanceResult:
    content = article.content or ""
    prose = prose_of(content) or content
    user_prompt = (
        f"URL: {article.url}\nTitle: {article.title}\n"
        f"Content:\n{prose[:MAX_RELEVANCE_CHARS]}"
    )
    try:
        result = await agent.run(user_prompt, model_settings={
            "temperature": 0, "logprobs": True, "top_logprobs": 10,
            "max_tokens": RELEVANCE_MAX_TOKENS,
        })
    except Exception:
        return decide(None, {}, cutoff=cutoff, system_prompt=agent.system_prompt)
    return decide(result.data, field_probabilities(getattr(result, "logprobs", None)),
                  cutoff=cutoff, system_prompt=agent.system_prompt)
