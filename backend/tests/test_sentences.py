"""The plain sentence each step writes. Invented evidence only."""
import re

import pytest

from audit.db import Store
from audit.demo import seed
from audit.domain import Classification, ConceptTag, StageName
from audit.search.base import SearchResult
from audit.search.fetch import DeadCandidate
from audit.search.rewrite import RewriteSignal
from audit.workflow import pipeline, related_removals, relevance, sentences, similarity
from audit.workflow.source import SourceEvidence
from audit.workflow.web_search import WebSearchEvidence

HIT = SearchResult(url="https://news.example/new", title="Invented copy", snippet="")
GONE = DeadCandidate(url="https://wire.example/old", title="Invented copy", snippet="",
                     status=404, reason="HTTP 404", source="web")
REWRITE = similarity.SimilarCandidate(
    url=HIT.url, status="live", same_publisher=True, old_in_new=0.08, new_in_old=0.1,
    title_overlap=0.8, title_overlap_reverse=0.8, word_overlap=0.5, own_words=40,
    date_gap_days=1, rewrite=True, fit="sibling")
NEWS = ConceptTag(notation="genre:Current", label="Current")
OPINION = ConceptTag(notation="genre:Opinion", label="Opinion")

# Technical words, internal names (snake_case, notations), shouted words, thresholds, addresses.
SHOUTED = re.compile(r"\b(?!AI\b)[A-Z]{2,}\b")
TECHNICAL = re.compile(
    r"\w_\w|P\(|medtop|genre:|https?:|→|≥|±|\(s\)"
    r"|\b(cutoff|floor|threshold|flag|republication|relocat\w+|candidates?|leads?|containment"
    r"|catalog|token|premise|probe|stage|pipeline|screen|original URL)\b", re.I)


def assert_plain(text):
    assert not SHOUTED.search(text) and not TECHNICAL.search(text), text
    assert text.endswith(".") and len(text) <= 300
    assert len(re.findall(r"\.(?= |$)", text)) <= 2, text


def topics(*labels, genre=NEWS, scope="local"):
    return Classification(genre=genre, geographic_scope=scope, subject_tags=[
        ConceptTag(notation=f"medtop:{i}", label=label) for i, label in enumerate(labels)])


def similar(*candidates, **values):
    return similarity.SimilarityEvidence(available=True, candidates=[
        similarity.SimilarCandidate(url=f"https://news.example/{i}", **c)
        for i, c in enumerate(candidates)], **values)


def judged(p=(0.99, 0.99, 0.01), **changes):
    answer = relevance.RelevanceAnswer(**{
        "subject": "Public spending on a reservoir.", "domestic_powerful_party": True,
        "exposure": "Missing invoices.", "exposes_powerful_party": True,
        "sensitive_subject": False, "is_relevant": True, **changes})
    return relevance.decide(answer, {**dict(zip(relevance.PROBABILITY_FIELDS, p)),
                                     "exposure_not_none": 0.001})


def removals(*newspapers, **values):
    members = [related_removals.RelatedRemoval(audit_id=i, newspaper=n)
               for i, n in enumerate(newspapers)]
    flag, publishers, _ = related_removals.decide_flag(members)
    return related_removals.RelatedRemovalsEvidence(**{
        "available": True, "members": members, "publishers": publishers, "flag": flag, **values})


def credited(status, **values):
    return SourceEvidence(**{
        "self_status": "dead_or_unreachable", "source_kind": "other_outlet",
        "source_name": "Meridian Wire", "source_status": status, **values})


def searched(**values):
    return WebSearchEvidence(**{"search_queries": 3, **values})


LOW = dict(domestic_powerful_party=False, exposure="none", exposes_powerful_party=False,
           is_relevant=False)
