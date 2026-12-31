"""Incomplete screening keeps invented articles in the real offline graph."""
import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from openai.types.chat import ChatCompletion

from audit.clients.karakutu import AUDIT_TABS, own_read_outcome
from audit.domain import AuditRequest
from audit.engine import AuditEngine
from audit.model import Agent
from audit.search import fetch as fetch_module
from audit.search.urls import host_of
from audit.workflow import classification, related_removals as rr, source, web_search
from relevance_helpers import AnswerAgent, answer
from test_archive_contract import (
    CURRENT_TABS, archive_client, current_article, current_audit, current_read,
    listing_page,
)
from test_verdict_patterns import EmptySearch, FakeAgent, budget_article, details


# Reuse the transport fixture without copying its client lifecycle.
__all__ = ['archive_client']


def neighbours(n=1, *, censored=False, stamp=None):
    stamp = stamp or int(time.time()) - 60
    stems = sorted(rr.key_terms('', rr.prose_of(budget_article().content))[1])
    return [current_audit(
        i + 20, created_at=stamp, decision='censored' if censored else None,
        article=current_article(
            i + 20, title=(f'Karaçam water budget reservoir report {i}' if n < 9
                           else f'{stems[2 * i]} {stems[2 * i + 1]} report {i}'),
            newspaper={'slug': f'paper-{i % 2}',
                       'display_name': f'Invented paper {i % 2}'},
        ),
    ) for i in range(n)]


def archive_handler(*, fault=None, rows=None, record_status=404,
                    checks_status=200, record_body=None, checks_body=None):
    rows = neighbours() if rows is None else rows

    def handle(request):
        if request.url.path == '/articles':
            if record_status == 'exception':
                raise RuntimeError('invented failure')
            if record_status == 'timeout':
                raise httpx.ReadTimeout('invented timeout', request=request)
            body = current_read() if record_body is None else record_body
            return httpx.Response(record_status, json=body)
        if request.url.path == '/articles/7':
            if checks_status == 'exception':
                raise RuntimeError('invented failure')
            return httpx.Response(checks_status, json=(
                {'checks': {'entries': []}} if checks_body is None else checks_body))
        if request.url.path == '/articles/7/similar':
            return httpx.Response(200, json={'items': []})
        assert request.url.path == '/audits'
        tab = request.url.params['tab']
        if fault == 'tab' and tab == 'closed':
            return httpx.Response(500)
        items = rows if tab == 'to_review' else []
        if fault == 'cap' and tab == 'closed':
            page = int(request.url.params['page'])
            items = [current_audit(
                1000 + page * 100 + i, created_at=int(time.time()) - 60,
                article=current_article(1000 + page * 100 + i,
                                        title=f'Invented pottery exhibit {i}'),
            ) for i in range(100)]
        response = listing_page(request, items, workflow=CURRENT_TABS)
        if fault == 'tabs' and tab == 'closed':
            body = response.json()
            body['counts']['invented_sixth_tab'] = 0
            return httpx.Response(200, json=body)
        return response
    return handle


async def graph(monkeypatch, client, reply='NONE', finish=None, *, prompts=None):
    monkeypatch.setattr(fetch_module, '_guarded_transport', lambda limits:
                        httpx.MockTransport(lambda request: httpx.Response(404)))
    engine = AuditEngine({'model_enabled': True})
    await engine.archive.close()
    engine.archive = client
    engine.search = EmptySearch()

    class SelectionAgent:
        async def run(self, prompt, model_settings=None):
            if prompts is not None:
                prompts.append(prompt)
            return SimpleNamespace(data=reply, finish_reason=finish)

    engine.agents = SimpleNamespace(
        classification=SimpleNamespace(
            coarse=FakeAgent(classification.CoarseClassification()),
            fine=FakeAgent(classification.FineClassification()),
        ),
        relevance=AnswerAgent(answer(False), (0.01, 0.01, 0.01)),
        related_removals=SelectionAgent(),
        source=FakeAgent(source.SourceResult()),
        web_search=FakeAgent(web_search.WebSearchResult(reasoning='Invented no match')),
    )
    try:
        result = await engine.run(AuditRequest(removed_article=budget_article()))
    finally:
        await engine.close()
    assert all(step['status'] != 'failed' for step in result['steps'])
    return result


def assert_screen(result, *, available=True, listing=None, failed=False,
                  flag=False, stays=False):
    ev = details(result, 'related_removals')
    assert ev['available'] is available
    assert ev['listing_reason'] == listing
    assert ev['model_failed'] is failed
    assert ev['flag'] is flag
    assert ev['kept_unchecked'] is (stays and not flag)
    assert ev['kept_in_scope'] is flag
    response = result['response']
    if stays:
        assert response['short_circuited_at'] is None
        assert response['verdict'] != 'LIKELY_LOW_PUBLIC_INTEREST'
        for name in ('source', 'web_search'):
            assert next(s for s in result['steps'] if s['name'] == name)['status'] == 'completed'
    else:
        assert response['short_circuited_at'] == 'relevance'
        assert response['verdict'] == 'LIKELY_LOW_PUBLIC_INTEREST'
    return ev


