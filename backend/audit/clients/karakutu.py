"""Optional, read-only archive integration; never writes to the archive."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import math
import re
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
from audit.clients.models import ArticleRecord, FoundArticle, SimilarArticle
from audit.clients.concepts import Concept
from audit.model import trace
from audit.evidence import archive_output, bounded, record_full_evidence
from audit.clients.auth import ArweaveWalletAuth

ArchiveState = Literal[
    "disabled", "unchecked", "ok", "wallet_missing", "wallet_unreadable",
    "auth_unavailable", "unreachable", "rejected",
]

read_outcome: ContextVar[dict | None] = ContextVar('read_outcome', default=None)


@contextmanager
def own_read_outcome():
    """Collect only the reads made within this caller's context."""
    outcome = {}
    token = read_outcome.set(outcome)
    try:
        yield outcome
    finally:
        read_outcome.reset(token)


# The end of the year 9999: a later date is a wrong unit or damaged.
LAST_CHECK_DATE = 253402300799
# Only a direct article read can name one missing article; nested routes such as
# /articles/{id}/similar are endpoints whose absence is a failure.
ARTICLE_PATH = re.compile(r'/articles/[^/]+')

AUDIT_STATUSES = (
    'pending', 'skipped', 'in_review', 'investigated', 'published',
)
AUDIT_TABS = (
    'to_review', 'in_progress', 'ready_to_publish', 'republished', 'closed',
)


def archive_address_key(base_url: str) -> str:
    """Fingerprint a configured address without retaining the address itself."""
    parts = urlsplit(base_url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and (scheme, port) not in {("http", 80), ("https", 443)}:
        host += f":{port}"
    if "@" in parts.netloc:
        host = parts.netloc.rsplit("@", 1)[0] + "@" + host
    address = urlunsplit((scheme, host, parts.path.rstrip("/"), parts.query, parts.fragment))
    return "sha256:" + hashlib.sha256(address.encode("utf-8")).hexdigest()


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
            'id', 'status', 'availability', 'publish_date', 'language_code', 'newspaper',
        )},
        'url': article.get('link'),
        'title': article.get('title') or latest.get('title') or '',
        'description': article.get('description') or latest.get('description') or '',
        'news_text': latest.get('news_text') or '',
        'authors': article.get('authors') or [],
        'versions': versions,
        'checks': body['checks'] if isinstance(body.get('checks'), dict) else {},
    }


def found_articles(body):
    """Answers of `/search`: `items` on the current archive, `hits` on the older one."""
    if not isinstance(body, dict):
        return None
    current = 'items' in body
    rows = body.get('items' if current else 'hits')
    if not isinstance(rows, list):
        return None
    found = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = row.get('article' if current else '_source')
        if not isinstance(item, dict):
            continue
        item = {**item, 'newspaper': newspaper_name(item.get('newspaper'))}
        try:
            found.append(FoundArticle.model_validate(item))
        except ValueError:
            continue
    return found if found or not rows else None


