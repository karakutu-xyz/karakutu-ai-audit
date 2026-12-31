"""Own-index search transports and controls, entirely offline with invented evidence."""
import asyncio
from datetime import date, datetime, timezone
import json
import logging

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from audit import evidence
from audit.config import Settings
from audit.db import MIGRATIONS, SCHEMA_VERSION, SearchUsage, Store, begin_write, set_version
from audit.engine import AuditEngine
from audit.model import trace
from audit.provenance import build_workflow
from audit.search.api_providers import (
    BraveSearchProvider, MojeekSearchProvider, StaanSearchProvider,
)
from audit.search.pacing import (
    MemorySearchUsageStore, consume_search_query, remaining_search_queries,
    run_failures, run_search_budget,
)

ADAPTERS = [BraveSearchProvider, MojeekSearchProvider, StaanSearchProvider]
TODAY = datetime(2026, 6, 12, 12, tzinfo=timezone.utc)
KEY = 'fabricated-account-credential'
QUERY = '"Imagined village library opening"'
HIT = {'url': 'https://paper.example/copy', 'title': 'Invented search title',
       'description': 'Invented search snippet', 'desc': 'Invented search snippet',
       'snippet': 'Invented search snippet'}


def payload(adapter, hits):
    if adapter is BraveSearchProvider:
        return {'web': {'results': hits}}
    if adapter is MojeekSearchProvider:
        return {'response': {'results': hits}}
    return {'results': hits}


def unread(response):
    """A network-like copy: `httpx.Response(content=...)` is pre-read, so its raw bytes
    cannot be streamed again. The adapters read wire bytes, as from a real connection."""
    if isinstance(response, httpx.Response) and response.is_stream_consumed:
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=httpx.ByteStream(response.content))
    return response


def provider(adapter, route=None, **options):
    if adapter is StaanSearchProvider:
        options.setdefault('endpoint', 'https://search.example/unconfirmed')
    options.setdefault('min_interval', 0)
    options.setdefault('utcnow', lambda: TODAY)
    if route is None:
        route = lambda request: httpx.Response(200, json=payload(adapter, []))

    if asyncio.iscoroutinefunction(route):
        async def handler(request):
            return unread(await route(request))
    else:
        def handler(request):
            return unread(route(request))
    return adapter(KEY, transport=httpx.MockTransport(handler), **options)


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('language', [None, 'tr', 'en', 'az'])
async def test_request_mapping_and_transient_trace(adapter, language):
    calls = []

    def route(request):
        calls.append(request)
        assert request.method == 'GET'
        params = request.url.params
        assert params['q'] == QUERY  # exact quotes survive encoding
        if adapter is BraveSearchProvider:
            assert request.headers['X-Subscription-Token'] == KEY
            assert params['count'] == '20'
            assert params['country'] == 'TR'
            assert params.get('search_lang') == (None if language == 'az' else language or 'tr')
            assert params['freshness'] == '2026-06-01to2026-06-12'
        elif adapter is MojeekSearchProvider:
            assert params['api_key'] == KEY
            assert params['fmt'] == 'json' and params['t'] == '30'
            assert params['lb'] == params['lr'] == (language or 'tr')
            assert params['since'] == '20260601'
        else:
            assert request.headers['Authorization'] == f'Bearer {KEY}'
            assert dict(params) == {'q': QUERY, 'lang': language or 'tr'}
        assert request.headers['Accept'] == 'application/json'
        return httpx.Response(200, json=payload(adapter, [HIT, {**HIT, 'url': '/relative'},
                                                        {**HIT, 'url': 'file:///local'}]))

    search = provider(adapter, route)
    events = []
    token = trace.set(events)
    full_token = evidence.record_full_evidence.set(True)
    try:
        assert await search.probe() == 'unchecked' and not calls
        results, failed = await search.search_checked(QUERY, 30, language=language,
                                                     since=date(2026, 6, 1))
        assert not failed
        assert [(hit.url, hit.title, hit.snippet) for hit in results] == [
            (HIT['url'], HIT['title'], HIT['snippet'])]
        assert await search.probe() == 'ok' and len(calls) == 1
    finally:
        evidence.record_full_evidence.reset(full_token)
        trace.reset(token)
    assert search.retains_results is False
    assert events == [{'type': 'search', 'provider': search.provider, 'query': QUERY,
                       'max_results': 30, 'language': language,
                       'results': [{'url': HIT['url']}], 'result_count': 1, 'error_type': None}]
    assert KEY not in json.dumps(events)


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_no_date_means_no_date_parameter_and_search_wrapper(adapter):
    def route(request):
        assert 'freshness' not in request.url.params and 'since' not in request.url.params
        return httpx.Response(200, json=payload(adapter, [HIT]))
    assert len(await provider(adapter, route).search(QUERY)) == 1


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('malformed', [False, True])
async def test_empty_and_malformed_are_distinct(adapter, malformed):
    response = payload(adapter, {} if malformed else [])
    search = provider(adapter, lambda req: httpx.Response(200, json=response))
    assert await search.search_checked(QUERY) == ([], malformed)
    assert search.state == ('rejected' if malformed else 'ok')


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('body', [None, [], 'invalid', {'web': None}, {'response': None}])
async def test_invalid_payloads_never_raise(adapter, body):
    # Missing web is expressly an empty Brave answer, including unrelated objects.
    expected = not (adapter is BraveSearchProvider and isinstance(body, dict) and 'web' not in body)
    search = provider(adapter, lambda req: httpx.Response(200, json=body))
    assert await search.search_checked(QUERY) == ([], expected)