ORIGINAL = "The original page could not be read."
CASES = [
    (sentences.classification, topics("local government", "public finance"),
     "Local news about local government and public finance."),
    (sentences.classification, topics("a", "b", "c", genre=OPINION, scope="global_scope"),
     "International article (opinion) about a, b and c."),
    (sentences.classification, topics(scope=None), "News; the topic could not be determined."),

    (sentences.similarity, similar(relocated_to=HIT, relocation_old_in_new=1.0),
     "The same publisher has this article at another address. That page holds 100% of its text."),
    (sentences.similarity,
     similar(dict(status="live", same_publisher=True, old_in_new=0.12), dict(status="unreadable")),
     "No moved copy found. The closest page of the same publisher holds 12% of the text; "
     "1 similar page could not be read."),
    (sentences.similarity,
     similar(dict(status="live", same_publisher=True, old_in_new=0.6), rewrite=REWRITE),
     "No complete copy found. The closest page of the same publisher holds 60% of the text; "
     "one page of the same publisher may be a rewritten version."),
    (sentences.similarity,
     similar(dict(status="live", same_publisher=True, old_in_new=0.988, known_move=True),
             dict(status="unreadable")),
     "No complete copy found. The closest page of the same publisher, the new address that the "
     "archive recorded, holds 98% of the text; 1 similar page could not be read."),
    (sentences.similarity,
     similar(dict(status="live", same_publisher=True, old_in_new=0.12), move_unread=True),
     "The archive recorded a move to another address, but that address could not be read. "
     "The closest page of the same publisher holds 12% of the text."),
    (sentences.similarity,
     similar(relocated_to=HIT, relocation_old_in_new=1.0, move_unread=True),
     "The archive recorded a move to another address, but that address could not be read. "
     "The same publisher has this article at another address, which holds 100% of its text."),
    (sentences.similarity,
     similarity.SimilarityEvidence(reason=similarity.NOTHING_RETURNED, move_unread=True),
     "The archive recorded a move to another address, but that address could not be read. "
     "No similar pages could be obtained from the archive, so there was nothing to compare."),
    (sentences.similarity, similar(dict(status="live", same_publisher=True)),
     "No moved copy could be confirmed. The text of the publisher's similar page could not be "
     "compared."),
    (sentences.similarity, similar(dict(status="live")),
     "No moved copy found. No similar page that was read is from the same publisher."),
    (sentences.similarity, similar(dict(status="dead"), dict(status="unreadable")),
     "No other similar page could be read, so there was nothing to compare."),
    (sentences.similarity, similarity.SimilarityEvidence(reason=similarity.ARCHIVE_OFF),
     "Not checked for a moved copy: access to the archive is switched off."),
    (sentences.similarity, similarity.SimilarityEvidence(reason=similarity.NOTHING_RETURNED),
     "No similar pages could be obtained from the archive, so there was nothing to compare."),
    (sentences.similarity, similarity.SimilarityEvidence(reason="crashed"),
     "The check for a moved copy failed. The audit went on without it."),

    (sentences.relevance, judged(),
     "Of public interest: Public spending on a reservoir. The article reports: Missing invoices."),
    (sentences.relevance, judged((0.99, 0.01, 0.99), exposure="none",
                                 exposes_powerful_party=False, sensitive_subject=True),
     "Of public interest: Public spending on a reservoir."),
    (sentences.relevance, judged((0.01, 0.01, 0.01), **LOW),
     "Likely of low public interest: Public spending on a reservoir."),
    (sentences.relevance, judged(subject=" ", exposure=""), "Of public interest."),
    (sentences.relevance, judged((0.01, 0.01, 0.01), **LOW, subject=""),
     "Likely of low public interest."),
    (sentences.relevance, judged((0.4, 0.4, 0.4), **LOW),
     "It is not clear enough that the article is of low public interest, so the article stays "
     "in the audit."),
    (sentences.relevance, judged((0.01, 0.01, 0.01), **{**LOW, "exposure": "Praise."}),
     "It is not clear enough that the article is of low public interest, so the article stays "
     "in the audit."),
    (sentences.relevance, judged((0.01, 0.01, 0.01), **{**LOW, "is_relevant": True}),
     "The AI model's answers about public interest contradict each other, so the article stays "
     "in the audit."),
    (sentences.relevance, judged((None, None, None)),
     "It could not be measured how sure the AI model is about public interest, so the article "
     "stays in the audit."),
    (sentences.relevance, relevance.decide(None, {}),
     "The AI model gave no usable answer about public interest, so the article stays in the "
     "audit."),
    (sentences.relevance, relevance.decide(None, {}, prompt_codes=["invented"]),
     "Public interest was not judged, because the AI model's instructions are incomplete; the "
     "article stays in the audit."),

    (sentences.related_removals, removals("A", "B", "C"),
     "3 other articles on the same subject disappeared within two weeks of this one, from 3 "
     "publishers."),
    (sentences.related_removals, removals("A", human_censored=[0], flag=True, incomplete=True),
     "1 other article on the same subject disappeared within two weeks of this one, from 1 "
     "publisher; a person had already judged 1 of them censored. There may be more, because the "
     "check was incomplete."),
    (sentences.related_removals, removals("A"),
     "1 other article on the same subject disappeared within two weeks of this one, from 1 "
     "publisher. That is too few for a pattern."),
    (sentences.related_removals, removals("A", available=False, incomplete=True),
     "1 other article on the same subject disappeared within two weeks of this one, from 1 "
     "publisher. There may be more, because the check was incomplete."),
    (sentences.related_removals, removals(),
     "No other article on the same subject was found to have disappeared within two weeks of "
     "this one."),
    (sentences.related_removals, removals(anchor_source="now"),
     "No other article on the same subject was found to have disappeared within the last two "
     "weeks."),
    (sentences.related_removals, removals("A", "B", "C", anchor_source="now"),
     "3 other articles on the same subject disappeared within the last two weeks, from 3 "
     "publishers."),
    (sentences.related_removals, removals(available=False),
     "The check was incomplete, so it is not known whether other articles on the same subject "
     "disappeared."),
    (sentences.related_removals, removals(model_failed=True),
     "The AI model gave no usable answer, so it is not known whether other articles on the same "
     "subject disappeared."),
    (sentences.related_removals, removals(available=False, reason=related_removals.ARCHIVE_OFF),
     "Not checked for related removals: access to the archive is switched off."),

    (sentences.source, SourceEvidence(self_status="live_intact", self_containment=0.98,
                                      source_kind="self"),
     "The original page is still online with 98% of the article's text. The article credits no "
     "other outlet or agency."),
    (sentences.source, SourceEvidence(self_status="live_other"),
     "The original address still opens a page, but the article's text was not recognized there. "
     "The article does not make clear where the story comes from."),
    (sentences.source, SourceEvidence(self_status="dead_or_unreachable", model_failed=True),
     f"{ORIGINAL} The AI model gave no usable answer about where the story comes from."),
    (sentences.source, SourceEvidence(),
     "The original page and the source of the article could not be checked."),
    (sentences.source, credited("live"),
     f"{ORIGINAL} The article credits Meridian Wire, and the page it links to still tells the "
     "same story."),
    (sentences.source, credited("live_other"),
     f"{ORIGINAL} The article credits Meridian Wire, but the page it links to was not recognized "
     "as the same story."),
    (sentences.source, credited("dead", dead_source=GONE),
     f"{ORIGINAL} The article credits Meridian Wire, and the page it links to is gone."),
    (sentences.source, credited("unreadable", source_name="", source_host="wire.example"),
     f"{ORIGINAL} The article credits wire.example, but the page it links to could not be read."),
    (sentences.source, credited("leads_only", source_host="wire.example", extra_hits=[HIT]),
     f"{ORIGINAL} The article credits Meridian Wire without a link; a search of that website "
     "found 1 page to check."),
    *[(sentences.source, credited("not_located", **values),
       f"{ORIGINAL} The article credits Meridian Wire without a link; {what}.")
      for values, what in (
          ({}, "its website is not known"),
          (dict(source_host="wire.example"), "its website was not searched"),
          (dict(source_host="wire.example", search_queries=1),
           "a search of its website found nothing"),
          (dict(source_host="wire.example", search_queries=1, search_queries_failed=1),
           "the search of its website failed"))],

    (sentences.web_search, searched(live_pages_read=2),
     "The web search found no copy of the story. 2 pages were read; none was confirmed as the same story."),
    (sentences.web_search, searched(live_pages_read=1, search_queries_failed=1),
     "Part of the web search failed. 1 page was read; it was not confirmed as the same story."),
    (sentences.web_search, searched(live_pages_read=2, search_disabled=True),
     "The web was not searched, because web search is switched off. 2 pages were read; none was "
     "confirmed as the same story."),
    (sentences.web_search, searched(search_queries_failed=3),
     "The web search failed. No web page could be read, so it is not known whether the story "
     "is still online."),
    (sentences.web_search, searched(matches=[HIT]),
     "The same story is still online on another page."),
    (sentences.web_search, searched(matches=[HIT, HIT], dead_same_story=[GONE]),
     "The same story is still online on 2 other pages; 1 page that may have told the same story "
     "is gone."),
    (sentences.web_search, searched(live_pages_read=1, dead_same_story=[GONE, GONE]),
     "The web search confirmed no live copy of the story; 2 pages that may have told the same "
     "story are gone."),
    (sentences.web_search, searched(matches=[HIT], relocated_to=HIT, relocation_old_in_new=0.6,
                                    relocation_covers_key_facts=False),
     "The same publisher has this story at another address; that page holds 60% of the original "
     "text, and important facts may be missing."),
    (sentences.web_search, searched(matches=[HIT], relocated_to=HIT, relocation_old_in_new=0.99,
                                    relocation_covers_key_facts=False),
     "The same publisher has this story at another address; that page holds 99% of the original "
     "text."),
    (sentences.web_search, searched(matches=[HIT], relocated_to=HIT, relocation_old_in_new=0.08,
                                    relocation_rewrite=RewriteSignal(**REWRITE.model_dump())),
     "The same publisher has this story at another address, worded differently: that page "
     "holds 8% of the original text."),
    (sentences.web_search, searched(search_queries_failed=3, dead_same_story=[GONE]),
     "The web search failed. 1 page that may have told the same story is gone."),
    (sentences.web_search, searched(matches=[HIT], relocated_to=HIT, relocation_old_in_new=0.6,
                                    search_disabled=True, dead_same_story=[GONE]),
     "The web was not searched, because web search is switched off. The same publisher has this "
     "story at another address; that page holds 60% of the original text; 1 page that may have "
     "told the same story is gone."),
    (sentences.web_search, searched(matches=[HIT], relocated_to=HIT),
     "The same publisher has this story at another address; how much of the text is the same "
     "could not be measured."),
]


