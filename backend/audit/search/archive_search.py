"""Pure archive queries and measured signs; none are verdict rules."""
import html
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from audit.search.fetch import _strip_all_tags

FOLD = str.maketrans(dict(zip(
    'ıİşŞğĞüÜöÖçÇâÂîÎûÛ', 'iissgguuooccaaiiuu',
)))
STOP = set(('bir bu ve ile icin gibi daha cok de da ki ne nasil olan olarak '
            'oldu sonra ise ama veya her yeni son ilk dedi iste mi mu haber haberi').split())
# A notice replaces the article, so it starts the text: the court, or "this article" and then
# the court. Between the court and the block only the decision and "this article" may stand.
# News about somebody else's block names it ("20 accounts", "23 articles") and is no notice.
THIS_ARTICLE = r'(bu )?(habere|haberimize|icerige|icerigimize)'
NOTICE = re.compile(
    rf'^(t c )?({THIS_ARTICLE} )?'
    r'(([^\W\d_]+ ){1,2}(\d+ (\w*inci |\w*uncu )?)?(sulh|asliye) ceza )?'
    r'(hakimli[gk]\w*|mahkeme\w*|erisim saglayicilari birligi\w*)'
    r'( (n?in|tarafindan|karar\w*|ile|ve|neden\w*|uyarinca|geregi\w*|tarih\w*|nolu|sayili|d|is|\d+))*'
    rf'((?<!\d) {THIS_ARTICLE})?'
    r' erisim engeli getiril(di|mis|mistir|mesine karar verildi)\b(?! (mi|degil\w*|de degil\w*)\b)'
    r'|^icerik kaldirma hakimlik mahkeme adi')


def plain(text):
    """Tags removed, entities decoded, spaces joined."""
    return ' '.join(html.unescape(_strip_all_tags(text or '')).split())


def fold(text):
    """Fold Turkish letters and Unicode consistently."""
    return unicodedata.normalize('NFKC', text).translate(FOLD).lower()


def normalize(text):
    """Extract folded words from plain text."""
    return ' '.join(re.findall(r'[^\W_]+', fold(plain(text))))


def names(newspaper, text, n=3):
    """Choose recurring names, excluding the publisher."""
    seen = Counter(m.group(1) for m in re.finditer(
        r'''(?<![.!?:”"'’] )(?<!^)\b([A-ZÇĞİÖŞÜ][\w]+(?: [A-ZÇĞİÖŞÜ][\w]+){0,2})''',
        plain(text)))
    own, out = fold(newspaper), []
    for name, _ in sorted(seen.items(), key=lambda x: (-x[1] * (1 + (' ' in x[0])), x[0])):
        key = fold(name)
        if ((own and (key in own or own in key)) or key in STOP
                or any(key in fold(other) or fold(other) in key for other in out)):
            continue
        out.append(name)
        if len(out) == n:
            break
    return out


def publication_day(value, today):
    """Accept a valid publication day no later than today."""
    try:
        day = date.fromisoformat(str(value)[:10])
        return day if day.year > 1 and day <= today else None
    except (TypeError, ValueError):
        return None


def base_body(published, language=None, *, today=None, reports=False):
    """Build a bounded date window for archive searches."""
    today = today or date.today()
    day = publication_day(published, today)
    if day is None:
        return None
    body = {'page_size': 20,
            'publish_date_start': (day if reports else day - timedelta(days=4)).isoformat(),
            'publish_date_end': (today if reports else day + timedelta(days=5)).isoformat()}
    if language:
        body['language_code'] = language
    return body


def same_story_by_first_sentence(text, published, language=None, *, today=None):
    """Build a copy search from the first substantial sentence."""
    body = base_body(published, language, today=today)
    for sentence in re.split(r'(?<=[.!?])\s+', plain(text)[:1500]):
        words = sentence.replace('"', ' ').split()
        if len(words) >= 9:
            return {**body, 'news_text': ' '.join(words[:30])} if body else None
    return None


def same_story_by_headline(title, published, language=None, *, today=None):
    """Build a fallback copy search from the headline."""
    body = base_body(published, language, today=today)
    return {**body, 'title': plain(title)} if body and plain(title) else None


def block_reports(title, text, newspaper, published, language=None, *, today=None):
    """Build a keyword search for reports of blocked coverage."""
    body = base_body(published, language, today=today, reports=True)
    words = [w for w in re.findall(r'[^\W_]+', plain(title))
             if len(w) >= 3 and fold(w) not in STOP][:12]
    unique = {}
    for word in words + names(newspaper, text):
        unique.setdefault(fold(word), word)
    keywords = list(unique.values())
    if not body or not keywords:
        return None
    groups = [
        ('text', keywords),
        ('title_search', 'erişim erişime erişimi erişimin'.split()),
        ('title_search', ('engel engeli engeline engelini engelli engellendi engellenen '
                          'engellenmesi engelleme engelledi engelleniyor engellenmiş').split()),
    ]
    return {**body, 'keyword_groups': [
        {'field': field, 'keywords': values, 'match': 'or'} for field, values in groups]}


def check_day(value):
    """Convert an archive check timestamp to a day."""
    try:
        return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def block_notice(versions):
    """Find a saved description or text that starts with a block notice."""
    # Only "was imposed": a block asked for, refused or lifted is no notice.
    for version in sorted(versions, key=lambda v: (v.check_date is None, v.check_date or 0)):
        for where, text in [('description', version.description), ('text', version.news_text)]:
            if NOTICE.search(normalize(text)):
                original = unicodedata.normalize('NFKC', plain(text))
                first_word = re.search(r'[^\W_]', original).start()
                return {'where': where, 'check_date': check_day(version.check_date),
                        'quote': original[first_word:][:300]}
    return None


def repeats_block_headline(headlines, title):
    """Whether a title is only a longer form of a headline that is itself about a block.

    That is the same news again. A title that adds a block of its own is a report.
    """
    words = ' ' + normalize(title) + ' '
    for headline in headlines:
        head = ' ' + normalize(headline) + ' '
        if (len(head.split()) >= 5 and head in words
                and ' erisim' in head and ' engel' in head):
            rest = words.replace(head, ' ', 1)
            if not any(word in rest for word in (' erisim', ' engel', ' yasak', ' sansur')):
                return True
    return False


def quotes_headline(headlines, report_parts):
    """Check for a whole headline within one report part."""
    reports = [' ' + normalize(part) + ' ' for part in report_parts]
    return any(len((head := normalize(title)).split()) >= 5
               and any(' ' + head + ' ' in part for part in reports) for title in headlines)
