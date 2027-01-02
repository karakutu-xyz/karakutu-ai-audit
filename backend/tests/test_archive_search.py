"""Invented archive searches: measured signs are reviewer evidence only."""
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from audit.clients.karakutu import KarakutuClient, found_articles
from audit.clients.models import ArticleRecord, FoundArticle, VersionEntry
from audit.domain import Article
from audit.model import trace
from audit.search import archive_search as rules
from audit.workflow import archive_search as step, sentences

DAY = date(2024, 5, 3)
TITLE = 'Fictional council opens unusual reservoir tender'
WORDS = ' '.join('distinctive' + chr(97 + i) for i in range(24))
ARTICLE = Article(url='https://original.example.invalid/story', title=TITLE,
                  content=WORDS + '.', published_at='2024-05-01T12:00:00Z')


def test_normalize_and_names():
    assert rules.normalize('"Belediye\'nin İhalesi" – 3. Bölüm') == (
        'belediye nin ihalesi 3 bolum')
    assert rules.normalize('<b>I\u0307hale</b> &amp; Şûra') == 'ihale sura'
    assert rules.names('', 'today Narin Bora spoke. later Narin Bora spoke.') == ['Narin Bora']


def test_bodies_and_dates():
    a = rules.same_story_by_first_sentence('short. ' + WORDS, DAY, 'tr', today=DAY)
    assert a['news_text'] == WORDS
    assert a['publish_date_start'] == '2024-04-29'
    assert a['publish_date_end'] == '2024-05-08'
    assert a['page_size'] == 20 and a['language_code'] == 'tr'
    b = rules.same_story_by_headline(TITLE, DAY, today=DAY)
    assert b['title'] == TITLE and 'language_code' not in b
    c = rules.block_reports(TITLE, WORDS, '', DAY, today=DAY)
    assert c['publish_date_start'] == c['publish_date_end'] == DAY.isoformat()
    assert [g['field'] for g in c['keyword_groups']] == ['text', 'title_search', 'title_search']
    assert all(g['match'] == 'or' for g in c['keyword_groups'])
    for bad in [None, '0001-01-01', '2030-01-01', 'broken']:
        assert rules.same_story_by_headline(TITLE, bad, today=DAY) is None
    assert rules.same_story_by_first_sentence('Too short.', DAY) is None
    assert rules.block_reports('bir ve', '', '', DAY) is None


@pytest.mark.parametrize('where', ['description', 'news_text'])
def test_notices_all_versions_and_bounds(where):
    notice = 'Mahkeme kararıyla erişim engeli getirilmiştir.'
    old = VersionEntry(**{where: notice}, check_date=1000000000)
    latest = VersionEntry(check_date=1100000000)
    hit = rules.block_notice([latest, old])
    assert hit['where'] == ('text' if where == 'news_text' else where)
    assert notice in hit['quote']
    assert hit['check_date'] == '2001-09-09'
    assert rules.block_notice([VersionEntry(news_text='An invented opening. ' + notice)]) is None
    assert rules.block_notice([VersionEntry(news_text='erişim engeli getirilmiştir')]) is None
    for text, found in [('getirildi', True), ('getirilmesine karar verildi', True),
                        ('getirilmiş değil', False), ('getirilmedi', False), ('getirilmiyor', False),
                        ('getirilmesi talebini reddetti', False),
                        ('getirilmesini talep etti', False),
                        ('getirildi mi?', False), ('getirilmiş de değildir', False),
                        ('getirilmesine karar verilmedi', False)]:
        version = VersionEntry(description='Mahkeme kararıyla erişim engeli ' + text)
        assert bool(rules.block_notice([version])) is found


@pytest.mark.parametrize('text,found', [
    ('Bu habere Erişim Sağlayıcıları Birliği\'nin kararıyla erişim engeli getirildi.', True),
    ('T.C. Örnekşehir 3. Sulh Ceza Hakimliği\'nin 2024/10 nolu kararıyla habere '
     'erişim engeli getirilmiştir.', True),
    ('Yeni Örnekşehir 3\'üncü Sulh Ceza Hakimliği\'nin 01.02.2024 tarih ve 2024/10 D. İş sayılı '
     'kararı nedeniyle erişim engeli getirilmiştir.', True),
    ('İçerik kaldırma Hakimlik/Mahkeme Adı: Örnekşehir', True),
    ('Mahkeme kararıyla iki internet sitesine erişim engeli getirildi.', False),
    ('Mahkeme kararıyla 23 habere erişim engeli getirildi.', False),
    ('Mahkeme tarafından 108 içeriğe erişim engeli getirildi.', False),
    ('Mahkeme kararıyla haberlere erişim engeli getirildi.', False),
    ('Yirmi hesaba mahkeme kararıyla erişim engeli getirildi.', False),
    ('Uydurma gazetenin haberine Örnekşehir 3. Sulh Ceza Hakimliği kararıyla '
     'erişim engeli getirildi.', False),
])
def test_news_about_somebody_elses_block_is_no_notice(text, found):
    assert bool(rules.block_notice([VersionEntry(news_text=text)])) is found


