"""Related removals: did OTHER articles on the same subject vanish from the archive
within ±WINDOW_DAYS of this one?

Why (operator's rule): an article can be individually out of scope — a sports note, a routine
business item — and still be part of a pattern. When several articles about one financial story
disappear from several publishers within two weeks, and one of them has already been
human-decided *censored*, the pattern is a reason to keep the audit in scope and to tell the
reviewer, even when the topic alone would not qualify. A deterministic-only matcher fires far
too often (single generic words link unrelated stories); the prefilter plus model confirmation
below keeps the flag to real clusters.

How (deterministic first, one bounded model judgement last, everything grounded in code):
  1. KEY TERMS from the title + head of the text — multi-word proper names, 3–6-letter acronyms,
     capitalised words that recur, content stems ≥ 3 chars — Turkish-folded (ı→i, ş→s …) so URL
     slugs match too. Generic tokens (cities, ministries, weekdays, section names) never count.
  2. CANDIDATES = every audit the archive created in [anchor − 14 d, anchor + 14 d]
     (`KarakutuClient.audits_created_between`, all statuses), minus this article's own URL
     variants and same-title duplicates at the same newspaper. The same title at another
     newspaper is another removal. The anchor is the article's own DETECTION moment (first
     dead check after it was last online) when the archive knows it, else now. Failed
     anchor reads and incomplete listings leave the check incomplete.
  3. PREFILTER: a candidate's title + slug must share a multi-word name or an acronym, or a single
     entity PLUS a content stem, or ≥ 3 stems, or two RARE stems. A term that hits more than
     GENERIC_MAX candidates is dropped as generic for this window — which also defuses a
     publisher-wide pruning wave. Dropped strong names, or any dropped terms when nothing
     remains to show, leave the check incomplete. So does a human-censored
     decision that a duplicate entry hides, when that entry, its title or its address is listed
     or the hidden entry shares two key terms or one name (see `misses_censored`), and a
     censored removal that changed while the list was being read.
  4. MODEL CONFIRMATION: the local model sees the article (title, gist, text head, publish date)
     and up to MAX_TO_MODEL numbered prefiltered headlines. When more match, human-censored
     candidates take priority, then the oldest; the chosen list stays oldest first. A cut
     leaves the check incomplete. Headlines carry THEIR publish dates; answers are numbers or
     NONE — a PLAIN-TEXT answer, not a tool call (gemma-4-12b returns empty tool arguments for
     this list-selection question; the plain answer is exact).
     Only numbers that exist in the list shown are accepted; an exact NONE confirms none.
     Unusable or token-limited answers leave the check incomplete. A token-limited plain
     list can still raise a flag; its last number is dropped when it may be the start of a
     longer number in the list.
  5. FLAG when ≥ MIN_MEMBERS confirmed members come from ≥ MIN_PUBLISHERS publishers, or when any
     confirmed member is already human-decided censored. Arrived evidence can still flag
     despite gaps; a negative answer cannot close on incomplete evidence.

Read and model failures are caught. Archive, prefilter and candidate-limit gaps set
`available=False` unless arrived evidence raises a flag; unusable or token-limited replies
set `model_failed=True`.
The pipeline turns `flag` into `AuditFlag.RELATED_REMOVALS` and keeps out-of-scope
articles in the audit when flagged or when this check is incomplete.
"""
import html
import re
import time
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field
from audit.model import Agent
from audit.model import Model

from audit.domain import Article
from audit.clients.karakutu import (
    KarakutuClient, get_client as get_karakutu_client, own_read_outcome,
)
from audit.clients.models import ArticleRecord
from audit.search.fetch import normalize_url, prose_of, same_article_variant
from audit.search.urls import host_of, same_publisher
from audit.workflow.prompts import RELATED_REMOVALS_PROMPT


WINDOW_DAYS = 14
ARCHIVE_OFF = "archive client disabled (no wallet keyfile)"
MIN_MEMBERS = 3          # confirmed same-subject removals needed for the flag …
MIN_PUBLISHERS = 2       # … from at least this many distinct publishers
GENERIC_MAX = 6          # a term matching more candidates than this is generic in this window
RARE_MAX = 3             # a stem matching at most this many candidates is "rare"
MAX_TO_MODEL = 15        # headlines shown to the model at most
TEXT_HEAD_CHARS = 900    # of the article's prose used for key terms
MODEL_TEXT_CHARS = 500   # of the article's prose shown to the model
RELATED_MAX_TOKENS = 40

