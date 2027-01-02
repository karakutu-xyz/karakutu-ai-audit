"""Query failures change descriptions, never evidence verdicts or lead standing."""
from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace

import httpx
import pytest

from audit.domain import Article, AuditRequest, Verdict
from audit.engine import AuditEngine, Search
from audit.search.api_providers import (
    BraveSearchProvider, MojeekSearchProvider, StaanSearchProvider,
)
from audit.search.base import BaseSearchProvider, SearchResult
from audit.search.fetch import FetchOutcome, LivePage
from audit.search.pacing import (
    consume_search_query, remaining_search_queries, run_search_budget,
)
from audit.workflow import pipeline, source, web_search


def article():
    return Article(url='https://paper.example/fictional', title='Imagined report',
                   content=' '.join(f'fictionalword{i}' for i in range(100)))


def hit(source, name):
    return SearchResult(url=f'https://{name}.example/copy', title='Fictional copy',
                        snippet='Invented evidence', source=source)


@pytest.mark.parametrize('failures', [0, 1, 3])
async def test_query_failure_counts_and_explanations(monkeypatch, failures):
    calls = []
    web_hit = hit('web', 'web')
    leads = [hit('archive', 'archive'), hit('cited', 'cited')]

    def route(request):
        calls.append(request)
        if len(calls) <= failures:
            raise httpx.ConnectError('fabricated upstream text', request=request)
        return httpx.Response(200, json={'results': [
            {'url': web_hit.url, 'title': web_hit.title, 'content': web_hit.snippet}]})

    async def fetch(hits, **_kwargs):
        return FetchOutcome(live=[LivePage(url=h.url, final_url=h.url, status=200,
                                          title=h.title, text='Invented unrelated page')
                                  for h in hits])

    async def judge(*_args, **_kwargs):
        return SimpleNamespace(data=web_search.WebSearchResult(reasoning='No same-story match.'))

    monkeypatch.setattr(web_search, 'fetch_candidates', fetch)
    search = Search('https://search.example', transport=httpx.MockTransport(route))
    evidence = await web_search.run(article(), search, SimpleNamespace(run=judge), extra_hits=leads)
    assert len(calls) == evidence.search_queries == 3
    assert evidence.search_queries_failed == failures
    assert not evidence.search_disabled
    assert evidence.archive_candidates == evidence.cited_source_leads == 1
    assert evidence.web_hits == (0 if failures == 3 else 1)
    assert evidence.hits_searched == evidence.web_hits + 2
    verdict, findings = pipeline._decide(evidence)
    assert verdict == Verdict.INCONCLUSIVE
    assert pipeline._decide(evidence.model_copy(update={'search_queries_failed': 0}))[0] == verdict
    counts = (f'Read {evidence.live_pages_read} live page(s) from 1 similar-article lead(s), '
              f'1 cited-source lead(s) and {evidence.web_hits} search hit(s)')
    assert counts in evidence.reasoning
    assert counts in findings
    note = web_search.search_failure_note(evidence)
    assert evidence.reasoning.startswith(note) and findings.startswith(note)
    if failures == 3:
        assert note == ('Web search failed: all 3 search queries failed, so the web was not '
                        'searched. Only similar-article leads (1) and cited-source leads (1) '
                        'were available. ')
    elif failures:
        assert note == ('Web search was degraded: 1 of 3 search queries failed, so part '
                        'of the web was not searched. ')
        assert 'could not be fully checked, not that it is absent' in findings
    else:
        assert not note
        assert 'could not be fully checked' not in findings
        assert 'recall is known to be poor' in findings
    details = pipeline._web_details(evidence)
    for key in ('search_queries', 'search_queries_failed', 'web_hits',
                'archive_candidates', 'cited_source_leads', 'hits_searched'):
        assert details[key] == getattr(evidence, key)