def test_headlines_whole_words_separate_parts():
    assert not rules.quotes_headline(['one two three four'], ['one two three four'])
    assert rules.quotes_headline([TITLE], ['', TITLE.upper(), ''])
    assert not rules.quotes_headline([TITLE], ['prefix' + TITLE])
    assert not rules.quotes_headline([TITLE], ['Fictional council opens',
                                                            'unusual reservoir tender'])


@pytest.mark.parametrize('shape', ['hits', 'items'])
async def test_client_shapes_and_event(shape):
    item = {'id': 8, 'link': 'https://other.example.invalid/story', 'title': TITLE,
            'newspaper': 'Lantern' if shape == 'hits' else {'display_name': 'Lantern'},
            'publish_date': '2019-08-20T18:04:28+03:00'}
    body = {shape: [{'_source' if shape == 'hits' else 'article': item}], 'total': 1}
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(200, json=body)

    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    events = []
    token = trace.set(events)
    try:
        found = await client.search_articles({'page_size': 20})
        assert found[0].newspaper == 'Lantern'
        assert requests[0].method == 'POST'
        assert events[0]['type'] == 'archive_search'
        assert events[0]['output']['summary']['ids'] == [8]
    finally:
        trace.reset(token)
        await client.close()


@pytest.mark.parametrize('status,body,expected', [
    (429, {}, None), (422, {}, None), (200, {}, None),
    (200, {'hits': [{}]}, None), (200, {'items': []}, []),
])
async def test_client_failure_is_not_empty(status, body, expected):
    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json=body)))
    try:
        assert await client.search_articles({}) == expected
    finally:
        await client.close()


class Archive:
    enabled = True

    def __init__(self, answers, texts=None):
        self.answers = iter(answers)
        self.texts = texts or {}
        self.bodies = []
        self.reads = []

    async def get_article_by_url(self, url, **kwargs):
        return ArticleRecord(id=1, url=url, newspaper={'display_name': 'Original'},
                             versions=[VersionEntry(title=TITLE, news_text=WORDS)])

    async def get_article(self, id, **kwargs):
        self.reads.append(id)
        if id == 1:
            return await self.get_article_by_url(ARTICLE.url)
        text = self.texts.get(id)
        return ArticleRecord(id=id, url=ARTICLE.url, news_text=text) if text else None

    async def search_articles(self, body, **kwargs):
        self.bodies.append(body)
        return next(self.answers)


def hit(id=2, host='other', outlet='Lantern', title='Invented report'):
    return FoundArticle(id=id, link=f'https://{host}.example.invalid/story',
                        newspaper=outlet, title=title)


async def test_copy_fallback_filter_and_read_once():
    same_host = hit(3, 'original').model_copy(
        update={'link': 'https://www.original.example.invalid/another-page'})
    client = Archive([[same_host, hit(4, outlet='Original')], [hit()], [hit()]],
                     {2: WORDS, 3: WORDS, 4: WORDS})
    ev = await step.run(ARTICLE, client=client)
    assert [c.url for c in ev.copies] == [hit().link] and ev.copies[0].shared_words == 1
    assert [key for body in client.bodies for key in body if key in ('title', 'news_text')] == [
        'news_text', 'title']
    assert client.reads.count(2) == 1


async def test_a_republication_under_the_same_headline_is_a_copy_and_no_report():
    again = hit(title=TITLE)
    assert not (await step.run(ARTICLE, client=Archive([[], [], [again]], {2: f'{TITLE}. {WORDS}'}))).reports
    ev = await step.run(ARTICLE, client=Archive([[again], [again]], {2: f'{TITLE}. {WORDS}'}))
    assert len(ev.copies) == 1 and not ev.reports and not ev.clear_signs
    report = await step.run(ARTICLE, client=Archive(
        [[again], [hit(5, 'third')]], {2: WORDS, 5: f'{TITLE}. It was blocked.'}))
    assert len(report.reports) == 1

    class Titled(Archive):
        async def get_article(self, id, **kwargs):
            record = await super().get_article(id)
            return record if id == 1 else record.model_copy(update={'title': TITLE})
    untitled = Titled([[], [], [hit(title='')]], {2: 'An invented short text.'})
    assert not (await step.run(ARTICLE, client=untitled)).reports

    renamed = f'{TITLE} in spring'
    client = Archive([[again], [hit(title=renamed)]], {2: f'{renamed}. {WORDS}'})
    client.get_article_by_url = lambda url, **kwargs: answer(ArticleRecord(
        id=1, url=url, title=renamed, news_text=WORDS))
    assert not (await step.run(ARTICLE, client=client)).reports


