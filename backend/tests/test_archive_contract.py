"""Both archive contracts, using fabricated inline responses and offline transports."""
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
        requests.append(params)
        assert request.method == 'GET'
        assert 'view' not in params and 'status' not in params
        assert params == {
            'tab': AUDIT_TABS[(len(requests) - 1) % 5], 'date_from': '10',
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
        return httpx.Response(200, json={'items': [
            current_audit(99, 'in_review', decision='relocated'), item,
        ]})

    client = await archive_client(handle)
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
    assert len(requests) == 10


async def test_current_dedup_keeps_first_observation(archive_client):
    def handle(request):
        first = request.url.params['tab'] == AUDIT_TABS[0]
        return httpx.Response(200, json={'items': [current_audit(
            status='pending' if first else 'published',
            decision=None if first else 'censored',
        )]})

    client = await archive_client(handle)
    rows = await client.audits_created_between(0, 200)
    assert len(rows) == 1
    assert rows[0]['status'] == 0 and rows[0]['decision'] is None


async def test_legacy_detection_and_remembered_contract(archive_client):
    requests = []

    def handle(request):
        params = dict(request.url.params)
        requests.append(params)
        if 'tab' in params:
            assert 'view' not in params and 'status' not in params
            return httpx.Response(422, json={'type': 'about:blank'})
        assert params['view'] == 'public'
        code = int(params['status'])
        return httpx.Response(200, json={'items': [{
            'id': code + 10, 'status': code, 'decision': 'preservation',
            'created_at': 100, 'updated_at': 120,
            'article': {'id': code + 1, 'link': f'https://news.example/a{code}',
                        'title': 'Invented report', 'newspaper': 'Invented paper'},
        }]})

    client = await archive_client(handle)
    for _ in range(2):
        rows = await client.audits_created_between(0, 200)
        assert [r['status'] for r in rows] == list(range(5))
        assert all(r['newspaper'] == 'Invented paper' for r in rows)
        assert all(r['updated_at'] == 120 for r in rows)
    assert client.audit_contract == 'legacy'
    assert len(requests) == 11
    assert sum('tab' in p for p in requests) == 1
    assert {k: v for k, v in requests[0].items() if k != 'tab'} == {
        k: v for k, v in requests[1].items() if k not in ('view', 'status')}
    # The selected status subset and missing/invalid row-status fallback remain legacy.
    client.http = await replace_transport(client.http, lambda request: httpx.Response(
        200, json={'items': [{'article': current_article(), 'status': True}]}))
    assert (await client.audits_created_between(0, 200, statuses=(3,)))[0]['status'] == 3


async def replace_transport(http, handle):
    await http.aclose()
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize('complete', [False, True])
async def test_both_contracts_rejected_stay_unknown(archive_client, complete):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return httpx.Response(422, json={'type': 'about:blank'},
                              headers={'content-type': 'application/problem+json'})

    client = await archive_client(handle)
    assert await client.audits_created_between(0, 200, require_complete=complete) is None
    assert client.audit_contract is None and client.last_status == 422
    assert client.state == client.listing_reason == 'unreachable'
    # Each failed page gets one contract fallback, plus the existing complete-read retry.
    per_page = 3 if complete else 2
    assert len(requests) == len(AUDIT_TABS) * per_page
    for start in range(0, len(requests), per_page):
        assert 'tab' in requests[start]
        assert requests[start + 1]['view'] == 'public'
        if complete:
            assert requests[start + 1] == requests[start + 2]


@pytest.mark.parametrize('contract', ['current', 'legacy'])
async def test_remembered_contract_never_reprobes(archive_client, contract):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return httpx.Response(422)

    client = await archive_client(handle, contract)
    assert await client.audits_created_between(0, 200) is None
    assert client.audit_contract == contract
    assert len(requests) == 5
    assert all(('tab' in p) == (contract == 'current') for p in requests)


@pytest.mark.parametrize('status', [403, 404, 500, 503])
async def test_other_failures_do_not_negotiate(archive_client, status):
    requests = []

    def handle(request):
        requests.append(dict(request.url.params))
        return httpx.Response(status)

    client = await archive_client(handle)
    assert await client.audits_created_between(0, 200) is None
    assert client.audit_contract is None
    assert len(requests) == 5 and all('tab' in p for p in requests)
    assert client.listing_reason == ('rejected' if status == 403 else 'unreachable')


@pytest.mark.parametrize('failure', ['transient', 'failed', 'malformed'])
async def test_current_failed_page_retry_and_reason(archive_client, failure):
    requests = []

    def handle(request):
        params = dict(request.url.params)
        requests.append(params)
        if params['tab'] == 'to_review':
            if failure == 'failed' or (failure == 'transient' and len(requests) == 1):
                return httpx.Response(503)
            if failure == 'malformed':
                return httpx.Response(200, json={'items': [None]})
        return httpx.Response(200, json={'items': []})

    client = await archive_client(handle)
    rows = await client.audits_created_between(0, 200, require_complete=True)
    assert client.audit_contract == 'current'
    if failure == 'transient':
        assert rows == [] and client.listing_reason is None
    else:
        assert rows is None
        assert client.listing_reason == (
            'unreachable' if failure == 'failed' else 'archive_page_malformed')
    assert len(requests) == (5 if failure == 'malformed' else 6)
    if failure != 'malformed':
        assert requests[0] == requests[1]


@pytest.mark.parametrize('complete', [False, True])
async def test_current_page_cap_per_tab(archive_client, complete):
    requests = {tab: [] for tab in AUDIT_TABS}

    def handle(request):
        params = request.url.params
        tab, page = params['tab'], int(params['page'])
        requests[tab].append(page)
        return httpx.Response(200, json={'items': [current_audit(
            AUDIT_TABS.index(tab) * 10000 + page * 100 + i,
            created_at=10000 - page * 100 - i,
        ) for i in range(100)]})

    client = await archive_client(handle)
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
        return httpx.Response(200, json={'items': [current_audit(
            AUDIT_TABS.index(tab) * 10000 + i, created_at=10000 - i,
        ) for i in available[(page - 1) * 100:page * 100]]})

    client = await archive_client(handle)
    rows = await client.audits_created_between(
        0, 10001, require_complete=True, continue_past_cap=True)
    assert len(rows) == len({row['audit_id'] for row in rows}) == 3105 * 5
    assert all(len(pages) == 32 and pages[30] == (7002, 1)
               for pages in requests.values())
    assert client.listing_reason is client.listing_covered_from is None


async def test_current_continuation_budget_and_coverage_per_tab(archive_client):
    calls = {tab: 0 for tab in AUDIT_TABS}
    oldest = {}

    def handle(request):
        params = request.url.params
        tab, page = params['tab'], int(params['page'])
        upper = int(params['date_to'])
        calls[tab] += 1
        oldest[tab] = upper - page * 100 - AUDIT_TABS.index(tab) * 10
        return httpx.Response(200, json={'items': [
            {'id': f'{tab}-{upper}-{page}-{i}', 'status': 'pending',
             'created_at': oldest[tab] + i, 'article': current_article(i)}
            for i in range(100)]})

    client = await archive_client(handle)
    rows = await client.audits_created_between(
        0, 100000, require_complete=True, continue_past_cap=True)
    assert len(rows) == 150000
    assert list(calls.values()) == [300] * 5
    assert client.listing_reason == 'archive_page_cap'
    assert client.listing_covered_from == max(oldest.values()) + 1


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
    assert await client.first_dead_check(7) == 102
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
        return httpx.Response(200, json={'items': [current_audit()]
                              if tab == 'to_review' else []})

    client = await archive_client(handle)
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