async def test_failure_without_candidates_does_not_call_model():
    def route(request):
        return httpx.Response(403, text='fabricated upstream text')

    async def forbidden(*_args, **_kwargs):
        pytest.fail('No pages to judge')

    evidence = await web_search.run(article(), Search('https://search.example',
        transport=httpx.MockTransport(route)), SimpleNamespace(run=forbidden))
    assert evidence.search_queries == evidence.search_queries_failed == 3
    assert evidence.hits_searched == evidence.web_hits == 0
    assert 'so the web was not searched' in evidence.reasoning
    verdict, findings = pipeline._decide(evidence)
    assert verdict == Verdict.INCONCLUSIVE
    assert findings.startswith(web_search.search_failure_note(evidence))


async def test_unresponsive_engines_use_existing_search_failure_note():
    calls = []

    def route(request):
        calls.append(request)
        return httpx.Response(200, json={
            'results': [], 'unresponsive_engines': [
                ['brave', 'fabricated private rate-limit reason'],
                ['duckduckgo', 'fabricated private CAPTCHA reason'],
            ],
        })

    async def forbidden(*_args, **_kwargs):
        pytest.fail('No pages to judge')

    search = Search('https://search.example', transport=httpx.MockTransport(route))
    evidence = await web_search.run(article(), search, SimpleNamespace(run=forbidden))
    assert len(calls) == evidence.search_queries == evidence.search_queries_failed == 3
    assert search.state == 'degraded'
    assert evidence.web_hits == evidence.hits_searched == 0
    assert evidence.reasoning.startswith(
        'Web search failed: all 3 search queries failed, so the web was not searched. ')
    assert evidence.reasoning.startswith(web_search.search_failure_note(evidence))
    assert 'fabricated private' not in evidence.reasoning


async def test_default_checked_provider_and_independent_archive_upgrade():
    lead = hit('archive', 'archive')

    class Provider(BaseSearchProvider):
        async def search(self, query, max_results=5, *, language=None, since=None):
            return [lead.model_copy(update={'source': 'web'})]

    provider = Provider()
    assert await provider.search_checked('fictional') == (
        [lead.model_copy(update={'source': 'web'})], False)
    hits, queries, failed, disabled = await web_search._gather_hits(article(), provider, [lead])
    assert queries == 3 and failed == 0
    assert len(hits) == 1 and hits[0].source == 'web'


async def test_disabled_provider_does_not_count_queries():
    hits, queries, failed, disabled = await web_search._gather_hits(article(), Search(''), [])
    assert (hits, queries, failed, disabled) == ([], 0, 0, True)


async def test_disabled_search_with_unreadable_leads_does_not_blame_search(monkeypatch):
    from audit.search.fetch import UnreadableCandidate

    async def fetch(hits, **kwargs):
        return FetchOutcome(unreadable=[UnreadableCandidate(url=h.url, title=h.title,
                                                            reason='pdf') for h in hits])

    async def judge(*args, **kwargs):
        pytest.fail('No pages to judge')

    monkeypatch.setattr(web_search, 'fetch_candidates', fetch)
    evidence = await web_search.run(article(), Search(''), SimpleNamespace(run=judge),
                                    extra_hits=[hit('archive', 'archive')])
    assert evidence.search_disabled and evidence.unreadable_count == 1
    verdict, findings = pipeline._decide(evidence)
    assert verdict == Verdict.INCONCLUSIVE
    for text in (evidence.reasoning, findings):
        assert 'search-quality' not in text.lower()
    assert 'Web search is disabled, so only earlier leads were tried' in evidence.reasoning
    assert 'no readable news page came back from the earlier leads' in findings


