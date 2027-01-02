"""Both archive contracts, using fabricated inline responses and offline transports."""
import asyncio
from copy import deepcopy

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from audit.clients.karakutu import (
    AUDIT_STATUSES,
    AUDIT_TABS,
    KarakutuClient,
    audit_status_code,
    normalize_article,
)
from audit.clients.models import ArticleRecord
from audit.db import ArchiveDecisionChange, ArticleRow
from audit.evidence import archive_output, record_full_evidence, summary, text_summary
from test_poller import service


def current_article(article_id=7, **values):
    return {
        'id': article_id, 'link': f'https://news.example/invented-{article_id}',
        'title': 'Invented report', 'description': 'Invented description',
        'publish_date': '2030-03-11', 'language_code': 'en', 'image': None,
        'newspaper': {'slug': 'invented-paper', 'display_name': 'Invented paper',
                      'country': 'XX'},
        'authors': [], 'access_right': 'open_public', 'status': 404,
        'availability': None, 'version_id': 17, **values,
    }


def current_audit(audit_id=12, status='pending', **values):
    return {
        'id': audit_id, 'status': status, 'decision': 'censored',
        'created_at': 100, 'censorship_date': 101, 'article': current_article(),
        'censorship_actor': None, 'stated_reason': None, 'public_description': None,
        'is_unread': False, 'evidence_count': 0, **values,
    }


def current_read(**values):
    return {
        'article': current_article(),
        'latest_version': {
            'id': 17, 'title': 'Invented snapshot', 'description': None,
            'metadata_info': None, 'kind': 'editorial', 'check_date': 110,
            'content_hash': 'invented-hash', 'news_text': 'Invented archived prose.',
        },
        'audit_decision': 'censored', 'change_metrics': None,
        'versions': None, 'checks': None, 'redirect': None,
        'redirected_from': None, **values,
    }


CURRENT_TABS = ('to_review', 'in_progress', 'ready_to_publish', 'republished', 'closed')
CURRENT_STATUSES = ('pending', 'skipped', 'in_review', 'investigated', 'published')
LEGACY_TABS = ('to_review', 'in_progress', 'done', 'skipped')


def problem():
    return httpx.Response(422, json={
        'type': 'about:blank', 'title': 'Unprocessable Entity', 'status': 422,
    }, headers={'content-type': 'application/problem+json'})


def listing_page(request, items, *, workflow=None):
    """Paginated public or workflow envelope; deliberate faults may override it."""
    if isinstance(items, httpx.Response):
        return items
    page = int(request.url.params.get('page', 1))
    has_more = len(items) == 100
    body = {
        'items': items, 'total': (page - 1) * 100 + len(items) + int(has_more),
        'page': page, 'page_size': 100, 'total_pages': page + int(has_more),
        'has_more': has_more,
    }
    if workflow:
        body.update(counts=dict.fromkeys(workflow, 0),
                    unread_counts=dict.fromkeys(workflow, 0))
        if workflow == CURRENT_TABS:
            body['facets'] = {key: {} for key in (
                'term_facets', 'range_facets', 'histogram_facets', 'exhaustive_facets')}
    return httpx.Response(200, json=body)


def current_server(page=None, *, requests=None):
    """Current archive rejects legacy params before serving workflow pages."""
    def handle(request):
        assert request.method == 'GET' and request.url.path == '/audits'
        params = dict(request.url.params)
        if requests is not None:
            requests.append(params)
        if (params.get('tab') not in CURRENT_TABS or 'view' in params
                or ('status' in params and params['status'] not in CURRENT_STATUSES)):
            return problem()
        index = CURRENT_TABS.index(params['tab'])
        items = page(request) if page else [current_audit(
            index + 10, CURRENT_STATUSES[index], article=current_article(index + 1))]
        return listing_page(request, items, workflow=CURRENT_TABS)
    return handle


def legacy_server(page=None, *, requests=None, empty_workflow=False):
    """Legacy defaults to workflow even with tab; public uses integer status."""
    def handle(request):
        assert request.method == 'GET' and request.url.path == '/audits'
        params = dict(request.url.params)
        if requests is not None:
            requests.append(params)
        raw = params.get('status')
        if raw is not None and not raw.lstrip('-').isdigit():
            return problem()
        code = int(raw or 0)
        if params.get('view', 'workflow') == 'public':
            items = page(request) if page else [{
                **current_audit(code + 10, code, article=current_article(
                    code + 1, newspaper='Invented paper')),
                'news_link_id': code + 1, 'decision': 'preservation', 'updated_at': 120,
            }]
            return listing_page(request, items)
        if params.get('tab') not in LEGACY_TABS:
            return problem()
        item = current_audit(article=current_article(newspaper='Invented paper'))
        item.pop('status')
        item['audit_status'] = 0
        return listing_page(request, [] if empty_workflow else [item],
                            workflow=(*LEGACY_TABS, 'ready_to_publish'))
    return handle


@pytest.fixture
async def archive_client():
    clients = []

    async def create(handle, contract=None):
        client = KarakutuClient('https://archive.example')
        await client.http.aclose()
        client.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        client.audit_contract = contract
        clients.append(client)
        return client

    yield create
    for client in clients:
        await client.close()


@pytest.mark.parametrize('params', [
    {}, {'tab': 'to_review', 'view': 'public'},
    {'tab': 'to_review', 'status': '0'}, {'tab': 'done'},
])
def test_current_server_rejects_legacy_parameters(params):
    response = current_server()(httpx.Request('GET', 'https://archive.example/audits',
                                              params=params))
    assert response.status_code == 422
    assert response.headers['content-type'] == 'application/problem+json'
    assert response.json()['status'] == 422


@pytest.mark.parametrize('status', [None, *AUDIT_STATUSES])
def test_current_server_workflow_shape(status):
    params = {'tab': 'to_review'}
    if status is not None:
        params['status'] = status
    response = current_server()(httpx.Request('GET', 'https://archive.example/audits',
                                              params=params))
    assert response.status_code == 200
    assert set(response.json()) == {
        'items', 'total', 'page', 'page_size', 'total_pages', 'has_more',
        'counts', 'unread_counts', 'facets',
    }
    assert response.json()['items'][0]['status'] in CURRENT_STATUSES
    assert tuple(response.json()['counts']) == CURRENT_TABS