class KarakutuClient:
    reports_read_state = True

    def __init__(self, base_url="", wallet_path="", wallet_json=""):
        self.base_url = base_url.rstrip("/")
        self.enabled = bool(self.base_url)
        self.http = httpx.AsyncClient(timeout=15)
        self.auth = ArweaveWalletAuth(wallet_path=wallet_path, wallet_json=wallet_json, base_url=self.base_url) if wallet_path or wallet_json else None

        self.listing_reason = None
        self.listing_covered_from = None
        # Cache of the listing contract the archive last accepted; each listing call
        # keeps its own copy, so concurrent calls never mix tabs and statuses.
        self.audit_contract: Literal['current', 'legacy'] | None = None
        self.state: ArchiveState = (
            (self.auth.wallet_state if self.auth else None) or "unchecked"
        ) if self.enabled else "disabled"

    def _state_for(self, event):
        """Project call outcomes to fixed public labels, never upstream messages."""
        if event['error_type'] == 'AuthenticationUnavailable':
            return (getattr(self.auth, 'wallet_state', None)
                    or getattr(self.auth, 'failure_kind', None) or 'auth_unavailable')
        elif event['error_type'] == 'AuthenticationRejected':
            return 'rejected'
        elif event['error_type']:
            status = event.get('retry_status') or event['status']
            if (event['error_type'] == 'HTTPStatusError' and status in (404, 410)
                    and ARTICLE_PATH.fullmatch(event['path'])):
                # One missing article: the archive answered. A missing listing or
                # other endpoint stays a failure.
                return 'ok'
            else:
                return ('rejected' if event['error_type'] == 'HTTPStatusError'
                        and status in (401, 403) else 'unreachable')
        else:
            return 'ok'

    def _record_state(self, event, outcome=None):
        state = self._state_for(event)
        self.state = state
        if outcome is not None:
            outcome['state'] = state
        owned = read_outcome.get()
        if owned is not None:
            owned['state'] = state
            owned['status'] = event.get('retry_status', event['status'])

    async def close(self):
        await self.http.aclose()

    async def _get(self, path, params=None, outcome=None, *, evidence_only=False):
        return await self._request('GET', path, params, outcome, evidence_only=evidence_only)

    async def _request(self, method, path, params=None, outcome=None, *,
                       evidence_only=False):
        """`outcome`, when given, receives this request's final status and state.

        An `evidence_only` request waits once when the archive's limit is reached. It never
        renews the shared sign-in, so a refusal cannot cost a later step its own reads.
        """
        if not self.enabled:
            return None
        # A recorded copy only: the request itself always sends the real parameters.
        recorded = (params if record_full_evidence.get() and path != '/search'
                    else bounded(params))
        event = {
            'type': 'archive_search' if path == '/search' else 'archive_get',
            'path': path, 'params': recorded, 'output': None,
            'status': None, 'error_type': None,
        }
        events = trace.get()
        if events is not None:
            events.append(event)
        token = await self.auth.get_token() if self.auth else None
        # Explicit wallet configuration must fail closed, rather than silently becoming public.
        if self.auth and not token:
            event['error_type'] = 'AuthenticationUnavailable'
            self._record_state(event, outcome)
            return None
        completed = True
        try:
            headers = {'Authorization': f'Bearer {token}'} if token else {}
            send = self.http.post if method == 'POST' else self.http.get
            arguments = {'json': params} if method == 'POST' else {'params': params}
            result = await send(self.base_url + path, headers=headers, **arguments)
            event['status'] = result.status_code
            if outcome is not None:
                outcome['status'] = result.status_code
            if result.status_code in (401, 403) and self.auth and not evidence_only:
                token = await self.auth.get_token(force=True, rejected_token=token)
                if not token:
                    event['error_type'] = (
                        'AuthenticationRejected' if getattr(self.auth, 'refresh_throttled', False)
                        else 'AuthenticationUnavailable'
                    )
                    return None
                headers = {'Authorization': f'Bearer {token}'}
                result = await send(
                    self.base_url + path, headers=headers,
                    **arguments)
                event['retry_status'] = result.status_code
                if outcome is not None:
                    outcome['status'] = result.status_code
            if result.status_code == 429 and evidence_only:
                try:
                    delay = float(result.headers.get('Retry-After', '60'))
                    if not math.isfinite(delay) or delay < 0:
                        delay = 60
                except ValueError:
                    delay = 60
                await asyncio.sleep(min(delay, 60))
                result = await send(self.base_url + path, headers=headers, **arguments)
                event['retry_status'] = result.status_code
                if outcome is not None:
                    outcome['status'] = result.status_code
            result.raise_for_status()
            body = result.json()
            try:
                event['output'] = archive_output(path, body)
            except Exception as exc:  # noqa: BLE001 — recording never changes the read
                event['output'] = {'summary': {'record_error': type(exc).__name__}}
            if path == '/search' and found_articles(body) is None:
                raise ValueError('Malformed archive search response')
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
                self._record_state(event, outcome)

    async def search_articles(
        self, body: dict, *, evidence_only=False,
    ) -> list[FoundArticle] | None:
        """Search the archive. None: the search failed or was refused; []: nothing found."""
        try:
            body = await self._request('POST', '/search', body, evidence_only=evidence_only)
        except Exception:
            return None
        return found_articles(body)

    async def get_article_by_url(self, url, *, evidence_only=False):
        body = await self._get('/articles', {'url': url}, evidence_only=evidence_only)
        try:
            return ArticleRecord.model_validate(normalize_article(body))
        except Exception:
            return None

    async def find_similar_by_url(self, url, limit=5, outcome=None):
        """`outcome` receives `move_unread` when a recorded move has no readable address."""
        article = await self.get_article_by_url(url)
        if not article:
            return []
        move = await self.known_move(article, outcome)
        body = await self._get(f'/articles/{article.id}/similar', {'limit': limit, 'date_range_days': 30})
        if not isinstance(body, dict):
            return [move] if move else []
        current = 'items' in body
        items = body.get('items' if current else 'articles')
        if not isinstance(items, list):
            return [move] if move else []
        articles = [move] if move else []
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
                hit = SimilarArticle.model_validate(item)
                if move is not None and hit.id == move.id:
                    # The list also holds the day gap and the scores: keep them.
                    articles[0] = hit.model_copy(update={'known_move': True})
                else:
                    articles.append(hit)
            except ValueError:
                continue
        return articles

    async def known_move(self, article, outcome=None):
        """Read the destination only when the archive records a redirect."""
        if article.availability != 'redirected':
            return None
        body = await self._get(f'/articles/{article.id}', {'expand': ['redirect']})
        redirect = body.get('redirect') if isinstance(body, dict) else None
        if isinstance(body, dict) and redirect is None:
            return None  # The archive answered, and knows no new address.
        if isinstance(redirect, dict):
            try:
                move = SimilarArticle.model_validate({
                    **redirect, 'newspaper': newspaper_name(redirect.get('newspaper')),
                    'known_move': True,
                })
                address = urlsplit(move.link)
                if address.scheme in ('http', 'https') and address.hostname:
                    return move
            except ValueError:
                pass
        if outcome is not None:
            outcome['move_unread'] = True
        return None

    async def list_concepts(self, scheme, locale='en-GB'):
        body = await self._get('/concepts', {'scheme': scheme, 'locale': locale}) or {}
        try:
            return [Concept.model_validate(x) for x in body.get('concepts', [])]
        except Exception:
            return []

    async def first_dead_check(self, article_id) -> tuple[int | None, bool]:
        """The first dead check's date and whether entries and pagination are complete.

        Missing pagination fields are accepted; affirmative or malformed truncation
        metadata and totals above the entry count leave the read incomplete.
        """
        body = await self._get(f'/articles/{article_id}', {'expand': ['checks']})
        checks = body.get('checks') if isinstance(body, dict) else None
        # An article without checks still has an empty list of entries.
        entries = checks.get('entries') if isinstance(checks, dict) else None
        if not isinstance(entries, list):
            return None, False
        readable = [entry for entry in entries if is_readable_check(entry)]
        # An unreadable entry blocks a close but leaves the window where the entries put it.
        try:
            first = int(first_dead_check_date(checks) or 0) or None
        except (AttributeError, TypeError, ValueError, OverflowError):
            first = first_dead_check_date({'entries': readable})
        total = checks.get('total')
        complete = (all(checks.get(field) is None or checks.get(field) is False
                        for field in ('has_more', 'group_truncated'))
                    and (total is None or (type(total) is int and total <= len(entries))))
        return first, len(readable) == len(entries) and complete

    async def get_article(self, article_id, *, evidence_only=False):
        body = await self._get(f'/articles/{article_id}',
                               {'expand': ['checks', 'versions']}, evidence_only=evidence_only)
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
        # This call's contract: read once from the cache, changed only by this call's
        # own accepted (HTTP 200) listing page. An unknown archive is asked with legacy
        # parameters first: a legacy archive also accepts `tab` (its workflow view), so
        # only legacy parameters tell the two apart; the current one answers them 422.
        negotiated = self.audit_contract
        contract = negotiated or ('legacy' if statuses else 'current')
        partitions = iter(statuses if contract == 'legacy' else AUDIT_TABS)
        seen_audits = {}  # audit id -> its rows so far
        first_request = True
        while (partition := next(partitions, None)) is not None:
            status = partition if contract == 'legacy' else None
            upper, page, chunk_times, seen = date_to, 1, [], set()
            # Each chunk is its own window: its page-1 total counts distinct audits.
            # The first chunk's total covers the whole tab window, so the tab's
            # distinct audits across all chunks must reach it too.
            first_total, chunk_ids, chunk_anonymous = None, set(), 0
            chunk_observations, handoff = [], None
            tab_total, tab_ids, tab_anonymous = None, set(), 0
            for total_page in range(1, (300 if continue_past_cap else 30) + 1):
                params = audit_listing_params(contract, partition, date_from, upper, page)
                outcome, retried = {}, False
                body = await self._get('/audits', params, outcome)
                legacy_workflow = contract == 'current' and is_legacy_workflow(body)
                if legacy_workflow:
                    # A downgraded archive accepts tab but returns its workflow view,
                    # whose audit_status rows must never become public listing rows.
                    body = None
                if ((outcome.get('status') == 422 or legacy_workflow)
                        and (negotiated is None or first_request)):
                    # Try the other contract once on the same page, including when a
                    # cached current contract encounters the legacy workflow default.
                    other = 'legacy' if contract == 'current' else 'current'
                    other_partitions = statuses if other == 'legacy' else AUDIT_TABS
                    if other_partitions:
                        other_params = audit_listing_params(
                            other, other_partitions[0], date_from, upper, page)
                        other_outcome = {}
                        other_body = await self._get('/audits', other_params, other_outcome)
                        if other == 'current' and is_legacy_workflow(other_body):
                            other_body = None
                        if other_body is None and require_complete:
                            # Retry the fallback page, not the rejected primary contract.
                            other_outcome, retried = {}, True
                            other_body = await self._get(
                                '/audits', other_params, other_outcome)
                        if other == 'current' and is_legacy_workflow(other_body):
                            other_body = None
                        if other_outcome.get('status') == 200 and other_body is not None:
                            # Only page 1 of a partition reaches here: restart the
                            # partitions under the accepted contract.
                            contract, params, body, outcome = (
                                other, other_params, other_body, other_outcome)
                            partition = other_partitions[0]
                            partitions = iter(other_partitions[1:])
                            status = partition if other == 'legacy' else None
                        elif other_body is None:
                            outcome = other_outcome
                first_request = False
                if body is None and require_complete and not retried:
                    # Polling retries once; partial reads retain their existing behavior.
                    outcome = {}
                    body = await self._get('/audits', params, outcome)
                    if contract == 'current' and is_legacy_workflow(body):
                        body = None
                if (negotiated != contract and outcome.get('status') == 200
                        and body is not None):
                    negotiated = self.audit_contract = contract
                if body is None:
                    # Keep this page's failure even if a later status succeeds.
                    state = outcome.get('state')
                    reason = reason or (state if state not in (None, 'ok', 'unchecked')
                                        else 'archive_page_failed')
                    break
                any_ok = True
                if not isinstance(body, dict) or not isinstance(body.get('items'), list):
                    reason = reason or 'archive_page_malformed'
                    break
                if contract == 'current':
                    counts = body.get('counts')
                    if not isinstance(counts, dict) or set(counts) != set(AUDIT_TABS):
                        reason = reason or 'archive_tabs_changed'
                        break
                    if page == 1:
                        value = body.get('total')
                        first_total = value if type(value) is int else None
                        if handoff is not None and first_total is not None:
                            previous_total, received, at_boundary = handoff
                            # Newest first: an archive whose date_to is inclusive lists
                            # audits created exactly at the boundary at the top of this
                            # page; they belong to this window's total, not the earlier one.
                            relisted = any(
                                isinstance(item, dict) and listing_timestamp(
                                    item.get('created_at')) == upper
                                for item in body['items'])
                            if not relisted:
                                received += at_boundary
                            if (previous_total is not None
                                    and received < previous_total - first_total):
                                reason = reason or 'archive_total_mismatch'
                                break
                        if upper == date_to:
                            tab_total = first_total
                items = body['items']
                for item in items:
                    if isinstance(item, dict):
                        audit_id = item.get('id')
                        if contract == 'current' and continue_past_cap:
                            chunk_observations.append((
                                audit_id, listing_timestamp(item.get('created_at'))))
                        if isinstance(audit_id, (str, int, float)):
                            chunk_ids.add(audit_id)
                            tab_ids.add(audit_id)
                        else:
                            chunk_anonymous += 1
                            tab_anonymous += 1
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
                    item_status = audit_status_code(item.get('status'))
                    row = {
                        'audit_id': item.get('id'), 'article_id': art.get('id'),
                        'url': art.get('link') or '', 'title': art.get('title') or '',
                        'newspaper': newspaper_name(art.get('newspaper')),
                        'status': item_status if item_status is not None else status,
                        'decision': item.get('decision'),
                        'created_at': item.get('created_at'),
                        'updated_at': item.get('updated_at'),
                        'publish_date': art.get('publish_date'),
                    }
                    if isinstance(audit_id, (str, int, float)):
                        earlier = seen_audits.setdefault(audit_id, [])
                        # A different later observation that is censored shows that
                        # the list changed while it was read.
                        if row['decision'] == 'censored':
                            for first in earlier:
                                if any(first[k] != row[k] for k in
                                       ('decision', 'article_id', 'title', 'url')):
                                    first['censored_later'] = True
                        if earlier and contract == 'current':
                            continue  # the first observation stays
                        earlier.append(row)
                    rows.append(row)
                if len(items) < 100:
                    if contract == 'current' and (
                            (first_total is not None
                             and len(chunk_ids) + chunk_anonymous < first_total)
                            or (tab_total is not None
                                and len(tab_ids) + tab_anonymous < tab_total)):
                        reason = reason or 'archive_total_mismatch'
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
                        # A current handoff verifies only what follows its boundary
                        # instant: audits created exactly at it may belong to this window.
                        verified = upper + 1 if contract == 'current' else upper
                        capped.append(verified if upper < date_to else None)
                        break
                    if total_page == 300:
                        # The final full chunk has no next total to verify its rows.
                        capped.append(upper + 1 if contract == 'current' else boundary)
                        break
                    if contract == 'current':
                        above, at_boundary, anonymous = set(), set(), 0
                        for audit_id, stamp in chunk_observations:
                            # Unknown identities/times can hide a miss, never prove one.
                            if not isinstance(audit_id, (str, int, float)):
                                anonymous += 1
                            elif stamp is None or stamp > boundary:
                                above.add(audit_id)
                            elif stamp == boundary:
                                at_boundary.add(audit_id)
                        handoff = (first_total, len(above) + anonymous,
                                   len(at_boundary - above))
                        chunk_observations = []
                    upper, page, chunk_times = boundary, 1, []
                    first_total, chunk_ids, chunk_anonymous = None, set(), 0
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