@pytest.mark.parametrize('listed_as_copy', [True, False])
async def test_a_republication_is_no_report_when_the_saved_versions_cannot_be_read(listed_as_copy):
    renamed = f'{TITLE} in spring'
    page = hit(title=renamed)

    class VersionsFail(Archive):
        async def get_article_by_url(self, url, **kwargs):
            return ArticleRecord(id=1, url=url, title='' if listed_as_copy else renamed)

        async def get_article(self, id, **kwargs):
            return None if id == 1 else await super().get_article(id)

    same_page = page.model_copy(update={'link': page.link + '?utm_source=feed'})
    answers = [[page], [same_page]] if listed_as_copy else [[], [], [page]]
    ev = await step.run(ARTICLE, client=VersionsFail(answers, {2: f'{renamed}. {WORDS}'}))
    assert len(ev.copies) == listed_as_copy and not ev.reports and not ev.saved_copy_read


async def test_the_step_waits_once_at_the_archives_limit_and_keeps_the_sign_in(monkeypatch):
    calls, waits = [], []

    def refuse(request):
        calls.append(request.url.path)
        return httpx.Response(429 if request.url.path != '/search' else 401,
                              headers={'Retry-After': '7'})

    async def sleep(seconds):
        waits.append(seconds)

    class SignIn:
        forced = 0

        async def get_token(self, force=False, **kwargs):
            self.forced += force
            return 'invented'

        async def close(self):
            pass

    monkeypatch.setattr('audit.clients.karakutu.asyncio.sleep', sleep)
    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    client.auth = SignIn()
    try:
        ev = await step.run(ARTICLE, client=client)
    finally:
        await client.close()
    assert calls.count('/articles') == 2 and waits == [7]
    assert client.auth.forced == 0
    assert ev.searches == ev.searches_failed == calls.count('/search') > 0


async def test_first_copy_skips_headline_and_under_bar_does_not_count():
    client = Archive([[hit()], []], {2: WORDS})
    ev = await step.run(ARTICLE, client=client)
    assert ev.copies and len(client.bodies) == 2
    client = Archive([[hit()], [], []], {2: 'unrelated invented report'})
    ev = await step.run(ARTICLE, client=client)
    assert not ev.copies


async def test_failed_first_search_never_becomes_nothing_found():
    ev = await step.run(ARTICLE, client=Archive([None, [], []]))
    assert ev.copies_search == 'failed' and ev.searches_failed == 1
    assert 'search for copies at other outlets failed' in sentences.archive_search(ev)


async def test_quoted_old_headline_same_outlet_and_own_skipped():
    earlier = 'Council quietly opens an unusual reservoir'
    blocked = f'Access to "{earlier}" was blocked'
    client = Archive([[], [], [hit(1, title=blocked), hit(2, outlet='Original', title=blocked)]])

    async def by_url(url, **kwargs):
        return ArticleRecord(id=1, url=url, versions=[
            VersionEntry(title=earlier, news_text=WORDS)])

    client.get_article_by_url = by_url
    ev = await step.run(ARTICLE, client=client)
    assert [r.newspaper for r in ev.reports] == ['Original']
    assert 'Clear sign' in sentences.archive_search(ev)
    assert 'does not change the result' in step.findings(ev, ARTICLE)


BLOCK_TITLE = 'Invented harbour story erişim engeli getirildi'


@pytest.mark.parametrize('title,counts', [
    (f'Son dakika: {BLOCK_TITLE}', False),
    (f'“{BLOCK_TITLE}” haberine erişim engeli', True),
    (f'“{BLOCK_TITLE}” haberine yasak getirildi', True),
    (f'“{BLOCK_TITLE}” haberine sansür', True),
])
async def test_the_same_news_about_a_block_is_no_report(title, counts):
    article = ARTICLE.model_copy(update={'title': BLOCK_TITLE})
    ev = await step.run(article, client=Archive([[], [], [hit(title=title)]], {2: title}))
    assert bool(ev.reports) is counts and bool(step.findings(ev, article)) is counts