async def test_brave_missing_web_is_successful_empty_answer():
    search = provider(BraveSearchProvider, lambda req: httpx.Response(200, json={}))
    assert await search.search_checked(QUERY) == ([], False)


@pytest.mark.parametrize('status', ['OK', ' ok ', 'Ok', None])
async def test_mojeek_accepts_ok_or_missing_status(status):
    response = payload(MojeekSearchProvider, [HIT])
    if status is not None:
        response['response']['status'] = status
    search = provider(MojeekSearchProvider, lambda req: httpx.Response(200, json=response))
    results, failed = await search.search_checked(QUERY)
    assert not failed and len(results) == 1 and search.state == 'ok'


async def test_mojeek_application_refusal_is_remembered_and_opens_breaker(caplog):
    calls = []
    private_status = 'Fabricated daily limit reached for private account'

    def route(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={'response': {'status': private_status,
                                                     'results': []}})

    search = provider(MojeekSearchProvider, route, breaker_threshold=2)
    assert await search.search_checked(QUERY) == ([], True)
    events = []
    token = trace.set(events)
    memory_token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'rejected'
        assert search._pacing.refusals == 2 and search._pacing.open_until > 0
        assert await search.search_checked('Another fabricated query') == ([], True)
        assert [event['error_type'] for event in events] == ['ProviderError', 'ProviderError']
        assert len(calls) == 2
    finally:
        run_failures.reset(memory_token)
        trace.reset(token)
    assert await search.search_checked(QUERY) == ([], True)
    assert len(calls) == 2  # the application error did not clear the open breaker
    assert private_status not in json.dumps(events) + caplog.text


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('failure,state,error_type', [
    ('server', 'rejected', 'HTTPStatusError'),
    ('redirect', 'rejected', 'HTTPStatusError'),
    ('connect', 'unreachable', 'ConnectError'),
    ('timeout', 'unreachable', 'ReadTimeout'),
    ('malformed', 'rejected', 'ValueError'),
    ('json', 'rejected', 'JSONDecodeError'),
    ('store', 'rejected', 'RuntimeError'),
])
async def test_attempt_failure_skips_later_queries_only_in_same_run(
        adapter, failure, state, error_type):
    calls = []

    class UsageStore:
        attempts = 0

        def reserve_search(self, *args):
            self.attempts += 1
            if failure == 'store':
                raise RuntimeError('Fabricated private store error')
            return True

    def route(request):
        calls.append(request)
        if failure == 'connect':
            raise httpx.ConnectError('Fabricated private error', request=request)
        if failure == 'timeout':
            raise httpx.ReadTimeout('Fabricated private error', request=request)
        if failure == 'malformed':
            return httpx.Response(200, json=payload(adapter, {}))
        if failure == 'json':
            return httpx.Response(200, text='Fabricated invalid JSON')
        return httpx.Response({'server': 503, 'redirect': 302, 'client': 400}[failure])

    store = UsageStore()
    search = provider(adapter, route, store=store)
    events = []
    token = trace.set(events)
    try:
        for run in range(2):
            memory_token = run_failures.set({})
            try:
                for query in [QUERY, 'Another fabricated query']:
                    assert await search.search_checked(query) == ([], True)
                    assert search.state == state
                    assert events[-1]['error_type'] == error_type
                assert len(calls) == (run + 1 if failure != 'store' else 0)
                assert store.attempts == run + 1
                assert search._pacing.refusals == 0
            finally:
                run_failures.reset(memory_token)
    finally:
        trace.reset(token)
    assert 'private' not in json.dumps(events)


