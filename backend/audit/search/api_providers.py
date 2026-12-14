"""Own-index API adapters. No retries, paid health probes or upstream error text.

Staan's request/response contract below is UNCONFIRMED and deliberately minimal;
validate it against the trial's documentation before relying on live Staan searches.
"""
import asyncio
from datetime import date, datetime, timezone
import time

import httpx

from audit import network_logging  # noqa: F401 — redact even direct adapter use
from audit.search._common import results_from_hits
from audit.search.base import BaseSearchProvider, SearchState
from audit.search.pacing import MemorySearchUsageStore, Pacing, SearchUsageStore, run_failures
from audit.search.recording import record_results, search_event

# Brave's documented search_lang enum; unsupported guesses (including az) are omitted.
BRAVE_LANGUAGES = frozenset('''ar eu bn bg ca zh-hans zh-hant hr cs da nl en en-gb et fi
fr gl de gu he hi hu is it jp kn ko lv lt ms ml mr nb pl pt-br pt-pt pa ro ru sr sk sl
es sv ta te th tr uk vi'''.split())


class ProviderError(Exception):
    """An application-level refusal; upstream status text is never retained."""


class APISearchProvider(BaseSearchProvider):
    retains_results = False
    provider: str
    endpoint: str

    def __init__(self, key: str, *, endpoint=None, transport=None,
                 store: SearchUsageStore | None = None,
                 min_interval=1.1, breaker_threshold=3, breaker_cooldown=900,
                 monthly_cap=1000, clock=time.monotonic, sleep=asyncio.sleep,
                 utcnow=None):
        self._key = key
        if endpoint is not None:
            self.endpoint = endpoint
        self._transport = transport
        self._store = store if store is not None else MemorySearchUsageStore()
        self._cap = monthly_cap
        self._utcnow = utcnow or (lambda: datetime.now(timezone.utc))
        self._pacing = Pacing(interval=min_interval, threshold=breaker_threshold,
                              cooldown=breaker_cooldown, clock=clock, sleep=sleep)
        self.state: SearchState = 'unchecked'

    async def probe(self) -> SearchState:
        """Status is remembered only: a health poll never spends a paid query."""
        return self.state

    async def search(self, query, max_results=5, *, language=None, since: date | None = None):
        results, _ = await self.search_checked(query, max_results, language=language, since=since)
        return results

    def _request(self, query, max_results, language, since):
        raise NotImplementedError

    def _hits(self, payload):
        raise NotImplementedError

    async def search_checked(self, query, max_results=5, *, language=None,
                             since: date | None = None):
        event = search_event(self.provider, query, max_results, language)
        record_results(event, [], retains_results=False)
        memory = run_failures.get()

        def fail(reason, state, *, remember=False):
            event['error_type'] = reason
            # A replayed run memory (state None) or a query-specific rejection must not
            # overwrite newer provider health set by another audit's request.
            if state is not None:
                self.state = state
            if remember and memory is not None:
                memory[self.provider] = (reason, state)
            return [], True

        try:
            async with self._pacing.lock:
                if memory is not None and self.provider in memory:
                    reason, _state = memory[self.provider]
                    return fail(reason, None)
                if self._pacing.clock() < self._pacing.open_until:
                    return fail('CircuitOpen', 'rejected', remember=True)
                if max_results <= 0:
                    return [], False
                await self._pacing.wait()
                headers, params = self._request(query, max_results, language, since)
                # UTC month is evaluated after pacing (including across month boundaries).
                month = self._utcnow().astimezone(timezone.utc).strftime('%Y-%m')
                async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
                    if not self._store.reserve_search(self.provider, month, self._cap):
                        return fail('MonthlyCapReached', 'capped', remember=True)
                    self._pacing.last_start = self._pacing.clock()
                    response = await client.get(self.endpoint, params=params, headers=headers)
                if response.status_code in {401, 403, 429}:
                    self._pacing.refused(response.headers.get('Retry-After')
                                         if response.status_code == 429 else None)
                    return fail('HTTPStatusError', 'rejected', remember=True)
                response.raise_for_status()
                hits = self._hits(response.json())
                if not isinstance(hits, list):
                    raise ValueError('Invalid search response')
                results = results_from_hits(
                    hits, self._extract, query=query, provider=self.provider,
                    max_results=max_results,
                )
                self._pacing.reset()
                self.state = 'ok'
                record_results(event, results, retains_results=False)
                return results, False
        except Exception as exc:
            if isinstance(exc, ProviderError):
                self._pacing.refused(None)
            else:
                # Non-refusal failures break the consecutive-refusal streak;
                # only successful answers clear all breaker state.
                self._pacing.refusals = 0
            # Exception messages/HTTP request URLs can contain Mojeek's API key.
            if (isinstance(exc, httpx.HTTPStatusError)
                    and 400 <= exc.response.status_code < 500):
                # The provider rejected this query (too long, invalid syntax), not the
                # service: later queries in the audit still run and health is unchanged.
                return fail(type(exc).__name__, None)
            return fail(type(exc).__name__,
                        'unreachable' if isinstance(exc, httpx.TransportError) else 'rejected',
                        remember=True)


