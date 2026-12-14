"""Shared hit mapping for own-index APIs and the optional SearXNG transport.

Every provider drops non-http(s) leads here before downstream guarded fetching.
Raw field names vary by provider; result order and the caller's budget do not.
"""
from typing import Any, Callable, Iterable, List, Tuple

from audit.search.base import SearchResult


# (url, title, snippet) pulled out of one backend-specific raw hit.
HitExtractor = Callable[[Any], Tuple[Any, str, str]]


def results_from_hits(
    raw_hits: Iterable[Any],
    extract: HitExtractor,
    *,
    query: str,
    provider: str,
    max_results: int,
) -> List[SearchResult]:
    """Map raw hits to `SearchResult`s, dropping non-http(s) URLs, capped at `max_results`."""
    results: List[SearchResult] = []
    if max_results <= 0:
        return results
    for raw in raw_hits:
        url, title, snippet = extract(raw)
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        results.append(SearchResult(url=url, title=title, snippet=snippet))
        if len(results) >= max_results:
            break
    return results