@pytest.mark.parametrize('tab', [*LEGACY_TABS, 'ready_to_publish', 'republished', 'closed'])
def test_legacy_server_tab_defaults_to_workflow(tab):
    response = legacy_server()(httpx.Request('GET', 'https://archive.example/audits',
                                             params={'tab': tab}))
    assert response.status_code == (200 if tab in LEGACY_TABS else 422)
    if tab in LEGACY_TABS:
        item = response.json()['items'][0]
        assert item['audit_status'] == 0 and 'status' not in item
        assert item['article']['newspaper'] == 'Invented paper'
    else:
        assert response.headers['content-type'] == 'application/problem+json'


@pytest.mark.parametrize('status', AUDIT_STATUSES)
def test_legacy_server_rejects_string_status(status):
    response = legacy_server()(httpx.Request('GET', 'https://archive.example/audits',
                                             params={'view': 'public', 'status': status}))
    assert response.status_code == 422
    assert response.headers['content-type'] == 'application/problem+json'


async def test_unknown_current_negotiates_once_then_lists_all_tabs(archive_client):
    requests = []
    client = await archive_client(current_server(requests=requests))
    rows = await client.audits_created_between(0, 200)
    assert client.audit_contract == 'current'
    assert [r['audit_id'] for r in rows] == list(range(10, 15))
    assert [r['status'] for r in rows] == list(range(5))
    assert len(requests) == 6
    assert requests[0]['view'] == 'public' and requests[0]['status'] == '0'
    assert [p['tab'] for p in requests[1:]] == list(AUDIT_TABS)
    assert all('view' not in p and 'status' not in p for p in requests[1:])
    assert await client.audits_created_between(0, 200) == rows
    assert [p['tab'] for p in requests[6:]] == list(AUDIT_TABS)


@pytest.mark.parametrize('empty_workflow', [False, True])
@pytest.mark.parametrize('cached,server,expected', [
    ('legacy', current_server, 'current'), ('current', legacy_server, 'legacy'),
])
async def test_cached_contract_heals_after_archive_change(
        archive_client, cached, server, expected, empty_workflow):
    requests = []
    handle = (server(requests=requests, empty_workflow=empty_workflow)
              if server is legacy_server else server(requests=requests))
    client = await archive_client(handle, cached)
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert client.audit_contract == expected
    assert [r['audit_id'] for r in rows] == list(range(10, 15))
    assert [r['status'] for r in rows] == list(range(5))
    assert client.listing_reason is None
    if expected == 'current':
        assert requests[0]['view'] == 'public' and requests[0]['status'] == '0'
        assert [p['tab'] for p in requests[1:]] == list(AUDIT_TABS)
    else:
        assert len(requests) == 6 and requests[0]['tab'] == 'to_review'
        assert [p['status'] for p in requests[1:]] == list(map(str, range(5)))
        assert all(p['view'] == 'public' and 'tab' not in p for p in requests[1:])
    before = len(requests)
    assert await client.audits_created_between(0, 200) == rows
    assert len(requests) == before + 5


@pytest.mark.parametrize('failure', ['timeout', '500'])
async def test_concurrent_article_success_cannot_negotiate_failed_listing(
        archive_client, failure):
    held, release = asyncio.Event(), asyncio.Event()
    requests = []
    server = current_server(requests=requests)
    fail_listing = True
    failed_requests = []

    async def handle(request):
        if request.url.path == '/articles/7':
            return httpx.Response(200, json=current_read())
        if fail_listing:
            failed_requests.append(dict(request.url.params))
            held.set()
            await release.wait()
            if failure == 'timeout':
                raise httpx.ReadTimeout('Invented timeout', request=request)
            return httpx.Response(500)
        return server(request)

    client = await archive_client(handle)
    listing = asyncio.create_task(client.audits_created_between(0, 200))
    try:
        await asyncio.wait_for(held.wait(), 2)
        article = await client.get_article(7)
        assert article.id == 7 and client.state == 'ok'
        assert not listing.done() and client.audit_contract is None
    finally:
        release.set()
        failed_rows = await asyncio.wait_for(listing, 2)
    assert failed_rows is None and client.audit_contract is None
    assert client.listing_reason == 'unreachable'
    assert len(failed_requests) == 5
    assert all(p['view'] == 'public' and 'tab' not in p for p in failed_requests)
    fail_listing = False
    rows = await client.audits_created_between(0, 200)
    assert [r['audit_id'] for r in rows] == list(range(10, 15))
    assert client.audit_contract == 'current'
    assert len(requests) == 6 and requests[0]['view'] == 'public'
    assert [p['tab'] for p in requests[1:]] == list(AUDIT_TABS)


async def test_concurrent_first_use_listings_keep_contract_per_call(archive_client):
    held, release = asyncio.Event(), asyncio.Event()
    requests = []
    server = current_server(requests=requests)

    async def handle(request):
        if request.url.params.get('tab') == 'to_review' and not held.is_set():
            held.set()
            await release.wait()
        return server(request)

    client = await archive_client(handle)
    first = asyncio.create_task(client.audits_created_between(0, 200, require_complete=True))
    try:
        await asyncio.wait_for(held.wait(), 2)
        second = await asyncio.wait_for(
            client.audits_created_between(0, 200, require_complete=True), 2)
        assert client.audit_contract == 'current' and not first.done()
    finally:
        release.set()
        first_rows = await asyncio.wait_for(first, 2)
    assert first_rows == second
    assert [r['audit_id'] for r in first_rows] == list(range(10, 15))
    assert [r['status'] for r in first_rows] == list(range(5))
    assert len(requests) == 12
    assert sum('view' in p for p in requests) == 2
    for params in requests:
        if 'tab' in params:
            assert params['tab'] in AUDIT_TABS
            assert 'status' not in params and 'view' not in params
        else:
            assert params['view'] == 'public' and params['status'] == '0'
    assert [p['tab'] for p in requests if 'tab' in p] == list(AUDIT_TABS) * 2


