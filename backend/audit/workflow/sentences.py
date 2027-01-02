"""One or two plain sentences per step: what it found, for a reader without technical knowledge.

Each function reads a finished step's evidence and returns the step's `explanation`. No rule,
prompt or later step reads these sentences. The exact facts and numbers stay in
the step details, and the verdict's findings are built from the evidence.

Say only what the step knows: a page that did not load "could not be read" (only a confirmed
404 or 410 is "gone"), and a search that did not run found nothing out. No internal names,
cutoffs or addresses.
"""
from datetime import date
from urllib.parse import urlsplit

from audit.domain import Classification, GeographicScope
from audit.search.textmatch import MOVED_THRESHOLD, SIBLING_MAX, percent_down
from audit.workflow import related_removals as related_step, similarity as similarity_step

NO_ANSWER = "The AI model gave no usable answer"
_SCOPES = {
    GeographicScope.LOCAL: "Local", GeographicScope.REGIONAL: "Regional",
    GeographicScope.NATIONAL: "National", GeographicScope.GLOBAL_SCOPE: "International",
}


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _listed(items: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(items[:-1]), items[-1]]))


def classification(cls: Classification, *, broad_only: bool = False) -> str:
    genre = cls.genre
    kind = "news" if genre and genre.notation == "genre:Current" else "article"
    text = f"{_SCOPES[cls.geographic_scope]} {kind}" if cls.geographic_scope else kind.capitalize()
    if genre and kind == "article":
        text += f" ({genre.label.lower()})"
    if not cls.subject_tags:
        return text + "; the topic could not be determined."
    text += f" about {_listed([tag.label for tag in cls.subject_tags])}."
    return text + (" Only the broad topic could be determined." if broad_only else "")


def similarity(ev) -> str:
    move = next((c for c in ev.candidates if c.known_move), None)
    if move and ev.relocated_to and move.url == ev.relocated_to.url:
        return ("The archive knows that this article moved to another address "
                "of the same publisher. "
                f"That page holds {percent_down(ev.relocation_old_in_new)} of its text.")
    text = _similarity(ev, move)
    if ev.move_unread:
        return ("The archive recorded a move to another address, but that address could not be "
                f"read. {text}")
    if move and not _is_closest(move, ev):
        if move.old_in_new is not None:
            state = f"holds {percent_down(move.old_in_new)} of the text"
        else:
            state = {"dead": "is gone", "unreadable": "could not be read"}.get(
                move.status, "could not be compared")
        text += f" The archive recorded a move to another address; that page {state}."
    return text


def _is_closest(move, ev) -> bool:
    """Whether the recorded move is also the page named as the closest one."""
    return not ev.relocated_to and move.old_in_new is not None and move.old_in_new == max(
        c.old_in_new for c in ev.candidates if c.old_in_new is not None)


def _similarity(ev, move) -> str:
    if ev.relocated_to:
        if ev.move_unread:
            return ("The same publisher has this article at another address, which holds "
                    f"{percent_down(ev.relocation_old_in_new)} of its text.")
        return ("The same publisher has this article at another address. "
                f"That page holds {percent_down(ev.relocation_old_in_new)} of its text.")
    if not ev.available:
        if ev.reason == similarity_step.ARCHIVE_OFF:
            return "Not checked for a moved copy: access to the archive is switched off."
        if ev.reason == similarity_step.NOTHING_RETURNED:
            return "No similar pages could be obtained from the archive, so there was nothing to compare."
        return "The check for a moved copy failed. The audit went on without it."
    live = [c for c in ev.candidates if c.status == "live"]
    if not live:
        return "No other similar page could be read, so there was nothing to compare."
    same = [c for c in live if c.same_publisher]
    measured = [c.old_in_new for c in same if c.old_in_new is not None]
    unread = sum(c.status == "unreadable" for c in ev.candidates)
    if measured:
        closest = max(measured)
        lead = "No moved copy found. " if closest < SIBLING_MAX else "No complete copy found. "
        text = "The closest page of the same publisher"
        if move and _is_closest(move, ev):
            text += ", the new address that the archive recorded,"
        text += f" holds {percent_down(closest)} of the text"
    elif same:
        lead = "No moved copy could be confirmed. "
        text = "The text of the publisher's similar page could not be compared"
    else:
        lead = "No moved copy found. "
        text = "No similar page that was read is from the same publisher"
    if not ev.move_unread:
        text = lead + text
    if unread:
        text += f"; {_count(unread, 'similar page', 'similar pages')} could not be read"
    if ev.rewrite:
        text += "; one page of the same publisher may be a rewritten version"
    return text + "."