@pytest.mark.parametrize('fault,label', [
    (None, None), ('tab', 'unreachable'),
    ('tabs', 'archive_tabs_changed'), ('cap', 'archive_page_cap'),
])
async def test_listing_completeness(monkeypatch, archive_client, fault, label):
    client = await archive_client(archive_handler(fault=fault), contract='current')
    result = await graph(monkeypatch, client)
    ev = assert_screen(result, available=not bool(fault), listing=label,
                       stays=bool(fault))
    assert ev['model_confirmed'] is True
    if fault:
        assert ev['reason'].startswith("the archive's audit list was incomplete")
        assert ev['prefiltered']


@pytest.mark.parametrize('status,body,stays', [
    (500, None, True), ('timeout', None, True), ('exception', None, True),
    (403, None, True),
    (200, [], True), (200, {}, True), (404, None, False), (410, None, False),
])
async def test_record_read(monkeypatch, archive_client, status, body, stays):
    client = await archive_client(archive_handler(
        record_status=status, record_body=body), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=not stays,
                       stays=stays)
    assert ev['anchor_source'] == 'now'
    if stays:
        assert ev['reason'].startswith("this article's archive record could not be read")


@pytest.mark.parametrize('status,body,stays', [
    ('exception', None, True), (500, None, True), (404, None, True), (410, None, True),
    (200, [], True), (200, {}, True), (200, {'checks': None}, True),
    (200, {'checks': {}}, True), (200, {'checks': {'entries': None}}, True),
    (200, {'checks': {'entries': ['invented']}}, True),
    (200, {'checks': {'entries': [{}]}}, True),
    (200, {'checks': {'entries': [{'status': 404}]}}, True),
    (200, {'checks': {'entries': [{'check_date': 100, 'status': None}]}}, True),
    (200, {'checks': {'entries': [{'check_date': 100, 'status': True}]}}, True),
    (200, {'checks': {'entries': [{'check_date': 'soon', 'status': 200}]}}, True),
    *[(200, {'checks': {'entries': [{'check_date': date, 'status': 404}]}}, True)
      for date in ('soon', 0, None)],
    (200, None, False),
    (200, {'checks': {'entries': [{'check_date': 100, 'status': 200}]}}, False),
    (200, {'checks': {'entries': [{'check_date': 100, 'status': 10 ** 309}]}}, False),
    *[(200, {'checks': {'entries': [{'check_date': date, 'status': 200}]}}, True)
      for date in (253402300800, 1_700_000_000_000, 10 ** 309)],
    (200, {'checks': {'entries': [{'check_date': 2 ** 53 + 1, 'status': 200},
                                  {'check_date': 2 ** 53, 'status': 404}]}}, True),
])
async def test_checks_read(monkeypatch, archive_client, status, body, stays):
    client = await archive_client(archive_handler(
        record_status=200, checks_status=status, checks_body=body), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=not stays,
                       stays=stays)
    assert ev['anchor_source'] == 'now'