@pytest.mark.parametrize('value,expected', [
    *[(i, i) for i in range(5)],
    *[(name, i) for i, name in enumerate(AUDIT_STATUSES)],
    (True, None), (False, None), (-1, None), (5, None), (1.0, None),
    ('0', None), ('unknown', None), ('Pending', None), (None, None),
    ([], None), ({}, None),
])
def test_audit_status_codes(value, expected):
    assert audit_status_code(value) == expected


async def test_current_listing_tabs_statuses_newspaper_and_dedup(archive_client):
    requests = []

    def handle(request):
        params = dict(request.url.params)
        assert request.method == 'GET'
        assert 'view' not in params and 'status' not in params
        assert params == {
            'tab': AUDIT_TABS[(len(requests) - 2) % 5], 'date_from': '10',
            'date_to': '200', 'page': '1', 'page_size': '100',
            'sort_by': 'created_at', 'sort_order': 'desc',
        }
        index = AUDIT_TABS.index(params['tab'])
        # Tab membership is deliberately independent of status ordering.
        item = current_audit(index + 1, AUDIT_STATUSES[4 - index],
                             article=current_article(index + 1))
        if index == 1:
            item['article']['newspaper'] = {'slug': 'invented-slug'}
        if index == 2:
            item['article']['newspaper'] = 'Invented legacy publisher'
        if index == 3:
            item['article']['newspaper'] = {}
        return [current_audit(99, 'in_review', decision='relocated'), item]

    client = await archive_client(current_server(handle, requests=requests))
    rows = await client.audits_created_between(10, 200)
    assert client.audit_contract == 'current'
    assert [r['audit_id'] for r in rows] == [99, 1, 2, 3, 4, 5]
    assert [r['status'] for r in rows] == [2, 4, 3, 2, 1, 0]
    assert [r['newspaper'] for r in rows] == [
        'Invented paper', 'Invented paper', 'invented-slug',
        'Invented legacy publisher', '', 'Invented paper',
    ]
    assert all(r['updated_at'] is None for r in rows)
    assert rows[0]['decision'] == 'relocated'
    assert client.listing_reason is client.listing_covered_from is None
    await client.audits_created_between(10, 200)
    assert len(requests) == 11
    assert requests[0] == {
        'view': 'public', 'status': '0', 'date_from': '10', 'date_to': '200',
        'page': '1', 'page_size': '100', 'sort_by': 'created_at', 'sort_order': 'desc',
    }
    assert [p['tab'] for p in requests[1:]] == list(AUDIT_TABS) * 2


async def test_current_dedup_keeps_first_observation(archive_client):
    def page(request):
        first = request.url.params['tab'] == AUDIT_TABS[0]
        return [current_audit(status='pending' if first else 'published',
                              decision=None if first else 'censored')]

    client = await archive_client(current_server(page))
    rows = await client.audits_created_between(0, 200)
    assert len(rows) == 1
    assert rows[0]['status'] == 0 and rows[0]['decision'] is None


async def test_legacy_detection_and_remembered_contract(archive_client):
    requests = []
    client = await archive_client(legacy_server(requests=requests))
    for _ in range(2):
        rows = await client.audits_created_between(0, 200)
        assert [r['status'] for r in rows] == list(range(5))
        assert [r['audit_id'] for r in rows] == list(range(10, 15))
        assert all(r['decision'] == 'preservation' for r in rows)
        assert all(r['newspaper'] == 'Invented paper' for r in rows)
        assert all(r['updated_at'] == 120 for r in rows)
    assert client.audit_contract == 'legacy'
    assert len(requests) == 10
    assert all('tab' not in p and p['view'] == 'public' for p in requests)
    assert [p['status'] for p in requests] == list(map(str, range(5))) * 2
    # The selected status subset and missing/invalid row-status fallback remain legacy.
    client.http = await replace_transport(client.http, legacy_server(
        lambda request: [{'article': current_article(), 'status': True}]))
    assert (await client.audits_created_between(0, 200, statuses=(3,)))[0]['status'] == 3


async def test_legacy_listing_preserves_repeated_ids_across_statuses(archive_client):
    client = await archive_client(legacy_server(lambda request: [current_audit(
        status=int(request.url.params['status']),
        article=current_article(newspaper='Invented paper'))]))
    rows = await client.audits_created_between(0, 200)
    assert [r['audit_id'] for r in rows] == [12] * 5
    assert [r['status'] for r in rows] == list(range(5))


@pytest.mark.parametrize('complete', [False, True])
async def test_failed_downgrade_never_imports_workflow_rows(archive_client, complete):
    requests = []
    client = await archive_client(legacy_server(
        lambda request: httpx.Response(503), requests=requests), 'current')
    assert await client.audits_created_between(0, 200, require_complete=complete) is None
    assert client.audit_contract == 'current'
    assert client.listing_reason == 'unreachable'
    assert len([p for p in requests if 'view' in p]) == 1 + int(complete)
    if complete:
        assert requests[1] == requests[2]
    assert requests[1]['view'] == 'public' and requests[1]['status'] == '0'


