"""Optional SearXNG transport, retained for the bundled mwmbl index."""
import asyncio
import re
import time

import httpx

from audit.search.base import BaseSearchProvider, SearchState
from audit.search._common import results_from_hits
from audit.search.recording import record_results, search_event

# A SearXNG engine name ("brave", "google cse", "mymemory translated"): at most three
# lowercase words and 32 characters. Anything else is not kept.
ENGINE_NAME = re.compile(r'(?=.{1,32}$)[a-z0-9][a-z0-9_.-]*(?: [a-z0-9_.-]+){0,2}')


class Search(BaseSearchProvider):
    def __init__(self, base, *, transport=None):
        self.base = base.rstrip('/')
        self.enabled = bool(self.base)
        self.state: SearchState = "unchecked" if self.enabled else "disabled"
        self._transport = transport
        self._probe_at = None
        self._probe_lock = asyncio.Lock()
        # Probes and transport failures cannot clear remembered query failures.
        # Valid search answers clear rejection; successful queries clear degradation.
        self._rejected = False
        self._degraded = False
        self._search_generation = 0

    async def probe(self) -> SearchState:
        """Bounded reachability only; HTTP answers cannot clear search failures.

        Coalesce concurrent status polls and cache for 30 seconds. A real search
        completed during a probe owns the newer state. No upstream text escapes.
        """
        if not self.enabled:
            return "disabled"
        async with self._probe_lock:
            if self._probe_at is not None and time.monotonic() - self._probe_at < 30:
                return self.state
            generation = self._search_generation
            try:
                async with asyncio.timeout(2):
                    async with httpx.AsyncClient(timeout=2, transport=self._transport) as client:
                        async with client.stream('GET', self.base + '/healthz'):
                            pass  # Headers suffice; never download an upstream body.
                state = ("rejected" if self._rejected else
                         "degraded" if self._degraded else "ok")
            except Exception:
                state = "unreachable"
            if generation == self._search_generation:
                self.state = state
            self._probe_at = time.monotonic()
            return self.state

    async def search(self, query, max_results=5, *, language=None, since=None):
        results, _failed = await self.search_checked(query, max_results, language=language, since=since)
        return results

    async def search_checked(self, query, max_results=5, *, language=None, since=None):
        event = search_event('searxng', query, max_results, language)
        if not self.base:
            event['disabled'] = True
            return [], False
        try:
            async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
                response = await client.get(self.base + '/search', params={
                    'q': query, 'format': 'json', 'categories': 'general',
                    'language': language or 'auto',
                })
                response.raise_for_status()
                payload = response.json()
                hits = payload.get('results') if isinstance(payload, dict) else None
                if not isinstance(hits, list):
                    # A 200 without a results list (an error object, a proxy page) is a failed
                    # query, not an empty search: it must not clear a rejection or hide an outage.
                    raise ValueError('search response has no results list')
                # SearXNG lists blocked engines as [name, reason] pairs. Only that shape counts;
                # the reason is upstream text and is never kept, and a name is kept only when it
                # looks like an engine name, so no upstream sentence can reach the trace.
                unresponsive = payload.get('unresponsive_engines')
                pairs = [entry for entry in
                         (unresponsive if isinstance(unresponsive, list) else [])
                         if isinstance(entry, (list, tuple)) and len(entry) == 2]
                names = [name.strip() for name, _reason in pairs if isinstance(name, str)
                         and ENGINE_NAME.fullmatch(name.strip())][:20]
                if names:
                    event['unresponsive_engines'] = names
            results = results_from_hits(
                hits, lambda h: (h.get('url'), h.get('title') or '', h.get('content') or ''),
                query=query, provider='searxng', max_results=max_results,
            )
            record_results(event, results, retains_results=self.retains_results)
            if not results and pairs:
                event['error_type'] = 'EnginesUnresponsive'
                self.state = 'degraded'
                self._degraded = True
                self._rejected = False
                self._search_generation += 1
                return [], True
            if hits and not results and max_results > 0:
                # Hits without one requestable URL are a malformed answer, not an empty search.
                raise ValueError('search hits carry no usable URL')
            self.state = 'ok'
            self._rejected = False
            self._degraded = False
            self._search_generation += 1
            return results, False
        except Exception as exc:
            event['error_type'] = type(exc).__name__
            if isinstance(exc, httpx.TransportError):
                self.state = 'unreachable'
            else:
                self.state = 'rejected'
                self._rejected = True
            self._search_generation += 1
            return [], True