@pytest.mark.parametrize('date,anchor', [(True, 1), (-1, -1)])
async def test_an_unusable_dead_check_date_leaves_the_window_but_blocks_the_close(
        monkeypatch, archive_client, date, anchor):
    client = await archive_client(archive_handler(record_status=200, checks_body={
        'checks': {'entries': [{'check_date': date, 'status': 404}]}}), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert (ev['anchor_source'], ev['anchor_ts']) == ('first_dead_check', anchor)


@pytest.mark.parametrize('form,complete', [
    (int, True), (float, False), (str, False), (lambda t: t + 0.5, False),
])
async def test_only_whole_number_dates_count_as_read(
        monkeypatch, archive_client, form, complete):
    """Other forms still place the window, in the order it had before."""
    older, newer = 900_000_000, 1_000_000_000
    client = await archive_client(archive_handler(record_status=200, checks_body={
        'checks': {'entries': [{'check_date': form(older), 'status': 404},
                               {'check_date': form(newer), 'status': 404}]}}),
        contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=complete,
                       stays=not complete)
    # As text, "1000000000" sorts before "900000000".
    assert (ev['anchor_source'], ev['anchor_ts']) == (
        'first_dead_check', newer if form is str else older)


@pytest.mark.parametrize('dead,live', [
    (2 ** 53, 2 ** 53 + 1), (100, 253402300800), (100, 1_700_000_000_000), (100, 10 ** 309),
])
async def test_an_unreadable_later_live_check_keeps_a_flag_around_now(
        monkeypatch, archive_client, dead, live):
    """Dropping or rounding the live check would move the window to the older dead one."""
    client = await archive_client(archive_handler(
        record_status=200, rows=neighbours(censored=True), checks_body={'checks': {'entries': [
            {'check_date': live, 'status': 200}, {'check_date': dead, 'status': 404}]}}),
        contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1'), flag=True, stays=True)
    assert ev['anchor_source'] == 'now'


DAY = 86400


@pytest.mark.parametrize('unreadable', [
    None, {}, 'invented', {'check_date': 200, 'status': None},
    {'check_date': 'soon', 'status': 404},
])
@pytest.mark.parametrize('reply', ['NONE', '1'])
async def test_readable_checks_place_the_window_of_an_incomplete_read(
        monkeypatch, archive_client, unreadable, reply):
    """An unreadable check blocks the close, but a pattern around the old removal still flags."""
    detected = int(time.time()) - 60 * DAY
    entries = [{'check_date': detected, 'status': 404}] + ([unreadable] if unreadable is not None else [])
    client = await archive_client(archive_handler(
        record_status=200, checks_body={'checks': {'entries': entries}},
        rows=neighbours(censored=True, stamp=detected + DAY)), contract='current')
    flag, incomplete = reply == '1', unreadable is not None
    ev = assert_screen(await graph(monkeypatch, client, reply), flag=flag,
                       available=flag or not incomplete, stays=flag or incomplete)
    assert (ev['anchor_source'], ev['anchor_ts']) == ('first_dead_check', detected)
    assert ("this article's archive checks could not be fully read" in ev['reason']) is incomplete


@pytest.mark.parametrize('failure,listing', [
    ({'fault': 'tab'}, 'unreachable'), ({'record_status': 500}, None),
    ({'record_status': 200, 'checks_status': 500}, None),
])
async def test_incomplete_arrivals_can_flag(monkeypatch, archive_client, failure, listing):
    client = await archive_client(archive_handler(
        rows=neighbours(censored=True), **failure), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1'),
                       listing=listing, flag=True, stays=True)
    assert ev['human_censored'] == [20]
    assert 'more related removals may be missing' in ev['reason']


@pytest.mark.parametrize('reply,expected', [
    ('1', {1}), ('1 (none of the rest)', {1}), ('1, 99', {1}),
    ('NONE', set()), (' NONE\n', set()), ('none', None), ('"NONE"', None), ('NONE.', None),
    ('', None), ('There are no others', None), ('unusable prose', None),
    ('99', None), ('0, 99', None), ('NONE, 99', None), ('NONE others', None),
])
def test_parse_selection(reply, expected):
    assert rr.parse_selection(reply, 3) == expected


@pytest.mark.parametrize('reply,failed,flag', [
    ('', True, False), ('There are no others', True, False),
    ('99', True, False), ('1 (none of the rest)', False, True),
    ('NONE', False, False),
])
async def test_model_reply(monkeypatch, archive_client, reply, failed, flag):
    client = await archive_client(archive_handler(rows=neighbours(censored=True)),
                                  contract='current')
    ev = assert_screen(await graph(monkeypatch, client, reply), failed=failed,
                       flag=flag, stays=failed or flag)
    assert ev['model_confirmed'] is (not failed)


@pytest.mark.parametrize('reply,flag,ids', [
    ('NONE', False, []), ('1, 2, 3, 1', True, [20, 21, 22]),
    ('1, 2', False, []), ('1, 2, 3', True, [20, 21, 22]),
    # Twelve headlines: a final 1 may be the start of 10, 11 or 12.
    ('2, 3, 1', False, []), ('2, 3, 1,', True, [20, 21, 22]),
    ('These are 1, 2, 3, 4', False, []),
    ('1, 2, 3, ', True, [20, 21, 22]),
    ('1, 2, 3\n', True, [20, 21, 22]),
])
async def test_token_limited_reply(monkeypatch, archive_client, reply, flag, ids):
    client = await archive_client(archive_handler(rows=neighbours(12)), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, reply, 'length'),
                       failed=True, flag=flag, stays=True)
    assert ev['model_confirmed'] is False
    assert 'cut off by the token limit' in ev['reason']
    assert ('PATTERN FLAG' in ev['reason']) is flag
    assert [m['audit_id'] for m in ev['members']] == ids
    assert len(ev['prefiltered']) >= 12


@pytest.mark.parametrize('finish', ['length', 'stop', None])
async def test_agent_preserves_finish_reason(finish):
    async def create(**kwargs):
        response = ChatCompletion.model_validate({
            'id': 'invented', 'object': 'chat.completion', 'created': 0,
            'model': 'invented-model', 'choices': [{
                'index': 0, 'message': {'role': 'assistant', 'content': 'NONE'},
                'finish_reason': finish or 'stop',
            }],
        })
        if finish is None:
            del response.choices[0].finish_reason
        return response
    model = SimpleNamespace(
        name='invented-model', max_tokens=40, temperature=0,
        thinking_control=None,
        client=SimpleNamespace(chat=SimpleNamespace(
            completions=SimpleNamespace(create=create))),
    )
    result = await Agent(model, result_type=str, system_prompt='Select').run('Invented')
    assert result.data == 'NONE'
    assert result.finish_reason == finish


@pytest.mark.parametrize('failing_slow', [False, True])
@pytest.mark.parametrize('held_in', ['listing', 'model'])
async def test_audits_sharing_a_client_keep_their_own_listing_outcome(
        archive_client, held_in, failing_slow):
    """The slow audit waits in its listing or in its model call while the fast one runs."""
    waiting, fast_done = asyncio.Event(), asyncio.Event()
    slow_now = int(time.time())
    fast_now = slow_now - 10
    failing_now = slow_now if failing_slow else fast_now

    async def hold():
        waiting.set()
        await fast_done.wait()

    async def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(404)
        now, tab = int(request.url.params['date_to']), request.url.params['tab']
        if held_in == 'listing' and now == slow_now and tab == AUDIT_TABS[1]:
            await hold()
        if now == failing_now and tab == 'closed':
            return httpx.Response(500)
        return listing_page(request, neighbours() if tab == 'to_review' else [],
                            workflow=CURRENT_TABS)

    class SlowAgent:
        async def run(self, prompt, model_settings=None):
            if held_in == 'model':
                await hold()
            return SimpleNamespace(data='NONE')

    client = await archive_client(handle, contract='current')
    slow = asyncio.create_task(rr.run(budget_article(), SlowAgent(), client=client, now=slow_now))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        fast = await rr.run(budget_article(), FakeAgent('NONE'), client=client, now=fast_now)
    finally:
        fast_done.set()
    slow_ev = await asyncio.wait_for(slow, 5)
    for ev, failing in ((slow_ev, failing_slow), (fast, not failing_slow)):
        assert ev.prefiltered and ev.model_confirmed
        assert ev.available is not failing
        assert ev.listing_reason == ('unreachable' if failing else None)


@pytest.mark.parametrize('failing_slow', [False, True])
async def test_audits_sharing_a_client_keep_their_own_record_outcome(
        archive_client, failing_slow):
    """The slow audit has read its record and waits in its listing while the fast one runs."""
    waiting, fast_done = asyncio.Event(), asyncio.Event()
    slow_now = int(time.time())
    fast_now = slow_now - 10
    slow_article = budget_article()
    fast_article = slow_article.model_copy(update={'url': 'https://publisher.example/invented'})
    failing_url = (slow_article if failing_slow else fast_article).url

    async def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(500 if request.url.params['url'] == failing_url else 404)
        if int(request.url.params['date_to']) == slow_now:
            waiting.set()
            await fast_done.wait()
        return listing_page(request, [], workflow=CURRENT_TABS)

    client = await archive_client(handle, contract='current')
    slow = asyncio.create_task(rr.run(slow_article, None, client=client, now=slow_now))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        fast = await rr.run(fast_article, None, client=client, now=fast_now)
    finally:
        fast_done.set()
    slow_ev = await asyncio.wait_for(slow, 5)
    assert slow_ev.available is not failing_slow
    assert fast.available is failing_slow


@pytest.mark.parametrize('initial,final', [(403, 404), (403, 200)])
async def test_owned_outcome_uses_retry_status(archive_client, initial, final):
    calls = 0

    async def token(**kwargs):
        return 'invented-token'

    def handle(request):
        nonlocal calls
        calls += 1
        return httpx.Response(initial if calls == 1 else final, json=current_read())

    client = await archive_client(handle)
    client.auth = SimpleNamespace(get_token=token)
    with own_read_outcome() as outcome:
        await client.get_article_by_url(budget_article().url)
    assert outcome == {'state': 'ok' if final == 200 else 'unreachable', 'status': final}


async def test_multiple_gaps_keep_arrived_members(monkeypatch, archive_client):
    client = await archive_client(archive_handler(
        fault='tab', record_status=500), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1'),
                       available=False, listing='unreachable', stays=True)
    assert len(ev['members']) == 1
    assert ev['reason'].startswith(
        "the archive's audit list was incomplete and "
        "this article's archive record could not be read")


async def test_missing_owned_outcome_is_a_gap():
    class UnreportedArchive:
        enabled = True

        async def get_article_by_url(self, url):
            return None

        async def audits_created_between(self, lo, hi):
            return []

    ev = await rr.run(budget_article(), None, client=UnreportedArchive())
    assert ev.available is False
    assert ev.reason.startswith("this article's archive record could not be read")


async def test_no_token_is_a_gap(monkeypatch, archive_client):
    from audit.workflow import archive_search

    async def evidence_only(*args, **kwargs):
        # Keep this transient-auth fixture scoped to the related-removals reads.
        return archive_search.ArchiveSearchEvidence()

    monkeypatch.setattr(archive_search, 'run', evidence_only)
    calls = 0

    async def token(**kwargs):
        nonlocal calls
        calls += 1
        return None if calls <= 2 else 'invented-token'

    client = await archive_client(archive_handler(), contract='current')
    client.auth = SimpleNamespace(get_token=token, wallet_state='auth_unavailable')
    assert_screen(await graph(monkeypatch, client), available=False, stays=True)


UNUSED = ("a person's decision that a removal is censored was not used, because the archive "
          'list holds another entry with the same article, title or address')


def exhibit(number, slug, *, title='Invented exhibit', censored=False, **fields):
    stamp = int(time.time()) - 100 + number
    return current_audit(number, created_at=stamp, decision='censored' if censored else None,
                         article=current_article(number, title=title, link=(
                             f'https://news.example/{slug}')), **fields)


CHANGED = ("a removal that a person decided censored changed while the archive's audit "
           'list was being read')
MATCH = 'karacam-water-budget-reservoir'


def term_rows(n, title, *, censored=False, stamp=None):
    stamp = stamp or int(time.time()) - 100
    return [current_audit(
        100 + i, created_at=stamp + i,
        decision='censored' if censored and i == n - 1 else None,
        article=current_article(100 + i, title=f'{title(i)} item {i}'),
    ) for i in range(n)]


def distinct_terms(monkeypatch):
    terms = {f'qz{chr(97 + i)}': f'QZ{chr(65 + i)}' for i in range(23)}
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        terms, set(), dict.fromkeys(terms, 'acronym')))
    return list(terms.values())