async def test_a_short_block_headline_never_hides_a_report():
    assert not rules.repeats_block_headline(['Erişim engeli'], f'“{TITLE}”: erişim engeli')
    assert not rules.repeats_block_headline([TITLE], f'Son dakika: {TITLE}')


@pytest.mark.parametrize('recorded', [False, True])
async def test_the_recorded_new_address_is_the_articles_own(monkeypatch, recorded):
    """The engine hands the address from the step before to the archive search."""
    from audit.domain import AuditRequest
    from audit.engine import AuditEngine
    from audit.workflow import similarity
    moved = hit(title='Invented new headline')

    async def sim(*args, **kwargs):
        return similarity.SimilarityEvidence(available=True, candidates=[
            similarity.SimilarCandidate(url=moved.link + '?utm_source=feed', known_move=recorded)])
    monkeypatch.setattr(similarity, 'run', sim)
    engine = AuditEngine({'model_enabled': True})
    await engine.archive.close()
    engine.archive = Archive([[], [], [moved]], {2: f'{TITLE}. An invented text.'})
    engine.archive.close = lambda: answer(None)
    try:
        result = await engine.run(AuditRequest(removed_article=ARTICLE))
    finally:
        await engine.close()
    details = next(s for s in result['steps'] if s['name'] == 'archive_search')['output']['details']
    assert bool(details['reports']) is not recorded


async def test_a_report_without_its_own_title_still_counts():
    ev = await step.run(ARTICLE, client=Archive(
        [[], [], [hit(title='')]], {2: f'Access to "{TITLE}" was blocked.'}))
    assert len(ev.reports) == 1


async def test_a_report_without_the_headline_is_no_sign():
    ev = await step.run(ARTICLE, client=Archive(
        [[], [], [hit()]], {2: 'Fictional council opens reservoir news was blocked.'}))
    assert not ev.reports and not ev.clear_signs and step.findings(ev, ARTICLE) == ''


async def test_archive_switched_off():
    ev = await step.run(ARTICLE, client=None)
    assert sentences.archive_search(ev) == (
        'Not searched: access to the archive is switched off.')


@pytest.mark.parametrize('auth_missing', [False, True])
async def test_search_authentication_and_single_retry(auth_missing):
    calls = []
    class Auth:
        async def get_token(self, **kwargs):
            calls.append(kwargs)
            return None if auth_missing else 'fabricated-token'
    attempts = []
    def reply(request):
        attempts.append(request)
        return httpx.Response(401 if len(attempts) == 1 else 200, json={'hits': []})
    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    client.auth = Auth()
    try:
        result = await client.search_articles({})
        assert result == (None if auth_missing else [])
        assert len(attempts) == (0 if auth_missing else 2)
        if not auth_missing:
            assert calls[1]['force'] is True
    finally:
        await client.close()


@pytest.mark.parametrize('exit', ['normal', 'low', 'online', 'failed'])
@pytest.mark.parametrize('evidence', ['clear', 'copies', 'exception'])
async def test_engine_evidence_never_changes_decisions_or_later_inputs(
    monkeypatch, exit, evidence,
):
    from audit.domain import AuditRequest
    from audit.engine import AuditEngine, NAMES
    from audit.workflow import classification, similarity, relevance, related_removals
    from audit.workflow import source, web_search
    from relevance_helpers import decided

    async def cls(*args, **kwargs):
        return classification.ClassificationOutcome(explanation='Invented classification')
    async def sim(*args, **kwargs):
        return similarity.SimilarityEvidence()
    async def rel(*args, **kwargs):
        return decided(exit != 'low')
    async def related(*args, **kwargs):
        return related_removals.RelatedRemovalsEvidence(available=True)
    async def src(*args, **kwargs):
        return source.SourceEvidence(live_at_original_url=exit == 'online')
    captured = []
    async def web(*args, **kwargs):
        captured.append(kwargs)
        if exit == 'failed':
            raise web_search.WebSearchModelFailure('Invented failure')
        return web_search.WebSearchEvidence()
    for module, fn in [(classification, cls), (similarity, sim), (relevance, rel),
                       (related_removals, related), (source, src), (web_search, web)]:
        monkeypatch.setattr(module, 'run', fn)
    engine = AuditEngine({'model_enabled': True})
    engine.agents = SimpleNamespace(classification=None, relevance=None, related_removals=None,
                                    source=None, web_search=None)
    async def archive(*args, **kwargs):
        return step.ArchiveSearchEvidence()
    monkeypatch.setattr(step, 'run', archive)
    try:
        before = await engine.run(AuditRequest(removed_article=ARTICLE))
        fields = dict(url='https://other.example.invalid/report', title=TITLE, newspaper='Lantern')
        async def signs(*args, **kwargs):
            if evidence == 'exception':
                raise RuntimeError('Private article data')
            return step.ArchiveSearchEvidence(
                available=True, reports=[step.Report(**fields)] if evidence == 'clear' else [],
                copies=[step.Copy(**fields, shared_words=0.63)] if evidence == 'copies' else [])
        monkeypatch.setattr(step, 'run', signs)
        after = await engine.run(AuditRequest(removed_article=ARTICLE))
    finally:
        await engine.close()
    assert NAMES[2] == 'archive_search' and len(NAMES) == 7
    for key in ['verdict', 'flags', 'short_circuited_at']:
        assert before['response'][key] == after['response'][key]
    for old, new in zip(before['steps'][3:], after['steps'][3:]):
        assert old['input'] == new['input']
        assert old['output'] == new['output']
    if captured:
        assert captured[0] == captured[1]
    findings = after['response']['findings']
    if evidence == 'clear':
        if exit == 'failed':
            assert findings.startswith('AUDIT DID NOT COMPLETE')
            assert 'Clear sign of a block' in findings
        else:
            assert findings.startswith('Clear sign of a block')
    else:
        assert findings == before['response']['findings']
    assert 'Private article data' not in str(after)