async def replace_transport(http, handle):
    await http.aclose()
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize('complete', [False, True])
async def test_both_contracts_rejected_stay_unknown(archive_client, complete):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return problem()

    client = await archive_client(handle)
    assert await client.audits_created_between(0, 200, require_complete=complete) is None
    assert client.audit_contract is None
    assert client.state == client.listing_reason == 'unreachable'
    # Each failed page gets one contract fallback, plus the existing complete-read retry.
    per_page = 3 if complete else 2
    assert len(requests) == len(AUDIT_TABS) * per_page
    for start in range(0, len(requests), per_page):
        assert requests[start]['view'] == 'public'
        assert requests[start]['status'] == str(start // per_page)
        assert requests[start + 1]['tab'] == AUDIT_TABS[0]
        assert {k: v for k, v in requests[start].items()
                if k not in ('view', 'status')} == {
                    k: v for k, v in requests[start + 1].items() if k != 'tab'}
        if complete:
            assert requests[start + 1] == requests[start + 2]


@pytest.mark.parametrize('contract', ['current', 'legacy'])
async def test_remembered_contract_rejected_fallback_does_not_replace_cache(
        archive_client, contract):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return problem()

    client = await archive_client(handle, contract)
    assert await client.audits_created_between(0, 200) is None
    assert client.audit_contract == contract
    assert len(requests) == 6
    assert ('tab' in requests[1]) == (contract == 'legacy')
    assert all(('tab' in p) == (contract == 'current')
               for p in [requests[0], *requests[2:]])


@pytest.mark.parametrize('contract', [None, 'legacy', 'current'])
@pytest.mark.parametrize('status', [403, 404, 500, 503])
async def test_other_failures_do_not_negotiate(archive_client, status, contract):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return httpx.Response(status)

    client = await archive_client(handle, contract)
    assert await client.audits_created_between(0, 200) is None
    assert client.audit_contract == contract
    assert len(requests) == 5
    if contract == 'current':
        assert [p['tab'] for p in requests] == list(AUDIT_TABS)
        assert all('status' not in p and 'view' not in p for p in requests)
    else:
        assert all(p['view'] == 'public' and 'tab' not in p for p in requests)
        assert [p['status'] for p in requests] == list(map(str, range(5)))
    assert client.listing_reason == ('rejected' if status == 403 else 'unreachable')


@pytest.mark.parametrize('transient', [False, True])
async def test_current_negotiation_retries_failed_fallback_page(archive_client, transient):
    requests = []
    attempts = 0

    def page(request):
        nonlocal attempts
        attempts += 1
        if not transient or attempts == 1:
            return httpx.Response(503)
        index = CURRENT_TABS.index(request.url.params['tab'])
        return [current_audit(index + 10, CURRENT_STATUSES[index])]

    client = await archive_client(current_server(page, requests=requests))
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert requests[0]['view'] == 'public' and requests[0]['status'] == '0'
    assert requests[1] == requests[2] and requests[1]['tab'] == 'to_review'
    if transient:
        assert [r['audit_id'] for r in rows] == list(range(10, 15))
        assert client.audit_contract == 'current' and client.listing_reason is None
        assert len(requests) == 7
        assert [p['tab'] for p in requests[2:]] == list(CURRENT_TABS)
    else:
        assert rows is None and client.audit_contract is None
        assert client.listing_reason == 'unreachable'
        assert len(requests) == 15
        for index in range(5):
            primary, fallback, retry = requests[index * 3:index * 3 + 3]
            assert primary['view'] == 'public' and primary['status'] == str(index)
            assert fallback == retry and fallback['tab'] == 'to_review'


@pytest.mark.parametrize('failure', ['transient', 'failed', 'malformed'])
async def test_current_failed_page_retry_and_reason(archive_client, failure):
    requests = []

    def handle(request):
        params = dict(request.url.params)
        requests.append(params)
        if params['tab'] == 'in_progress':
            if failure == 'failed' or (failure == 'transient' and len(requests) == 2):
                return httpx.Response(503)
            if failure == 'malformed':
                return [None]
        return []

    all_requests = []
    client = await archive_client(current_server(handle, requests=all_requests))
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert all_requests[0]['view'] == 'public'
    assert len(all_requests) == len(requests) + 1
    assert client.audit_contract == 'current'
    if failure == 'transient':
        assert rows == [] and client.listing_reason is None
    else:
        assert rows is None
        assert client.listing_reason == (
            'unreachable' if failure == 'failed' else 'archive_page_malformed')
    assert len(requests) == (5 if failure == 'malformed' else 6)
    if failure != 'malformed':
        assert requests[1] == requests[2]


@pytest.mark.parametrize('complete', [False, True])
async def test_current_page_cap_per_tab(archive_client, complete):
    requests = {tab: [] for tab in AUDIT_TABS}

    def handle(request):
        params = request.url.params
        tab, page = params['tab'], int(params['page'])
        requests[tab].append(page)
        return [current_audit(
            AUDIT_TABS.index(tab) * 10000 + page * 100 + i,
            created_at=10000 - page * 100 - i,
        ) for i in range(100)]

    client = await archive_client(current_server(handle))
    rows = await client.audits_created_between(0, 10001, require_complete=complete)
    assert rows is None if complete else len(rows) == 15000
    assert all(pages == list(range(1, 31)) for pages in requests.values())
    assert client.listing_reason == 'archive_page_cap'
    assert client.listing_covered_from is None


async def test_current_continues_chunks_and_dedups_per_tab(archive_client):
    requests = {tab: [] for tab in AUDIT_TABS}

    def handle(request):
        params = request.url.params
        tab, page = params['tab'], int(params['page'])
        upper = int(params['date_to'])
        requests[tab].append((upper, page))
        available = [i for i in range(3105) if 10000 - i <= upper]
        return [current_audit(
            AUDIT_TABS.index(tab) * 10000 + i, created_at=10000 - i,
        ) for i in available[(page - 1) * 100:page * 100]]

    client = await archive_client(current_server(handle))
    rows = await client.audits_created_between(
        0, 10001, require_complete=True, continue_past_cap=True)
    assert len(rows) == len({row['audit_id'] for row in rows}) == 3105 * 5
    assert all(len(pages) == 32 and pages[30] == (7002, 1)
               for pages in requests.values())
    assert client.listing_reason is client.listing_covered_from is None


async def test_current_continuation_budget_and_coverage_per_tab(archive_client):
    calls = {tab: 0 for tab in AUDIT_TABS}
    starts = {}

    def handle(request):
        params = request.url.params
        tab, page = params['tab'], int(params['page'])
        upper = int(params['date_to'])
        calls[tab] += 1
        starts[tab] = upper
        oldest = upper - page * 100 - AUDIT_TABS.index(tab) * 10
        return [current_audit(
            AUDIT_TABS.index(tab) * 10000000 + upper * 1000 + page * 100 + i,
            created_at=oldest + i, article=current_article(i),
        ) for i in range(100)]

    client = await archive_client(current_server(handle))
    rows = await client.audits_created_between(
        0, 100000, require_complete=True, continue_past_cap=True)
    assert len(rows) == 150000
    assert list(calls.values()) == [300] * 5
    assert client.listing_reason == 'archive_page_cap'
    # Audits created exactly at a handoff instant stay outside verified coverage.
    assert client.listing_covered_from == max(starts.values()) + 1


@pytest.mark.parametrize('repeat_page', [False, True])
@pytest.mark.parametrize('per_second', [1, 3, 100])
@pytest.mark.parametrize('inclusive', [True, False])
async def test_current_capped_walk_verifies_handoffs_and_preserves_boundary_overlap(
        archive_client, repeat_page, per_second, inclusive):
    calls = []
    top, total = 100000, 40000

    def handle(request):
        params = request.url.params
        upper, page = int(params['date_to']), int(params['page'])
        if params['tab'] != AUDIT_TABS[0]:
            items, remaining = [], 0
        else:
            calls.append((upper, page))
            # An inclusive date_to also lists the boundary second in the next window,
            # where those audits must not also vouch for rows above it.
            start = max(0, (top - upper + (0 if inclusive else 1)) * per_second)
            remaining = total - start
            # An early repeated page leaves a hole above the handoff boundary,
            # even though all ten chunks would otherwise reach the 300-page cap.
            index = 1 if repeat_page and upper == top + 1 and page == 2 else page
            items = [current_audit(i, created_at=top - i // per_second)
                     for i in range(start + (index - 1) * 100, start + index * 100)]
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = remaining
        return httpx.Response(200, json=body)

    client = await archive_client(handle, contract='current')
    rows = await client.audits_created_between(
        0, top + 1, require_complete=True, continue_past_cap=True)
    if repeat_page:
        assert rows is None
        assert client.listing_reason == 'archive_total_mismatch'
        assert client.listing_covered_from is None
        assert len(calls) == 31
    else:
        assert rows is not None
        assert len(calls) == 300
        assert client.listing_reason == 'archive_page_cap'
        assert client.listing_covered_from == calls[-30][0] + 1
        # Last-chunk rows remain returned below the conservative coverage boundary.
        assert min(row['created_at'] for row in rows) < client.listing_covered_from
        # Multiple rows in each boundary second are re-read without a mismatch.
        assert len(rows) < 30000


def filtered_archive(stamps, *, inclusive, repeat=None):
    """A first tab holding `stamps` (newest first), filtered and paged like the archive."""
    def handle(request):
        params = request.url.params
        upper, page = int(params['date_to']), int(params['page'])
        if params['tab'] != AUDIT_TABS[0]:
            window = []
        else:
            window = [(i, stamp) for i, stamp in enumerate(stamps)
                      if (stamp <= upper if inclusive else stamp < upper)]
        index = 1 if repeat is not None and (upper, page) == repeat else page
        items = [current_audit(i, created_at=stamp)
                 for i, stamp in window[(index - 1) * 100:index * 100]]
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = len(window)
        return httpx.Response(200, json=body)
    return handle


@pytest.mark.parametrize('inclusive', [True, False])
async def test_current_handoff_accepts_fractional_boundary_stamps(archive_client, inclusive):
    # Half-second spacing: an inclusive bound re-lists the boundary instant only.
    stamps = [10000 - i / 2 for i in range(4000)]
    client = await archive_client(filtered_archive(stamps, inclusive=inclusive),
                                  contract='current')
    rows = await client.audits_created_between(
        0, 10001, require_complete=True, continue_past_cap=True)
    assert client.listing_reason is None
    assert len({row['audit_id'] for row in rows}) == 4000


async def test_current_capped_coverage_leaves_unverified_boundary_instant_out(
        archive_client):
    # Many audits share each second; an inclusive handoff cannot vouch for the
    # audits created exactly at its boundary, so coverage starts after it.
    stamps = [100000 - i // 1501 for i in range(40000)]
    client = await archive_client(
        filtered_archive(stamps, inclusive=True, repeat=(100000, 2)), contract='current')
    await client.audits_created_between(
        0, 100001, require_complete=True, continue_past_cap=True)
    assert client.listing_reason == 'archive_page_cap'
    assert client.listing_covered_from == 100001


@pytest.mark.parametrize('unknown', ['id', 'created_at'])
async def test_current_handoff_counts_unknown_identity_or_stamp_conservatively(
        archive_client, unknown):
    def handle(request):
        upper, page = map(int, (request.url.params['date_to'], request.url.params['page']))
        if upper == 10001:
            items = [current_audit(page * 100 + i, created_at=10000 - page * 100 - i)
                     for i in range(100)]
            if page == 30:
                items[-1][unknown] = None
            # One uncertain row can cover a potential miss above the boundary.
            total = 2999 if unknown == 'id' else 2998
        else:
            items, total = [], 0
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = total
        return httpx.Response(200, json=body)

    client = await archive_client(handle, contract='current')
    assert await client.audits_created_between(
        0, 10001, require_complete=True, continue_past_cap=True) is not None
    assert client.listing_reason is None


@pytest.mark.parametrize('lookup', ['url', 'id'])
async def test_nested_article_reads_versions_and_checks(archive_client, lookup):
    body = current_read()
    version = {
        **body['latest_version'], 'id': 16, 'title': None, 'description': None,
        'news_text': None, 'captured_at': {'news_link_id': 7,
                                         'link': 'https://news.example/invented-7'},
    }
    body['versions'] = [version, {**version, 'id': 15, 'details_id': 91,
                                 'news_text': 'Invented older prose.'}]
    body['checks'] = {'entries': [
        {'check_date': 100, 'status': 404}, {'check_date': 101, 'status': 200},
        {'check_date': 102, 'status': 410}, {'check_date': 103, 'status': 404},
    ], 'has_more': False, 'total': 4, 'group_truncated': False}
    original = deepcopy(body)
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    client = await archive_client(handle)
    record = (await client.get_article_by_url(body['article']['link']) if lookup == 'url'
              else await client.get_article(7))
    assert record.id == 7 and record.url == body['article']['link']
    assert record.title == 'Invented report'
    assert record.description == 'Invented description'
    assert record.news_text == 'Invented archived prose.'
    assert record.newspaper.display_name == 'Invented paper'
    assert record.status == 404 and record.language_code == 'en'
    assert record.publish_date == '2030-03-11'
    assert [v.details_id for v in record.versions] == [16, 91]
    assert record.versions[0].title == record.versions[0].description == ''
    assert record.versions[0].news_text == ''
    assert record.versions[1].news_text == 'Invented older prose.'
    assert record.checks == body['checks']
    assert await client.first_dead_check(7) == (102, True)
    assert body == original
    if lookup == 'url':
        assert requests[0].url.params['url'] == body['article']['link']
    else:
        assert requests[0].url.params.get_list('expand') == ['checks', 'versions']
    assert requests[1].url.params.get_list('expand') == ['checks']


@pytest.mark.parametrize('latest', [None, {}, {'title': None, 'description': None,
                                             'news_text': None}])
def test_nested_null_text_and_optional_fields(latest):
    body = current_read(article=current_article(title=None, description=None),
                        latest_version=latest)
    record = ArticleRecord.model_validate(normalize_article(body))
    assert record.title == record.description == record.news_text == ''
    assert record.versions == [] and record.checks == {}


def test_nested_title_description_fallback_and_legacy_passthrough():
    body = current_read(article=current_article(title=None, description=None))
    body['latest_version']['description'] = 'Invented version description'
    record = ArticleRecord.model_validate(normalize_article(body))
    assert record.title == 'Invented snapshot'
    assert record.description == 'Invented version description'
    legacy = {'id': 7, 'url': 'https://news.example/invented-7',
              'title': 'Invented report', 'news_text': 'Invented prose.'}
    assert normalize_article(legacy) is legacy
    assert normalize_article(None) is None
    assert normalize_article([]) is None


@pytest.mark.parametrize('current', [False, True])
async def test_similar_shapes_skip_malformed_items(archive_client, current):
    scores = {'similarity_score': 0.9, 'url_similarity': 0.4,
              'title_similarity': 0.8, 'date_proximity_days': 2,
              'date_proximity_score': 0.7}
    good = ({'article': current_article(8), **scores} if current else {
        **current_article(8, newspaper='Invented paper'), **scores})
    malformed = [None, 'invalid', {}, {'article': None},
                 {'article': current_article(9), 'similarity_score': 'invalid'}]

    def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(200, json=current_read() if current else {
                'id': 7, 'url': 'https://news.example/invented-7'})
        assert request.url.path == '/articles/7/similar'
        assert dict(request.url.params) == {'limit': '5', 'date_range_days': '30'}
        return httpx.Response(200, json={
            'items' if current else 'articles': [*malformed, good], 'total': 6})

    client = await archive_client(handle)
    hits = await client.find_similar_by_url('https://news.example/invented-7')
    assert len(hits) == 1
    hit = hits[0]
    assert hit.id == 8 and hit.link == 'https://news.example/invented-8'
    assert hit.title == 'Invented report' and hit.newspaper == 'Invented paper'
    for key, value in scores.items():
        assert getattr(hit, key) == value


@pytest.mark.parametrize('status', [*AUDIT_STATUSES, *range(5), None, 'unknown', True])
async def test_by_article_status_normalization_preserves_body(archive_client, status):
    body = {**current_audit(status=status), 'updated_at': 130,
            'events': [], 'extra_field': {'kept': True}}
    original = deepcopy(body)
    client = await archive_client(lambda request: httpx.Response(200, json=body))
    result = await client.audit_for_article(7)
    assert result == {**body, 'status': audit_status_code(status)}
    assert body == original
    assert await client.audit_for_article(8) is None


@pytest.mark.parametrize('path', ['/articles', '/articles/7'])
def test_archive_output_nested_article(path):
    body = current_read()
    original = deepcopy(body)
    assert archive_output(path, body) == {'summary': {
        **summary(body), 'id': 7, 'title': 'Invented report',
        'publish_date': '2030-03-11', 'url': 'https://news.example/invented-7',
        'news_text': text_summary('Invented archived prose.'),
    }}
    context = record_full_evidence.set(True)
    try:
        assert archive_output(path, body) is body
    finally:
        record_full_evidence.reset(context)
    assert body == original


async def test_current_poll_import_stores_decision(tmp_path, archive_client):
    def handle(request):
        assert request.url.path == '/audits'
        tab = request.url.params['tab']
        return [current_audit()] if tab == 'to_review' else []

    client = await archive_client(current_server(handle))
    async with service(tmp_path, archive=client) as (app, _, _):
        cycle = await app.state.poller.run_cycle()
        assert cycle['new'] == cycle['found'] == 1
        assert cycle['reason'] is None
        store = app.state.store
        with Session(store.engine) as session:
            row = session.get(ArticleRow, 'ka-7')
            assert row.archive_audit_id == '12'
            assert row.archive_decision == 'censored'
            assert row.archive_decision_updated_at is None
            assert row.source == 'Invented paper'
            changes = list(session.scalars(select(ArchiveDecisionChange)))
            assert len(changes) == 1
            assert changes[0].decision == 'censored'
            assert changes[0].source == 'listing'
        # A dated by-article revision wins over subsequent undated current listings.
        store.record_decision('ka-7', {
            'id': 12, 'decision': 'relocated', 'updated_at': 140,
        })
        await app.state.poller.run_cycle()
        with Session(store.engine) as session:
            assert session.get(ArticleRow, 'ka-7').archive_decision == 'relocated'


@pytest.mark.parametrize('address', [
    'https://ARCHIVE.example:443/api/', ' HTTPS://archive.EXAMPLE/api/// ',
    'https://archive.example/api',
])
def test_archive_address_key_normalizes(address):
    from audit.clients.karakutu import archive_address_key
    key = archive_address_key(address)
    assert key == archive_address_key('https://archive.example/api')
    assert key.startswith('sha256:') and len(key) == 71
    assert 'archive.example' not in key
    assert key != archive_address_key('https://other.example/api')
    assert key != archive_address_key('https://archive.example/other')
    assert key != archive_address_key('https://archive.example/API')
    assert key != archive_address_key('https://archive.example:444/api')
    assert archive_address_key('http://ARCHIVE.example:80/') == archive_address_key(
        'http://archive.example')


@pytest.mark.parametrize('counts', [None, [], {},
    dict.fromkeys(AUDIT_TABS[:-1], 0), dict.fromkeys((*AUDIT_TABS, 'invented_tab'), 0),
])
@pytest.mark.parametrize('complete', [False, True])
async def test_current_counts_require_exact_tab_keys(archive_client, counts, complete):
    def handle(request):
        body = listing_page(request, [current_audit()], workflow=CURRENT_TABS).json()
        if counts is None:
            body.pop('counts')
        else:
            body['counts'] = counts
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 200, require_complete=complete)
    assert rows is None if complete else rows == []
    assert client.listing_reason == 'archive_tabs_changed'


@pytest.mark.parametrize('total,reason', [
    (2, 'archive_total_mismatch'), (1, None), (None, None), ('2', None), (True, None),
])
@pytest.mark.parametrize('complete', [False, True])
async def test_current_total_counts_each_tab_before_cross_tab_dedup(
        archive_client, total, reason, complete):
    def handle(request):
        body = listing_page(request, [current_audit()], workflow=CURRENT_TABS).json()
        if total is None:
            body.pop('total')
        else:
            body['total'] = total
        # Values need not agree with the date-filtered rows.
        body['counts'] = dict.fromkeys(AUDIT_TABS, 9999)
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 200, require_complete=complete,
                                               continue_past_cap=True)
    assert rows is None if complete and reason else len(rows) == 1
    assert client.listing_reason == reason


async def test_current_total_counts_all_pages(archive_client):
    def handle(request):
        page = int(request.url.params['page'])
        items = [current_audit(i) for i in range(100)] if page == 1 else [current_audit(100)]
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = 101 if page == 1 else 9999
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert len(rows) == 101 and client.listing_reason is None


@pytest.mark.parametrize('last_total,reason', [
    (3, None), (4, 'archive_total_mismatch'),
])
async def test_current_total_checked_per_continuation_chunk(
        archive_client, last_total, reason):
    def handle(request):
        upper, page = map(int, (request.url.params['date_to'], request.url.params['page']))
        first_chunk = upper == 10001
        items = ([current_audit(page * 100 + i, created_at=10000 - page * 100 - i)
                  for i in range(100)] if first_chunk else [
                      current_audit(3098, created_at=6902),
                      current_audit(3099, created_at=6901), current_audit(9999)])
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        # The next chunk re-reads both rows at/below the inclusive handoff boundary.
        body['total'] = 3001 if first_chunk else last_total
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 10001, require_complete=True,
                                               continue_past_cap=True)
    assert client.listing_reason == reason
    assert rows is None if reason else len(rows) == 3001