@pytest.mark.parametrize('n', [10, 20, 40])
async def test_all_terms_dropped_keeps_article(monkeypatch, archive_client, n):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'karacam water': 'Karaçam Water', 'kzb': 'KZB'}, {'budget'},
        {'karacam water': 'bigram', 'kzb': 'acronym'}))
    rows = term_rows(n, lambda i: 'Karaçam Water KZB budget')
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert 'Karaçam Water' in ev['reason'] and 'KZB' in ev['reason']
    assert "this article's key terms" not in ev['reason']
    assert 'remaining key terms' in ev['reason']


@pytest.mark.parametrize('fault', [None, 'tab'])
@pytest.mark.parametrize('select', [False, True])
async def test_cut_candidates_keep_censored_newest(monkeypatch, archive_client, fault, select):
    terms = distinct_terms(monkeypatch)
    rows = term_rows(23, lambda i: terms[i], censored=True)
    client = await archive_client(archive_handler(rows=rows, fault=fault), contract='current')
    prompts = []
    ev = assert_screen(await graph(monkeypatch, client, '15' if select else 'NONE',
                                   prompts=prompts),
                       available=select, listing='unreachable' if fault else None,
                       flag=select, stays=True)
    assert ev['matched'] == 23 and len(ev['prefiltered']) == 15
    assert [m['audit_id'] for m in ev['prefiltered']] == list(range(100, 114)) + [122]
    assert 'only 15 of the 23 removals' in ev['reason']
    assert terms[-1] in prompts[0]
    assert '; 23 shared key terms; the model confirmed' in ev['reason']
    if select:
        assert ev['human_censored'] == [122]
    if fault and not select:
        assert ev['reason'].startswith("the archive's audit list was incomplete and only 15")