@pytest.mark.parametrize('with_leads', [False, True])
async def test_disabled_search_note_and_inconclusive_findings(monkeypatch, with_leads):
    leads = [hit('archive', 'archive'), hit('cited', 'cited')] if with_leads else []

    async def fetch(hits, **kwargs):
        return FetchOutcome(live=[LivePage(url=h.url, final_url=h.url, status=200,
                                          title=h.title, text='Invented unrelated page')
                                  for h in hits])

    async def judge(*args, **kwargs):
        assert with_leads
        return SimpleNamespace(data=web_search.WebSearchResult(reasoning='No same-story match.'))

    monkeypatch.setattr(web_search, 'fetch_candidates', fetch)
    evidence = await web_search.run(article(), Search(''), SimpleNamespace(run=judge),
                                    extra_hits=leads)
    assert evidence.search_disabled
    assert evidence.search_queries == evidence.search_queries_failed == 0
    assert pipeline._web_details(evidence)['search_disabled'] is True
    count = int(with_leads)
    note = ('Web search is disabled, so the web was not searched. '
            f'Only similar-article leads ({count}) and cited-source leads ({count}) '
            'were available. ')
    assert web_search.search_failure_note(evidence) == note
    assert web_search.search_failure_note(evidence.model_copy(update={
        'search_queries': 1, 'search_queries_failed': 1})) == note
    assert evidence.reasoning.startswith(note)
    verdict, findings = pipeline._decide(evidence)
    assert verdict == Verdict.INCONCLUSIVE and findings.startswith(note)
    assert ('With web search disabled, only archive and cited-source leads could be checked, '
            'so this inconclusive result does not mean the story is absent. ') in findings
    assert 'could not be checked on the web' not in findings
    assert 'With search degraded' not in findings
    assert 'recall is known to be poor' not in findings
    if with_leads:
        assert 'live page(s) from' in findings and 'none was confirmed' in findings
        assert findings.count('does not mean the story is absent') == 1


async def test_prior_failed_lookup_is_included_in_query_totals():
    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, query, *args, **kwargs):
            calls.append(query)
            return []

    async def forbidden(*args, **kwargs):
        pytest.fail('No pages to judge')

    token = run_search_budget.set([2])  # the cited lookup already consumed one slot
    try:
        evidence = await web_search.run(article(), Provider(), SimpleNamespace(run=forbidden),
                                        prior_queries=(1, 1))
    finally:
        run_search_budget.reset(token)
    assert len(calls) == 2
    assert evidence.search_queries == 1 + len(calls)
    assert evidence.search_queries_failed == 1
    note = ('Web search was degraded: 1 of 3 search queries failed, so part '
            'of the web was not searched. ')
    assert web_search.search_failure_note(evidence) == note
    assert evidence.reasoning.startswith(note)


@pytest.mark.parametrize('evidence, verdict', [
    ({'matches': [hit('web', 'web')]}, Verdict.FOUND_ONLINE),
    ({'relocated_to': hit('web', 'paper')}, Verdict.LIKELY_MOVED),
])
def test_failure_prefix_also_precedes_positive_verdicts(evidence, verdict):
    web = web_search.WebSearchEvidence(search_queries=3, search_queries_failed=3, **evidence)
    actual, findings = pipeline._decide(web)
    assert actual == verdict
    assert findings.startswith(web_search.search_failure_note(web))
    # Only an inconclusive result gets the could-not-check sentence.
    assert ('could not be fully checked' in findings) == (verdict == Verdict.INCONCLUSIVE)


async def test_model_failure_keeps_search_diagnostics(monkeypatch):
    def route(request):
        raise httpx.ConnectError('fabricated upstream text', request=request)

    async def fetch(hits, **_kwargs):
        return FetchOutcome(live=[LivePage(url=h.url, final_url=h.url, status=200,
                                          title=h.title, text='Invented unrelated page')
                                  for h in hits])

    async def broken(*_args, **_kwargs):
        raise RuntimeError('fabricated model reply')

    monkeypatch.setattr(web_search, 'fetch_candidates', fetch)
    search = Search('https://search.example', transport=httpx.MockTransport(route))
    with pytest.raises(web_search.WebSearchModelFailure) as caught:
        await web_search.run(article(), search, SimpleNamespace(run=broken),
                             extra_hits=[hit('archive', 'archive')])
    evidence = caught.value.evidence
    assert evidence.search_queries == evidence.search_queries_failed == 3
    assert evidence.archive_candidates == 1 and evidence.web_hits == 0
    assert web_search.search_failure_note(evidence).startswith('Web search failed: all 3')
    assert 'fabricated' not in str(caught.value) + evidence.reasoning


