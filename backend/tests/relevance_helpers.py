"""Fabricated relevance answers and token streams for offline tests."""

import json
import math
import re
from types import SimpleNamespace

from audit.workflow import relevance


def answer(relevant=True):
    return relevance.RelevanceAnswer(
        subject="Fictional council spending.", domestic_powerful_party=relevant,
        exposure="Fictional criticism." if relevant else "none",
        exposes_powerful_party=relevant, sensitive_subject=False, is_relevant=relevant,
    )


def logprobs_for(data, probabilities=(0.99, 0.99, 0.01), *, exposure_not_none=0.001):
    tokens = []
    field = 0
    for part in re.split(r'(true|false|(?<=")none(?="))', data.model_dump_json()):
        if part == "none":
            tokens.append({"token": part, "logprob": math.log(1 - exposure_not_none),
                           "top_logprobs": [
                               {"token": "none", "logprob": math.log(1 - exposure_not_none)},
                               {"token": "some", "logprob": math.log(exposure_not_none)},
                           ]})
        elif part in {"true", "false"}:
            p = probabilities[field] if field < 3 else 0.5
            field += 1
            alternatives = [
                {"token": value, "logprob": math.log(mass) if mass else -10000.0}
                for value, mass in ((" true", p / 4), ("true", p * 3 / 4),
                                    (" false", (1 - p) / 4), ("false", (1 - p) * 3 / 4))
            ]
            tokens.append({"token": part, "logprob": -0.1, "top_logprobs": alternatives})
        else:
            # Field names and punctuation span multiple tokens, as in provider output.
            middle = len(part) // 2
            # Syntax the schema forces is certain, as in provider output.
            tokens.extend({"token": chunk, "logprob": 0.0,
                           "top_logprobs": [{"token": chunk, "logprob": 0.0}]}
                          for chunk in (part[:middle], part[middle:]) if chunk)
    assert json.loads("".join(token["token"] for token in tokens)) == data.model_dump()
    return {"content": tokens}


class AnswerAgent:
    system_prompt = relevance.PLACEHOLDER_RELEVANCE_PROMPT

    def __init__(self, data, probabilities=(0.99, 0.99, 0.01)):
        self.data = data
        self.logprobs = logprobs_for(data, probabilities)

    async def run(self, prompt, model_settings=None, *, system_prompt=None):
        return SimpleNamespace(data=self.data, logprobs=self.logprobs)


def decided(relevant=True):
    return relevance.decide(answer(relevant), dict(zip(
        relevance.PROBABILITY_FIELDS,
        (0.99, 0.99, 0.01) if relevant else (0.01, 0.01, 0.01))))