class BraveSearchProvider(APISearchProvider):
    provider = 'brave'
    endpoint = 'https://api.search.brave.com/res/v1/web/search'

    def _request(self, query, max_results, language, since):
        params = {'q': query, 'count': min(max_results, 20), 'country': 'TR'}
        hint = language if language is not None else 'tr'
        if hint in BRAVE_LANGUAGES:
            params['search_lang'] = hint
        if since is not None:
            today = self._utcnow().astimezone(timezone.utc).date()
            params['freshness'] = f'{since.isoformat()}to{today.isoformat()}'
        return {'X-Subscription-Token': self._key, 'Accept': 'application/json'}, params

    def _hits(self, payload):
        if not isinstance(payload, dict):
            return None
        if 'web' not in payload:
            return []  # Brave omits this entire section when nothing matched.
        web = payload['web']
        return web.get('results') if isinstance(web, dict) else None

    @staticmethod
    def _extract(hit):
        return hit.get('url'), hit.get('title') or '', hit.get('description') or ''


class MojeekSearchProvider(APISearchProvider):
    provider = 'mojeek'
    endpoint = 'https://api.mojeek.com/search'

    def _request(self, query, max_results, language, since):
        # Exact-phrase quotes are forwarded unchanged; their semantics are UNCONFIRMED.
        params = {'q': query, 'api_key': self._key, 'fmt': 'json', 't': max_results,
                  'lb': language or 'tr', 'lr': language or 'tr'}
        if since is not None:
            params['since'] = since.strftime('%Y%m%d')
        return {'Accept': 'application/json'}, params

    def _hits(self, payload):
        response = payload.get('response') if isinstance(payload, dict) else None
        if isinstance(response, dict) and 'status' in response:
            status = response['status']
            if not isinstance(status, str) or status.strip().casefold() != 'ok':
                raise ProviderError
        return response.get('results') if isinstance(response, dict) else None

    @staticmethod
    def _extract(hit):
        return hit.get('url'), hit.get('title') or '', hit.get('desc') or ''


class StaanSearchProvider(APISearchProvider):
    provider = 'staan'
    endpoint = ''

    def _request(self, query, max_results, language, since):
        # UNCONFIRMED trial contract. Do not invent count/date parameters.
        return {'Authorization': f'Bearer {self._key}', 'Accept': 'application/json'}, {
            'q': query, 'lang': language or 'tr',
        }

    def _hits(self, payload):
        return payload.get('results') if isinstance(payload, dict) else None

    @staticmethod
    def _extract(hit):
        return hit.get('url'), hit.get('title') or '', hit.get('snippet') or hit.get('description') or ''
