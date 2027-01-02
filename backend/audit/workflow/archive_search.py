"""Read archive evidence without feeding any later decision or search."""
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from audit.clients.karakutu import newspaper_name
from audit.clients.models import VersionEntry
from audit.domain import Article
from audit.search import archive_search as rules
from audit.search.fetch import normalize_url, prose_of
from audit.search.rewrite import distinctive_words, word_overlap
from audit.search.urls import same_article_variant
from audit.workflow.sentences import readable_date

# Chosen on one half of 186 past cases with known answers and confirmed on the
# other: fewer than one in ten matches at or above it told another story.
SAME_STORY_MIN = 0.55
SearchStatus = Literal['done', 'failed', 'not_possible']


class Notice(BaseModel):
    where: Literal['description', 'text']
    check_date: str | None = None
    quote: str = Field(max_length=300)


class ArchiveItem(BaseModel):
    url: str = ''
    title: str = ''
    newspaper: str = ''
    publish_date: str | None = None

    @field_validator('title', 'newspaper', mode='before')
    @classmethod
    def short(cls, value):
        return rules.plain(value or '')[:300]

    @field_validator('publish_date', mode='before')
    @classmethod
    def short_date(cls, value):
        return str(value)[:10] if value else None


class Copy(ArchiveItem):
    shared_words: float
    online_at_last_check: bool = False


class Report(ArchiveItem):
    """A block report that quotes one of the article's headlines."""


class ArchiveSearchEvidence(BaseModel):
    available: bool = False
    reason: str = ''
    saved_copy_read: bool = False
    notice: Notice | None = None
    copies: list[Copy] = Field(default_factory=list)
    reports: list[Report] = Field(default_factory=list)
    searches: int = 0
    searches_failed: int = 0
    copies_search: SearchStatus = 'not_possible'
    reports_search: SearchStatus = 'not_possible'
    candidates_read: int = 0
    copies_unread: int = 0
    reports_unread: int = 0

    @property
    def clear_signs(self):
        return bool(self.notice or self.reports)


async def run(removed: Article, *, client, moved_to=()) -> ArchiveSearchEvidence:
    """Collect notices, other-outlet copies and block reports that quote the headline.

    `moved_to` holds the new addresses that the archive recorded for the article.
    """
    ev = ArchiveSearchEvidence()
    if client is None or not client.enabled:
        ev.reason = 'archive_off'
        return ev
    ev.available = True
    saved, versions_read = await saved_copy(removed, client)
    texts = saved_texts(saved) if versions_read else []
    ev.saved_copy_read = bool(texts)
    notice = rules.block_notice(texts)
    ev.notice = Notice(**notice) if notice else None
    newspaper = (newspaper_name(saved.newspaper.model_dump())
                 if saved and saved.newspaper else '')
    language = saved.language_code if saved else None
    published = saved.publish_date if saved and saved.publish_date else removed.published_at
    cache = {}
    await find_copies(removed, saved, client, ev, cache, [
        rules.same_story_by_first_sentence(removed.content, published, language),
        rules.same_story_by_headline(removed.title, published, language),
    ], newspaper, moved_to)
    await find_reports(removed, saved, client, ev, cache,
                       rules.block_reports(removed.title, removed.content,
                                           newspaper, published, language), moved_to)
    return ev


async def read(fn, *args):
    """One archive request, waiting once when the archive's limit is reached; None when it failed."""
    try:
        return await fn(*args, evidence_only=True)
    except Exception:
        return None


async def read_article(client, article_id):
    """An article by id; None when the read failed or answered with another article."""
    record = await read(client.get_article, article_id)
    return record if record and record.id == article_id else None


async def saved_copy(article, client):
    """The archive's record of the article, and whether its saved versions were read."""
    found = await read(client.get_article_by_url, article.url)
    if not found or not same_article_variant(article.url, found.url):
        return None, False
    full = await read_article(client, found.id)
    return full or found, full is not None


def saved_texts(record):
    """Every saved version, then the article's own text."""
    own = VersionEntry(description=record.description, news_text=record.news_text)
    return [v for v in [*record.versions, own]
            if rules.normalize(v.description) or rules.normalize(v.news_text)]


def text_of(record):
    """Choose the longest saved article text."""
    texts = [record.news_text, *(v.news_text for v in record.versions)]
    text = max(texts, key=len, default='')
    return (prose_of(text) or rules.plain(text)) if rules.normalize(text) else ''


def item_fields(hit):
    """Project a search lead onto bounded reviewer fields."""
    return dict(url=hit.link, title=hit.title, newspaper=hit.newspaper,
                publish_date=hit.publish_date)


