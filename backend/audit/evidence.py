"""Recording projections; never replace the values consumed by the workflow."""
from contextvars import ContextVar
import hashlib
import json

from audit.jsonsafe import json_safe


record_full_evidence = ContextVar('record_full_evidence', default=False)
search_retains_results = ContextVar('search_retains_results', default=True)


def text_summary(text):
    return {'chars': len(text),
            'sha256': hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()}


def summary(value):
    """Hash compact, sorted UTF-8 JSON, with non-finite numbers normalized to null."""
    body = json.dumps(json_safe(value), sort_keys=True, ensure_ascii=False,
                      separators=(',', ':')).encode('utf-8', 'surrogatepass')
    return {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}


SCALAR_MAX_CHARS = 500
LIST_MAX_ITEMS = 50


def _scalar(value):
    """A short scalar as is; anything else (an object, a long string) only as size and hash."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str) and len(value) <= SCALAR_MAX_CHARS:
        return value
    return {'summary': text_summary(value) if isinstance(value, str) else summary(value)}


def bounded(value):
    """Recorded metadata with every long string (a title holding a body, say) as size and hash,
    and every list cut to LIST_MAX_ITEMS items plus a count and hash of the whole list."""
    if isinstance(value, dict):
        return {key: bounded(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        kept = [bounded(item) for item in value[:LIST_MAX_ITEMS]]
        if len(value) > LIST_MAX_ITEMS:
            kept.append({'omitted': {'items': len(value) - LIST_MAX_ITEMS, **summary(list(value))}})
        return kept
    return _scalar(value)


def archive_output(path, body):
    if record_full_evidence.get() and path != '/search':
        return body
    result = summary(body)
    if path == '/search' and isinstance(body, dict):
        rows = body.get('items', body.get('hits', []))
        rows = rows if isinstance(rows, list) else []
        result['answers'] = len(rows)
        result['ids'] = bounded([
            item.get('id') for row in rows if isinstance(row, dict)
            if isinstance(item := row.get('article', row.get('_source')), dict)
        ])
    elif path == '/audits' and isinstance(body, dict):
        result['items'] = len(body.get('items') or [])
    elif (path == '/articles' or path.startswith('/articles/')) and isinstance(body, dict):
        article, text = body, body.get('news_text')
        if isinstance(body.get('article'), dict):
            article = body['article']
            latest = body.get('latest_version')
            text = latest.get('news_text') if isinstance(latest, dict) else None
        if 'id' in article:
            result.update({key: _scalar(article.get(key)) for key in
                           ('id', 'title', 'publish_date')})
            result['url'] = _scalar(article.get('link') or article.get('url'))
        if isinstance(text, str):
            result['news_text'] = text_summary(text)
    return {'summary': result}


def page_summary(page):
    result = {key: bounded(page[key]) for key in
              ('url', 'final_url', 'status', 'title', 'reason') if key in page}
    if 'text' in page:
        result['text'] = text_summary(page['text'])
    return result


def fetch_input(args, kwargs, kind):
    if kind != 'probe_removed_url' and not search_retains_results.get():
        hits = args[0] if args else kwargs.get('hits', [])
        projected = [{'url': hit.url, 'source': hit.source} for hit in hits]
        if record_full_evidence.get():
            if args:
                return {'args': [projected, *args[1:]], 'kwargs': kwargs}
            return {'args': [], 'kwargs': {**kwargs, 'hits': projected}}
        return bounded({'hits': projected,
                        'exclude_url': kwargs.get(
                            'exclude_url', args[1] if len(args) > 1 else None)})
    if record_full_evidence.get():
        return {'args': list(args), 'kwargs': kwargs}
    if kind == 'probe_removed_url':
        return bounded({'urls': [args[0] if args else kwargs['url']]})
    hits = args[0] if args else kwargs.get('hits', [])
    return bounded({'urls': [hit.url for hit in hits],
                    'exclude_url': kwargs.get('exclude_url', args[1] if len(args) > 1 else None)})


def fetch_output(body):
    if record_full_evidence.get() or body is None:
        return body
    if 'url' in body:
        return page_summary(body)
    return {key: bounded([page_summary(page) for page in value])
            if key in ('live', 'dead', 'unreadable') else bounded(value)
            for key, value in body.items()}