async def test_cancellation_propagates():
    import asyncio
    class Cancelled(Archive):
        async def get_article_by_url(self, url, **kwargs):
            raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await step.run(ARTICLE, client=Cancelled([]))


async def test_saved_copy_unread_is_not_a_negative_notice_check():
    class Unread(Archive):
        async def get_article_by_url(self, url, **kwargs):
            return None
    ev = await step.run(ARTICLE, client=Unread([[], [], []]))
    line = sentences.archive_search(ev)
    assert 'the saved copy could not be read' in line
    assert 'No sign of a block was found' not in line


def test_old_run_keeps_its_six_saved_steps():
    from audit.provenance import STEPS
    from audit.run_summary import summarize_run
    old = [s for s in STEPS if s['name'] != 'archive_search']
    rows = [{'name': s['name'], 'status': 'completed', 'output': {
        'explanation': 'Invented saved sentence', 'outcome': 'inconclusive',
    }} for s in old]
    story = summarize_run({'status': 'succeeded', 'verdict': 'INCONCLUSIVE', 'steps': rows}, old)
    assert [s['name'] for s in story['steps']] == [s['name'] for s in old]
    assert all(s['line'] == 'Invented saved sentence' for s in story['steps'])


def test_text_notice_quote_reaches_past_long_punctuation():
    text = '!' * 500 + 'Mahkeme kararıyla erişim engeli getirilmiştir.'
    hit = rules.block_notice([VersionEntry(news_text=text)])
    assert 'erişim engeli getirilmiştir' in hit['quote']
    assert len(hit['quote']) <= 300


@pytest.mark.parametrize('full', [False, True])
def test_evidence_keeps_only_a_summary_of_a_search_in_both_recording_modes(full):
    from audit.evidence import archive_output, record_full_evidence
    token = record_full_evidence.set(full)
    try:
        output = archive_output('/search', {'hits': [{'_source': {
            'id': 7, 'title': 'Private invented headline', 'news_text': 'Private invented text'}}]})
    finally:
        record_full_evidence.reset(token)
    assert output['summary']['answers'] == 1
    assert output['summary']['ids'] == [7]
    assert 'rivate' not in str(output)


@pytest.mark.parametrize('status', [200, 404, None])
async def test_copy_last_check_status(status):
    copy = hit().model_copy(update={'status': status})
    ev = await step.run(ARTICLE, client=Archive([[copy], []], {2: WORDS}))
    assert ev.copies[0].online_at_last_check is (status == 200)


@pytest.mark.parametrize('header,seconds', [('2', 2), ('90', 60), (None, 60),
                                         ('Wed, 3 May', 60), ('0', 0)])
