"""Stage 3 — measured screening; uncertainty keeps the article in the audit.

Step details record answers (each answer and normalized p_true), subject, exposure,
exposure_not_none, exposure_route, model_is_relevant (can veto a close), p_out, cutoff,
decision, prompt_sha256, reference and method. Written true exposure, sensitive-subject
or relevance answers veto a close, as does exposure text other than the exact word "none"
(written exactly so). These answers can never cause a close.
Missing answers after model failure are null, never invented booleans. Token logprobs
are used transiently; only the computed field probabilities belong in step details.
"""

import hashlib
import json
import math
import re

from pydantic import BaseModel, Field, StrictBool

from audit.domain import Article
from audit.model import Agent, Model
from audit.search.fetch import prose_of
from audit.workflow import prompt_registry, prompts

PLACEHOLDER_RELEVANCE_PROMPT = prompts.RELEVANCE_PROMPT
# Bound the prose head, rather than raw HTML that can start with navigation or scripts.
MAX_RELEVANCE_CHARS = 2000
# Keep looping or malformed answers within the existing per-call output budget.
RELEVANCE_MAX_TOKENS = 400
ARTICLE_REFERENCE_LENGTH = 16
PROBABILITY_FIELDS = (
    "domestic_powerful_party", "exposes_powerful_party", "sensitive_subject",
)
METHOD = "d3-code-rule-v3"


class RelevanceAnswer(BaseModel):
    # Strict booleans: a quoted "false" is a model error (article kept), never coerced, so a
    # probability can only come from a real boolean value token.
    subject: str
    domestic_powerful_party: StrictBool
    exposure: str
    exposes_powerful_party: StrictBool
    sensitive_subject: StrictBool
    is_relevant: StrictBool


class RelevanceResult(BaseModel):
    """Code's decided scope; the model's answer can veto a close, never cause one."""

    is_relevant: bool
    confidence: float | None = None
    reasoning: str
    details: dict = Field(default_factory=dict)


def prompt_sha256(system_prompt: str) -> str:
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()


def article_reference(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:ARTICLE_REFERENCE_LENGTH]


def call_system_prompt(system_prompt: str, reference: str) -> str:
    # Local servers ignore cache_prompt: false; prefix reuse shifts temperature-0
    # probabilities. An article-specific system prefix prevents cross-article reuse.
    return f"Reference: {reference}\n\n{system_prompt}"


def build_agent(
    model: Model, system_prompt: str = PLACEHOLDER_RELEVANCE_PROMPT,
) -> Agent[None, RelevanceAnswer]:
    return Agent(model, result_type=RelevanceAnswer, system_prompt=system_prompt)


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


# Listed alternatives may round to slightly more than one in total.
MASS_TOLERANCE = 1e-6
_SMALLEST_MASS = math.ulp(0.0)


def _value_probability(token) -> float | None:
    """P(true) at one boolean value token, or None when it cannot be read safely.

    Conservative by construction: P(true) = 1 - (listed mass of alternatives that begin with
    "false"). Everything else (true variants, prefixes, syntax-bearing tokens, unlisted mass)
    counts as possibly true. P(in) rises with each P(true), so this can only keep more
    articles in the audit. The chosen token must be a whole boolean (whitespace aside) and
    appear among its own alternatives with positive mass; any non-finite or positive log
    probability (its own or an alternative's), or listed mass above one, makes the field
    unavailable.
    """
    chosen = _get(token, "token", "") if token is not None else ""
    if chosen.strip() not in ("true", "false"):
        return None
    own = _get(token, "logprob")
    if not isinstance(own, (int, float)) or not math.isfinite(own) or own > 0:
        return None
    false_mass = other_mass = total = 0.0
    chosen_listed = False
    for alternative in _get(token, "top_logprobs", []) or []:
        lp = _get(alternative, "logprob")
        if not isinstance(lp, (int, float)) or not math.isfinite(lp) or lp > 0:
            return None
        text = _get(alternative, "token", "")
        # A finite log probability is a positive mass even when exp() underflows.
        raw = math.exp(lp)
        mass = max(raw, _SMALLEST_MASS)
        total += mass
        chosen_listed = chosen_listed or (text == chosen and raw > 0)
        if text.lstrip().startswith("false"):
            false_mass += mass
        else:
            other_mass += mass
    if not chosen_listed or total > 1 + MASS_TOLERANCE:
        return None
    # Within the rounding tolerance the listed mass can exceed one; P(true) never falls below
    # the listed share of the alternatives that are not clearly false.
    return min(1.0, max(1.0 - false_mass, other_mass / total))