_FOLD = str.maketrans("ıİşŞğĞüÜöÖçÇâÂîÎûÛ", "iisSgGuUoOcCaAiIuU")
STOP = set("""bir bu şu ve ile için gibi daha çok en de da ki mi mı mu mü ne neden nasıl olan olarak oldu olduğu
oldugu sonra önce once kadar göre gore ise ama ancak fakat veya ya hem her hiç hic tüm tum bazı bazi diğer diger yeni
son ilk büyük buyuk küçük kucuk yıl yil yıllık yillik ay gün gun hafta bugün bugun dün dun yarın yarin saat dakika
milyon milyar bin yüzde yuzde lira dolar euro açıkladı acikladi açıklama aciklama dedi söyledi soyledi belirtti
ifade etti oldu olacak edildi edilen yapılan yapilan yaptı yapti geldi gelen verdi veren aldı aldi alan çıktı cikti
ortaya haber haberi haberleri gündem gundem türkiye turkiye türkiyede turkiyede istanbul ankara izmir dünya dunya
başkanı baskani başkan baskan hakkında hakkinda ilgili üzerine uzerine arasında arasinda nedeniyle karşı karsi
tarafından tarafindan ardından ardindan sonrası sonrasi öncesi oncesi içinde icinde dışında disinda spor futbol
maç mac maçı maci takım takim""".split())
GENERIC_ENTITIES = {
    "turkiye", "istanbul", "ankara", "izmir", "abd", "avrupa", "cumhurbaskani", "erdogan", "akp", "chp", "mhp",
    "meclis", "bakan", "bakanligi", "bakani", "valilik", "belediye", "belediyesi", "universitesi", "son", "dakika",
    "tl", "usd", "euro", "pazar", "pazartesi", "sali", "carsamba", "persembe", "cuma", "cumartesi",
    "ocak", "subat", "mart", "nisan", "mayis", "haziran", "temmuz", "agustos", "eylul", "ekim", "kasim", "aralik",
    "gazete", "gazetesi", "haberleri", "haber", "cumhuriyet", "bassavciligi", "savciligi", "mudurlugu", "baskanligi",
    "baskani", "yardimcisi", "milletvekili", "emniyet", "meydani", "limani", "sube", "genel", "kurulu", "idaresi",
    "resmi", "mahkemesi", "mahkeme", "hastanesi", "kaymakamligi", "il", "ilce", "kadin", "erkek", "cocuk", "polis",
    "video", "canli", "spor", "ekonomi", "dunya", "gundem", "yasam", "saglik", "magazin", "makro", "kultur", "sanat",
}
GENERIC_BIGRAM_PARTS = {"haberleri", "gazete", "gazetesi", "resmi", "spor", "ekonomi", "makro", "son", "dakika",
                        "genel", "kurulu"}
# Company and legal-form words (folded). A capitalised pair with one of these names a company
# form ("Anonim Şirketi", "Yatırım Holding"), which many unrelated companies share, so it is
# never a strong term; the distinctive part can still count as a recurring single word.
# Stems cover Turkish inflection ("Holdingleri", "Şirketlerin"); short forms match exactly.
LEGAL_FORM_STEMS = ("anonim", "sirket", "limited", "holding", "sanayi", "ticaret", "insaat",
                    "yatirim", "grub", "grup", "group", "kooperatif", "corporat", "compan")
LEGAL_FORM_EXACT = {"ltd", "sti", "as", "tic", "san", "inc", "corp", "gmbh", "llc", "plc"}


def is_legal_form(word: str) -> bool:
    """Whether a folded word is a company or legal-form word, inflected or not."""
    return word in LEGAL_FORM_EXACT or word.startswith(LEGAL_FORM_STEMS)

# All-caps labels that mark a header or a page section, not a named body.
HEADER_LABELS = {"flas", "ozel", "video", "guncel", "guncelleme", "foto", "galeri", "canli",
                 "yorum", "analiz", "roportaj", "manset", "duyuru", "reklam", "ilan"}


class RelatedRemoval(BaseModel):
    """One other removal in the window that shares this article's subject."""
    audit_id: int
    title: str = ""
    url: str = ""
    newspaper: str = ""
    created_at: Optional[int] = None
    publish_date: Optional[str] = None
    status: Optional[int] = None
    decision: Optional[str] = None
    shared_terms: List[str] = Field(default_factory=list)