async def test_exactly_fifteen_preserves_prompt_order(monkeypatch, archive_client):
    terms = distinct_terms(monkeypatch)
    rows = term_rows(15, lambda i: terms[i], censored=True)
    for row in rows:  # equal times keep the order in which the archive listed them
        row['created_at'] = rows[0]['created_at']
    client = await archive_client(archive_handler(rows=rows), contract='current')
    prompts = []
    ev = assert_screen(await graph(monkeypatch, client, prompts=prompts))
    assert ev['matched'] == 15
    assert [m['audit_id'] for m in ev['prefiltered']] == list(range(100, 115))
    members = [rr.RelatedRemoval.model_validate(m) for m in ev['prefiltered']]
    assert prompts == [rr.build_prompt(budget_article(), members)]
    shown = [line.split('] ')[1] for line in prompts[0].splitlines() if '. [' in line]
    assert shown == [f'{terms[i]} item {i}' for i in range(15)]


async def test_a_dropped_acronym_with_remaining_candidates(monkeypatch, archive_client):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'kzb': 'KZB', 'qza': 'QZA'}, set(), {'kzb': 'acronym', 'qza': 'acronym'}))
    rows = term_rows(8, lambda i: 'KZB ' + ('QZA' if i == 0 else ''))
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert ev['model_confirmed'] and 'left out (KZB)' in ev['reason']