async def test_staan_description_fallback_and_local_result_limit():
    hit = {key: value for key, value in HIT.items() if key != 'snippet'}
    search = provider(StaanSearchProvider, lambda req: httpx.Response(200, json={
        'results': [hit, {**hit, 'url': 'https://other.example/copy'}]}))
    results, failed = await search.search_checked(QUERY, 1)
    assert not failed and len(results) == 1 and results[0].snippet == HIT['description']


class FakeClock:
    def __init__(self):
        self.time = 0.0
        self.sleeps = []

    def clock(self):
        return self.time

    async def sleep(self, delay):
        self.sleeps.append(delay)
        self.time += delay
        await asyncio.sleep(0)  # yield without a real delay


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_requests_are_serial_and_starts_are_paced(adapter):
    clock = FakeClock()
    started, release = asyncio.Event(), asyncio.Event()
    starts = []
    active = 0

    async def route(request):
        nonlocal active
        active += 1
        assert active == 1
        starts.append(clock.time)
        if len(starts) == 1:
            started.set()
            await release.wait()
        active -= 1
        return httpx.Response(200, json=payload(adapter, []))

    search = provider(adapter, route, min_interval=1.1, clock=clock.clock, sleep=clock.sleep)
    first = asyncio.create_task(search.search(QUERY))
    await started.wait()
    second = asyncio.create_task(search.search(QUERY))
    await asyncio.sleep(0)
    assert starts == [0]  # second cannot start while first is in flight
    release.set()
    await asyncio.gather(first, second, search.search(QUERY))
    assert starts == pytest.approx([0, 1.1, 2.2])
    assert clock.sleeps == pytest.approx([1.1, 1.1])


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('status', [401, 403, 429])
async def test_breaker_opens_and_does_not_retry(adapter, status):
    clock = FakeClock()
    calls = []

    def route(req):
        calls.append(req)
        return httpx.Response(status)

    search = provider(adapter, route, clock=clock.clock, sleep=clock.sleep)
    events = []
    token = trace.set(events)
    try:
        for _ in range(3):
            assert await search.search_checked(QUERY) == ([], True)
        assert len(calls) == 3
        assert await search.search_checked(QUERY) == ([], True)
        assert events[-1]['error_type'] == 'CircuitOpen'
        assert search.state == 'rejected' and len(calls) == 3
        clock.time = 901
        await search.search_checked(QUERY)
        assert len(calls) == 4
    finally:
        trace.reset(token)


@pytest.mark.parametrize('retry,delay', [('1800', 1800), ('999999', 86400),
                                        ('not-a-number', 900), ('-1', 900), ('nan', 900)])
async def test_retry_after_extends_breaker_with_a_day_limit(retry, delay):
    clock = FakeClock()
    calls = []

    def route(req):
        calls.append(req)
        return httpx.Response(429, headers={'Retry-After': retry})

    search = provider(BraveSearchProvider, route, clock=clock.clock)
    for _ in range(3):
        await search.search(QUERY)
    clock.time = delay - 1
    await search.search(QUERY)
    assert len(calls) == 3
    clock.time = delay
    await search.search(QUERY)
    assert len(calls) == 4


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_success_resets_consecutive_refusals(adapter):
    statuses = iter([403, 403, 200, 403, 403, 200])
    calls = []

    def route(req):
        calls.append(req)
        return httpx.Response(next(statuses), json=payload(adapter, []))

    search = provider(adapter, route)
    for failed in [True, True, False, True, True, False]:
        assert await search.search_checked(QUERY) == ([], failed)
    assert len(calls) == 6 and search.state == 'ok'