def relevance(out) -> str:
    details = out.details
    decision = details["decision"]
    stays = "the article stays in the audit."
    if decision == "kept_prompt_invalid":
        return f"Public interest was not judged, because the AI model's instructions are incomplete; {stays}"
    if decision == "kept_model_failed":
        return f"{NO_ANSWER} about public interest, so {stays}"
    if decision == "kept_no_confidence":
        return f"It could not be measured how sure the AI model is about public interest, so {stays}"
    if decision == "kept_contradiction":
        return f"The AI model's answers about public interest contradict each other, so {stays}"
    subject = details["subject"].strip().rstrip(". ")
    about = f": {subject}." if subject else "."
    if decision == "closed":
        return f"Likely of low public interest{about}"
    if decision == "kept" and details["model_is_relevant"]:
        text = f"Of public interest{about}"
        exposure = details["exposure"].strip().rstrip(". ")
        if exposure.strip("\"'").lower() not in ("", "none"):
            text += f" The article reports: {exposure}."
        return text
    return f"It is not clear enough that the article is of low public interest, so {stays}"


def related_removals(ev) -> str:
    if ev.reason == related_step.ARCHIVE_OFF:
        return "Not checked for related removals: access to the archive is switched off."
    period = "two weeks" if ev.window_days == 14 else f"{ev.window_days} days"
    # Without a known removal date the archive is searched back from today.
    when = (f"within the last {period}" if ev.anchor_source == "now"
            else f"within {period} of this one")
    if not ev.members:
        if ev.model_failed:
            return (f"{NO_ANSWER}, so it is not known whether other articles on the same subject "
                    "disappeared.")
        if not ev.available:
            return ("The check was incomplete, so it is not known whether other articles on the "
                    "same subject disappeared.")
        return f"No other article on the same subject was found to have disappeared {when}."
    text = (f"{_count(len(ev.members), 'other article', 'other articles')} on the same subject "
            f"disappeared {when}, from "
            f"{_count(len(ev.publishers), 'publisher', 'publishers')}")
    if ev.human_censored:
        text += f"; a person had already judged {len(ev.human_censored)} of them censored"
    text += "."
    if ev.incomplete or ev.model_failed or not ev.available:
        text += " There may be more, because the check was incomplete."
    elif not ev.flag:
        text += " That is too few for a pattern."
    return text


def _outlet_search(ev) -> str:
    if not ev.source_host:
        return "its website is not known"
    if not ev.search_queries:
        return "its website was not searched"
    if ev.search_queries_failed:
        return "the search of its website failed"
    return "a search of its website found nothing"


def source(ev) -> str:
    itself = {
        "forwarded": "The original address forwards to a new address of the same newspaper, "
                     f"which holds {percent_down(ev.self_containment or 0)} of the article's text.",
        "live_intact": "The original page is still online with "
                       f"{percent_down(ev.self_containment or 0)} of the article's text.",
        "live_other": "The original address still opens a page, but the article's text was not "
                      "recognized there.",
        "dead_or_unreachable": "The original page could not be read.",
    }.get(ev.self_status)
    if itself is None:
        return "The original page and the source of the article could not be checked."
    if ev.model_failed:
        return f"{itself} {NO_ANSWER} about where the story comes from."
    if ev.source_kind == "self":
        return f"{itself} The article credits no other outlet or agency."
    if ev.source_kind == "unknown":
        return f"{itself} The article does not make clear where the story comes from."
    leads = len(ev.extra_hits)
    found = {
        "live": "and the page it links to still tells the same story",
        "live_other": "but the page it links to was not recognized as the same story",
        "dead": "and the page it links to is gone",
        "unreadable": "but the page it links to could not be read",
        "leads_only": "without a link; a search of that website found "
                      f"{_count(leads, 'page', 'pages')} to check",
        "not_located": f"without a link; {_outlet_search(ev)}",
    }.get(ev.source_status, "")
    joint = "" if not found else " " if found.startswith("without") else ", "
    return f"{itself} The article credits {ev.source_name or ev.source_host}{joint}{found}."


def search_note(ev) -> str:
    """What limited the web search; empty when every query was answered."""
    if ev.search_disabled:
        return "The web was not searched, because web search is switched off."
    if not ev.search_queries:
        return "The web was not searched."
    if ev.search_queries_failed == ev.search_queries:
        return "The web search failed."
    return "Part of the web search failed." if ev.search_queries_failed else ""