async def test_current_total_checked_across_chunks(archive_client):
    def handle(request):
        upper, page = map(int, (request.url.params['date_to'], request.url.params['page']))
        if upper == 10001:
            # Page 2 repeats page 1: the first chunk hides 100 audits.
            index = 1 if page == 2 else page
            items = [current_audit(index * 100 + i, created_at=10000 - index * 100 - i)
                     for i in range(100)]
            total = 3001
        else:
            items, total = [current_audit(9999)], 1
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = total
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 10001, require_complete=True,
                                               continue_past_cap=True)
    assert rows is None and client.listing_reason == 'archive_total_mismatch'


async def test_current_total_counts_distinct_audits_within_a_tab(archive_client):
    def handle(request):
        page = int(request.url.params['page'])
        # Pages one and two repeat the same audits; the archive claims 200.
        items = [current_audit(i) for i in range(100)] if page <= 2 else []
        body = listing_page(request, items, workflow=CURRENT_TABS).json()
        body['total'] = 200
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert rows is None and client.listing_reason == 'archive_total_mismatch'


@pytest.mark.parametrize('retry', [False, True])
@pytest.mark.parametrize('cached', [None, 'legacy'])
@pytest.mark.parametrize('complete', [False, True])
async def test_fallback_current_rejects_legacy_workflow(
        archive_client, retry, cached, complete):
    fallback_calls = 0

    def handle(request):
        nonlocal fallback_calls
        if 'view' in request.url.params:
            return problem()
        fallback_calls += 1
        if retry and fallback_calls == 1:
            return httpx.Response(503)
        return listing_page(request, [{
            'id': 12, 'audit_status': 0, 'article': current_article(),
        }], workflow=(*LEGACY_TABS, 'ready_to_publish'))

    client = await archive_client(handle, contract=cached)
    assert await client.audits_created_between(0, 200, require_complete=complete) is None
    assert client.audit_contract == cached
    assert client.listing_reason is not None
    assert fallback_calls == ((2 if cached else 10) if complete else (1 if cached else 5))