@pytest.mark.parametrize('path,first_phrase', [
    ('/news/imagined-library-opened-902.html', 'imagined library opened'),
    ('/news/902-imagined_library_opened.htm', 'imagined library opened'),
    ('/news/902-library.html', 'Imagined library opens'),
    ('/news/902', 'Imagined library opens'),
    ('/news/%22imagined%22-library-opened-902.html', 'imagined library opened'),
])
async def test_exact_phrase_passes_language_and_since(path, first_phrase):
    from datetime import date, datetime, timezone

    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, query, max_results=5, *, language=None, since=None):
            calls.append((query, max_results, language, since))
            return []

    removed = article().model_copy(update={
        'url': 'https://paper.example/az' + path,
        'title': 'Imagined "library" opens',
        'published_at': datetime(2026, 6, 1, tzinfo=timezone.utc),
    })
    _, queries, failed, disabled = await web_search._gather_hits(removed, Provider(), [])
    phrase = web_search.distinctive_phrase(web_search.prose_of(removed.content)).replace('"', '')
    assert [call[0] for call in calls] == [
        f'site:paper.example "{first_phrase}"', '"Imagined library opens"', f'"{phrase}"']
    assert all(call[1:] == (web_search._HITS_PER_PASS, 'az', date(2026, 5, 30)) for call in calls)
    assert (queries, failed) == (3, 0)


async def test_duplicate_and_empty_phrase_passes_are_skipped(monkeypatch):
    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, query, max_results=5, *, language=None, since=None):
            calls.append((query, since))
            return []

    monkeypatch.setattr(web_search, 'distinctive_phrase', lambda text: 'Imagined "report"')
    removed = article().model_copy(update={'title': 'Imagined "report"'})
    assert (await web_search._gather_hits(removed, Provider(), []))[1:] == (2, 0, False)
    assert calls == [('site:paper.example "Imagined report"', None), ('"Imagined report"', None)]
    calls.clear()
    removed = removed.model_copy(update={'url': 'relative', 'title': ''})
    monkeypatch.setattr(web_search, 'distinctive_phrase', lambda text: '')
    assert await web_search._gather_hits(removed, Provider(), []) == ([], 0, 0, False)
    assert not calls


@pytest.mark.parametrize('adapter', [BraveSearchProvider, MojeekSearchProvider,
                                    StaanSearchProvider, Search])
@pytest.mark.parametrize('cited', [False, True])
async def test_source_and_web_share_three_queries_per_audit(monkeypatch, adapter, cited):
    calls = []

    def route(request):
        calls.append(request.url.params['q'])
        item = {'url': f'https://copy.example/story/{len(calls)}',
                'title': 'Fictional result'}
        body = ({'web': {'results': [item]}} if adapter is BraveSearchProvider else
                {'response': {'results': [item]}} if adapter is MojeekSearchProvider else
                {'results': [item]})
        # A raw stream, as from a connection: API adapters read wire bytes.
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(body).encode()))

    transport = httpx.MockTransport(route)
    search = (Search('https://search.example', transport=transport) if adapter is Search else
              adapter('fabricated-credential', endpoint='https://search.example/query',
                      transport=transport, min_interval=0))
    removed = article().model_copy(update={
        'content': 'Credit: Fictional Wire. ' + article().content,
    })
    key_sentence = 'Fabricated sentence about the library budget'

    async def no_self(*args):
        return None

    async def claim(*args, **kwargs):
        return SimpleNamespace(data=source.SourceResult(
            source_kind='agency' if cited else 'unknown', source_name='Fictional Wire'))

    monkeypatch.setattr(source, 'probe_removed_url', no_self)
    monkeypatch.setattr(source, 'host_for', lambda name: 'wire.example')
    monkeypatch.setattr(web_search, 'distinctive_phrase', lambda text: key_sentence)
    engine = AuditEngine({})
    engine.search = search

    async def run(*args):
        assert remaining_search_queries() == 3
        src = await source.run(removed, SimpleNamespace(run=claim), search)
        assert src.search_queries == int(cited) and src.search_queries_failed == 0
        assert remaining_search_queries() == (2 if cited else 3)
        hits, queries, failed, disabled = await web_search._gather_hits(
            removed, search, src.extra_hits)
        assert (queries, failed) == (2 if cited else 3, 0)
        assert remaining_search_queries() == 0
        assert await web_search._gather_hits(removed, search, []) == ([], 0, 0, False)
        # Source leads stay first; retained web passes keep their result order.
        assert [h.url for h in hits] == [
            f'https://copy.example/story/{i}' for i in range(len(calls) - 2, len(calls) + 1)]
        return {}

    monkeypatch.setattr(engine, '_run', run)
    try:
        for _ in range(2):
            await engine.run(AuditRequest(removed_article=removed))
    finally:
        await engine.close()
    first = ('site:wire.example Imagined report' if cited else
             'site:paper.example "Imagined report"')
    assert calls == [first, '"Imagined report"', f'"{key_sentence}"'] * 2
    assert remaining_search_queries() is None