@pytest.mark.parametrize('adapter', ADAPTERS)
@pytest.mark.parametrize('reason', ['refusal', 'open', 'cap'])
async def test_failure_is_remembered_only_for_its_run(adapter, reason):
    clock = FakeClock()
    calls = []

    def route(req):
        calls.append(req)
        return httpx.Response(403 if reason == 'refusal' else 200,
                              json=payload(adapter, []))

    search = provider(adapter, route, monthly_cap=0 if reason == 'cap' else 100,
                      clock=clock.clock)
    if reason == 'open':
        search._pacing.open_until = 100
    events = []
    token = trace.set(events)
    memory_token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        first_reason = events[-1]['error_type']
        clock.time = 1000  # even if breaker cools, this run must keep skipping
        assert await search.search_checked('"another invented phrase"') == ([], True)
        assert events[-1]['error_type'] == first_reason
        assert len(calls) == (1 if reason == 'refusal' else 0)
    finally:
        run_failures.reset(memory_token)
        trace.reset(token)
    if reason != 'cap':
        await search.search(QUERY)
        assert len(calls) == (2 if reason == 'refusal' else 1)


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_monthly_cap_is_shared_by_provider_and_rolls_over(adapter):
    store = MemorySearchUsageStore()
    calls = []
    current = TODAY

    def route(req):
        calls.append(req)
        return httpx.Response(200, json=payload(adapter, []))

    options = dict(store=store, monthly_cap=1, utcnow=lambda: current)
    first = provider(adapter, route, **options)
    second = provider(adapter, route, **options)
    assert await first.search_checked(QUERY) == ([], False)
    assert await second.search_checked(QUERY) == ([], True)
    assert second.state == 'capped' and await second.probe() == 'capped'
    assert len(calls) == 1
    current = datetime(2026, 7, 1, tzinfo=timezone.utc)
    assert await second.search_checked(QUERY) == ([], False)
    assert len(calls) == 2
    assert store.counts == {(first.provider, '2026-06'): 1, (first.provider, '2026-07'): 1}


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_sent_failures_consume_quota_but_noop_and_open_queries_do_not(adapter):
    store = MemorySearchUsageStore()
    search = provider(adapter, lambda req: httpx.Response(403), store=store,
                      breaker_threshold=1)
    assert await search.search_checked(QUERY, 0) == ([], False)
    await search.search(QUERY)
    await search.search(QUERY)
    assert store.counts == {(search.provider, '2026-06'): 1}


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_transport_failure_and_diagnostics_do_not_leak_key(adapter, caplog):
    def route(req):
        logging.getLogger('httpx').info('private request %s', req.url)
        raise httpx.ConnectError(f'{KEY} {QUERY} {req.url}', request=req)

    events = []
    token = trace.set(events)
    caplog.set_level(logging.DEBUG)
    try:
        search = provider(adapter, route)
        assert await search.search_checked(QUERY) == ([], True)
    finally:
        trace.reset(token)
    assert search.state == 'unreachable'
    assert events[-1]['error_type'] == 'ConnectError'
    assert KEY not in json.dumps(events) + caplog.text
    assert QUERY not in caplog.text


@pytest.mark.parametrize('name,key', [('brave', 'brave_search_api_key'),
                                      ('mojeek', 'mojeek_api_key'), ('staan', 'staan_api_key')])
def test_configuration_requires_only_selected_key_and_never_exposes_it(tmp_path, name, key):
    with pytest.raises(ValueError, match=key.upper()):
        Settings(data_dir=tmp_path, search_provider=name)
    options = {key: KEY, 'staan_api_url': 'https://search.example/unconfirmed'}
    settings = Settings(data_dir=tmp_path, search_provider=name, **options)
    engine = AuditEngine(settings.engine_config())
    assert engine.search.provider == name
    assert KEY not in json.dumps(engine.public_config)
    assert KEY not in json.dumps(build_workflow(engine.public_config))
    assert KEY not in repr(settings)