class RelatedRemovalsEvidence(BaseModel):
    available: bool = False
    reason: str = ""
    listing_reason: Optional[str] = None
    anchor_ts: Optional[int] = None
    anchor_source: str = ""                  # first_dead_check | now
    # The publish date the model prompt carried. Recording only: excluded from dumps, so
    # stage details and the audit response stay as they were.
    prompt_publish_date: str = Field(default="", exclude=True)
    # Part of the archive could not be compared; `reason` says which. Excluded like the date.
    incomplete: bool = Field(default=False, exclude=True)
    window_days: int = WINDOW_DAYS
    window_size: int = 0                     # candidate audits in the window (after self-exclusion)
    entities: List[str] = Field(default_factory=list)
    generic_dropped: List[str] = Field(default_factory=list)
    matched: int = 0                        # picked candidates before the model limit
    prefiltered: List[RelatedRemoval] = Field(default_factory=list)
    members: List[RelatedRemoval] = Field(default_factory=list)   # model-confirmed
    publishers: Dict[str, int] = Field(default_factory=dict)
    human_censored: List[int] = Field(default_factory=list)       # member audit ids a human decided censored
    model_confirmed: bool = False
    model_failed: bool = False
    flag: bool = False
    kept_in_scope: bool = False              # set by the pipeline: relevance said out of scope, the flag kept it
    # Set by the pipeline: relevance said out of scope, but this check could not run.
    kept_unchecked: bool = False


# --- key terms ------------------------------------------------------------------------------

def fold(s: str) -> str:
    return (s or "").translate(_FOLD).lower()