@pytest.mark.parametrize('enabled,budget', [(False, 3), (True, 0)])
async def test_source_does_not_spend_budget_without_a_query(monkeypatch, enabled, budget):
    class Provider(BaseSearchProvider):
        async def search(self, *args, **kwargs):
            pytest.fail('disabled or exhausted searches must not be issued')

    search = Provider()
    search.enabled = enabled

    async def no_self(*args):
        return None

    async def claim(*args, **kwargs):
        return SimpleNamespace(data=source.SourceResult(source_kind='agency',
                                                       source_name='Fictional Wire'))

    monkeypatch.setattr(source, 'probe_removed_url', no_self)
    monkeypatch.setattr(source, 'host_for', lambda name: 'wire.example')
    token = run_search_budget.set([budget])
    try:
        removed = article().model_copy(update={'content': 'Credit: Fictional Wire.'})
        result = await source.run(removed, SimpleNamespace(run=claim), search)
        assert result.source_status == 'not_located'
        assert result.search_queries == result.search_queries_failed == 0
        assert remaining_search_queries() == budget
    finally:
        run_search_budget.reset(token)


async def test_budget_trims_after_deduplication_and_preserves_merge_order(monkeypatch):
    calls = []

    class Provider(BaseSearchProvider):
        async def search(self, query, *args, **kwargs):
            calls.append(query)
            return [hit('web', f'pass{len(calls)}')]

    monkeypatch.setattr(web_search, 'distinctive_phrase', lambda text: 'Imagined report')
    token = run_search_budget.set([2])
    try:
        hits, queries, failed, disabled = await web_search._gather_hits(article(), Provider(), [])
        assert calls == ['site:paper.example "Imagined report"', '"Imagined report"']
        assert [h.url for h in hits] == [hit('web', 'pass1').url, hit('web', 'pass2').url]
        assert (queries, failed) == (2, 0)
    finally:
        run_search_budget.reset(token)
    assert all(consume_search_query() for _ in range(10))  # no audit, no limit


@pytest.mark.parametrize('published, since', [
    ('2026-06-03T00:00:00Z', date(2026, 6, 1)),
    ('0001-01-01T00:00:00Z', None),  # the zero date: two days earlier does not exist
    ('9999-01-01T00:00:00Z', None),  # a range that starts in the future matches nothing
    # Wrong by days only: the range would start today and hide every older page.
    ((datetime.now(timezone.utc) + timedelta(days=2)).isoformat(), None),
    (None, None),
])
async def test_unusable_publication_date_sends_no_date_hint(monkeypatch, published, since):
    seen = []

    class Provider(BaseSearchProvider):
        async def search(self, query, max_results=5, *, language=None, since=None):
            seen.append(since)
            return []

    async def judge(*_args, **_kwargs):
        return SimpleNamespace(data=web_search.WebSearchResult(reasoning='No match.'))

    removed = Article(url='https://paper.example/fictional', title='Imagined report',
                      content='Invented prose about a library.', published_at=published)
    evidence = await web_search.run(removed, Provider(), SimpleNamespace(run=judge))
    assert evidence.search_queries_failed == 0
    assert seen and set(seen) == {since}