@pytest.mark.parametrize('last_status', [200, 429])
@pytest.mark.parametrize('method', ['search', 'saved', 'candidate'])
async def test_limit_waits_once(monkeypatch, header, seconds, last_status, method):
    waits, requests = [], []
    async def sleep(delay):
        waits.append(delay)
    monkeypatch.setattr('audit.clients.karakutu.asyncio.sleep', sleep)
    def reply(request):
        requests.append(request)
        status = 429 if len(requests) == 1 else last_status
        body = {'items': []} if method == 'search' else {'id': 1, 'url': ARTICLE.url}
        return httpx.Response(status, json=body,
                              headers={'Retry-After': header} if header else {})
    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    try:
        if method == 'search':
            value = await client.search_articles({}, evidence_only=True)
        elif method == 'saved':
            value = await client.get_article_by_url(ARTICLE.url, evidence_only=True)
        else:
            value = await client.get_article(1, evidence_only=True)
        assert waits == [seconds] and len(requests) == 2
        assert (value is None) is (last_status == 429)
    finally:
        await client.close()


def evidence(**changes):
    return step.ArchiveSearchEvidence(**{
        'available': True, 'saved_copy_read': True,
        'copies_search': 'done', 'reports_search': 'done', **changes})


NOTICE = step.Notice(where='text', check_date='2024-05-03', quote='Private invented notice')
QUOTED = step.Report(newspaper='Lantern', publish_date='2024-05-04')
COPY = step.Copy(newspaper='Harbour', shared_words=0.6, online_at_last_check=True)
NOTHING_FOUND = 'No sign of a block was found, which does not mean that the article was not blocked. '
NO_COPY = 'No copy at another outlet was found in the archive.'


@pytest.mark.parametrize('changes,line', [
    ({}, NOTHING_FOUND + NO_COPY),
    ({'notice': NOTICE, 'copies': [COPY]},
     'Clear sign of a block: a saved copy carries a block notice. The same story '
     "is likely at 1 other outlet, online at the archive's last check."),
    ({'notice': NOTICE, 'reports': [QUOTED],
      'copies': [COPY, step.Copy(newspaper='Beacon', shared_words=0.7)]},
     'Clear signs of a block: a saved copy carries a block notice, and a block '
     "report quotes the headline (Lantern, 4 May 2024). The same story is likely at "
     "2 other outlets, 1 of them online at the archive's last check."),
    ({'reports': [QUOTED], 'copies_search': 'failed'},
     "Clear sign of a block: a block report quotes the headline (Lantern, 4 May 2024). "
     'The search for copies at other outlets failed.'),
    ({'notice': NOTICE, 'reports_search': 'failed'},
     'Clear sign of a block: a saved copy carries a block notice; the '
     'search for block reports failed. ' + NO_COPY),
    ({'saved_copy_read': False, 'reports_unread': 1},
     'It is not known whether there are signs of a block: the saved copy '
     'and 1 report could not be read. ' + NO_COPY),
    ({'reports_search': 'not_possible', 'copies_search': 'not_possible'},
     'It is not known whether there are signs of a block: block reports could not be looked for. '
     'Copies at other outlets could not be looked for or compared.'),
    ({'reports_unread': 2},
     'It is not known whether there are signs of a block: 2 reports could not be read. '
     + NO_COPY),
    ({'copies_unread': 1},
     NOTHING_FOUND + 'Copies at other outlets could not all be compared, because 1 text could '
     'not be read.'),
])
def test_step_line_is_at_most_two_plain_sentences(changes, line):
    assert sentences.archive_search(evidence(**changes)) == line


async def test_a_found_notice_reaches_the_step_line_and_the_result_text():
    client = Archive([[], [], []])
    notice = 'Mahkeme kararıyla erişim engeli getirilmiştir.'

    async def by_url(url, **kwargs):
        return ArticleRecord(id=1, url=url, versions=[
            VersionEntry(description=notice, check_date=1714737600)])

    client.get_article_by_url = by_url
    ev = await step.run(ARTICLE, client=client)
    assert ev.notice.quote == notice and ev.clear_signs
    assert sentences.archive_search(ev).startswith('Clear sign of a block: a saved copy')
    assert step.findings(ev, ARTICLE) == (
        'Clear sign of a block: a saved copy of this article carries a block notice (saved '
        f'3 May 2024): {ARTICLE.url}. This sign does not change the result; a person decides.')


@pytest.mark.parametrize('share,words,copies', [(0.55, 20, 1), (0.54, 20, 0), (0.55, 19, 0)])
async def test_copy_threshold_boundary(monkeypatch, share, words, copies):
    monkeypatch.setattr(step, 'distinctive_words', lambda text: frozenset(range(words)))
    monkeypatch.setattr(step, 'word_overlap', lambda own, text: (share, words))
    ev = await step.run(ARTICLE, client=Archive([[hit()], [], []], {2: WORDS}))
    assert len(ev.copies) == copies


