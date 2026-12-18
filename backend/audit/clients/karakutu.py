"""Optional, GET-only archive integration; never writes to the archive."""
from datetime import datetime, timezone
import math
import re
from typing import Literal

import httpx
from audit.clients.models import ArticleRecord, SimilarArticle
from audit.clients.concepts import Concept
from audit.model import trace
from audit.evidence import archive_output, bounded, record_full_evidence
from audit.clients.auth import ArweaveWalletAuth

ArchiveState = Literal[
    "disabled", "unchecked", "ok", "wallet_missing", "wallet_unreadable",
    "auth_unavailable", "unreachable", "rejected",
]


# Only a direct article read can name one missing article; nested routes such as
# /articles/{id}/similar are endpoints whose absence is a failure.
ARTICLE_PATH = re.compile(r'/articles/[^/]+')

AUDIT_STATUSES = (
    'pending', 'skipped', 'in_review', 'investigated', 'published',
)
AUDIT_TABS = (
    'to_review', 'in_progress', 'ready_to_publish', 'republished', 'closed',
)


def audit_status_code(value) -> int | None:
    """Keep the stored legacy codes stable across both archive contracts."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 0 <= value < len(AUDIT_STATUSES) else None
    if isinstance(value, str) and value in AUDIT_STATUSES:
        return AUDIT_STATUSES.index(value)
    return None


def newspaper_name(value) -> str:
    if isinstance(value, dict):
        value = value.get('display_name') or value.get('slug') or ''
    return value if isinstance(value, str) else ''


def normalize_article(body) -> dict | None:
    """Project nested current reads onto the fields used by legacy consumers."""
    if not isinstance(body, dict):
        return None
    if not isinstance(body.get('article'), dict):
        return body
    article = body['article']
    latest = body.get('latest_version')
    latest = latest if isinstance(latest, dict) else {}
    versions = []
    for version in body.get('versions') or []:
        if not isinstance(version, dict):
            continue
        versions.append({
            **version,
            'details_id': version.get('details_id', version.get('id')),
            **{key: version.get(key) or '' for key in
               ('title', 'description', 'news_text')},
        })
    return {
        **{key: article.get(key) for key in (
            'id', 'status', 'publish_date', 'language_code', 'newspaper',
        )},
        'url': article.get('link'),
        'title': article.get('title') or latest.get('title') or '',
        'description': article.get('description') or latest.get('description') or '',
        'news_text': latest.get('news_text') or '',
        'authors': article.get('authors') or [],
        'versions': versions,
        'checks': body['checks'] if isinstance(body.get('checks'), dict) else {},
    }


class KarakutuClient:
    def __init__(self, base_url="", wallet_path="", wallet_json=""):
        self.base_url = base_url.rstrip("/")
        self.enabled = bool(self.base_url)
        self.http = httpx.AsyncClient(timeout=15)
        self.auth = ArweaveWalletAuth(wallet_path=wallet_path, wallet_json=wallet_json, base_url=self.base_url) if wallet_path or wallet_json else None

        self.listing_reason = None
        self.listing_covered_from = None
        self.audit_contract: Literal['current', 'legacy'] | None = None
        self.last_status: int | None = None
        self.state: ArchiveState = (
            (self.auth.wallet_state if self.auth else None) or "unchecked"
        ) if self.enabled else "disabled"

    def _record_state(self, event):
        """Project call outcomes to fixed public labels, never upstream messages."""
        if event['error_type'] == 'AuthenticationUnavailable':
            self.state = (getattr(self.auth, 'wallet_state', None)
                          or getattr(self.auth, 'failure_kind', None) or 'auth_unavailable')
        elif event['error_type'] == 'AuthenticationRejected':
            self.state = 'rejected'
        elif event['error_type']:
            status = event.get('retry_status') or event['status']
            if (event['error_type'] == 'HTTPStatusError' and status in (404, 410)
                    and ARTICLE_PATH.fullmatch(event['path'])):
                # One missing article: the archive answered. A missing listing or
                # other endpoint stays a failure.
                self.state = 'ok'
            else:
                self.state = ('rejected' if event['error_type'] == 'HTTPStatusError'
                              and status in (401, 403) else 'unreachable')
        else:
            self.state = 'ok'

    async def close(self):
        await self.http.aclose()

    async def _get(self, path, params=None):
        self.last_status = None
        if not self.enabled:
            return None
        # A recorded copy only: the request itself always sends the real parameters.
        recorded = params if record_full_evidence.get() else bounded(params)
        event = {'type':'archive_get', 'path':path, 'params':recorded, 'output':None, 'status':None, 'error_type':None}
        events = trace.get()
        if events is not None:
            events.append(event)
        token = await self.auth.get_token() if self.auth else None
        # Explicit wallet configuration must fail closed, rather than silently becoming public.
        if self.auth and not token:
            event['error_type'] = 'AuthenticationUnavailable'
            self._record_state(event)
            return None
        completed = True
        try:
            headers = {'Authorization': f'Bearer {token}'} if token else {}
            result = await self.http.get(self.base_url + path, params=params, headers=headers)
            event['status'] = result.status_code
            self.last_status = result.status_code
            if result.status_code in (401, 403) and self.auth:
                token = await self.auth.get_token(force=True, rejected_token=token)
                if not token:
                    event['error_type'] = (
                        'AuthenticationRejected' if getattr(self.auth, 'refresh_throttled', False)
                        else 'AuthenticationUnavailable'
                    )
                    return None
                result = await self.http.get(self.base_url + path, params=params, headers={'Authorization': f'Bearer {token}'})
                event['retry_status'] = result.status_code
                self.last_status = result.status_code
            result.raise_for_status()
            body = result.json()
            try:
                event['output'] = archive_output(path, body)
            except Exception as exc:  # noqa: BLE001 — recording never changes the read
                event['output'] = {'summary': {'record_error': type(exc).__name__}}
            return body
        except (httpx.HTTPError, ValueError) as exc:
            event['error_type'] = type(exc).__name__
            return None
        except BaseException:
            # A cancelled or interrupted read has no outcome: keep the previous state.
            completed = False
            raise
        finally:
            if completed:
                self._record_state(event)

    async def get_article_by_url(self, url):
        body = await self._get('/articles', {'url': url})
        try:
            return ArticleRecord.model_validate(normalize_article(body))
        except Exception:
            return None

    async def find_similar_by_url(self, url, limit=5):
        article = await self.get_article_by_url(url)
        if not article:
            return []
        body = await self._get(f'/articles/{article.id}/similar', {'limit': limit, 'date_range_days': 30})
        if not isinstance(body, dict):
            return []
        current = 'items' in body
        items = body.get('items' if current else 'articles')
        if not isinstance(items, list):
            return []
        articles = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if current:
                if not isinstance(item.get('article'), dict):
                    continue
                item = {**item['article'], **{
                    key: value for key, value in item.items() if key != 'article'
                }}
                item['newspaper'] = newspaper_name(item.get('newspaper'))
            try:
                articles.append(SimilarArticle.model_validate(item))
            except ValueError:
                continue
        return articles

    async def list_concepts(self, scheme, locale='en-GB'):
        body = await self._get('/concepts', {'scheme': scheme, 'locale': locale}) or {}
        try:
            return [Concept.model_validate(x) for x in body.get('concepts', [])]
        except Exception:
            return []

    async def first_dead_check(self, article_id):
        body = await self._get(f'/articles/{article_id}', {'expand': ['checks']}) or {}
        return first_dead_check_date(body.get('checks') or {})

    async def get_article(self, article_id):
        body = await self._get(f'/articles/{article_id}', {'expand': ['checks', 'versions']})
        try:
            return ArticleRecord.model_validate(normalize_article(body))
        except Exception:
            return None

    async def audit_for_article(self, article_id):
        try:
            requested = int(article_id)
        except (TypeError, ValueError, OverflowError):
            return None
        # Do not silently truncate fractional numeric identifiers.
        if isinstance(article_id, float) and article_id != requested:
            return None
        body = await self._get(f'/audits/by-article/{requested}')
        if isinstance(body, dict) and isinstance(body.get('article'), dict):
            if str(body['article'].get('id')) == str(requested):
                return {**body, 'status': audit_status_code(body.get('status'))}
        return None

    async def audits_created_between(self, date_from, date_to, statuses=(0, 1, 2, 3, 4),
                                    *, require_complete=False, continue_past_cap: bool = False):
        """Optionally continue bounded chunks; publish coverage with the final result."""
        rows, any_ok = [], False
        reason = None
        capped = []
        statuses = tuple(statuses)
        partitions = iter(statuses if self.audit_contract == 'legacy' else AUDIT_TABS)
        seen_audits = set()
        while (partition := next(partitions, None)) is not None:
            status = partition if self.audit_contract == 'legacy' else None
            upper, page, chunk_times, seen = date_to, 1, [], set()
            for total_page in range(1, (300 if continue_past_cap else 30) + 1):
                params = {
                    'date_from': date_from,
                    'date_to': upper, 'page': page, 'page_size': 100,
                    'sort_by': 'created_at', 'sort_order': 'desc',
                }
                contract = self.audit_contract or 'current'
                if contract == 'legacy':
                    params.update(view='public', status=status)
                else:
                    params['tab'] = partition
                body = await self._get('/audits', params)
                if (self.audit_contract is None and self.last_status == 422
                        and statuses):
                    # Probe the same page once with the first selected legacy status.
                    # A failed probe never changes the contract for future reads.
                    contract = 'legacy'
                    params.pop('tab')
                    params.update(view='public', status=statuses[0])
                    body = await self._get('/audits', params)
                if body is None and require_complete:
                    # Polling retries once; partial reads retain their existing behavior.
                    body = await self._get('/audits', params)
                if self.audit_contract is None and self.last_status == 200:
                    self.audit_contract = contract
                    if contract == 'legacy':
                        status = statuses[0]
                        partitions = iter(statuses[1:])
                if body is None:
                    # Keep this page's failure even if a later status succeeds.
                    reason = reason or (self.state if self.state not in ('ok', 'unchecked')
                                        else 'archive_page_failed')
                    break
                any_ok = True
                if not isinstance(body, dict) or not isinstance(body.get('items'), list):
                    reason = reason or 'archive_page_malformed'
                    break
                items = body['items']
                for item in items:
                    if not isinstance(item, dict):
                        reason = reason or 'archive_page_malformed'
                        continue
                    art = item.get('article') or {}
                    if not isinstance(art, dict):
                        reason = reason or 'archive_page_malformed'
                        continue
                    audit_id = item.get('id')
                    if continue_past_cap:
                        stamp = listing_timestamp(item.get('created_at'))
                        if stamp is not None:
                            chunk_times.append(stamp)
                        if isinstance(audit_id, (str, int, float)):
                            if audit_id in seen:
                                continue
                            seen.add(audit_id)
                    if self.audit_contract == 'current' and isinstance(
                            audit_id, (str, int, float)):
                        if audit_id in seen_audits:
                            continue
                        seen_audits.add(audit_id)
                    item_status = audit_status_code(item.get('status'))
                    rows.append({
                        'audit_id': item.get('id'), 'article_id': art.get('id'),
                        'url': art.get('link') or '', 'title': art.get('title') or '',
                        'newspaper': newspaper_name(art.get('newspaper')),
                        'status': item_status if item_status is not None else status,
                        'decision': item.get('decision'),
                        'created_at': item.get('created_at'),
                        'updated_at': item.get('updated_at'),
                        'publish_date': art.get('publish_date'),
                    })
                if len(items) < 100:
                    break
                if not continue_past_cap:
                    if page == 30:
                        reason = reason or 'archive_page_cap'
                        break
                elif page == 30:
                    # The archive filters on whole Unix seconds.
                    boundary = math.floor(min(chunk_times)) + 1 if chunk_times else None
                    if boundary is None or boundary >= upper:
                        # A stalled chunk proves nothing new; earlier chunks still
                        # cover every time from their boundary. A first chunk does not.
                        capped.append(upper if upper < date_to else None)
                        break
                    if total_page == 300:
                        capped.append(boundary)
                        break
                    upper, page, chunk_times = boundary, 1, []
                    continue
                page += 1
        coverage = None
        if capped:
            reason = reason or 'archive_page_cap'
            if reason == 'archive_page_cap' and all(value is not None for value in capped):
                coverage = max(capped)
        # No await between publishing this pair and returning: concurrent workflow
        # reads cannot replace the completed listing's diagnostics before its caller reads.
        self.listing_reason, self.listing_covered_from = reason, coverage
        if require_complete and reason and not (
                continue_past_cap and reason == 'archive_page_cap' and coverage is not None):
            return None
        return rows if any_ok else None


def listing_timestamp(value):
    """Unix seconds or a timezone-bearing ISO date; unusable timestamps stay unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        stamp = float(value)
    except OverflowError:
        return None
    except ValueError:
        try:
            date = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if date.tzinfo is None:
                return None
            stamp = date.astimezone(timezone.utc).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return stamp if math.isfinite(stamp) else None


def first_dead_check_date(checks):
    """First dead check after the last successful check (shared archive semantics)."""
    entries = sorted((e for e in (checks or {}).get('entries', []) if e.get('check_date')),
                     key=lambda e: e['check_date'])
    first = None
    for entry in entries:
        if entry.get('status') == 200:
            first = None
        elif entry.get('status') in (404, 410, 451) and first is None:
            first = entry['check_date']
    return first


def get_client():
    raise RuntimeError('Archive client must be injected')
