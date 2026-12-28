"""One safe private evidence-event shape for all search transports."""
from audit import evidence
from audit.model import trace
from audit.search.base import SearchResult


def search_event(provider: str, query: str, max_results: int, language: str | None) -> dict:
    event = {
        'type': 'search', 'provider': provider,
        'query': query if evidence.record_full_evidence.get() else evidence.bounded(query),
        'max_results': max_results, 'language': language, 'results': [], 'error_type': None,
    }
    events = trace.get()
    if events is not None:
        events.append(event)
    return event


def record_results(event: dict, results: list[SearchResult], *, retains_results: bool):
    if not retains_results:
        # Even full-evidence mode cannot retain paid-provider titles or snippets.
        event['result_count'] = len(results)
        event['results'] = [{'url': result.url} for result in results]
    else:
        values = [result.model_dump(mode='json') for result in results]
        event['results'] = (values if evidence.record_full_evidence.get()
                            else evidence.bounded(values))