@pytest.mark.parametrize('strong', [False, True])
async def test_dropped_term_with_remaining_candidates(monkeypatch, archive_client, strong):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'kzb': 'KZB', **({'common name': 'Common Name'} if strong else {})},
        {'common'}, {'kzb': 'acronym', **({'common name': 'bigram'} if strong else {})}))
    rows = term_rows(8, lambda i: ('KZB ' if i == 0 else '') + 'Common Name')
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=not strong, stays=strong)
    assert ev['model_confirmed'] and len(ev['prefiltered']) == 1
    if strong:
        assert 'Common Name' in ev['reason']
    else:
        assert ev['reason'].endswith('1 key term(s) ignored as too common')
        assert '1 key term(s) ignored as too common' in rr.describe(
            rr.RelatedRemovalsEvidence.model_validate(ev))


async def test_truncated_checks_keep_old_removal_in_audit(monkeypatch, archive_client):
    now = int(time.time())
    removed = now - 60 * 86400
    rows = neighbours(censored=True, stamp=removed + 86400)
    checks = {'checks': {'entries': [
        {'check_date': now - i * 86400, 'status': 404} for i in range(10)
    ], 'has_more': True}}
    client = await archive_client(archive_handler(
        rows=rows, record_status=200, checks_body=checks), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert 'checks could not be fully read' in ev['reason']


@pytest.mark.parametrize('agent_mode', ['missing', 'failed'])
@pytest.mark.parametrize('coverage', ['cut', 'strong'])
async def test_coverage_gap_survives_unavailable_model(
        monkeypatch, archive_client, agent_mode, coverage):
    if coverage == 'cut':
        terms = distinct_terms(monkeypatch)
        rows = term_rows(23, lambda i: terms[i])
        gap = 'only 15 of the 23 removals'
    else:
        monkeypatch.setattr(rr, 'key_terms', lambda *args: (
            {'kzb': 'KZB', 'common name': 'Common Name'}, set(),
            {'kzb': 'acronym', 'common name': 'bigram'}))
        rows = term_rows(8, lambda i: ('KZB ' if i == 0 else '') + 'Common Name')
        gap = 'left out (Common Name)'

    class FailedAgent:
        async def run(self, *args, **kwargs):
            raise RuntimeError('Invented failure')

    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = await rr.run(budget_article(), None if agent_mode == 'missing' else FailedAgent(),
                      client=client)
    assert ev.available is False and ev.model_failed
    assert gap in ev.reason and 'shown to the model' not in ev.reason
    assert f'{23 if coverage == "cut" else 1} candidate(s) shared key terms' in ev.reason


async def test_only_weak_terms_dropped_with_nothing_remaining(monkeypatch, archive_client):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: ({}, {'common'}, {}))
    rows = term_rows(8, lambda i: 'common')
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert 'left out (common)' in ev['reason']
    assert 'none shares enough of the remaining key terms' in ev['reason']


async def test_gap_names_strong_terms_first_and_limits_names(monkeypatch, archive_client):
    entities = {'common name': 'Common Name', 'kzb': 'KZB'}
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        entities, {'alpha', 'beta', 'delta', 'epsilon', 'gamma'},
        {'common name': 'bigram', 'kzb': 'acronym'}))
    rows = term_rows(8, lambda i: 'Common Name KZB alpha beta delta epsilon gamma')
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert 'left out (Common Name, KZB, alpha, beta, delta and 2 more)' in ev['reason']


@pytest.mark.parametrize('decision,same,stays', [
    ('censored', 'title', True), ('censored', 'address', True),
    ('relocated', 'title', False), ('censored', None, False), ('listed', 'address', False),
])
async def test_a_censored_twin_behind_an_undecided_one_prevents_a_close(
        monkeypatch, archive_client, decision, same, stays):
    first, twin = neighbours(2)
    listed = decision == 'listed'
    title = twin['article']['title'] if listed else 'Invented pottery exhibit'
    article = {**twin['article'], 'title': title, 'link':
               'https://news.example/invented-pottery'}
    if same:
        field = 'title' if same == 'title' else 'link'
        article[field] = first['article'][field]
    twin = {**twin, 'decision': 'censored' if listed else decision,
            'created_at': first['created_at'] + 10, 'article': article}
    client = await archive_client(archive_handler(rows=[first, twin]), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=not stays, stays=stays)
    assert [m['audit_id'] for m in ev['prefiltered']] == ([20, 21] if listed else [20])
    assert (UNUSED in ev['reason']) is stays


@pytest.mark.parametrize('reply', ['NONE', '1'])
async def test_a_decision_seen_only_in_a_later_tab_prevents_a_close(
        monkeypatch, archive_client, reply):
    """One audit moves from one tab to another while the list is being read."""
    before = neighbours()[0]
    client = await archive_client(moving_tabs(
        [before], [{**before, 'decision': 'censored'}]), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, reply), available=False, stays=True)
    assert [m['decision'] for m in ev['prefiltered']] == [None]
    assert CHANGED in ev['reason']