@pytest.mark.parametrize('reason', ['archive_tabs_changed', 'archive_total_mismatch'])
async def test_incomplete_listing_stops_poll_but_import_keeps_rows_and_gaps(
        tmp_path, archive_client, reason):
    def handle(request):
        tab = request.url.params['tab']
        body = listing_page(request, [current_audit()] if tab == 'to_review' else [],
                            workflow=CURRENT_TABS).json()
        if tab == 'closed':
            if reason == 'archive_tabs_changed':
                body['counts']['invented_tab'] = 0
            else:
                body['total'] = 1
        return httpx.Response(200, json=body)

    client = await archive_client(current_server(handle), contract='current')
    async with service(tmp_path, archive=client) as (app, _, _):
        store = app.state.store
        stamp = '2026-11-20T00:00:00+00:00'
        store.save_poll_position(stamp, {'from': '2026-11-19T00:00:00+00:00',
                                        'to': stamp, 'causes': ['page_cap']})
        await app.state.poller.load_state()
        gaps = store.poll_status()['gaps']
        cycle = await app.state.poller.run_cycle()
        assert cycle['reason'] == reason and cycle['new'] == cycle['queued'] == 0
        assert store.poll_status()['last_success_at'] == stamp
        assert store.article('ka-7') is None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),
                                     base_url='http://testserver') as api:
            response = await api.post('/api/articles/import?days=90')
        assert response.status_code == 200 and response.json()['imported'] == 1
        assert store.article('ka-7') is not None
        assert store.poll_status()['gaps'] == gaps


