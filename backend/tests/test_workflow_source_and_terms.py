"""Same-story bar for a cited source, and the related-removals key terms. Invented text only."""
from types import SimpleNamespace

import pytest

from audit.domain import Article
from audit.search.base import BaseSearchProvider
from audit.search.fetch import FetchOutcome, LivePage
from audit.workflow import related_removals as rr
from audit.workflow import source

CITED = "https://agency.example/gundem/2026/01/02/fictional-harbour-crane-report-12345"
STORY = (
    "Liman işletmesi Kuzeyhan'da yeni vinçlerin ihalesini iptal etti, belediye meclisi "
    "kararı oybirliğiyle aldı ve gerekçeyi bir sonraki oturumda açıklayacağını duyurdu. "
    "İşçiler vardiya düzeninin değişeceğini, sendika temsilcileri ise görüşmelerin "
    "sürdüğünü söyledi. Kararın ardından liman çevresinde trafik düzenlemesi yapıldı ve "
    "yetkililer yeni takvimin önümüzdeki ay ilan edileceğini bildirdi. "
) * 2
OTHER = (
    "Kuzeyhan kültür festivali bu yıl üç gün sürecek, konserler sahil parkında yapılacak "
    "ve bilet satışları gelecek hafta başlayacak. Organizasyon komitesi gönüllü başvurularını "
    "topladığını, çocuk atölyelerinin de programda yer alacağını açıkladı. "
) * 2


def removed() -> Article:
    return Article(url="https://news.example/ekonomi/fictional-harbour-cranes-777",
                   title="Kuzeyhan limanında vinç ihalesi iptal edildi",
                   content=f'<p>{STORY}</p><p>Kaynak: <a href="{CITED}">Kuzey Ajans</a></p>')


async def audit_with_cited_page(monkeypatch, page_text: str) -> source.SourceEvidence:
    async def no_self(url, title):
        return None

    async def fetch(hits, exclude_url):
        return FetchOutcome(live=[LivePage(url=CITED, final_url=CITED, status=200,
                                           title="cited", text=page_text)])

    class Agent:
        async def run(self, prompt, model_settings=None):
            return SimpleNamespace(data=source.SourceResult(
                source_kind="agency", source_name="Kuzey Ajans", source_url=CITED))

    monkeypatch.setattr(source, "probe_removed_url", no_self)
    monkeypatch.setattr(source, "fetch_candidates", fetch)
    return await source.run(removed(), Agent(), search_provider=None)


async def test_a_cited_page_carrying_the_story_is_the_same_story_and_a_lead(monkeypatch):
    ev = await audit_with_cited_page(monkeypatch, STORY)
    assert ev.source_status == "live"
    assert ev.source_containment >= source.CITED_SAME_STORY_MIN
    assert ev.live_source is not None and ev.live_source.url == CITED
    assert "LIVE and the same story" in ev.reasoning


NOT_LOCATED = "The text credits agency Fictional Wire; no URL was cited and "


@pytest.mark.parametrize("enabled, budget, failed, host, expected", [
    (True, None, False, "wire.example", "a search of wire.example returned no results."),
    (True, None, True, "wire.example", "the search of wire.example failed."),
    (False, None, False, "wire.example", "the outlet was not searched."),
    (True, 0, False, "wire.example", "the outlet was not searched."),
    (True, None, False, None, "the outlet could not be searched."),
    (True, None, False, "news.example", "the outlet could not be searched."),
], ids=["empty", "failed", "search-off", "limit-used", "unknown-site", "publisher-itself"])
async def test_outlet_without_a_url_says_what_the_search_did(
        monkeypatch, enabled, budget, failed, host, expected):
    from audit.search.pacing import run_search_budget
    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, *args, **kwargs):
            pytest.fail("Cited lookup must use search_checked")

        async def search_checked(self, query, **kwargs):
            calls.append(query)
            return [], failed

    async def no_self(*args):
        return None

    async def claim(*args, **kwargs):
        return SimpleNamespace(data=source.SourceResult(source_kind="agency",
                                                       source_name="Fictional Wire"))

    monkeypatch.setattr(source, "probe_removed_url", no_self)
    monkeypatch.setattr(source, "host_for", lambda name: host)
    search = Provider()
    search.enabled = enabled
    token = run_search_budget.set(None if budget is None else [budget])
    try:
        ev = await source.run(removed().model_copy(
            update={"content": "Credit: Fictional Wire."}), SimpleNamespace(run=claim), search)
    finally:
        run_search_budget.reset(token)
    assert ev.source_status == "not_located"
    assert ev.reasoning.endswith(NOT_LOCATED + expected)
    assert len(calls) == ("search of" in expected)