def _is_none_exposure(value) -> bool:
    return isinstance(value, str) and value.strip().strip('"\'.').lower() == "none"


# A first-token alternative that is the whole value "none" by itself: the same opening syntax
# as the emitted token, the word, an optional period, the closing quote, then only JSON syntax.
# Its continuation needs no measuring.
_COMPLETE_NONE_AFTER_QUOTE = re.compile(r'none\.?"[\s,}]*')
_COMPLETE_NONE_WITH_QUOTE = re.compile(r'\s*"none\.?"[\s,}]*')


def _valid_logprob(lp) -> bool:
    return isinstance(lp, (int, float)) and math.isfinite(lp) and lp <= 0


def _path_token(token, complete=None):
    """One emitted token on the exposure path, read conservatively.

    Returns (p_chosen, complete_mass, floor) or None when the token cannot be read: its own and
    every listed log probability must be finite and at most zero, the emitted token must be
    listed with the same probability as its own (within the rounding tolerance), and the listed
    mass may exceed one only by that tolerance. The emitted token's probability is the smaller
    of its own and listed value, normalized by a listed total above one, so rounding can only
    raise the doubt. ``floor`` is a positive lower bound on the doubt this token leaves.
    """
    own = _get(token, "logprob")
    if not _valid_logprob(own):
        return None
    chosen = _get(token, "token", "")
    complete_mass = other_mass = total = listed = 0.0
    chosen_lp = None
    for alternative in _get(token, "top_logprobs", []) or []:
        lp = _get(alternative, "logprob")
        if not _valid_logprob(lp):
            return None
        text = _get(alternative, "token", "")
        raw = math.exp(lp)
        mass = max(raw, _SMALLEST_MASS)
        total += mass
        listed += raw
        if text == chosen:
            if raw <= 0 or abs(raw - math.exp(own)) > MASS_TOLERANCE:
                return None
            chosen_lp = lp if chosen_lp is None else min(chosen_lp, lp)
        elif complete is not None and complete.fullmatch(text.lower()):
            complete_mass += raw
        else:
            other_mass += mass
    if chosen_lp is None or total > 1 + MASS_TOLERANCE:
        return None
    norm = max(1.0, total)
    p_lp = min(chosen_lp, own) - math.log(norm)
    # Doubt this token leaves for sure: the other alternatives' listed share, the unlisted mass,
    # and a positive floor unless the emitted token is exactly certain. Sums of alternatives
    # that should fill the rest can round to one, so they never prove an exact zero.
    floor = max(other_mass / total, 1.0 - listed,
                _SMALLEST_MASS if p_lp < 0 or chosen_lp != own else 0.0)
    return p_lp, complete_mass / norm, floor


def _exposure_not_none_probability(text: str, spans: list) -> float | None:
    """P(the exposure value is not "none"), bounded from above by what was measured.

    Only two things count as "none": the emitted token path from the value start through its
    closing quote (the product of those tokens' probabilities), and alternatives of the first
    value token that are themselves the complete value "none". Every other alternative, and
    every unmeasured continuation of one ("none_of", "None" then "theless"), counts as a
    possible exposure, so the bound can only keep more articles in the audit. Every token on
    the path is read with the same checks (``_path_token``).
    """
    matches = list(re.finditer(r'"exposure"\s*:\s*"([^"\\]*)"', text))
    if len(matches) != 1:
        return None
    content_start, closing = matches[0].start(1), matches[0].end(1)
    path = [(start, token) for start, end, token in spans
            if end > content_start and start <= closing]
    lead = text[path[0][0]:content_start] if path else ""
    if not path or re.fullmatch(r'\s*"?', lead) is None:
        return None
    # An alternative is a complete "none" only with the opening syntax the emitted token has:
    # after an already emitted quote, '"none"' would be malformed, not "none".
    complete = _COMPLETE_NONE_WITH_QUOTE if '"' in lead else _COMPLETE_NONE_AFTER_QUOTE
    path_logprob = 0.0
    complete_mass = 0.0
    floor = 0.0
    for index, (_, token) in enumerate(path):
        read = _path_token(token, complete if index == 0 else None)
        if read is None:
            return None
        p_lp, complete_part, token_floor = read
        path_logprob += p_lp
        if index == 0:
            complete_mass = complete_part
            floor = token_floor
        else:
            # A continuation's doubt is reached only along the emitted first token, but it is
            # still doubt: keep it above zero.
            floor = max(floor, _SMALLEST_MASS if token_floor > 0 else 0.0)
    # expm1 keeps a tiny path doubt from rounding to an exactly certain "none".
    return min(1.0, max(-math.expm1(path_logprob) - complete_mass, floor))