@pytest.mark.parametrize('metadata,complete', [
    ({}, True),
    *[({field: value}, complete)
      for field in ('has_more', 'group_truncated')
      for value, complete in [(None, True), (False, True), (True, False),
                              ('false', False), (0, False), (1, False), ([], False)]],
    *[({'total': value}, complete) for value, complete in [
        (None, True), (0, True), (1, True), (2, False),
        (True, False), (False, False), ('1', False), (1.0, False), ([], False)]],
])
async def test_first_dead_check_requires_complete_metadata(archive_client, metadata, complete):
    body = {'checks': {'entries': [{'check_date': 102, 'status': 404}], **metadata}}
    client = await archive_client(lambda request: httpx.Response(200, json=body))
    assert await client.first_dead_check(7) == (102, complete)


@pytest.mark.parametrize('availability', [None, 'available', 'removed', 123, {}])
def test_availability_is_optional_and_malformed_is_ignored(availability):
    from audit.clients.models import FoundArticle
    expected = availability if isinstance(availability, str) else None
    record = ArticleRecord.model_validate(normalize_article(current_read(
        article=current_article(availability=availability))))
    assert record.availability == expected
    found = FoundArticle(**current_article(availability=availability, newspaper=''))
    assert found.availability == expected


@pytest.mark.parametrize('similar_failed', [False, True])
@pytest.mark.parametrize('redirect', ['good', 'failed', 'malformed', 'absent'])
async def test_redirect_is_first_and_survives_similar_failure(
    archive_client, similar_failed, redirect,
):
    requests = []

    def handle(request):
        requests.append((request.url.path, dict(request.url.params)))
        if request.url.path == '/articles':
            article = current_article()
            if redirect != 'absent':
                article['availability'] = 'redirected'
            else:
                article.pop('availability')
            return httpx.Response(200, json=current_read(article=article))
        if request.url.path == '/articles/7':
            assert request.url.params.get_list('expand') == ['redirect']
            return httpx.Response(503 if redirect == 'failed' else 200, json={
                'redirect': current_article(9) if redirect == 'good' else {'id': 9}})
        assert request.url.path == '/articles/7/similar'
        return httpx.Response(503 if similar_failed else 200, json={
            'items': [{'article': current_article(i)} for i in (8, 9)]})

    client = await archive_client(handle)
    hits = await client.find_similar_by_url('https://news.example/invented-7')
    expected = ([9] if similar_failed else [9, 8]) if redirect == 'good' else (
        [] if similar_failed else [8, 9])
    assert [h.id for h in hits] == expected
    assert [h.id for h in hits if h.known_move] == ([9] if redirect == 'good' else [])
    if redirect == 'absent':
        assert requests == [('/articles', {'url': 'https://news.example/invented-7'}),
                            ('/articles/7/similar', {'limit': '5', 'date_range_days': '30'})]
    else:
        assert requests.count(('/articles/7', {'expand': 'redirect'})) == 1