async def test_failed_cited_outlet_lookup_counts_query_and_failure(monkeypatch):
    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, *args, **kwargs):
            pytest.fail('Cited lookup must use search_checked')

        async def search_checked(self, query, **kwargs):
            calls.append(query)
            return [], True

    async def no_self(*args):
        return None

    async def claim(*args, **kwargs):
        return SimpleNamespace(data=source.SourceResult(source_kind='agency',
                                                       source_name='Fictional Wire'))

    monkeypatch.setattr(source, 'probe_removed_url', no_self)
    monkeypatch.setattr(source, 'host_for', lambda name: 'wire.example')
    article = removed().model_copy(update={'content': 'Credit: Fictional Wire.'})
    ev = await source.run(article, SimpleNamespace(run=claim), Provider())
    assert len(calls) == ev.search_queries == ev.search_queries_failed == 1
    assert ev.source_status == 'not_located' and not ev.extra_hits


@pytest.mark.parametrize("page_text", [OTHER, "— · —"], ids=["other-story", "unmeasurable"])
async def test_a_cited_page_below_the_bar_is_not_the_same_story(monkeypatch, page_text):
    # A different story from the same outlet, or a page too short to measure.
    ev = await audit_with_cited_page(monkeypatch, page_text)
    assert ev.source_status == "live_other"
    assert ev.live_source is None            # never handed to web search as a lead
    assert ev.dead_source is None
    assert "not shown to be the same story" in ev.reasoning
    if page_text == OTHER:
        assert ev.source_containment is not None and ev.source_containment < 0.2
    else:
        assert ev.source_containment is None
        assert "the overlap could not be measured" in ev.reasoning
    assert f"{source.CITED_SAME_STORY_MIN:.0%} same-story bar" in ev.reasoning
    assert "LIVE" not in ev.reasoning.split("The text credits")[1]


def test_the_same_story_bar_is_the_calibrated_sibling_line():
    from audit.search.textmatch import SIBLING_MAX
    assert source.CITED_SAME_STORY_MIN == SIBLING_MAX


def kinds_of(title: str, text: str = "") -> dict:
    _, _, kinds = rr.key_terms(title, text)
    return kinds


def test_an_isolated_acronym_is_a_strong_term():
    assert kinds_of("Kuzeyhan'da KZB soruşturması genişledi")["kzb"] == "acronym"


@pytest.mark.parametrize("title", [
    "SON DAKİKA: KZB LİMAN İŞÇİLERİ GREVDE",  # an all-caps headline run
    "ÖZEL HABER Kuzeyhan limanında yeni karar",
    "FLAŞ Kuzeyhan limanında yeni karar",       # a lone header label
    "Kuzeyhan KZB'DE KRİZ yaşanıyor",           # a suffixed neighbour still makes a run
])
def test_header_runs_and_labels_are_not_acronyms(title):
    assert "acronym" not in kinds_of(title).values()


@pytest.mark.parametrize("pair", ["Anonim Şirketi", "Yatırım Holding", "Liman Holding",
                                  "Deniz Sanayi", "Kuzey Group", "Kuzey Holdingleri",
                                  "Liman Şirketleri", "Deniz Grubu"])