def own_article(hit, article, saved, moved_to):
    """Exclude the original, its recorded new address and their article variants."""
    return ((saved is not None and hit.id == saved.id)
            or any(normalize_url(hit.link) == normalize_url(url)
                   or same_article_variant(url, hit.link) for url in [article.url, *moved_to]))


def host(url):
    """Extract a comparable publisher hostname."""
    try:
        return (urlsplit(url).hostname or '').lower().removeprefix('www.')
    except ValueError:
        return ''


async def search(client, body, ev):
    """Run and count one bounded archive query."""
    if body is None:
        return None
    ev.searches += 1
    rows = await read(client.search_articles, body)
    if rows is None:
        ev.searches_failed += 1
    return rows


async def candidate(hit, client, cache, ev, part):
    """Cache candidate text while counting gaps for each search part."""
    if hit.id not in cache:
        record = await read_article(client, hit.id)
        text = text_of(record) if record else ''
        cache[hit.id] = (record, text, set())
        if text:
            ev.candidates_read += 1
    if not cache[hit.id][1] and part not in cache[hit.id][2]:
        setattr(ev, part + '_unread', getattr(ev, part + '_unread') + 1)
    cache[hit.id][2].add(part)
    return cache[hit.id][:2]


async def find_copies(article, saved, client, ev, cache, bodies, newspaper, moved_to):
    """Measure other-outlet copies against the original vocabulary."""
    own = distinctive_words(prose_of(article.content or '') or article.content or '')
    bodies = [body for body in bodies if body]
    if len(own) < 20 or not bodies:
        return
    failed = False
    for body in bodies:
        rows = await search(client, body, ev)
        failed |= rows is None
        picked = [h for h in rows or [] if not own_article(h, article, saved, moved_to)
                  and host(h.link) != host(article.url)
                  and not (newspaper and rules.normalize(h.newspaper) == rules.normalize(newspaper))]
        for hit in picked[:3]:
            _, text = await candidate(hit, client, cache, ev, 'copies')
            share, _ = word_overlap(own, text)
            if share >= SAME_STORY_MIN:
                ev.copies.append(Copy(**item_fields(hit), shared_words=share,
                                      online_at_last_check=(
                                          hit.status == 200
                                          and hit.availability in (None, "available"))))
        if ev.copies:
            break
    ev.copies_search = 'failed' if failed else 'done'


async def find_reports(article, saved, client, ev, cache, body, moved_to):
    """Keep the block reports that quote one of the article's headlines."""
    if body is None:
        return
    rows = await search(client, body, ev)
    ev.reports_search = 'failed' if rows is None else 'done'
    headlines = [article.title, *([saved.title, *(v.title for v in saved.versions)] if saved else [])]
    # A republication is no report: it carries the article's own headline, a longer form of a
    # headline that is itself about a block, or is listed as a copy.
    own_titles = {rules.normalize(title) for title in headlines} - {''}

    def republished(row, title):
        return (rules.normalize(title) in own_titles
                or rules.repeats_block_headline(headlines, title)
                or any(same_article_variant(copy.url, row.link) for copy in ev.copies))

    seen = set()
    for hit in [h for h in rows or [] if not own_article(h, article, saved, moved_to)
                and not republished(h, h.title)][:5]:
        if hit.id in seen:
            continue
        seen.add(hit.id)
        record, text = await candidate(hit, client, cache, ev, 'reports')
        parts = [hit.title, hit.description, text]
        if record:
            if republished(hit, record.title):
                continue
            parts += [record.title, record.description]
        if rules.quotes_headline(headlines, parts):
            ev.reports.append(Report(**item_fields(hit)))


def findings(ev, article):
    """Describe signs and links for the portable record without private text."""
    signs = []
    if ev.notice:
        signs.append('a saved copy of this article carries a block notice '
                     f'(saved {readable_date(ev.notice.check_date)}): {article.url}')
    for report in ev.reports:
        source = f'{report.newspaper or "outlet unknown"}, {readable_date(report.publish_date)}'
        signs.append(f"a block report quotes this article's headline ({source}): {report.url}")
    if not signs:
        return ''
    first, *rest = signs
    lead, ending = (('Clear signs', 'These signs do') if rest else ('Clear sign', 'This sign does'))
    sentences = '. '.join([first, *(sign[0].upper() + sign[1:] for sign in rest)])
    return f'{lead} of a block: {sentences}. {ending} not change the result; a person decides.'
