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


def _value_probability(token) -> float | None:
    """P(true) at one boolean value token, or None when it cannot be read safely.

    The chosen token must be a whole boolean (whitespace aside), so every counted alternative
    replaces the same value at the same JSON position. Alternatives are summed per value
    (" true" and "true" both count). A value missing from the top alternatives gets the
    largest mass it could still have (the smallest listed alternative, capped by the unlisted
    remainder). P(in) rises with each P(true), so this bound can only keep more articles in
    the audit, never close more. Any non-finite or positive log probability, or no listed
    mass for either value, makes the field unavailable.
    """
    if token is None or _get(token, "token", "").strip() not in ("true", "false"):
        return None
    alternatives = _get(token, "top_logprobs", []) or []
    masses = {"true": 0.0, "false": 0.0}
    listed = []
    for alternative in alternatives:
        lp = _get(alternative, "logprob")
        if not isinstance(lp, (int, float)) or not math.isfinite(lp) or lp > 0:
            return None
        listed.append(math.exp(lp))
        value = _get(alternative, "token", "").strip()
        if value in masses:
            masses[value] += math.exp(lp)
    if not listed or masses["true"] + masses["false"] == 0:
        return None
    if masses["true"] == 0:
        masses["true"] = min(min(listed), max(0.0, 1.0 - sum(listed)))
    if masses["false"] == 0:
        return 1.0
    return masses["true"] / (masses["true"] + masses["false"])


def field_probabilities(logprobs, answer: "RelevanceAnswer | None" = None) -> dict[str, float | None]:
    """Map each boolean's value start to its token, then normalize true/false mass.

    A field that appears more than once (for example inside an extra nested object), whose
    value starts inside a token that also holds JSON syntax, or whose emitted value differs
    from the validated answer gets no probability, so the article stays in the audit.
    """
    probabilities = dict.fromkeys(PROBABILITY_FIELDS)
    tokens = _get(logprobs, "content") or []
    spans = []
    offset = 0
    for token in tokens:
        piece = _get(token, "token", "")
        spans.append((offset, offset + len(piece), token))
        offset += len(piece)
    text = "".join(_get(token, "token", "") for token in tokens)
    matches = {}
    for match in re.finditer(r'"(\w+)"\s*:\s*(true|false)', text):
        if match.group(1) in probabilities:
            matches.setdefault(match.group(1), []).append(match)
    for field, found in matches.items():
        if len(found) != 1:
            continue
        match = found[0]
        if answer is not None and (match.group(2) == "true") != getattr(answer, field):
            continue
        span = next(((start, token) for start, end, token in spans
                     if start <= match.start(2) < end), None)
        if span is None or text[span[0]:match.start(2)].strip():
            continue
        probabilities[field] = _value_probability(span[1])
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
    return decide(result.data, field_probabilities(getattr(result, "logprobs", None), result.data),
                  cutoff=cutoff, system_prompt=agent.system_prompt)
