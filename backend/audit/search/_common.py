"""Shared hit mapping for own-index APIs and the optional SearXNG transport.

Every provider drops non-http(s) leads here before downstream guarded fetching.
Raw field names vary by provider; result order and the caller's budget do not.
"""
from typing import Any, Callable, Iterable, List, Tuple
from urllib.parse import urlsplit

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
    """Map raw hits to `SearchResult`s, dropping non-http(s), hostless or whitespace-bearing URLs, capped at `max_results`."""
    results: List[SearchResult] = []
    if max_results <= 0:
        return results
    for raw in raw_hits:
        url, title, snippet = extract(raw)
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")) or any(c.isspace() for c in url):
            continue
        try:
            parts = urlsplit(url)
            if not parts.hostname:
                continue
            parts.port  # noqa: B018 — raises on a non-numeric or out-of-range port
        except ValueError:  # e.g. a malformed IPv6 literal or port
            continue
        results.append(SearchResult(url=url, title=title, snippet=snippet))
        if len(results) >= max_results:
            break
    return results


# Search APIs reject long queries (Brave documents a limit in characters and words). An
# exact phrase is cut at whole words to stay well inside every provider's limit; a prefix
# of a headline or sentence still matches the same pages.
MAX_PHRASE_WORDS = 32
MAX_PHRASE_CHARS = 300


def bounded_phrase(text: str) -> str:
    """At most MAX_PHRASE_WORDS whole words and MAX_PHRASE_CHARS characters."""
    words = text.split()[:MAX_PHRASE_WORDS]
    while words and len(' '.join(words)) > MAX_PHRASE_CHARS:
        words.pop()
    if not words and text.strip():
        return text.strip()[:MAX_PHRASE_CHARS]  # one overlong token
    return ' '.join(words)