async def test_another_articles_record_is_an_unread_text():
    class Swapped(Archive):
        async def get_article(self, id, **kwargs):
            return ArticleRecord(id=99, url=ARTICLE.url, versions=[
                VersionEntry(description='Mahkeme kararıyla erişim engeli getirilmiştir.')])
    ev = await step.run(ARTICLE, client=Swapped([[], [], [hit()]]))
    assert not ev.notice and not ev.saved_copy_read and ev.reports_unread == 1


@pytest.mark.parametrize('record', [
    dict(id=1, url=ARTICLE.url), dict(id=1, url=ARTICLE.url, news_text='<p>&nbsp;</p>'),
    dict(id=1, url='https://original.example.invalid/another-story',
         description='Mahkeme kararıyla erişim engeli getirildi.')])
async def test_saved_copy_without_text_or_of_another_article_was_not_checked(record):
    client = Archive([[], [], []])
    client.get_article_by_url = lambda url, **kwargs: answer(ArticleRecord(**record))
    ev = await step.run(ARTICLE, client=client)
    assert not ev.notice and 'the saved copy could not be read' in sentences.archive_search(ev)


@pytest.mark.parametrize('text', ['   ', '&nbsp;', '...', '\u200b'])
async def test_candidate_without_words_is_an_unread_text(text):
    ev = await step.run(ARTICLE, client=Archive([[hit()], [], []], {2: text}))
    assert ev.copies_unread == 1


async def test_unknown_outlet_names_are_not_the_same_outlet():
    client = Archive([[hit(outlet='')], []], {2: WORDS})
    client.get_article_by_url = lambda url, **kwargs: answer(
        ArticleRecord(id=1, url=url, news_text=WORDS))
    assert len((await step.run(ARTICLE, client=client)).copies) == 1


async def test_notice_in_the_latest_text_alone_is_found():
    client = Archive([[], [], []])
    client.get_article_by_url = lambda url, **kwargs: answer(ArticleRecord(
        id=1, url=url, news_text='Mahkeme kararıyla erişim engeli getirilmiştir.'))
    assert (await step.run(ARTICLE, client=client)).notice


async def answer(value):
    return value


@pytest.mark.parametrize('link', [
    'https://other.example.invalid/story Private invented headline',
    'https://[broken/story', 'ftp://other.example.invalid/story', ''])
def test_search_answers_need_a_plain_web_address(link):
    good = {'id': 2, 'link': 'https://other.example.invalid/story'}
    rows = found_articles({'hits': [{'_source': good}, {'_source': {'id': 3, 'link': link}}]})
    assert [row.id for row in rows] == [2]


async def test_refused_evidence_read_never_renews_the_shared_sign_in():
    calls = []

    class Auth:
        async def get_token(self, **kwargs):
            calls.append(kwargs)
            return 'fabricated-token'

    client = KarakutuClient('https://archive.example.invalid')
    await client.http.aclose()
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    client.auth = Auth()
    try:
        assert await client.search_articles({}, evidence_only=True) is None
        assert calls == [{}]
        assert await client.get_article(1) is None
        assert calls[-1]['force'] is True
    finally:
        await client.close()


@pytest.mark.parametrize('broken', ['archive_search', 'findings', 'model_dump'])
async def test_a_crash_while_writing_the_step_never_stops_the_audit(monkeypatch, broken):
    from audit.domain import AuditRequest
    from audit.engine import AuditEngine

    def crash(*args, **kwargs):
        raise RuntimeError('Private article data')

    owner = {'archive_search': sentences, 'findings': step,
             'model_dump': step.ArchiveSearchEvidence}[broken]
    monkeypatch.setattr(owner, broken, crash)
    engine = AuditEngine({'model_enabled': True})
    try:
        state = {'request': AuditRequest(removed_article=ARTICLE), 'agents': None}
        result, updates = await engine._execute('archive_search', state)
    finally:
        await engine.close()
    assert result.explanation == 'The archive search failed.' and updates == {'archive_note': ''}


def test_two_copies_at_one_unnamed_outlet_are_one_outlet():
    copies = [step.Copy(url=f'https://{host}copy.example.invalid/story', shared_words=0.7)
              for host in ('', 'www.')]
    assert 'at 1 other outlet.' in sentences.archive_search(evidence(copies=copies))


