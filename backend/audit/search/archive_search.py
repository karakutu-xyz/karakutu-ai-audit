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
NOTICE = re.compile(
    r'(hakimli[gk]\w*|mahkeme\w*|erisim saglayicilari birligi\w*)'
    r'.{0,80}erisim engeli getiril(di|mis(?! degil)|mistir|mesine karar verildi)\b'
    r'|icerik kaldirma hakimlik mahkeme adi')

# A notice replaces the article, so in a saved text it stands at the very start.
NOTICE_OPENING = 175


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
    """Find a block notice in saved descriptions or text openings."""
    # Only "was imposed": a block asked for, refused or lifted is no notice.
    # Keep the court or union: the bare phrase also hits somebody else's block.
    for version in sorted(versions, key=lambda v: (v.check_date is None, v.check_date or 0)):
        for where, text in [('description', version.description), ('text', version.news_text)]:
            normalized = normalize(text)
            hit = NOTICE.search(normalized)
            if hit and (where == 'description' or hit.end() <= NOTICE_OPENING):
                words_before = len(normalized[:hit.start()].split())
                return {'where': where, 'check_date': check_day(version.check_date),
                        'quote': notice_quote(text, words_before)}
    return None


def notice_quote(text, words_before):
    """The notice in its own wording, from up to six words before the match."""
    original = unicodedata.normalize('NFKC', plain(text))
    starts = [word.start() for word in re.finditer(r'[^\W_]+', original)]
    return original[starts[max(0, words_before - 6)]:][:300]


def quotes_headline(headlines, report_parts):
    """Check for a whole headline within one report part."""
    reports = [' ' + normalize(part) + ' ' for part in report_parts]
    return any(len((head := normalize(title)).split()) >= 5
               and any(' ' + head + ' ' in part for part in reports) for title in headlines)