def web_search(ev) -> str:
    note = search_note(ev)
    if ev.relocated_to:
        share = ev.relocation_old_in_new
        text = "The same publisher has this story at another address"
        if share is None:
            text += "; how much of the text is the same could not be measured"
        elif ev.relocation_rewrite and share < SIBLING_MAX:
            text += f", worded differently: that page holds {percent_down(share)} of the original text"
        else:
            text += f"; that page holds {percent_down(share)} of the original text"
        # A page that holds the whole text cannot lack its facts, whatever the model reports.
        if not ev.relocation_covers_key_facts and (share is None or share < MOVED_THRESHOLD):
            text += ", and important facts may be missing"
    elif ev.matches:
        text = ("The same story is still online on "
                + ("another page" if len(ev.matches) == 1 else f"{len(ev.matches)} other pages"))
    elif ev.dead_same_story:
        text = "" if note else "The web search confirmed no live copy of the story"
    elif ev.live_pages_read:
        text = "" if note else "The web search found no copy of the story. "
        text += ("1 page was read; it was not" if ev.live_pages_read == 1
                 else f"{ev.live_pages_read} pages were read; none was")
        text += " confirmed as the same story"
    else:
        text = "No web page could be read, so it is not known whether the story is still online"
    if ev.dead_same_story:
        gone = len(ev.dead_same_story)
        text += ("; " if text else "") + (
            f"{_count(gone, 'page', 'pages')} that may have told the same story "
            f"{'is' if gone == 1 else 'are'} gone")
    return f"{note} {text}.".strip()


def readable_date(value) -> str:
    """A stored day as "3 May 2024"."""
    try:
        day = date.fromisoformat(value)
        return f'{day.day} {day:%B %Y}'
    except (TypeError, ValueError):
        return 'date unknown'


def archive_search(ev) -> str:
    """At most two sentences: signs of a block, then copies at other outlets."""
    line = _archive_search(ev, name_report=True)
    # The audit record cuts a longer line, and the end says what could not be read.
    # The written result names the report in any case.
    return line if len(line.encode()) <= 300 else _archive_search(ev, name_report=False)


def _archive_search(ev, *, name_report) -> str:
    if ev.reason == 'archive_off':
        return 'Not searched: access to the archive is switched off.'
    signs = []
    if ev.notice:
        signs.append('a saved copy carries a block notice')
    if len(ev.reports) == 1:
        report = ev.reports[0]
        signs.append("a block report quotes the headline" + (
            f' ({report.newspaper}, {readable_date(report.publish_date)})' if name_report else ''))
    elif ev.reports:
        signs.append(f"{len(ev.reports)} block reports quote the headline")
    unread = [] if ev.saved_copy_read else ['the saved copy']
    if ev.reports_unread:
        unread.append('1 report' if ev.reports_unread == 1 else f'{ev.reports_unread} reports')
    gaps = [' and '.join(unread) + ' could not be read'] if unread else []
    if ev.reports_search == 'failed':
        gaps.append('the search for block reports failed')
    elif ev.reports_search == 'not_possible':
        gaps.append('block reports could not be looked for')
    if signs:
        lead = 'Clear sign of a block: ' if len(signs) == 1 else 'Clear signs of a block: '
        first = lead + ', and '.join(signs)
        if gaps:
            first += '; ' + ' and '.join(gaps)
    elif gaps:
        first = 'It is not known whether there are signs of a block: ' + ' and '.join(gaps)
    else:
        first = ('No sign of a block was found, which does not mean '
                 'that the article was not blocked')
    if ev.copies:
        def outlet(copy):
            return copy.newspaper or (urlsplit(copy.url).hostname or '').removeprefix('www.')
        outlets = {outlet(c) for c in ev.copies}
        online = {outlet(c) for c in ev.copies if c.online_at_last_check}
        n = len(outlets)
        second = f'The same story is likely at {n} other {"outlet" if n == 1 else "outlets"}'
        if online:
            who = '' if n == 1 else f'{len(online)} of them '
            second += f", {who}online at the archive's last check"
        if ev.copies_search == 'failed':
            second += '; one search for copies failed'
        elif ev.copies_unread:
            n = ev.copies_unread
            second += f'; {n} {"text could" if n == 1 else "texts could"} not be read'
    elif ev.copies_search == 'failed':
        second = 'The search for copies at other outlets failed'
    elif ev.copies_search == 'not_possible':
        second = 'Copies at other outlets could not be looked for or compared'
    elif ev.copies_unread:
        n = ev.copies_unread
        second = ('Copies at other outlets could not all be compared, because '
                  f'{n} {"text could" if n == 1 else "texts could"} not be read')
    else:
        second = 'No copy at another outlet was found in the archive'
    return f'{first}. {second}.'