@pytest.mark.parametrize('url', ['', 'http://search.example/path', 'https://search.example/?key=x',
                                 'https://user:pass@search.example/path', 'https://[broken'])
def test_staan_requires_a_safe_explicit_url(tmp_path, url):
    with pytest.raises(ValueError, match='STAAN_API_URL') as caught:
        Settings(data_dir=tmp_path, search_provider='staan', staan_api_key=KEY, staan_api_url=url)
    assert KEY not in str(caught.value)


@pytest.mark.parametrize('setting,value', [('search_monthly_cap', -1),
    ('search_breaker_threshold', 0), ('search_min_interval_seconds', -1),
    ('search_min_interval_seconds', float('nan')), ('search_breaker_cooldown_seconds', -1),
    ('search_breaker_cooldown_seconds', float('inf'))])
def test_invalid_behavior_settings_are_named(tmp_path, setting, value):
    with pytest.raises(ValueError, match=setting.upper()):
        Settings(data_dir=tmp_path, **{setting: value})


def test_environment_and_test_mode(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('RUN_MODE', 'live')
    values = {'SEARCH_PROVIDER': 'brave', 'BRAVE_SEARCH_API_KEY': KEY,
              'MOJEEK_API_KEY': 'fabricated-other-credential', 'STAAN_API_KEY': KEY,
              'STAAN_API_URL': 'https://search.example/unconfirmed',
              'SEARCH_MONTHLY_CAP': '8', 'SEARCH_MIN_INTERVAL_SECONDS': '2.5',
              'SEARCH_BREAKER_THRESHOLD': '4', 'SEARCH_BREAKER_COOLDOWN_SECONDS': '40'}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert settings.search_provider == 'brave' and settings.brave_search_api_key == KEY
    assert settings.search_monthly_cap == 8 and settings.search_min_interval_seconds == 2.5
    assert settings.search_breaker_threshold == 4 and settings.search_breaker_cooldown_seconds == 40
    monkeypatch.setenv('RUN_MODE', 'test')
    settings = Settings.from_env()
    assert settings.search_provider == 'disabled'
    assert not settings.brave_search_api_key and not settings.mojeek_api_key and not settings.staan_api_key


def test_persistent_store_upgrade_and_counts_survive_restart(database_url):
    store = Store(database_url)
    saved = {'id': 'wf_invented', 'created_at': 'fabricated', 'definition': {'retained': True}}
    store.save_workflow(saved)
    with store.engine.begin() as connection:
        begin_write(connection)
        SearchUsage.__table__.drop(connection)
        set_version(connection, 7)
    store.close()
    upgraded = Store(database_url)
    assert upgraded.workflow(saved['id']) == saved
    assert SCHEMA_VERSION == 13 and MIGRATIONS[7][0] == 8
    assert upgraded.reserve_search('brave', '2026-06', 1)
    upgraded.close()
    reopened = Store(database_url)
    assert not reopened.reserve_search('brave', '2026-06', 1)
    assert reopened.reserve_search('mojeek', '2026-06', 1)
    assert reopened.reserve_search('brave', '2026-07', 1)
    assert not reopened.reserve_search('staan', '2026-06', 0)
    with Session(reopened.engine) as session:
        assert session.scalar(select(SearchUsage.count).where(
            SearchUsage.provider == 'brave', SearchUsage.month == '2026-06')) == 1
    reopened.close()


async def test_adapter_cap_uses_reopened_database_store(database_url):
    store = Store(database_url)
    first = provider(MojeekSearchProvider, store=store, monthly_cap=1)
    assert await first.search_checked(QUERY) == ([], False)
    store.close()
    store = Store(database_url)
    events = []
    token = trace.set(events)
    try:
        second = provider(MojeekSearchProvider,
                          lambda req: pytest.fail('cap must prevent outbound request'),
                          store=store, monthly_cap=1)
        assert await second.search_checked(QUERY) == ([], True)
        assert second.state == 'capped'
        assert events[-1]['error_type'] == 'MonthlyCapReached'
    finally:
        trace.reset(token)
        store.close()


async def test_audit_context_is_isolated_and_reset_on_cancellation():
    engine = AuditEngine({'search_provider': 'disabled'})
    engine.search.retains_results = False
    entered, release = asyncio.Event(), asyncio.Event()
    memories = []

    async def run(*args):
        memories.append(run_failures.get())
        assert evidence.search_retains_results.get() is False
        assert remaining_search_queries() == 3
        assert consume_search_query()
        assert remaining_search_queries() == 2
        if len(memories) == 1:
            run_failures.get()['brave'] = ('HTTPStatusError', 'rejected')
            entered.set()
            await release.wait()
        else:
            assert run_failures.get() == {}
        return {'fabricated': True}

    engine._run = run
    task = asyncio.create_task(engine.run(None))
    await entered.wait()
    await engine.run(None)
    assert memories[0] is not memories[1]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert run_failures.get() is None
    assert run_search_budget.get() is None
    assert evidence.search_retains_results.get() is True


@pytest.mark.parametrize('key,new_value', [('search_min_interval_seconds', 2),
    ('search_breaker_threshold', 4), ('search_breaker_cooldown_seconds', 30),
    ('search_monthly_cap', 8), ('staan_api_url', 'https://search.example/other')])
def test_provenance_fingerprints_nonsecret_behavior(key, new_value):
    engine = AuditEngine({'search_provider': 'brave', 'brave_search_api_key': KEY})
    config = engine.public_config
    assert build_workflow(config)['id'] != build_workflow({**config, key: new_value})['id']


@pytest.mark.parametrize('adapter', ADAPTERS)
def test_status_uses_remembered_api_state_without_spending_queries(tmp_path, adapter):
    from fastapi.testclient import TestClient
    from audit.api import create_app
    from test_api import FakeEngine, settings

    engine = FakeEngine()
    engine.search = provider(adapter, lambda req: pytest.fail('status must never search'))
    key_field = {'brave': 'brave_search_api_key', 'mojeek': 'mojeek_api_key',
                 'staan': 'staan_api_key'}[engine.search.provider]
    config = settings(tmp_path, search_provider=engine.search.provider, **{key_field: KEY},
                      staan_api_url='https://search.example/unconfirmed')
    with TestClient(create_app(config, engine)) as client:
        for state in ['unchecked', 'ok', 'rejected', 'unreachable', 'capped']:
            engine.search.state = state
            response = client.get('/api/status')
            assert response.status_code == 200 and response.json()['search'] == state
            assert response.json()['search_provider'] == engine.search.provider
            assert KEY not in response.text and 'search.example' not in response.text


async def test_persistent_cap_reservations_cannot_race(database_url):
    store = Store(database_url)
    try:
        outcomes = await asyncio.gather(*[
            asyncio.to_thread(store.reserve_search, 'brave', '2026-06', 3) for _ in range(8)
        ])
        assert sum(outcomes) == 3
    finally:
        store.close()


async def test_quota_store_failure_fails_closed():
    class BrokenStore:
        def reserve_search(self, *args):
            raise RuntimeError('fabricated sensitive database error')

    events = []
    token = trace.set(events)
    try:
        search = provider(BraveSearchProvider, lambda req: pytest.fail('must fail closed'),
                          store=BrokenStore())
        assert await search.search_checked(QUERY) == ([], True)
        assert events[-1]['error_type'] == 'RuntimeError'
        assert 'sensitive' not in json.dumps(events)
    finally:
        trace.reset(token)


async def test_replayed_run_failure_keeps_newer_provider_health():
    search = provider(BraveSearchProvider, lambda req: pytest.fail('replay sends nothing'))
    search.state = 'ok'  # another audit has since succeeded
    token = run_failures.set({'brave': ('HTTPStatusError', 'rejected')})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'ok'
    finally:
        run_failures.reset(token)


async def test_query_specific_rejection_is_not_remembered_for_the_run():
    answers = iter([httpx.Response(400, json={}),
                    httpx.Response(200, json=payload(BraveSearchProvider, [HIT]))])
    calls = []

    def route(request):
        calls.append(request)
        return next(answers)

    search = provider(BraveSearchProvider, route)
    token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'rejected' and run_failures.get() == {}
        results, failed = await search.search_checked(QUERY)
        assert not failed and [r.url for r in results] == [HIT['url']]
        assert len(calls) == 2 and run_failures.get() == {}
        assert search.state == 'ok'
    finally:
        run_failures.reset(token)


async def test_one_audit_cannot_open_the_breaker_for_the_others():
    calls = []

    def route(request):
        calls.append(request)
        return httpx.Response(400, json={})

    search = provider(BraveSearchProvider, route)
    events = []
    token = trace.set(events)
    try:
        # Equal but separate memories: each audit counts once, however often it is refused.
        for audit in range(1, 4):
            memory_token = run_failures.set({})
            try:
                for _ in range(4 if audit < 3 else 1):
                    assert await search.search_checked(QUERY) == ([], True)
                    assert events[-1]['error_type'] == 'HTTPStatusError'
                    assert search.state == 'rejected' and run_failures.get() == {}
                assert search._pacing.refusals == audit
            finally:
                run_failures.reset(memory_token)
        # The third refused audit opens it, also for an audit that starts now.
        assert await search.search_checked(QUERY) == ([], True)
        assert len(calls) == 9 and events[-1]['error_type'] == 'CircuitOpen'
    finally:
        trace.reset(token)


async def test_interleaved_audits_count_once_each_and_a_new_streak_counts_again():
    statuses = iter([400, 400, 400, 400, 200, 400])
    search = provider(BraveSearchProvider, lambda request: httpx.Response(
        next(statuses), json=payload(BraveSearchProvider, [])))

    async def ask(memory):
        token = run_failures.set(memory)
        try:
            await search.search_checked(QUERY)
        finally:
            run_failures.reset(token)

    first, second = {}, {}
    for memory in (first, second, first, second):
        await ask(memory)
    assert search._pacing.refusals == 2 and search._pacing.open_until == 0
    await ask(first)
    assert search._pacing.refusals == 0
    await ask(first)
    assert search._pacing.refusals == 1


async def test_brave_error_body_with_a_success_status_is_a_refusal():
    search = provider(BraveSearchProvider, lambda request: httpx.Response(200, json={
        'type': 'ErrorResponse', 'error': {'code': 'INVENTED', 'detail': 'invented detail'}}))
    events = []
    token = trace.set(events)
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert events[-1]['error_type'] == 'ProviderError'
        assert search.state == 'rejected' and search._pacing.refusals == 1
        assert 'invented detail' not in json.dumps(events)
    finally:
        trace.reset(token)


async def test_success_between_query_refusals_resets_breaker_streak():
    statuses = iter([400, 400, 200, 400, 400, 200])
    calls = []

    def route(request):
        calls.append(request)
        return httpx.Response(next(statuses), json=payload(BraveSearchProvider, []))

    search = provider(BraveSearchProvider, route)
    for failed in [True, True, False, True, True, False]:
        assert await search.search_checked(QUERY) == ([], failed)
        assert search.state == ('rejected' if failed else 'ok')
    assert len(calls) == 6 and search._pacing.refusals == 0


@pytest.mark.parametrize('adapter', ADAPTERS)
async def test_hits_without_usable_urls_are_remembered_as_malformed(adapter):
    search = provider(adapter, lambda req: httpx.Response(200, json=payload(adapter, [
        {'title': 'Invented missing address'}, {'url': 'ftp://paper.example/copy'},
        {'url': 'https://'}, {'url': 'http://[broken/copy'},
        {'url': 'https://paper.example:bad/copy'}, {'url': 'https://paper.example:70000/copy'},
        {'url': 'https:// /copy'}, {'url': 'https://paper.example/two words'},
        {'url': 'https://paper.example/\x00copy'}, {'url': 'https://paper.example/\x7fcopy'},
    ])))
    token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'rejected'
        assert run_failures.get() == {search.provider: ('ValueError', 'rejected')}
    finally:
        run_failures.reset(token)


async def test_gzip_body_is_decoded_within_the_cap():
    import gzip
    sent = []

    def route(request):
        sent.append(request.headers.get('Accept-Encoding'))
        body = gzip.compress(json.dumps(payload(StaanSearchProvider, [HIT])).encode())
        return httpx.Response(200, headers={'Content-Encoding': 'gzip'},
                              stream=httpx.ByteStream(body))

    search = provider(StaanSearchProvider, route)
    results, failed = await search.search_checked(QUERY)
    assert not failed and [r.url for r in results] == [HIT['url']]
    assert sent == ['gzip'] and search.state == 'ok'


@pytest.mark.parametrize('encoding, body', [
    ('gzip', 'bomb'),        # small on the wire, far over the cap once decoded
    ('gzip', b'not gzip'),
    ('gzip', 'truncated'),
    ('gzip', 'trailing'),    # a valid stream followed by data past the wire cap
    ('gzip', 'junk'),        # a valid stream followed by a little junk
    ('', 'oversized'),
    ('br', b'{"results": []}'),
])
async def test_unsafe_or_broken_encodings_are_rejected(encoding, body):
    # Apart from the plainly broken body, each carries a valid empty answer: only the
    # guard it names can refuse it.
    import gzip
    if body == 'bomb':
        body = gzip.compress(b'{"results": []}' + b' ' * 100_000)
    elif body == 'truncated':
        body = gzip.compress(b'{"results": []}')[:-8]
    elif body == 'trailing':
        body = gzip.compress(b'{"results": []}') + b'x' * 5000
    elif body == 'junk':
        body = gzip.compress(b'{"results": []}') + b'xx'
    elif body == 'oversized':
        body = b'{"results": []}' + b' ' * 5000
    search = provider(StaanSearchProvider, lambda req: httpx.Response(
        200, headers={'Content-Encoding': encoding}, stream=httpx.ByteStream(body)),
        max_body_bytes=1000)
    token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'rejected'
        assert run_failures.get()['staan'][1] == 'rejected'
    finally:
        run_failures.reset(token)


async def test_oversized_body_is_rejected_and_remembered():
    chunks_read = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in [b' ' * 20, b' ' * 20, b' ' * 20]:
                chunks_read.append(chunk)
                yield chunk

    search = provider(StaanSearchProvider, lambda req: httpx.Response(
        200, stream=Body()), max_body_bytes=32)
    token = run_failures.set({})
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'rejected'
        assert run_failures.get() == {'staan': ('ValueError', 'rejected')}
        assert len(chunks_read) == 2  # stop as soon as the cap is exceeded
    finally:
        run_failures.reset(token)


@pytest.mark.parametrize('slow_body', [False, True])
async def test_overall_timeout_is_remembered_and_releases_lock(slow_body):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{'
            await asyncio.sleep(1)
            yield b'}'

    async def slow(request):
        if slow_body:
            return httpx.Response(200, stream=Body())
        await asyncio.sleep(1)
        return httpx.Response(200, json=payload(BraveSearchProvider, []))

    search = provider(BraveSearchProvider, slow, overall_timeout=0.05)
    token = run_failures.set({})
    events = []
    trace_token = trace.set(events)
    try:
        assert await search.search_checked(QUERY) == ([], True)
        assert search.state == 'unreachable' and not search._pacing.lock.locked()
        assert events[-1]['error_type'] == 'TimeoutError'
        assert run_failures.get() == {'brave': ('TimeoutError', 'unreachable')}
    finally:
        run_failures.reset(token)
        trace.reset(trace_token)
    search._transport = httpx.MockTransport(lambda req: unread(httpx.Response(
        200, json=payload(BraveSearchProvider, [HIT]))))
    results, failed = await asyncio.wait_for(search.search_checked(QUERY), timeout=1)
    assert not failed and len(results) == 1 and search.state == 'ok'


def test_phrases_are_cut_at_whole_words_within_provider_limits():
    from audit.search._common import MAX_PHRASE_CHARS, MAX_PHRASE_WORDS, bounded_phrase

    long_title = ' '.join(f'w{n}' for n in range(81))
    cut = bounded_phrase(long_title)
    assert len(cut.split()) == MAX_PHRASE_WORDS and len(cut) <= MAX_PHRASE_CHARS
    assert long_title.startswith(cut)
    wide = ' '.join(['imaginedwordthatislong'] * 20)
    assert len(bounded_phrase(wide)) <= MAX_PHRASE_CHARS
    assert bounded_phrase('x' * 400) == 'x' * MAX_PHRASE_CHARS
    assert bounded_phrase('Short invented headline') == 'Short invented headline'