@pytest.mark.parametrize('contract', ['current', 'legacy'])
@pytest.mark.parametrize('first,later,stays', [
    ({}, {'title': 'Third show'}, True),
    ({'censored': True}, {'title': 'Third show'}, True),
    ({'censored': True}, {'slug': 'three'}, True),
    ({'censored': True}, {'article_id': 99}, True),
    ({'slug': ''}, {}, True),
    ({'censored': True}, {}, False),
])
async def test_a_censored_removal_that_changes_during_the_listing_prevents_a_close(
        monkeypatch, archive_client, contract, first, later, stays):
    later = dict(later)
    article_id = later.pop('article_id', None)
    entry = {'slug': 'two', 'title': 'Other show'}
    before = exhibit(21, **{**entry, **first})
    if first.get('slug') == '':
        before['article']['link'] = None
    after = exhibit(21, **{**entry, 'censored': True, **later})
    if article_id:
        after['article']['id'] = article_id
    client = await archive_client(moving_tabs([before], [after]), contract=contract)
    ev = assert_screen(await graph(monkeypatch, client), available=not stays, stays=stays)
    assert (CHANGED in ev['reason']) is stays


def moving_tabs(before, after):
    def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(404)
        if request.url.path != '/audits':
            return archive_handler()(request)
        legacy = 'status' in request.url.params
        key = request.url.params['status' if legacy else 'tab']
        rows = {'to_review': before, 'closed': after, '0': before, '4': after}.get(key, [])
        return listing_page(request, rows, workflow=None if legacy else CURRENT_TABS)
    return handle


async def test_ignored_terms_are_counted_beside_other_gaps_and_in_a_flag(
        monkeypatch, archive_client):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'kzb': 'KZB'}, {'common'}, {'kzb': 'acronym'}))
    rows = term_rows(8, lambda i: ('KZB ' if i == 7 else '') + 'common', censored=True)
    for reply in ('NONE', '1'):
        client = await archive_client(archive_handler(rows=rows, fault='tab'), contract='current')
        ev = assert_screen(await graph(monkeypatch, client, reply), available=reply == '1',
                           listing='unreachable', flag=reply == '1', stays=True)
        text = rr.describe(rr.RelatedRemovalsEvidence.model_validate(ev))
        for told in (ev['reason'], text):
            assert told.count('1 key term(s) ignored as too common') == 1


async def test_a_censored_twin_never_replaces_the_evidence_that_flags(
        monkeypatch, archive_client):
    """The older twin matches through its address only; it must stay in the list."""
    rows = neighbours(4)
    rows[0]['article'].update(title='Invented exhibit', link=(
        'https://news.example/karacam-water-budget-reservoir-report'))
    rows[3]['article'].update(title='Invented exhibit', link='https://news.example/exhibit')
    rows[3].update(decision='censored', created_at=rows[0]['created_at'] + 10)
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1, 2, 3'), flag=True, stays=True)
    assert [m['audit_id'] for m in ev['members']] == [20, 21, 22]


async def test_a_cut_list_holds_at_most_fifteen_headlines(monkeypatch, archive_client):
    """Audit numbers that are equal only as whole numbers must not widen the list."""
    terms = distinct_terms(monkeypatch)
    rows = term_rows(16, lambda i: terms[i])
    rows[15]['id'] = str(rows[14]['id'])
    client = await archive_client(archive_handler(rows=rows), contract='current')
    prompts = []
    ev = assert_screen(await graph(monkeypatch, client, prompts=prompts),
                       available=False, stays=True)
    assert ev['matched'] == 16 and len(ev['prefiltered']) == 15
    assert prompts[0].count('Invented paper') == 15


@pytest.mark.parametrize('number', ['21', 99])
async def test_a_listed_censored_removal_never_covers_for_another(
        monkeypatch, archive_client, number):
    """Audit numbers may be equal once read as whole numbers; the entries still differ."""
    plain, twin, listed = neighbours(3)
    twin.update(decision='censored', created_at=plain['created_at'] + 10)
    twin['article']['title'] = plain['article']['title']
    listed.update(id=number, decision='censored', created_at=plain['created_at'] + 20)
    client = await archive_client(archive_handler(rows=[plain, twin, listed]),
                                  contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1'), available=False, stays=True)
    assert [m['decision'] for m in ev['prefiltered']] == [None, 'censored']
    assert UNUSED in ev['reason']


@pytest.mark.parametrize('address,stays', [
    ('karacam-water-budget-reservoir-report', True), ('another-exhibit', False)])
@pytest.mark.parametrize('others', [0, 2])
async def test_a_dropped_censored_duplicate_that_matches_itself_prevents_a_close(
        monkeypatch, archive_client, others, address, stays):
    """The kept entry with the same title shares no key terms, so neither would be listed."""
    rows = neighbours(2 + others)
    rows[0]['article'].update(title='Invented exhibit', link='https://news.example/exhibit')
    rows[1]['article'].update(title='Invented exhibit', link=f'https://news.example/{address}')
    rows[1].update(decision='censored', created_at=rows[0]['created_at'] + 10)
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=not stays, stays=stays)
    assert len(ev['prefiltered']) == others
    assert (UNUSED in ev['reason']) is stays