def field_probabilities(logprobs, answer: "RelevanceAnswer | None" = None) -> dict[str, float | None]:
    """Measure boolean probabilities and, for exposure 'none', its alternative branches.

    A field that appears more than once (for example inside an extra nested object), whose
    value starts inside a token that also holds JSON syntax, or whose emitted value differs
    from the validated answer gets no probability, so the article stays in the audit.
    """
    probabilities = dict.fromkeys((*PROBABILITY_FIELDS, "exposure_not_none"))
    tokens = _get(logprobs, "content") or []
    spans = []
    offset = 0
    for token in tokens:
        piece = _get(token, "token", "")
        spans.append((offset, offset + len(piece), token))
        offset += len(piece)
    text = "".join(_get(token, "token", "") for token in tokens)
    # Read positions only from one flat object holding exactly the schema's keys, each once
    # and spelled literally: extra, nested or duplicate (also escaped) keys leave every field
    # unavailable.
    pairs = []

    def keep_pairs(items):
        pairs.append([key for key, _ in items])
        return dict(items)

    try:
        decoded = json.loads(text, object_pairs_hook=keep_pairs)
    except ValueError:
        return probabilities
    keys = pairs[-1] if pairs else []
    if len(pairs) != 1 or not isinstance(decoded, dict) or len(keys) != len(set(keys)) \
            or set(keys) != set(RelevanceAnswer.model_fields) \
            or any(text.count(f'"{key}"') != 1 for key in keys):
        return probabilities
    # The bound in decide() reads each answer as conditioned on the ones before it in the
    # schema's order; answers written in another order (possible in JSON-object mode) do not
    # fit it, so the article stays in the audit.
    if keys != list(RelevanceAnswer.model_fields):
        return probabilities
    # The decision reads the validated exposure and is_relevant; a token stream that says otherwise
    # cannot supply its probabilities.
    if answer is not None and (decoded.get("exposure") != answer.exposure
                               or decoded.get("is_relevant") is not answer.is_relevant):
        return probabilities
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
    if _is_none_exposure(decoded.get("exposure")):
        probabilities["exposure_not_none"] = _exposure_not_none_probability(text, spans)
    return probabilities