def test_every_step_line_fits_the_record():
    from itertools import product
    from audit.record import _cap

    report = step.Report(newspaper='Örnek İlçe Haberleri Gazetesi ' * 5, publish_date='2024-09-24')
    other = step.Copy(newspaper='Beacon', shared_words=0.7)
    for saved, notice, reports, report_search, unread, copies, copy_search, copies_unread in product(
            [True, False], [None, NOTICE], [[], [report], [report] * 5], ['done', 'failed'], [0, 5],
            [[], [COPY], [COPY, other]], ['done', 'failed'], [0, 6]):
        line = sentences.archive_search(evidence(
            notice=notice, reports=reports, reports_search=report_search, reports_unread=unread,
            copies=copies, copies_search=copy_search, copies_unread=copies_unread,
            saved_copy_read=saved))
        if (report_search == 'failed' and (reports or unread)) or (notice and not saved):
            continue  # these cannot happen together
        assert _cap(line, 300) == line, line



async def test_same_unread_text_counts_once_in_each_part():
    ev = await step.run(ARTICLE, client=Archive([[hit()], [hit()], [hit()]]))
    assert ev.copies_unread == ev.reports_unread == 1


@pytest.mark.parametrize('details,sentences_shown', [
    ({}, []),
    ({'copies': [{'url': 'https://copy.example.invalid/1'}]}, []),
    ({'notice': {'quote': 'Private invented notice'}},
     ['Clear sign of a block: a saved copy carries a block notice.']),
    ({'reports': [{'title': 'Private invented headline'}]},
     ['Clear sign of a block: a block report quotes the headline.']),
    ({'notice': {'quote': 'Private invented notice'}, 'reports': [{}, {}]},
     ['Clear signs of a block: a saved copy carries a block notice, '
      'and a block report quotes the headline.']),
])
def test_a_clear_sign_is_one_line_at_the_top_of_the_result(details, sentences_shown):
    from audit.provenance import STEPS
    from audit.run_summary import summarize_run
    run = {'status': 'succeeded', 'verdict': 'INCONCLUSIVE', 'steps': [
        {'name': 'archive_search', 'status': 'completed', 'output': {'details': details}}]}
    assert summarize_run(run, STEPS)['sentences'] == sentences_shown


@pytest.mark.parametrize('status', ['succeeded', 'cancelled'])
def test_the_clear_sign_comes_before_the_flags_and_not_on_a_stopped_run(status):
    from audit.provenance import STEPS
    from audit.run_summary import summarize_run
    shown = summarize_run({'status': status, 'verdict': 'INCONCLUSIVE',
                           'output': {'flags': ['SOURCE_DEAD']}, 'steps': [
        {'name': 'archive_search', 'status': 'completed',
         'output': {'details': {'notice': {'quote': 'Private invented notice'}}}}]}, STEPS)['sentences']
    assert [s.split(':')[0] for s in shown] == ([] if status == 'cancelled' else [
        'Clear sign of a block', 'The source the article cites no longer answers.'])


def test_the_run_and_the_article_both_show_the_line_for_a_clear_sign(tmp_path):
    from audit.api import create_app
    from audit.config import Settings
    from audit.demo_engine import DemoEngine
    from fastapi.testclient import TestClient
    line = ('Clear signs of a block: a saved copy carries a block notice, '
            'and a block report quotes the headline.')
    with TestClient(create_app(Settings(mode='test', data_dir=tmp_path),
                               DemoEngine(step_delay=0))) as client:
        shown = {True: 0, False: 0}
        for listed in client.get('/api/runs', params={'limit': 100}).json()['items']:
            run = client.get(f"/api/runs/{listed['id']}/details").json()
            found = next((s['output']['details'] or {} for s in run['steps']
                          if s['name'] == 'archive_search'), {})
            signs = bool(found.get('notice') or found.get('reports'))
            shown[signs] += 1
            if signs:
                published = run['input']['removed_article']['published_at'][:10]
                assert {found['notice']['check_date'], *(
                    d['publish_date'] for d in [*found['reports'], *found['copies']])} == {published}
            assert (line in run['summary']['sentences']) == signs
            if run['article_ref']:
                history = client.get(f"/api/articles/{run['article_ref']}").json()['runs']
                story = next(r for r in history if r['id'] == run['id'])
                assert story['summary']['sentences'] == run['summary']['sentences']
        assert shown[True] and shown[False]


@pytest.mark.parametrize('availability,online', [
    (None, True), ('available', True), ('removed', False),
])
async def test_copy_online_requires_available_state(availability, online):
    copy = hit().model_copy(update={'status': 200, 'availability': availability})
    ev = await step.run(ARTICLE, client=Archive([[copy], []], {copy.id: WORDS}))
    assert len(ev.copies) == 1
    assert ev.copies[0].online_at_last_check is online