@pytest.mark.parametrize("write, found, expected", CASES)
def test_every_result_has_its_plain_sentence(write, found, expected):
    text = write(found)
    assert text == expected
    assert_plain(text)


def test_only_broad_topics_are_named_as_such():
    text = sentences.classification(topics("politics"), broad_only=True)
    assert text == "Local news about politics. Only the broad topic could be determined."


@pytest.mark.parametrize("reason", [
    pipeline.MODEL_FAILED, pipeline.MODEL_OFF, pipeline.STOPPED, pipeline.UNEXPECTED_ERROR])
def test_failed_steps_are_plain(reason):
    assert_plain(pipeline._stage_failed(StageName.SOURCE, reason).explanation)


def test_seeded_audits_hold_only_plain_sentences(tmp_path):
    url = f"sqlite:///{tmp_path}/sentences-test.sqlite3"
    seed(url)
    store = Store(url)
    try:
        texts = {step["output"]["explanation"] for summary in store.runs(limit=100)["items"]
                 for step in store.run(summary["id"])["steps"]}
    finally:
        store.close()
    assert len(texts) > 15
    for text in texts:
        assert_plain(text)


@pytest.mark.parametrize("technical", [
    "The page is GONE.", "A RED FLAG.", "It is below the 0.9 cutoff.", "kept_no_confidence.",
    "Topics: medtop:20000657.", "It answers HTTP 404.", "1 archive candidate(s)."])
def test_the_wording_check_refuses_technical_text(technical):
    with pytest.raises(AssertionError):
        assert_plain(technical)