@pytest.mark.parametrize('rows,shown', [
    # Two censored entries with one title: the second is dropped behind the listed first.
    ([exhibit(20, MATCH, censored=True), exhibit(21, f'{MATCH}-2', censored=True)], [20]),
    # The listed entry matches through its address only; the dropped one shares nothing itself.
    ([exhibit(20, MATCH), exhibit(21, 'exhibit', censored=True)], [20]),
    # Several dropped duplicates are judged one by one.
    ([exhibit(20, 'exhibit'), *[exhibit(21 + i, f'water-{i}', censored=True)
                                for i in range(4)]], []),
    ([exhibit(20, 'exhibit'), *[exhibit(21 + i, f'{MATCH}-{i}', censored=True)
                                for i in range(9)]], []),
    # Dropped behind another entry of the same article, but its title is listed.
    ([exhibit(20, MATCH, title='Orchid show', censored=True),
      exhibit(21, 'two', title='Other show'),
      {**exhibit(22, 'two', censored=True), 'article': {
          **exhibit(21, 'two', title='Orchid show')['article']}}], [20]),
    # Dropped behind an unlisted title, but the address is listed.
    ([exhibit(20, 'one', title='Karaçam water budget'), exhibit(21, 'two'),
      exhibit(22, 'one', censored=True)], [20]),
])
async def test_a_dropped_censored_duplicate_prevents_a_close(
        monkeypatch, archive_client, rows, shown):
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client), available=False, stays=True)
    assert [m['audit_id'] for m in ev['prefiltered']] == shown
    assert UNUSED in ev['reason']


async def test_a_dropped_duplicate_without_a_usable_number_keeps_the_flag(
        monkeypatch, archive_client):
    rows = [exhibit(20, 'one', title='Karaçam water budget', censored=True),
            exhibit(21, 'exhibit'), {**exhibit(22, MATCH, censored=True), 'id': None}]
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1'), flag=True, stays=True)
    assert ev['human_censored'] == [20] and UNUSED in ev['reason']


async def test_a_dropped_duplicate_that_shares_one_name_prevents_a_close(
        monkeypatch, archive_client):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'yeni dunya': 'Yeni Dünya'}, {'common'}, {'yeni dunya': 'bigram'}))
    await _exhibit_slugs(monkeypatch, archive_client, 'yeni-dunya-report')


async def test_a_short_recurring_name_counts_as_the_prefilter_counts_it(
        monkeypatch, archive_client):
    monkeypatch.setattr(rr, 'key_terms', lambda *args: (
        {'kzb': 'Kzb'}, {'kzb', 'common'}, {'kzb': 'single'}))
    await _exhibit_slugs(monkeypatch, archive_client, 'kzb-report')


async def _exhibit_slugs(monkeypatch, archive_client, name):
    for slug, stays in ((name, True), ('common-report', False)):
        rows = [exhibit(20, 'exhibit'), exhibit(21, slug, censored=True)]
        client = await archive_client(archive_handler(rows=rows), contract='current')
        assert_screen(await graph(monkeypatch, client), available=not stays, stays=stays)


@pytest.mark.parametrize('papers,censored', [(0, True), (1, True), (3, False)])
@pytest.mark.parametrize('own_headline', [True, False])
async def test_one_headline_counts_once_per_other_newspaper(
        monkeypatch, archive_client, own_headline, papers, censored):
    """Each newspaper lists its copy twice; the article's own newspaper never counts."""
    article = budget_article()
    title = article.title if own_headline else 'Karaçam water budget reservoir report'
    hosts = [f'paper-{i}.example' for i in range(papers)]
    if own_headline:
        hosts.append(host_of(article.url))
    rows = [current_audit(
        20 + i, created_at=int(time.time()) - 60 + i, decision='censored' if censored else None,
        article=current_article(20 + i, title=title, link=f'https://{host}/{name}',
                                newspaper={'slug': host, 'display_name': host}),
    ) for i, (host, name) in enumerate((h, n) for h in hosts for n in ('first', 'second'))]
    client = await archive_client(archive_handler(rows=rows), contract='current')
    ev = assert_screen(await graph(monkeypatch, client, '1, 2, 3'),
                       flag=papers > 0, stays=papers > 0)
    assert ev['window_size'] == len(ev['members']) == papers