def is_legacy_workflow(body):
    """Legacy tab requests succeed, but their inbox is not a public audit list."""
    if not isinstance(body, dict):
        return False
    counts = body.get('counts')
    if isinstance(counts, dict) and ('done' in counts or 'skipped' in counts):
        return True
    items = body.get('items')
    return isinstance(items, list) and any(
        isinstance(item, dict) and 'audit_status' in item and 'status' not in item
        for item in items)


def audit_listing_params(contract, partition, date_from, date_to, page):
    """One `/audits` page: a tab (current) or a `view=public` integer status (legacy)."""
    params = {
        'date_from': date_from, 'date_to': date_to, 'page': page, 'page_size': 100,
        'sort_by': 'created_at', 'sort_order': 'desc',
    }
    if contract == 'legacy':
        params.update(view='public', status=partition)
    else:
        params['tab'] = partition
    return params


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


def is_readable_check(entry):
    """Whether a check has the whole-number status and plausible Unix date it needs."""
    return (isinstance(entry, dict) and type(entry.get('status')) is int
            and type(entry.get('check_date')) is int
            and 0 < entry['check_date'] <= LAST_CHECK_DATE)


def first_dead_check_date(checks):
    """First dead check after the last successful check (shared archive semantics)."""
    entries = sorted((e for e in (checks or {}).get('entries', []) if e.get('check_date')),
                     key=lambda e: e['check_date'])
    first = None
    for entry in entries:
        gone = (entry.get('status') in (404, 410, 451)
                or (entry.get('status') == 200
                    and entry.get('content_status') in ('soft_404', 'replaced')))
        if entry.get('status') == 200 and not gone:
            first = None
        elif gone and first is None:
            first = entry['check_date']
    return first


def get_client():
    raise RuntimeError('Archive client must be injected')