def decide(
    answer: RelevanceAnswer | None, probabilities: dict, *, cutoff: float = 0.90,
    system_prompt: str = PLACEHOLDER_RELEVANCE_PROMPT,
    reference: str | None = None,
    prompt_codes: list[str] | None = None,
) -> RelevanceResult:
    """Measured probabilities can close only when the written answers agree."""
    p_out = None
    confidence = None
    route = None
    if prompt_codes:
        decision = "kept_prompt_invalid"
        explanation = ("The active relevance prompt does not define the current questions; "
                       "the article stays in the audit.")
    elif answer is None:
        decision = "kept_model_failed"
        explanation = "The relevance model failed; the article stays in the audit."
    elif any(probabilities.get(field) is None for field in PROBABILITY_FIELDS) or (
        answer.domestic_powerful_party and _is_none_exposure(answer.exposure)
        and probabilities.get("exposure_not_none") is None
    ):
        decision = "kept_no_confidence"
        explanation = "Relevance confidence unavailable; the article stays in the audit."
    else:
        pp, ex, se = (probabilities[field] for field in PROBABILITY_FIELDS)
        if not answer.domestic_powerful_party:
            route = pp
        else:
            if _is_none_exposure(answer.exposure):
                q = probabilities["exposure_not_none"]
                ex = q + (1 - q) * ex
            route = pp * ex
            # A positive mathematical route must not become exactly zero through underflow.
            if pp > 0 and ex > 0:
                route = max(route, _SMALLEST_MASS)
        # The product form keeps P(out) == 1 only when every in-scope route is exactly zero.
        p_out = (1 - route) * (1 - se)
        p_in = 1 - p_out
        # P(out) can round to 1.0 while an in-scope route is still above zero; a 1.0 cutoff
        # closes only when every route is exactly zero.
        closed = p_out >= cutoff and (cutoff < 1.0 or (route == 0 and se == 0))
        decision = "closed" if closed else "kept"
        confidence = p_out if closed else p_in
        subject = answer.subject.rstrip(". ")
        # The cutoff at its exact value, P(out) rounded toward the side it is on, so the
        # stored sentence never contradicts the comparison.
        shown_cutoff = repr(float(cutoff))  # round-trips exactly
        contradictions = [field for field in (
            "exposes_powerful_party", "sensitive_subject", "is_relevant",
        ) if getattr(answer, field)]
        if closed and contradictions:
            decision = "kept_contradiction"
            confidence = None
            reason = ("Not closed: the written answers contradict a close ("
                      + ", ".join(contradictions) + "), although "
                      f"P(out) {math.ceil(p_out * 1000) / 1000:.3f} reaches "
                      f"the {shown_cutoff} cutoff")
        elif closed and answer.exposure != "none":
            decision = "kept_exposure_text"
            confidence = None
            reason = ('Not closed: only the exact word "none" can close, not '
                      f"{json.dumps(answer.exposure, ensure_ascii=False)}, although "
                      f"P(out) {math.ceil(p_out * 1000) / 1000:.3f} reaches "
                      f"the {shown_cutoff} cutoff")
        elif closed:
            reason = (f"Closed: P(out) {math.ceil(p_out * 1000) / 1000:.3f} is at or above "
                      f"the {shown_cutoff} cutoff")
        elif p_out >= cutoff:
            reason = (f"Not closed: an in-scope probability is still above zero, and the "
                      f"{shown_cutoff} cutoff closes only at exactly zero")
        else:
            reason = (f"Not closed: P(out) {math.floor(p_out * 1000) / 1000:.3f} is below "
                      f"the {shown_cutoff} cutoff")
        explanation = (f"{reason}; subject: {subject}; exposure: {answer.exposure}"
                       ).rstrip(". ") + "."
    details = {
        "answers": {field: {"answer": getattr(answer, field) if answer else None,
                            "p_true": probabilities.get(field)}
                    for field in PROBABILITY_FIELDS},
        "subject": answer.subject if answer else None,
        "exposure": answer.exposure if answer else None,
        "model_is_relevant": answer.is_relevant if answer else None,
        "exposure_not_none": probabilities.get("exposure_not_none"),
        "exposure_route": route,
        "p_out": p_out, "cutoff": cutoff, "decision": decision,
        "prompt_sha256": prompt_sha256(system_prompt), "reference": reference, "method": METHOD,
    }
    if prompt_codes:
        details["prompt_codes"] = prompt_codes
    return RelevanceResult(is_relevant=decision != "closed", confidence=confidence,
                           reasoning=explanation, details=details)


async def run(
    article: Article, agent: Agent[None, RelevanceAnswer], *, cutoff: float = 0.90,
) -> RelevanceResult:
    reference = article_reference(article.url or "")
    prompt_codes = prompt_registry.validation_codes("relevance", agent.system_prompt)
    if prompt_codes:
        return decide(None, {}, cutoff=cutoff, system_prompt=agent.system_prompt,
                      reference=reference, prompt_codes=prompt_codes)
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
        }, system_prompt=call_system_prompt(agent.system_prompt, reference))
    except Exception:
        return decide(None, {}, cutoff=cutoff, system_prompt=agent.system_prompt,
                      reference=reference)
    return decide(result.data, field_probabilities(getattr(result, "logprobs", None), result.data),
                  cutoff=cutoff, system_prompt=agent.system_prompt, reference=reference)
