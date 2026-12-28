"""The relevance step reads article prose, capped, and its prompt keeps the contract."""

import hashlib
from types import SimpleNamespace

import pytest

from audit import step_inputs
from audit.domain import Article, AuditRequest
from audit.workflow import prompts, relevance
from audit.workflow.prompt_registry import validation_codes


class CapturingAgent:
    system_prompt = prompts.RELEVANCE_PROMPT
    def __init__(self):
        self.prompts = []
        self.system_prompts = []

    async def run(self, user_prompt, model_settings=None, *, system_prompt=None):
        self.prompts.append(user_prompt)
        self.system_prompts.append(system_prompt)
        return SimpleNamespace(data=relevance.RelevanceAnswer(
            subject="Fictional budget.", domestic_powerful_party=True, exposure="none",
            exposes_powerful_party=False, sensitive_subject=False, is_relevant=False))


PARAGRAPH = (
    "The invented council of a fictional district approved next year's road budget "
    "after a long debate about repairs to the northern bridge and new bus shelters."
)


def article(content):
    return Article(url="https://dusulke.example/haber/1", title="Invented budget vote",
                   content=content)


async def screen(content):
    agent = CapturingAgent()
    await relevance.run(article(content), agent)
    return agent.prompts[0].split("Content:\n", 1)[1]


async def test_archive_html_reaches_the_model_as_prose():
    markup = "<div class='menu'>" + "<a href='/x'>Menu item</a>" * 120 + "</div>"
    html = f"<html><head><script>var x = 1;</script></head><body>{markup}<p>{PARAGRAPH}</p></body></html>"
    assert html.index("<p>") > relevance.MAX_RELEVANCE_CHARS

    content = await screen(html)

    assert content == PARAGRAPH
    assert "<" not in content and "Menu item" not in content


async def test_plain_text_passes_through_unchanged():
    assert await screen(PARAGRAPH) == PARAGRAPH


async def test_system_message_starts_with_a_stable_per_article_reference():
    agent = CapturingAgent()
    articles = [article(PARAGRAPH), article(PARAGRAPH), article(PARAGRAPH)]
    articles[-1].url = "https://dusulke.example/haber/2"
    for item in articles:
        result = await relevance.run(item, agent)
        reference = hashlib.sha256(item.url.encode("utf-8")).hexdigest()[:16]
        assert agent.system_prompts[-1] == f"Reference: {reference}\n\n{agent.system_prompt}"
        assert agent.prompts[-1] == (
            f"URL: {item.url}\nTitle: {item.title}\nContent:\n{PARAGRAPH}")
        assert result.details["reference"] == reference
        assert result.details["prompt_sha256"] == relevance.prompt_sha256(agent.system_prompt)
    assert agent.system_prompts[0] == agent.system_prompts[1]
    assert agent.system_prompts[0] != agent.system_prompts[2]
    assert agent.system_prompt == prompts.RELEVANCE_PROMPT


@pytest.mark.parametrize("url", ["", None, "https://dusulke.example/haber/ışık"])
async def test_reference_uses_utf8_and_treats_missing_urls_as_empty(url):
    item = article(PARAGRAPH).model_copy(update={"url": url})
    agent = CapturingAgent()
    result = await relevance.run(item, agent)
    reference = hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:16]
    assert result.details["reference"] == reference
    assert agent.system_prompts == [f"Reference: {reference}\n\n{agent.system_prompt}"]
    state = {"request": AuditRequest(removed_article=item),
             "agents": SimpleNamespace(relevance=agent)}
    engine = SimpleNamespace(public_config={"relevance_close_cutoff": 0.90})
    assert step_inputs.relevance(state, engine)["reference"] == reference


async def test_the_cap_applies_to_the_prose():
    long_html = "".join(f"<p>{i} {PARAGRAPH}</p>" for i in range(40))
    content = await screen(long_html)
    assert len(content) == relevance.MAX_RELEVANCE_CHARS
    assert content.startswith("0 " + PARAGRAPH)


async def test_markup_without_paragraphs_is_flattened():
    assert await screen("<div>Invented short notice</div>") == "Invented short notice"


async def test_markup_without_any_text_falls_back_to_the_stored_content():
    assert await screen("<br><hr>") == "<br><hr>"


@pytest.mark.parametrize("phrase", [
    "domestic_powerful_party:",
    "exposes_powerful_party:",
    "sensitive_subject:",
    "Examples (invented):",
])
def test_prompt_asks_d3_factual_questions(phrase):
    assert phrase in prompts.RELEVANCE_PROMPT


def test_prompt_keeps_its_contract():
    assert validation_codes("relevance", prompts.RELEVANCE_PROMPT) == []
    assert "GUARDRAIL — this is absolute" in prompts.RELEVANCE_PROMPT