def test_company_and_legal_form_pairs_are_not_strong_bigrams(pair):
    kinds = kinds_of(f"Dava açıldı: Kuzeyhan {pair} yöneticisi ifade verdi")
    assert not [k for k, v in kinds.items() if v == "bigram" and rr.fold(pair) in k]


def test_a_named_pair_is_still_a_strong_bigram():
    kinds = kinds_of("Soruşturmada Selin Karaduman ifade verdi")
    assert kinds["selin karaduman"] == "bigram"


@pytest.mark.parametrize("ctext, expected", [
    ("selin karaduman ifade verdi", True),
    ("selin karadumanin ifadesi", True),       # a short Turkish suffix on the last word
    ("eselin karaduman ifade verdi", False),   # not from a word start
    ("selin karadumanlarinizdan", False),      # more than a short suffix
    ("selin   karaduman", True),
])
def test_bigrams_match_on_word_boundaries(ctext, expected):
    assert rr.term_matches("selin karaduman", ctext) is expected


@pytest.mark.parametrize('original,final', [
    ('https://news.example/ölçüm-raporu', 'https://news.example/%C3%B6l%C3%A7%C3%BCm-raporu'),
    ('https://news.example/%c3%b6l%c3%a7', 'https://news.example/%C3%B6l%C3%A7/'),
])
async def test_an_encoded_address_is_not_forwarding(monkeypatch, original, final):
    text = ' '.join(f'invented{i}' for i in range(100))

    async def probe(*args):
        return LivePage(url=original, final_url=final, status=200, title='', text=text)

    async def reply(*args, **kwargs):
        return SimpleNamespace(data=source.SourceResult(source_kind='self'))

    monkeypatch.setattr(source, 'probe_removed_url', probe)
    ev = await source.run(Article(url=original, title='Invented', content=text),
                          SimpleNamespace(run=reply), None)
    assert ev.live_at_original_url and ev.forwards_to is None


@pytest.mark.parametrize('destination,share,status', [
    ('https://news.example/new-story', 1.0, 'forwarded'),
    ('https://news.example/new-story', 0.8, 'forwarded'),
    ('https://news.example/new-story', 0.98, 'forwarded'),
    ('https://news.example/new-story', 0.55, 'forwarded'),
    ('https://news.example/new-story', 0.45, 'live_other'),
    ('https://news.example/', 0.1, 'live_other'),
    ('https://other.example/new-story', 1.0, 'live_intact'),
    ('http://www.news.example/old-story/', 1.0, 'live_intact'),
])
async def test_original_forwarding_requires_same_publisher_and_text(
    monkeypatch, destination, share, status,
):
    from audit.workflow import pipeline, sentences
    text = ' '.join(f'invented{i}' for i in range(100))
    article = Article(url='https://news.example/old-story', title='Invented report', content=text)

    async def probe(*args):
        return LivePage(url=article.url, final_url=destination, status=200,
                        title='New report', text=' '.join(text.split()[:int(100 * share)]))

    class Agent:
        async def run(self, *args, **kwargs):
            return SimpleNamespace(data=source.SourceResult(source_kind='self'))

    monkeypatch.setattr(source, 'probe_removed_url', probe)
    ev = await source.run(article, Agent(), None)
    assert ev.self_status == status
    assert ev.live_at_original_url == (status == 'live_intact')
    details = pipeline._source_details(ev)
    assert 'forwards_to' not in details
    if status == 'forwarded':
        assert details['relocated_to'] == destination
        assert details['old_in_new'] == ev.self_containment
        assert details['new_in_old'] == ev.self_new_in_old == 1.0
        assert ev.forwards_to.snippet == ' '.join(text.split()[:int(100 * share)])[:200]
        assert f'forwards to {destination}' in source.describe(ev)
        assert sentences.source(ev) == (
            'The original address forwards to a new address of the same newspaper, '
            f"which holds {int(ev.self_containment * 100)}% of the article's text. "
            'The article credits no other outlet or agency.')
    else:
        assert details['relocated_to'] is details['old_in_new'] is details['new_in_old'] is None