def _tokens(s: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", fold(s))


def key_terms(title: str, text: str) -> Tuple[Dict[str, str], Set[str], Dict[str, str]]:
    """(entities folded→surface, content stems, entity kinds) from the title and the text head."""
    head = re.sub(r"\s+", " ", html.unescape(text or ""))[:TEXT_HEAD_CHARS]
    ents: Dict[str, str] = {}
    kinds: Dict[str, str] = {}
    stems: Counter = Counter()
    single_counts: Counter = Counter()
    single_surface: Dict[str, str] = {}
    for chunk in (title or "", head):
        for sent in re.split(r"(?<=[.!?:;])\s+|\n", chunk):
            toks = sent.split()
            for i, w in enumerate(toks):
                w_clean = w.strip("“”\"'’‘(),.:;!?")
                base = re.sub(r"[’'‘].*$", "", w_clean)                 # strip the Turkish apostrophe suffix
                is_acr = len(w_clean) >= 2 and w_clean.isupper() and w_clean.isalpha()
                # An acronym stands alone; a run of capitals is a header or shouting ("SON
                # DAKİKA", "ÖZEL HABER"), and a header label is never a named body.
                # Neighbours are judged without their suffix ("KZB'DE KRİZ" is a shouted run).
                shouted = any(
                    len(n) >= 2 and n.isupper() and n.isalpha()
                    for n in (re.sub(r"[’'‘].*$", "", toks[j].strip("“”\"'’‘(),.:;!?"))
                              for j in (i - 1, i + 1) if 0 <= j < len(toks)))
                if is_acr and (shouted or fold(base) in HEADER_LABELS):
                    is_acr = False
                is_cap = w_clean[:1].isupper() and not w_clean.isupper() and len(w_clean) >= 3
                if is_acr or (is_cap and i > 0):
                    f = fold(base)
                    if f and f not in GENERIC_ENTITIES and f not in STOP and len(f) >= 3:
                        if is_acr and 3 <= len(f) <= 6:
                            ents.setdefault(f, base)
                            kinds[f] = "acronym"
                        elif is_cap:
                            single_counts[f] += 1
                            single_surface.setdefault(f, base)
                    nxt = toks[i + 1].strip("“”\"'’‘(),.:;!?") if i + 1 < len(toks) else ""
                    nxt_base = re.sub(r"[’'‘].*$", "", nxt)
                    if is_cap and nxt_base[:1].isupper() and not nxt_base.isupper() and len(nxt_base) >= 3:
                        a, b = fold(base), fold(nxt_base)
                        if (a not in GENERIC_BIGRAM_PARTS and b not in GENERIC_BIGRAM_PARTS
                                and not is_legal_form(a) and not is_legal_form(b)
                                and not (a in GENERIC_ENTITIES and b in GENERIC_ENTITIES)):
                            ents.setdefault(a + " " + b, f"{base} {nxt_base}")
                            kinds[a + " " + b] = "bigram"
        for t in _tokens(chunk):
            # 3-letter words matter in Turkish finance/politics ("fon", "kur"); the rarity filter and
            # the bounded-suffix match keep them from becoming wildcards
            if len(t) >= 3 and t not in STOP and not t.isdigit():
                stems[t[:6] if len(t) > 6 else t] += 1
    for f, n in single_counts.items():                       # a lone capitalised word counts only when it recurs
        if n >= 2:
            ents.setdefault(f, single_surface[f])
            kinds.setdefault(f, "single")
    return ents, set(stems), kinds


def candidate_text(row: dict) -> str:
    slug = re.sub(r"^https?://[^/]+/", " ", row.get("url") or "").replace("-", " ").replace("/", " ")
    return fold((row.get("title") or "") + " " + slug)


def term_matches(term: str, ctext: str) -> bool:
    toks = set(re.findall(r"[a-z0-9]+", ctext))
    if " " in term:
        # Whole words from a word start, so "ali veli" never matches inside "kali velimi"; the
        # last word may carry a short suffix, as Turkish names do ("Ali Velinin" in a slug).
        words = term.split()
        pattern = (r"(?<![a-z0-9])" + r"\s+".join(re.escape(w) for w in words)
                   + r"[a-z0-9]{0,5}(?![a-z0-9])")
        return re.search(pattern, ctext) is not None
    if term in toks:
        return True
    if len(term) >= 4:
        return any(w.startswith(term) for w in toks)
    return any(w.startswith(term) and len(w) <= len(term) + 5 for w in toks)   # short stems: bounded suffix


# --- prefilter ------------------------------------------------------------------------------

def window_candidates(removed: Article, rows: List[dict], anchor_ts: int, *, window_days: int = WINDOW_DAYS,
                      set_aside: Optional[List[Tuple[dict, dict]]] = None) -> List[dict]:
    """Rows created within ±window_days of the anchor, minus this article's own URL variants and
    same-title duplicates, de-duplicated by article id / URL / title (oldest first). Titles are
    compared within one newspaper (the URL's host) only. Censored rows dropped as duplicates are
    added to ``set_aside`` as (kept row, dropped row)."""
    lo, hi = anchor_ts - window_days * 86400, anchor_ts + window_days * 86400
    own_title = fold(removed.title).strip()
    out: List[dict] = []
    seen: Dict[object, dict] = {}
    for c in sorted(rows, key=lambda c: c.get("created_at") or 0):
        if not (lo <= (c.get("created_at") or 0) <= hi):
            continue
        url = c.get("url") or ""
        if not url or normalize_url(url) == normalize_url(removed.url) or same_article_variant(removed.url, url):
            continue
        title = fold(c.get("title") or "").strip()
        if title and title == own_title and same_publisher(removed.url, url):
            continue
        title_key = (host_of(url), title) if title else None
        key = c.get("article_id") or normalize_url(url)
        kept = seen.get(key) or seen.get(title_key)
        if kept is not None:
            if set_aside is not None and c.get("decision") == "censored":
                set_aside.append((kept, c))
            continue
        seen[key] = c
        if title_key:
            seen[title_key] = c
        out.append(c)
    return out


def misses_censored(cands: List[dict], set_aside: List[Tuple[dict, dict]],
                    shown: List[RelatedRemoval], terms: List[str], strong: Set[str]) -> bool:
    """Whether a person's censored decision was not used although it may belong to the subject.

    That is so when a censored duplicate was dropped behind a listed entry, when an unlisted
    censored entry has a listed address or title, or when a dropped one shares two key terms or
    one name or acronym with the article. Every entry is judged on its own, common terms
    included, so every entry the prefilter could pick counts. ``terms`` holds names and words;
    a short name is in it twice, because the prefilter also counts it as both.
    """
    listed_keys = {(m.url, m.title, m.created_at) for m in shown}

    def is_listed(row):
        return (row.get("url") or "", row.get("title") or "",
                row.get("created_at")) in listed_keys

    def shares_terms(row):
        text = candidate_text(row)
        shared = [term for term in terms if term_matches(term, text)]
        return len(shared) >= 2 or not strong.isdisjoint(shared)

    dropped = [c for _, c in set_aside]
    unlisted = dropped + [c for c in cands
                          if c.get("decision") == "censored" and not is_listed(c)]
    urls = {normalize_url(m.url) for m in shown}
    titles = {fold(m.title).strip() for m in shown} - {""}
    return (any(is_listed(kept) for kept, _ in set_aside)
            or any(normalize_url(c["url"]) in urls or fold(c.get("title") or "").strip() in titles
                   for c in unlisted)
            or any(shares_terms(c) for c in dropped))


def prefilter(removed: Article, cands: List[dict], *, text: Optional[str] = None
              ) -> Tuple[List[RelatedRemoval], Dict[str, str], List[str]]:
    """(prefiltered candidates with their shared terms, entities, generic terms dropped)."""
    prose = text if text is not None else (prose_of(removed.content or "") or removed.content or "")
    ents, stems, kinds = key_terms(removed.title, prose)
    ctexts = {c["audit_id"]: candidate_text(c) for c in cands}

    def hits(term):
        return [c for c in cands if term_matches(term, ctexts[c["audit_id"]])]

    ent_hits = {e: hits(e) for e in ents}
    stem_hits = {s: hits(s) for s in stems}
    generic = {t for t, h in {**ent_hits, **stem_hits}.items() if len(h) > GENERIC_MAX}
    picked: List[RelatedRemoval] = []
    for c in cands:
        ct = ctexts[c["audit_id"]]
        shared_e = [ents[e] for e in ents if e not in generic and term_matches(e, ct)]
        strong = [e for e in ents if e not in generic and kinds.get(e) in ("bigram", "acronym") and term_matches(e, ct)]
        shared_s = [s for s in stems if s not in generic and term_matches(s, ct)]
        rare_pair = sum(1 for s in shared_s if len(stem_hits[s]) <= RARE_MAX) >= 2
        if strong or (shared_e and shared_s) or len(shared_s) >= 3 or rare_pair:
            picked.append(RelatedRemoval(
                audit_id=int(c["audit_id"]), title=c.get("title") or "", url=c.get("url") or "",
                newspaper=c.get("newspaper") or "", created_at=c.get("created_at"),
                publish_date=c.get("publish_date"), status=c.get("status"), decision=c.get("decision"),
                shared_terms=(shared_e or shared_s)[:6]))
    return picked, ents, sorted(generic)


# --- model confirmation ------------------------------------------------------------------

def build_agent(model: Model, system_prompt: str = RELATED_REMOVALS_PROMPT) -> Agent[None, str]:
    """A plain-TEXT agent (result_type=str): the model answers with numbers or NONE; parsing and
    grounding happen in code. Not a tool call — see the module docstring."""
    return Agent(model, result_type=str, system_prompt=system_prompt)


def build_prompt(removed: Article, members: List[RelatedRemoval], *, gist: str = "",
                 publish_date: Optional[str] = None, text: Optional[str] = None) -> str:
    prose = text if text is not None else (prose_of(removed.content or "") or removed.content or "")
    head = re.sub(r"\s+", " ", html.unescape(prose))[:MODEL_TEXT_CHARS]
    listing = "\n".join(f"{i}. [{m.newspaper}, published {(m.publish_date or '?')[:10]}] {m.title[:120]}"
                        for i, m in enumerate(members, 1))
    pub = publish_date or (removed.published_at.date().isoformat() if removed.published_at else "?")
    return (f"ARTICLE title: {removed.title}\nARTICLE published: {str(pub)[:10]}\n"
            f"ARTICLE summary: {gist or ''}\nARTICLE text (start): {head}\n\n"
            f"OTHER REMOVED HEADLINES:\n{listing}\n\n"
            f"Which numbers are about the same subject or event as the article?")


def parse_selection(answer: str, n: int) -> Optional[Set[int]]:
    """Numbers from 1 to n, or the exact word NONE as an empty set; None means unusable."""
    text = (answer or "").strip()
    numbers = {int(x) for x in re.findall(r"\d+", text) if 1 <= int(x) <= n}
    if numbers:
        return numbers
    return set() if text == "NONE" else None


def parse_cut_off_selection(answer: str, n: int) -> Optional[Set[int]]:
    """The complete numbers of a plain list that hit the token limit; prose gives None.

    Fifteen headlines can need more than RELATED_MAX_TOKENS, so the largest pattern is the
    one most likely to be cut off. A number at the very end is dropped when a longer number
    in the list starts with it: "1" may be the start of "12".
    """
    if not re.fullmatch(r"[0-9,\s]+", answer):
        return None
    last = re.search(r"\d+\Z", answer)
    if last and any(str(i).startswith(last[0]) and str(i) != last[0] for i in range(1, n + 1)):
        answer = answer[:last.start()]
    return parse_selection(answer, n)


def decide_flag(members: List[RelatedRemoval]) -> Tuple[bool, Dict[str, int], List[int]]:
    pubs = Counter(m.newspaper for m in members)
    censored = [m.audit_id for m in members if m.decision == "censored"]
    flag = (len(members) >= MIN_MEMBERS and len(pubs) >= MIN_PUBLISHERS) or bool(censored)
    return flag, dict(pubs), censored


def describe(ev: RelatedRemovalsEvidence) -> str:
    """One paragraph for `findings` / the comment. Always says it is a pointer, not a finding."""
    ignored = (f"; {len(ev.generic_dropped)} key term(s) ignored as too common"
               if ev.generic_dropped else "")
    if not ev.available:
        return f"Related removals: not checked ({ev.reason})."
    if not ev.flag:
        n = len(ev.members)
        return (f"Related removals: no pattern — {n} other removal(s) in the archive within ±{ev.window_days} days "
                f"were confirmed to be about the same subject (needed ≥ {MIN_MEMBERS} from ≥ {MIN_PUBLISHERS} publishers"
                f"{', or one human-decided censored' if n else ''}){ignored}.")
    def when(m):
        return time.strftime("%d %b", time.gmtime(m.created_at)) if m.created_at else "?"
    items = "; ".join(f"{when(m)} {m.newspaper}: {m.title[:90]}"
                      + (" [human decision: censored]" if m.decision == "censored" else "") for m in ev.members)
    return (f"RELATED REMOVALS (pattern flag): {len(ev.members)} other article(s) on the same subject disappeared "
            f"within ±{ev.window_days} days of this one, from {len(ev.publishers)} publisher(s): {items}{ignored}. "
            f"This is a pointer for the reviewer, not a finding — related removals can also be a publisher "
            f"pruning a section.")


async def run(removed: Article, agent: Optional[Agent], *, client: Optional[KarakutuClient] = None,
              gist: str = "", now: Optional[int] = None) -> RelatedRemovalsEvidence:
    """Anchor → window → prefilter → model confirmation → flag. Failed reads and model
    calls are recorded in the evidence, never raised."""
    ev = RelatedRemovalsEvidence()
    client = client or get_karakutu_client()
    if client is None or not client.enabled:
        ev.reason = ARCHIVE_OFF
        return ev
    now = int(now or time.time())
    gaps = []
    with own_read_outcome() as outcome:
        try:
            record = await client.get_article_by_url(removed.url)
        except Exception:  # noqa: BLE001
            record = None
    if record is None and outcome.get("status") not in (404, 410):
        gaps.append("this article's archive record could not be read")
    anchor = None
    if record is not None:
        try:
            anchor, complete = await client.first_dead_check(record.id)
        except Exception:  # noqa: BLE001
            complete = False
        if not complete:
            gaps.append("this article's archive checks could not be fully read")
    ev.anchor_ts, ev.anchor_source = (int(anchor), "first_dead_check") if anchor else (now, "now")
    lo, hi = ev.anchor_ts - WINDOW_DAYS * 86400, min(ev.anchor_ts + WINDOW_DAYS * 86400, now)
    try:
        rows = await client.audits_created_between(lo, hi)
        # Other audits share this client: read its reason before the next await.
        ev.listing_reason = getattr(client, "listing_reason", None)
    except Exception:  # noqa: BLE001
        rows = None
    if rows is None:
        ev.reason = "the archive's audit list could not be read"
        return ev
    if ev.listing_reason is not None:
        gaps.insert(0, "the archive's audit list was incomplete")
    ev = await _confirm(removed, agent, ev, rows, record, gist, gaps)
    if ev.generic_dropped:
        ev.reason += f"; {len(ev.generic_dropped)} key term(s) ignored as too common"
    if gaps:
        ev.incomplete = True
        gap = " and ".join(gaps)
        if ev.flag:
            ev.reason += f"; more related removals may be missing because {gap}"
        else:
            ev.available = False
            ev.reason = f"{gap}; {ev.reason}"
    return ev


async def _confirm(
    removed: Article, agent: Optional[Agent], ev: RelatedRemovalsEvidence,
    rows: List[dict], record: Optional[ArticleRecord], gist: str, gaps: List[str],
) -> RelatedRemovalsEvidence:
    """Evaluate arrived rows and record coverage gaps before model confirmation."""
    ev.available = True
    set_aside: List[Tuple[dict, dict]] = []
    cands = window_candidates(removed, rows, ev.anchor_ts, set_aside=set_aside)
    ev.window_size = len(cands)
    prose = prose_of(removed.content or "") or removed.content or ""
    picked, ents, generic = prefilter(removed, cands, text=prose)
    ev.matched = len(picked)
    if len(picked) > MAX_TO_MODEL:
        first = sorted(range(len(picked)), key=lambda i: picked[i].decision != "censored")
        picked = [picked[i] for i in sorted(first[:MAX_TO_MODEL])]
        gaps.append(f"only {MAX_TO_MODEL} of the {ev.matched} removals that share key terms "
                    "fit in the list for the model")
    if any(row.get("censored_later") for row in rows):
        gaps.append("a removal that a person decided censored changed while the archive's audit "
                    "list was being read")
    _, stems, kinds = key_terms(removed.title, prose)
    names = {term for term, kind in kinds.items() if kind in ("bigram", "acronym")}
    if misses_censored(cands, set_aside, picked, [*ents, *stems], names):
        gaps.append("a person's decision that a removal is censored was not used, because the "
                    "archive list holds another entry with the same article, title or address")
    ev.entities, ev.generic_dropped, ev.prefiltered = list(ents.values()), generic, picked
    strong = [term for term in generic if term in names]
    if strong or (generic and not picked):
        ordered = strong + [term for term in generic if term not in strong]
        left_out = ", ".join(ents.get(term, term) for term in ordered[:5])
        if len(ordered) > 5:
            left_out += f" and {len(ordered) - 5} more"
        gaps.append(f"key terms that match more than {GENERIC_MAX} removals each were left "
                    f"out ({left_out})")
    if not ev.prefiltered:
        terms = "the remaining key terms" if generic else "this article's key terms"
        ev.reason = (f"{len(cands)} other removal(s) in the archive within ±{WINDOW_DAYS} days; "
                     f"none shares enough of {terms}")
        return ev
    if agent is None:
        ev.model_failed = True
        ev.reason = f"{ev.matched} candidate(s) shared key terms but no model was available to confirm them"
        return ev
    publish_date = (record.publish_date if record is not None and record.publish_date else None)
    prompt = build_prompt(removed, ev.prefiltered, gist=gist, publish_date=publish_date, text=prose)
    ev.prompt_publish_date = str(publish_date or (
        removed.published_at.date().isoformat() if removed.published_at else "?"))[:10]
    try:
        # temperature 0: the same list must give the same answer run to run (at the default
        # temperature a member can drop in and out between otherwise identical calls)
        result = await agent.run(prompt, model_settings={"max_tokens": RELATED_MAX_TOKENS, "temperature": 0})
        cut_off = getattr(result, "finish_reason", None) == "length"
        parse = parse_cut_off_selection if cut_off else parse_selection
        picked_idx = parse(str(result.data), len(ev.prefiltered))
    except Exception as exc:  # noqa: BLE001
        ev.model_failed = True
        ev.reason = (f"{ev.matched} candidate(s) shared key terms but the model could not confirm them "
                     f"({type(exc).__name__}); nothing flagged")
        return ev
    members = [ev.prefiltered[i - 1] for i in sorted(picked_idx or ())]
    flag, publishers, censored = decide_flag(members)
    ev.model_failed = cut_off or picked_idx is None
    ev.model_confirmed = not ev.model_failed
    if ev.model_failed and not flag:
        ev.reason = ("the model's reply was cut off by the token limit" if cut_off
                     else "the model's reply was neither headline numbers nor NONE")
        return ev
    ev.members, ev.flag, ev.publishers, ev.human_censored = members, flag, publishers, censored
    ev.reason = (f"{len(cands)} removal(s) in the window; {ev.matched} shared key terms; the model confirmed "
                 f"{len(ev.members)} as the same subject from {len(ev.publishers)} publisher(s)"
                 + (f"; {len(ev.human_censored)} already human-decided censored" if ev.human_censored else "")
                 + (" → PATTERN FLAG" if ev.flag else " → no flag")
                 + ("; the model's reply was cut off by the token limit, so more may be missing" if cut_off else ""))
    return ev