async def test_a_move_keeps_what_the_similar_list_says_about_it(archive_client):
    def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(200, json=current_read(
                article=current_article(availability='redirected')))
        if request.url.path == '/articles/7':
            return httpx.Response(200, json={'redirect': current_article(9)})
        return httpx.Response(200, json={'items': [
            {'article': current_article(8)},
            {'article': current_article(9), 'similarity_score': .8, 'date_proximity_days': 1}]})

    client = await archive_client(handle)
    move, other = await client.find_similar_by_url('https://news.example/invented-7')
    assert (move.id, move.known_move, move.similarity_score) == (9, True, .8)
    # The rewrite rule uses the day gap only when the archive sent one.
    assert move.date_proximity_days == 1 and 'date_proximity_days' in move.model_fields_set
    assert (other.id, other.known_move) == (8, False)


@pytest.mark.parametrize('similar', [[], [8]])
@pytest.mark.parametrize('status,redirect,unread', [
    (429, None, True), (503, None, True), (200, {'id': 9}, True),
    (200, {'id': 9, 'link': ' '}, True), (200, {'id': 9, 'link': 'http://[invalid'}, True),
    (200, {'id': 9, 'link': 'https:///invented'}, True), (200, None, False)])
async def test_a_recorded_move_that_cannot_be_read_is_said(
    archive_client, monkeypatch, status, redirect, unread, similar,
):
    from audit.domain import Article
    from audit.search.fetch import FetchOutcome
    from audit.workflow import sentences, similarity

    def handle(request):
        if request.url.path == '/articles':
            return httpx.Response(200, json=current_read(
                article=current_article(availability='redirected')))
        if request.url.path == '/articles/7':
            return httpx.Response(status, json={'redirect': redirect})
        return httpx.Response(200, json={'items': [{'article': current_article(i)} for i in similar]})

    async def fetch(*args, **kwargs):
        return FetchOutcome()

    monkeypatch.setattr(similarity, 'fetch_candidates', fetch)
    article = Article(url='https://news.example/invented-7', title='Invented', content='Invented')
    ev = await similarity.run(article, client=await archive_client(handle))
    assert ev.move_unread is unread and ev.available is bool(similar)
    said = 'recorded a move to another address, but that address could not be read.'
    assert (said in sentences.similarity(ev)) is unread


@pytest.mark.parametrize('content_status', ['soft_404', 'replaced', 'unchanged', None])
def test_content_removal_date(content_status):
    from audit.clients.karakutu import first_dead_check_date
    checks = {'entries': [{'status': 404, 'check_date': 100},
                          {'status': 200, 'content_status': content_status, 'check_date': 200}]}
    assert first_dead_check_date(checks) == (
        100 if content_status in ('soft_404', 'replaced') else None)
    checks['entries'].pop(0)
    assert first_dead_check_date(checks) == (
        200 if content_status in ('soft_404', 'replaced') else None)
