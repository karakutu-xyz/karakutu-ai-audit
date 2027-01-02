# Workflow and iteration

`backend/audit/engine.py` builds a LangGraph `StateGraph` with seven named steps and conditional edges. `workflow/` owns domain logic and prompts; `search/` owns measured text matching and guarded page fetching. The original evidence logic is retained instead of replacing calibrated rules with model opinion.

| Step | Input and action | Output / branch |
| --- | --- | --- |
| 1. Classification | Article text plus catalog-grounded IPTC topic/genre menus. Coarse then fine model calls. | Up to five validated tags, genre, scope and gist. Unavailable catalog or failed classification never decides the audit. |
| 2. Similarity | Archive similarity candidates, with a recorded move first, fetched through the public-address guard. A recorded move whose address could not be read is named in the step's sentence. | Measured same-publisher republication ends as `MOVED` when at least 99% of the original is contained. Remaining steps are recorded as skipped. Measured partial copies and dated headline-and-word rewrite candidates are retained for the low-interest exit or web search. |
| 3. Archive search | Saved versions and read-only archive searches for other outlets and block reports. | Evidence only: notices, quoted headlines and measured copies. No verdict, flag or later-step input changes. |
| 4. Relevance | Title and the first 2,000 characters of the article prose (archive HTML is reduced to its paragraphs first, as in the other steps). One call at temperature 0 with token probabilities. | Three small questions: is a powerful domestic party at the centre, does the article expose it, is it mainly about a restricted subject. Code turns their token probabilities into P(out) and closes the article as low interest only when P(out) is at or above `RELEVANCE_CLOSE_CUTOFF` (default 90%) and the written answers agree with a close. No probabilities or a failed model call keep the article in the audit (stage `INCONCLUSIVE`). A close waits for step 5 before exiting as `LIKELY_MOVED` or `LIKELY_LOW_PUBLIC_INTEREST`; if step 5 could not run, the article stays in the audit. See "Relevance confidence and cutoff". |
| 5. Related removals | Archive removal window (±14 days), same-subject model matching. | At least three confirmed related items across at least two publishers, or a related item already marked censored by a human auditor, raise `RELATED_REMOVALS`, keeping an otherwise low-interest item in scope. Without a pattern, a measured same-publisher partial copy holding at least 50% of the original text gives `LIKELY_MOVED`; otherwise a qualifying same-publisher rewrite gives `LIKELY_MOVED`, then a below-floor partial copy adds a relocation note to `LIKELY_LOW_PUBLIC_INTEREST`. Missing archive evidence does not manufacture a pattern, but it does not let a relevance close stand either: when the check could not run or saw only part of the related removals, the article continues to the full audit. Strong key terms are lone acronyms (not all-caps header runs or labels) and two-word names (not company or legal-form pairs such as "Anonim Şirketi"); a name matches only from a word start. |
| 6. Source | Original URL, article citations, source search. | A live original at the same address with at least 50% text overlap ends as `NOT_REMOVED`. Forwarding to another address of the same newspaper with that overlap ends as `MOVED` at 99%, otherwise `LIKELY_MOVED`, and skips web search. A cited-source 404/410 may supply `SOURCE_DEAD`; access blocks and fetch refusals cannot. A live cited page counts as the same story, and becomes a web-search lead, only when it holds at least 20% of the archived text (the sibling line); below that it is reported as not shown to be the same story. |
| 7. Web search | Search queries, archive/source leads, fetched page evidence and structured model outputs. | Prompts preserve the first budgeted live pages and append the best rewrite if absent. Models identify candidate matches; measured grounding first applies the existing relocation rule, promoting a demoted rewrite only if no other same-publisher match qualifies. The deterministic decision function selects the verdict. All failed model attempts mean `AUDIT_FAILED`. |

`workflow/pipeline.py::_decide` maps substantive evidence to `NOT_REMOVED`, `MOVED`,
`LIKELY_MOVED`, `FOUND_ONLINE`, `POSSIBLE_CENSORSHIP`, or `INCONCLUSIVE`. When the
evidence gives `INCONCLUSIVE` but the run called the model and got no usable answer,
the engine ends the run as `AUDIT_FAILED` instead: nothing was analysed. This happens
when the model server lists its model but answers no call and there is no page to
compare. An answer is usable when it had the requested form and at least one requested
field, and for the plain-text related-removals call when that step could read it. Verdicts measured without the model
(`MOVED`, `NOT_REMOVED`) stand, one usable answer keeps the ordinary rules, and a run
with a confirmed flag keeps its result so that a person still sees the flag.
An audit that fails for another reason, such as web-search model failure, stays failed
without flags or alert, but its findings repeat what finished steps had confirmed.
The pipeline also assembles the low-interest exit. First, the best live, measured same-publisher
partial copy from step 2 gives `LIKELY_MOVED` when it holds at least 50% of the
removed article's text (`old_in_new`). This starting floor is to be set from the
benchmark. Otherwise, a qualifying same-publisher rewrite gives `LIKELY_MOVED`.
Otherwise, a below-floor partial copy adds a relocation note to
`LIKELY_LOW_PUBLIC_INTEREST`. Sentences and findings round every share of text down. Siblings without a rewrite
signal, unmeasured fits without that signal, other publishers and redirects ending
on another host do not decide this exit. Without a qualifying candidate, the
low-interest response is unchanged. Source and web search are skipped, so no model
compares key facts on this path; a person should compare the pages. This path never
gives `POSSIBLE_CENSORSHIP`. The engine handles failed-execution exits. The eight
verdict names remain compatible with the archived auditor. Every
`POSSIBLE_CENSORSHIP` explanation says it is not a finding of censorship and requires
human review. A missing search hit is not evidence of censorship.

Same-publisher rewrites can preserve facts while changing nearly every five-word
phrase. `search/rewrite.py` therefore measures headline words and distinctive words
(at least five characters), using the same Turkish case folding as text matching.
The removed article's own words are those covered by shingles surviving boilerplate
cleaning; if cleaning is capped or leaves nothing, all its distinctive words count.
These words are looked for throughout the candidate page. For at least 20 own words,
a rewrite needs at least 35% of those words, at least 35% of the original headline
words and a publication gap of at most two days. Shorter originals instead need
at least 80% headline overlap in both directions within one day, with at least 80%
of the original headline words present in the live page's text. For both rules, the
page must not redirect to a different page: a final URL, when present, must normalize
to the requested URL or identify the same article variant. All bars include
the boundary. A missing title falls back to the URL's final path segment, dropping
all-digit slug tokens. The candidate uses its archive title, else the URL slug.
Dates use the two publication dates when parseable, comparing calendar
dates regardless of timezone; otherwise only an explicitly supplied archive day gap
counts. Missing dates fail closed. Archive title and URL similarity scores are not
used, and verbatim copies remain republications rather than rewrites.

Similarity retains the best rewrite by word overlap, then headline overlap (headline
for short originals), unless a measured republication was found. It hands only that
best rewrite to web search. Each prompt preserves the first `max_pages` live pages
in their unchanged order and appends the rewrite page only if absent, giving at
most `max_pages + 1` pages. This also applies to every smaller prompt retry, so a
rewrite never pushes an otherwise-visible partial copy out of the prompt.
In scope, the model must still identify the page as the same story. Grounding first
applies the existing relocation rule in model-match order, demoting same-publisher
hits whose shingle containments are both below 20%. Only if that selection found no
relocation does it promote the first demoted rewrite, removing it from sibling
context and retaining its measurements and model-reported key facts and omissions.
A rewrite never pre-empts another match that the existing rule would select.
A selected relocation that also qualifies as a rewrite retains its rewrite details.
With key facts covered, findings give the headline and word shares rounded down,
publication gap and differing wording as `LIKELY_MOVED`; short originals say their
text was too short to compare. Missing key facts retain the existing
`POSSIBLE_CENSORSHIP` review path. Numeric rewrite evidence is saved in stage details.
No new flags are added. A pure paraphrase retaining too few distinctive words stays
set aside: lowering that bar would also admit unrelated pages.

Similarity and web-search overlap bars use prose after dropping paragraphs shared
by two other live same-site articles. Both requested URLs and fetched destinations
must stay on the removed article's publisher to vote or be measured as same-publisher.
Independence uses whole-page five-token shingles: each voter must have at least 30
shingles absent from both the removed article and the other voter, and at least half
as many as the distinct shingles within their shared paragraph keys. Shared volume
is symmetric; repeated paragraphs and page order cannot inflate it. The removed
article never votes, and reflowed copies cannot vote each other's body out.
Learned paragraphs are found as token sequences anywhere in a page (every occurrence,
overlapping ones included), and each side's own text, the shingles touching none of them,
is looked for in the whole other side. A footer then cannot inflate either score, a
different paragraph break cannot make identical text differ, and cleaning cannot hide
the removed article's text that a candidate carries (for example after the site revised
its footer; an archived footer that no longer matches today's is simply not dropped).
The removed article loses a learned paragraph only when the candidate also carries it;
a learned paragraph the candidate lacks counts in the old-in-new score as missing text,
like any other. A background paragraph that follow-up stories repeat word for word is
learned, but its absence from a relocated copy can no longer be hidden by dropping it.
The same applies to furniture: a copy on a different page template, with another footer
or none, keeps the learned footer it lacks in its score (below the cap described next,
where it was dropped before) and may fall below the move bar.
If the learned text covers more than 50% of the removed article's shingles, neither
side is stripped: both scores stay raw and `boilerplate_capped` is true. This cap also
protects against copies with long distinct teasers voting most of the body into
boilerplate. With fewer than two other pages, scores stay raw
(see `search/boilerplate.py`). The bars
(99% move, 30% partial, 20% sibling) were rechecked on cleaned invented page families
(`backend/tests/test_boilerplate.py`) and kept; the original-URL check in the source step
(50%) is not cleaned.
Review details retain raw and cleaned scores, the cap flag and matched paragraph
counts in removed-article/candidate order, including pages set aside as siblings;
the removed article's count covers only learned lines the candidate carries. The cap
still weighs everything learned. When capped, counts show proposed removals; neither side was stripped.

Residual limitation: unrelated articles can quote the same lede and vote it into
boilerplate when it covers at most half the removed text. In the invented regression,
a genuine partial copy falls from 71/223 (31.84%) to 33/185 (17.84%) old-in-new after
the quoted lede is removed. Its reverse score is 13.04% when the rest is rewritten,
so it is demoted below the sibling bar. The cap does not protect every partial copy
or prevent every score increase below its limit.

## Web search engines

`SEARCH_PROVIDER` selects exactly one own-index API (`brave`, `mojeek`, `staan`),
optional `searxng`, or `disabled` (default). No fallback or key rotation occurs.
SearXNG remains optional for mwmbl only: `use_default_settings.engines.keep_only`
is `[mwmbl]`. Scraped Google, Brave web, Startpage, DuckDuckGo, Wikipedia and
Wikidata are excluded. The settings file remains part of the workflow fingerprint.

Each audit has a shared budget of three search queries for every provider,
including SearXNG. The source step consumes one slot if it searches for a named
cited outlet without a URL. The web-evidence step plans these exact-phrase passes:

1. `site:<host> "<slug words>"` from the removed address's last path segment,
   replacing hyphens/underscores with spaces, removing file extensions and pure
   number tokens. Fewer than three words falls back to `site:<host> "<headline>"`.
   No host skips this pass. It can reveal a relocation or an indexed removed URL;
   fetching still excludes the removed URL as before.
2. `"<headline>"` across the web.
3. `"<distinctive key sentence>"` from the existing prose helper.

Embedded double quotes are stripped before quoting, and each phrase (and the
cited-outlet lookup's title) is cut at whole words to at most 32 words and 300
characters, inside every provider's query limit. Empty and duplicate query
strings are skipped before fitting the plan to the remaining budget. If the plan
is too long, passes are dropped from the front: the address pass goes first,
since archive similarity already covers same-publisher relocations. With one
cited-outlet lookup, web search normally runs the headline and key sentence,
in that order. Disabled providers consume no slots; each query issued to an
enabled provider consumes one, including failures and requests skipped by its
failure memory, breaker or cap. Existing leads stay first; merge order, hit budgets, source
upgrades and verdict rules are unchanged. Language comes from the existing URL
hint. A known publication date supplies `since = publication date - 2 days`; an
impossible or future date supplies none.
Brave uses a date range through today in UTC, Turkish country routing and a
supported language hint (default Turkish, unsupported hints omitted). Mojeek
uses language boost/restriction (default Turkish) and `since=YYYYMMDD`; it receives
quotes unchanged, whose exact-phrase semantics are **undocumented**, to be checked
in the trial. Staan's minimal GET `q`/`lang`, bearer authentication and `results`
response shape are **UNCONFIRMED** until the trial validates its accessible docs;
`STAAN_API_URL` has no default. SearXNG accepts and ignores `since`.

All API queries, including the source step's cited-outlet `site:` lookup,
share serial pacing (default 1.1 seconds between starts). Each request has a
20-second overall deadline (excluding the pacing wait) and a 2 MiB body cap. Only
gzip or unencoded answers are accepted and gzip is inflated in bounded steps, so the
cap holds for the decoded body too. A non-empty hit list without any usable HTTP(S)
URL (with a host, a valid port and no whitespace or control characters) is malformed;
SearXNG treats it the same way unless it reports unresponsive engines (then `degraded`).
Three consecutive 4xx or application refusals (a Mojeek error status, a Brave
error body) open a 900-second breaker. Each audit counts once per streak, so one
article with several refused queries cannot open it alone; numeric 429 `Retry-After` can extend it up to 24 hours. A Mojeek status other than
`OK` (ignoring surrounding whitespace and case) is a refusal; a missing status
with a valid results list is accepted. There are no retries. Transport, server,
malformed-response, quota-store and 401/403/429 failures, as well as application
refusals, prevent every later outbound query in that audit, without affecting
concurrent runs' failure memory. A 4xx other than 401/403/429 rejects that one query
only: it is not remembered, but marks the provider `rejected` and counts toward
the breaker.
Transport failures and overall timeouts are `unreachable`; other failures are
`rejected`, or `capped` at the monthly limit.
Replaying an audit's remembered failure never overwrites newer provider state. Only refusals count toward the
breaker; a successful answer or another kind of failure ends the streak. Status reads only
remembered API state and never spends a paid query. SearXNG retains its health probe.

Web-search query and failure totals include the earlier cited-outlet lookup.
Disabled search explicitly says the web was not searched and only archive
candidates and cited-source leads were available; an inconclusive result then
describes the inability to check the web, not absence of the story. See
[Search status and evidence](data-and-api.md#search-status-and-evidence) for the
fixed notes.

Each request actually sent reserves quota per provider per UTC month in the
database before sending, including unsuccessful requests. The default monthly
cap is 1000; 0 forbids requests. At the cap no request is sent and Settings shows
`capped`. Quota persists across restarts. About 130–330 removed articles a month
from eight outlets mean about 250–600 searches a month now (many audits stop early
or skip duplicate/empty passes); the upper bound is three per audit, including any
cited-outlet lookup. At 5× volume, plan for 1,200–3,000 searches a month and review
the cap deliberately. This is a planning estimate, not measured provider billing.

### Provider privacy and storage

The selected provider receives exact headline, key-sentence and slug phrases,
and the cited-outlet lookup when used. Its API key identifies our account.
Brave Software Inc (US) keeps query logs up to 90 days for billing/troubleshooting;
zero retention is Enterprise-only, and its terms forbid retaining results.
Mojeek Ltd (UK) operates its own UK servers with no sub-processors; API query logs
last up to 90 days unless zero retention is agreed. Staan (EUSP, EU-hosted) has no
confirmed retention period for this integration. Confirm current plan terms and
request zero retention where needed before using live article phrases.

`retains_results` is false for Brave, Mojeek (until the plan is confirmed) and
Staan (until its terms are known), true for SearXNG. API search events keep provider,
bounded query, result count, URLs and exception type only, never titles/snippets,
keys, request URLs or upstream error text. Full-evidence mode does not override
this limit. Fetch inputs also keep only each hit's URL and source in both recording
modes, including hits excluded before fetching. Web-search step inputs likewise
keep only URL and source for API-sourced cited leads, including discarded
duplicates; archive leads and fetched live-source titles remain available.
Fetch outputs stay exact within the recording mode, so a provider's title or
snippet is kept only
where the audit used it as evidence: a fetched live page (`LivePage.title`, the
verified live copy) or a dead candidate (`DeadCandidate` title/snippet) and an
unreadable candidate's title, plus the model messages that quoted them. That is
the per-provider limit to confirm in the trial; if a provider's plan forbids even
this, keep model transcripts off-site or choose a plan with storage rights.
Historical records are unchanged. Independent fetched article text is not an API
search result. No API credentials enter public config, status or provenance.

## Review a saved run

Open a run from the Runs ledger (`/runs/<id>`). The page puts the saved prediction first, with the stored findings behind **Full written result**, then **What the audit did**, an append-only human reaction (**Human review**) and the run facts. Reviewer identity is required; the note and expected verdict are optional.

Each step writes one or two plain sentences about what it found (`backend/audit/workflow/sentences.py`); no rule, prompt or later step reads them, except that a step counts as failed when its text starts with `This step did not finish`. The exact facts and numbers are in the step's `details`. Runs saved before this change keep their older, more technical text.

Each step row shows its recorded explanation. **Evidence** opens its pages, quotes and counts; **Prompts and raw data** opens the exact messages of each model call, the step's result and input, its fetch/search/archive requests and the full model calls. **Verdict decided here** marks a step that ended the audit early; after a full audit no step is marked, because the verdict follows from several steps together (never from the archive search). **Article and records** shows the submitted text, with the exact run input and output on demand. **Saved workflow** opens the run's preserved definition, not the currently configured workflow. These are presentation changes only; stored runs and verdict rules are unchanged.

## Run lifecycle and operator controls

Live runs audit saved live articles: manual requests use origin `article`, and
opt-in automatic audits use origin `poll`. Benchmark submissions stay in the
benchmark category; historical `api` and `webhook` origins remain readable.
Archive polling registers metadata every five minutes by default, then optionally
queues due retries first, then first attempts in numeric archive-id order (oldest
detections first), independent of local registration time, within the configured
backlog budget. A failed automatic audit (`AUDIT_FAILED`, an engine error or a crash
interruption) is retried at +1 h, +24 h and +48 h from its first failure, never sooner
than an hour after the latest failure; after the fourth failed attempt the article is
finally failed locally (`retries_exhausted`) and intake skips it. Do not start a manual
audit just because an automatic one failed: a manual audit, a success or a person's
stop ends the schedule. Retries obey the same readiness, budget and binding rules.
Polling requires a complete, structurally valid listing before registering or
queueing anything. Metadata imports commit in batches of at most 100 listing rows,
releasing the writer lock and connection between batches for foreground requests;
URL deduplication spans all batches. It
refreshes the latest archive text even when cached, then uses the same article lock
and submission path as Run audit. Failed text reads increment the
cycle's `unreadable` count and become retryable after a ten-minute cooldown,
including reads with empty text. They create no run, with one exception: a due retry
that the archive answered without usable text is saved as failed with `archive_text_missing`
and uses one attempt, so its schedule ends. Each cycle makes at most
`AUTO_AUDIT_MAX_PER_POLL` text reads and twice that many candidate attempts outside
cooldown. Cooling candidates cost no read or attempt. Untried due retries take
priority in due order, then one least-recently-tried queue combines fresh articles
and already-tried due retries. Arrival gets the current read counter as its key;
only an actual archive read assigns a new, higher key. Skips retain their place,
so temporarily unreadable work stays ahead of later fresh arrivals. Candidate
keys are pruned each cycle. A read that leaves the archive client unavailable or
rejected ends the sweep with a fixed reason, retaining its read turn while
keeping the metadata import result. Cancellation exits the poller after draining
any persistence worker, including a failed worker. Workflow snapshots and verdict
rules are unchanged. See
[Archive polling](data-and-api.md#archive-polling) for scheduling and status.

After each successful metadata import, the poller refreshes archive decisions
for archive articles with a succeeded live run or a failed automatic run, even
with auto-audit off.
Undecided and unknown decisions wait at least 24 hours between attempts;
known non-censored decisions wait at least seven days, including failed reads.
Censored decisions are not refreshed. It makes at most ten sequential GETs,
one second apart, oldest check first (unchecked first), outside the import lock.
Refresh failures stop or skip this best-effort work without changing the listing outcome or backoff. Only counts enter the cycle log.

Submission stores `queued` before execution. A free concurrency slot moves a run
to `running`; a completed workflow becomes `succeeded`, or `failed` for
`AUDIT_FAILED`. Graceful shutdown returns active poll work to `queued`; startup
resumes queued poll runs only if their captured workflow ID is still current.
After current models become ready, stale queued runs are withdrawn so the next
cycle can capture the current workflow and fresh archive text; reviewed queued
rows instead fail with `interrupted`. A poll run still running after a crash
becomes failed with `interrupted` and counts as a failed automatic attempt in the
retry schedule. A database outage is not a failed audit: an automatic run that loses
its task to one keeps its row. A scan every minute restarts it once the database answers;
a run lost repeatedly waits longer, up to an hour. See
[Runs lost in a database outage](data-and-api.md#runs-lost-in-a-database-outage).
Other incomplete runs also fail with `interrupted`. Poll work waits queued while
the current workflow models are unavailable, probing before it takes a slot,
and re-queues up to three times per process when a failure coincides with the
run's own captured models being unavailable. Three distinct articles failing in
a row (retries count, each article once per streak) attempt to persistently turn
auto-audit off when at least one of them failed on its first automatic attempt; failed
writes retry on later failures and set no pause reason until successful. Already-off controls
are left alone. Enabling clears the pause reason and count under the same lock as
the threshold check and disable write. The consecutive count and candidate read order
reset on restart; exceptions and cancellation retain completed read turns within the
process.
Cancelled polling cycles save skipped history with reason `shutdown`. See
[Archive polling](data-and-api.md#archive-polling) for the full recovery contract.

A person can stop a queued or running audit from a Runs ledger row, run detail or the
[cancel API](data-and-api.md#run-and-queue-controls). It becomes terminal
`cancelled`, with no verdict or output, a finish time and a message explaining that a person stopped it.
Steps already appended remain exact records; steps never reached remain pending.
The story label is "Stopped by a person" and the headline is "A person stopped
this audit before it finished. This is not a result." There is no verdict, human
review note or flag sentence. A failed step whose recorded `details.error_type`
is `CancelledError` is presented as neutral `stopped`, excluded from failed-step
lists; its saved record stays `failed` unchanged. Other reached steps keep their
statuses and unreached steps are pending. A late engine completion cannot replace
a cancelled record. Submit a new run to retry.

The shell shows queue state on every page; its indicator links to Runs. The Runs
queue bar is the single place to pause/resume starting queued work and stop all queued
audits after confirmation. Pausing leaves running audits alone and accepts new
submissions into the queue. Pause resets to open on every service restart. The API
also supports bulk stopping running work with `include_running=true`.

Test mode uses the same stop path. `DemoEngine` yields during every step delay,
so stopping mid-step retains already-emitted steps and cancels the pending delay.
The seed includes a separate cancelled example alongside the existing queued,
running and service-interrupted examples.

## Relevance confidence and cutoff

The relevance step decides whether an article is in scope for an archive of removed
journalism. A human "Discard" in the archive means "not relevant for the archive", not "of no
public interest", so the step no longer asks for a public-affairs judgment. It asks the model
three small factual questions (prompt `relevance`, fields in this order):

- `domestic_powerful_party`: a Turkish or Azerbaijani party with real power or national fame
  is at the centre of the article;
- `exposes_powerful_party`: the article states an allegation, criticism, embarrassing fact or
  private detail about that party;
- `sensitive_subject`: the article is mainly about a subject that is restricted now (political
  trials, security operations with a political side, protests, prisons, questioned deaths,
  women's or LGBT rights, minorities, press freedom, military or intelligence matters).

It also writes `subject`, `exposure` and its own `is_relevant`; that last answer never
closes an article, but a written `true` prevents a close. The call runs at temperature 0 with `logprobs` and 10
`top_logprobs`. For each of the three booleans, the reader finds the token where its value
starts; that token must be a whole `true` or `false` listed among its own alternatives. P(true)
is one minus the listed mass of alternatives that begin with "false", and never less than the
listed share of the other alternatives: true variants, other tokens and unlisted mass all count
as possibly true, so the reading can only keep articles in. The output must be one flat JSON
object with exactly the answer's keys, spelled literally and in the schema's order (the bound
below reads each answer as conditioned on the ones before it); otherwise no field has a
probability.
A field has no probability when it appears more than once, its value token also holds JSON
syntax, its value differs from the validated answer, a log probability is not finite or above
zero, or the listed mass exceeds one by more than 1e-6 (rounding). Booleans must be real JSON
booleans; a quoted "false" is a model error. The decision is code:

    P(out) = (1 - route) x (1 - P(sensitive))
    P(in)  = 1 - P(out)

`route` stands for "a powerful party is at the centre and the article exposes it": an upper
bound in the first two cases below, a plain product in the third.
The model writes its answers in order, so each later answer is measured given what it already
wrote: once it has written "no powerful party" or exposure "none", the prompt all but forces
`exposes_powerful_party` to false, however unsure the earlier choice was. The first two
cases therefore do not let that forced answer hide the doubt:

- party written `false`: `route = P(party)`. P(exposes) was only measured for the "no party"
  branch, so the exposure answer is not allowed to lower the route.
- party written `true` and exposure written "none": `route = P(party) x (q + (1 - q) x
  P(exposes))`, where `q` is the measured probability that the exposure value was *not* "none".
  Only measured mass counts as "none": the emitted tokens from the value start through its
  closing quote (the product of their probabilities), plus alternatives of the first value token
  that are themselves the complete value with the same opening syntax as the emitted token
  (`None"` after an emitted quote, ` "none",` when the token carries the quote). Every other
  alternative, and any
  unmeasured continuation of one ("none_of", "None" then "theless"), counts as possibly an
  exposure, and any doubt left in the continuation keeps `q` above zero. The first value token
  must be listed among its own alternatives with the same probability as its own, and every token
  on the path needs a valid log probability; otherwise `q` cannot be read and the article stays
  in the audit (`kept_no_confidence`). A list whose listed mass rounds slightly above one is
  normalized first, which can only raise `q`.
  For this measurement only, "none" is read without regard to case, outer spaces, and quotes and
  periods around it.
- party written `true` and any other exposure text: `route = P(party) x P(exposes)`. Doubt about
  that text is not measured, so this case can never close (next paragraph).

Reaching the cutoff is not enough. The written answers must also agree with a close:

- `exposes_powerful_party`, `sensitive_subject` and `is_relevant` must all be written `false`.
  Otherwise the answers contradict a close, and the article stays in the audit
  (`kept_contradiction`). For example, "no powerful party" at 0.03 together with "exposes a
  powerful party" and P(sensitive) 0.04 would reach P(out) 0.93. The model's own `is_relevant` can only keep an
  article, never close one.
- the exposure must be written exactly `none`. Any other text keeps the article
  (`kept_exposure_text`), also text that means the same, such as "None.", "none (routine
  report)" or the word in another language.

In both cases `p_out` is still stored, the confidence is empty and the stage is `INCONCLUSIVE`.
The required tokens of a relevance prompt therefore include `exposure` and `"none"` (with the
double quotes). The check only looks for the tokens anywhere in the text: a prompt that has them
but asks for another word is accepted. An answer that uses the other word keeps its article.

Example: P(party) 0.45 but "false" written, exposure "none", P(exposes) 0.002, P(sensitive)
0.05. Multiplying the conditional values would give P(out) 0.949 and a close; the bound gives
0.52 and keeps the article.

The article closes as low interest only when P(out) >= `RELEVANCE_CLOSE_CUTOFF` (default
0.90; valid range above 0.5 up to 1.0, other values stop startup; at 1.0 only an article with
the route and P(sensitive) both exactly zero closes). At 0.90 a close needs a
P(out) of at least 0.90 from the formulas above. That is not 90% certainty across the whole
chain of answers: each probability is measured given the answers already written. Raising the cutoff closes fewer articles and sends more to the later
steps; lowering it closes more and risks closing censored ones. Anything not closed continues
as in scope. Fail closed: when the provider returns no token probabilities, when any of the
three is missing, or when the call fails, the article stays in the audit and the stage is
`INCONCLUSIVE` with a plain explanation; the run continues. A provider without logprobs
therefore never closes anything here. The step also checks the active prompt before each call:
if it lacks the registry's required tokens (for example an older prompt still active after an
upgrade), the model is not called and the article stays in the audit (`kept_prompt_invalid`,
with only the safe `prompt_codes` stored).

A close is also not final until the related-removals check (step 5) has run. When that check
could not run and found no pattern, the article stays in the audit and goes through the full audit
instead of ending as low interest; the findings say so, and the related-removals step records
`kept_unchecked`. For an article in scope the findings add "Related removals: not checked"
with the reason, except when archive reads are switched off.

One newspaper listing the same headline twice counts once, and the article's own newspaper
listing it again does not count. The same headline at another newspaper (another host) is
another removal, also when it is the article's own headline. It is then matched like any
other removal: when it shares only words that are too common, it does not keep the article in
the audit by itself. The conditions below still can.

The check could not run when:

- there is no archive client, or the archive list could not be read;
- the archive list is incomplete: a page read failed, the archive changed its tabs, the
  page limit cut it off or rows are missing. The step stores the client's fixed label as
  `listing_reason`;
- the article's own archive record or its checks could not be read, one of the checks has no
  usable date or status, or the archive cut the list of checks short (`has_more` or
  `group_truncated` is set, or `total` is above the number of entries). The window may then sit around the wrong time. An article that is
  not in the archive (404 or 410) is not a failed read: its window sits around the time of the
  audit and the check counts;
- it saw only part of the candidates. The step's text then says which of these happened:
  - More than 15 removals shared key terms, so not all were listed for the model. Those a person
    decided censored are chosen first, then the oldest; the list itself stays oldest first, and
    `matched` holds the number before the cut.
  - A two-word name or acronym of the article matched more than 6 removals and was dropped as too
    common, or nothing was left to show the model and at least one key term had been dropped
    that way.
  - A person's decision that a removal is censored was not used, because the archive list holds
    another entry with the same article, address or title (for a dropped duplicate, the title
    at the same newspaper). For a dropped duplicate this counts when its counterpart, its title
    or its address was listed, or when it shares two key terms, or one name or acronym, with
    the article.
  - The list returned a removal twice, the second time decided censored and with another
    decision, article, title or address than the first;
- the model call failed, or its reply is unusable. A usable reply holds at least one number from
  the list shown, or is exactly `NONE`. Numbers win over the word "none" and numbers outside
  the list are ignored, so a reply with only such numbers is unusable. A reply cut off by the token
  limit is a model failure (`model_failed`) even when it says NONE.

Dropping other common words while candidates still reach the model does not stop a close, because
almost every article shares some with unrelated removals. The step's text says how many key terms
were ignored, as do the findings when they describe this check, and `generic_dropped` lists them. A related removal that
shares only such words is not seen.

What did arrive still counts towards a pattern: with an incomplete list, a failed record or
checks read, cut or dropped candidates, or a cut-off reply that is a plain list of numbers (without a last number that may
be the start of a longer one), the flag rule runs on it. If it raises `RELATED_REMOVALS`, the
flag stands and the step says that more may be missing.

Each run stores on the relevance step (`details`): the three answers with their P(true),
`subject`, `exposure`, `model_is_relevant`, `exposure_not_none` (`q`, or null when exposure
did not read as "none"), `exposure_route`, `p_out`, `cutoff`, `decision` (`closed`, `kept`,
`kept_contradiction`, `kept_exposure_text`, `kept_no_confidence`, `kept_model_failed`,
`kept_prompt_invalid`), `prompt_sha256` (matches the
prompt version's SHA-256), `reference` and `method` (`d3-code-rule-v3`). The cutoff is also part of the run's workflow snapshot.

The relevance call's system message starts with one line naming the article,
`Reference: <first 16 hex characters of the URL's SHA-256>`, followed by a blank line and the
prompt. Local model servers such as LM Studio reuse the longest prompt prefix they already
hold, even when asked not to, and that reuse shifts the numbers at temperature 0: one censored
article moved from P(out) 0.77 to 0.94 depending on which article ran before it. With a line
that differs per article, no other article's cached prompt matches, so P(out) no longer depends
on run order. `prompt_sha256` stays the hash of the prompt itself; the step's `reference` and
its input record the line. The cost is a full prompt evaluation on every call (about 5 s more
per article on the local test machine). A re-audit of the same article can still reuse its own
cached prompt; measured drift there stayed within 0.002.

The actor and subject lists sit in one block, `workflow/relevance_lists.py`, from which
`prompts.py` composes the prompt. They are hand-written from the 2026-12 measurement, to be
maintained from the archive's own removal records later. Any edit to them or to the prompt
changes what gets closed: re-measure before merging. The source default's SHA-256 is pinned in
a test for that reason.

Measured with the shipped prompt, the reference line and this decision rule
at the 0.90 cutoff: on 78 unseen archive cases (44 human discards, 34 censored) 27
discards closed and no censored article; on the 108-case iteration set (77 / 31) 42 discards
closed and no censored article. The earlier product rule closed 30 and 46 on the same
probabilities; the difference is discards whose "no powerful party" or exposure "none" answer
was itself unsure. The most likely censored case stays at P(out) 0.78, below the cutoff. Requiring
written answers that agree with a close changed none of these decisions; no case in the sets had
such a conflict at a close.

The related-removals conditions above were replayed offline on the 69 closes among 186 cases, with a
stored archive listing and a stand-in model that finds nothing related. With a complete listing,
8 of 62 closes became full audits when audited at the removal, and 16 of 59 when audited two
weeks later, most of them because key terms had been dropped. No list exceeded 15 candidates.
Before headlines were compared within one newspaper only, the second number was 17: the other
article, which a person had discarded, shared two too common words with a censored removal.

Relevance cannot separate
discards that themselves expose a powerful party or touch a restricted subject; those need
removal evidence from the later steps.

## Exact review record

Each step stores lean inputs by name, output, duration, model calls and evidence events.
Article-reading steps record `article.ref: "run.input.removed_article"` with URL,
title, publication date, content character count and SHA-256, without article text.
Classification adds catalog topic/genre counts, serialized bytes and SHA-256;
similarity adds archive availability; relevance adds the prose head length, the cutoff and the prompt's SHA-256.
Related removals adds the classification gist, relevance flag, text head lengths,
the actual archive anchor/window when available, and the publish date its model prompt
carried (the archive's date when its record was valid, otherwise the submitted one).
Source reads only the article.
Web search records lead URLs and permitted titles, prefetched page counts, the
best rewrite URL and the cited dead-source URL. Skipped steps record their reason.
Earlier stage objects and the catalog are never copied into a step input.

A model call includes the actual system/user messages, response schema, sampling controls and token limit, the unmodified successful completion envelope, parsed result, returned model name and usage. Failed parsing retains the raw completion; transport errors retain an exception type only, never an upstream error body. Authentication headers and wallet material are excluded.

Search events retain provider, query and failure type; result storage follows
the provider limits above. SearXNG retains its results. Fetch events
retain requested URLs and per-page URL, final URL, status, title, text character count
and SHA-256, or the dead/unreadable reason. Archive events retain GET path, params,
status, retry status and error type; output becomes `{"summary": {...}}` with bytes
and SHA-256, audit-list item counts or article identity and text length/hash where
available. Hashes of text use UTF-8; JSON byte counts/hashes use compact, sorted,
non-ASCII-preserving UTF-8 JSON with non-finite numbers normalized to null.
Prefiltered related headlines remain in stage details and prompts only.
An archive search (`POST /search`) retains its query: the headline, the article's first
long sentence (up to 30 words) or a few names from its text. Of the answer it retains only
the count and article ids.
`RECORD_FULL_EVIDENCE=true` restores full archive/fetch bodies, except for archive searches, for explicit local
debugging; step inputs remain lean. The default is false. These private records exist for human review in the ignored local database. They are not log output. Network/SDK diagnostic logs are redacted; LangSmith tracing is explicitly disabled.

The run's input stores the submitted audit request once. Article text is not repeated
in step inputs, default evidence or details, apart from those queries and the
first 300 characters of a saved copy that starts with a block notice. Exact model prompts remain in
`model_calls`, making truncation and retry ladders visible. Neither recording mode
changes computation or prompts. Historical cumulative inputs and full evidence
remain readable without rewriting stored records or migrating the database. Error response bodies and secrets are deliberately excluded.

## Change a prompt or rule

The six editable system prompts come from the database, seeded byte-for-byte from `workflow/prompts.py` through `workflow/prompt_registry.py`. Default constants remain the source of truth. Prompt versions and activations are append-only; creating a version does not activate it. API writes require a configured bearer token even when local reads are open. See [the routes and validation contract](data-and-api.md). Prompt examples must remain fabricated: never quote a real headline or name a real person, place or event.

1. Create a prompt version through the API, retaining the required output tokens and guardrail section; activate it explicitly. For source defaults or deterministic rules, edit the relevant source constant deliberately. Every prompt change is a verdict-semantics change and needs a benchmark.
2. Run focused regression tests and complete local checks. Update this guide and the changelog when behavior or contracts change.
3. Activation/rollback immediately saves a new workflow snapshot and replaces the current workflow, without restarting. Activation reuses the source, dependencies and settings captured at startup; source edits need a restart. Format 3 fingerprints include the effective per-step model mapping and exact active prompt texts, source, locked dependencies, search configuration and behavior settings. Version IDs, authors, activation notes and timestamps do not affect the fingerprint. Returning to the same texts returns the same workflow ID when the rest of the definition is unchanged.
4. Each submission captures the workflow, prompts and models before queueing.
   Running audits and queued manual/benchmark runs keep that set throughout
   execution. Queued poll runs wait for current model readiness, then withdraw
   if their workflow ID is stale. Later submissions use the newly active set.
   Stage agents are private to each run. Historical inputs and workflow
   snapshots never change.
5. Run the same benchmark cases against the new revision, including
   `scripts/benchmark.py --set verdict-quality` for the invented Turkish relevance
   boundaries. Use `scripts/benchmark_compare.py` on the before/after reports,
   selecting workflow IDs when needed, to inspect fixed/broke verdicts and
   relevance outcomes. Compare per-step evidence, model responses and reviewer
   reactions too. Retain previous runs; reactions do not silently tune prompts
   or outputs.

At startup, a changed source default creates a new default-origin version only if that exact default text has never been stored. It activates automatically only while a default-origin version is active. An active API version stays selected across source-default changes and restarts; operators must activate a new default explicitly if desired. Identical source defaults do nothing on restart. Backend source/rule changes still require restart and also change the fingerprint. Historical format 1 snapshots remain readable without a `prompts` field; format 1/2 snapshots remain readable without a `models` block.

The fingerprint identifies the configured implementation, not a guarantee of identical generative output or unchanged remote web pages. Returned model IDs and completion envelopes are stored per call. If model weights are replaced under the same server ID, assign a different `MODEL_NAME`/server model identifier; identical names do not prove identical weights. Remote source/search changes remain visible in per-run evidence.

## Provider profiles and step models

The default `lmstudio` provider preserves the existing request body, sampling controls, token limits and prompts byte-for-byte, except the relevance step, which always runs at temperature 0 with token log probabilities (see "Relevance confidence and cutoff"). Its default response mode is `json_schema` and its default thinking control is `lmstudio`. The `openai_compatible` provider defaults to `auto` response mode and `none` thinking control. LM Studio thinking control is invalid with that provider; explicit `reasoning_effort` sends only that extension. Provider credentials never enter public configuration, snapshots, transcripts or errors.

The five model-using steps (classification, relevance, related removals, source and web search) each have a descriptor sharing one OpenAI client. Classification's coarse and fine calls use the same step model. `MODEL_NAME_<STEP>` overrides the default; empty means use `MODEL_NAME`. Only the default name resolves `auto` through provider discovery, filtering embedding/reranking models. Similarity makes no model call and has no override. Each saved step records the requested model name when a call occurred, otherwise `null` (including skipped and synthetic steps). Returned model identities remain in individual call traces.

`MODEL_RESPONSE_FORMAT=json_schema` preserves the existing schema request. `json_object` sends `{"type":"json_object"}` and appends this fixed instruction to the system prompt, separated by two newlines: `Return only a JSON object that conforms to the following JSON schema:` followed by a newline and the result type's JSON schema (sorted keys). Pydantic output validation and non-finite-number rejection remain identical. String-only calls retain their existing request without a response format.

`auto` first tries `json_schema`. Only an SDK `BadRequestError`/`UnprocessableEntityError` with HTTP 400/422 triggers one retry of that call using `json_object`. The fallback is remembered by model name across runs for the lifetime of this single-process engine. Other errors and invalid model output never trigger this retry. Each attempt has its own trace, including the response mode actually used; rejected attempts retain only their exception type. Failure continues through the existing stage failure rules; a failed relevance call keeps the article in the audit (see "Relevance confidence and cutoff").

Format 3 definitions contain `models: {provider, response_format, default, steps}` with all five effective names. API assignments share the prompt activation lock and atomically save their workflow with the assignment. A run builds private agents from both its captured prompts and models. Returning to an earlier mapping restores its workflow ID when the rest of the definition matches. Assignment author/note/timestamp and API credentials do not affect the fingerprint. Existing installations receive a new workflow ID on restart because the format changes, even though defaults and verdict semantics are unchanged. Benchmark deliberate provider/model changes before relying on equivalence.

## Intentional rewrite differences

LangGraph replaces the sequential orchestrator; a small OpenAI-compatible structured JSON adapter replaces pydantic-ai. Prompts, textual thresholds and the central verdict rules were retained at the migration, except that the relevance prompt's example headlines were replaced with fabricated equivalents before publishing. The relevance prompt has since been rewritten twice: around public affairs, then as three small questions decided in code with a confidence cutoff; its example headlines are invented and deliberately cover different subjects from the benchmark set. Model transport/schema behavior can still affect predictions; benchmark before trusting equivalence. Failure descriptions and skip explanations can differ. Old comment rendering, publishing jobs and apply ledgers are not part of this service. Input `similar_articles` remains accepted for structural compatibility, but archive similarity lookup supplies the step-2 candidates, as in the archived implementation.

## Search karakutu's archive

The third step asks the archive, before any web search, three plain questions:

1. Does a saved version of the article start with a block notice? News about somebody
   else's block does not count.
2. Does a report of a block quote one of the article's headlines (at least five words)? A
   text with the article's own headline, or one listed as a copy, is a republication, not a
   report. So is a page at the new address that the archive recorded for the article. When
   the article's headline is itself about a block, a longer form of it is the same news; it
   counts only when the added words speak of a block again.
3. Did another outlet publish the same story? The first search uses the first sentence of at
   least nine words near the start of the text; the second uses the headline, when the first
   found no copy or no such sentence exists. A copy must share at least 55% of the
   article's distinctive words; an article with fewer than 20 of them is not compared.

The first two are clear signs of a block. One line at the top of the result names them, and
they lead the written result with their link; in a failed audit the failure stays first there.
Copies appear only in the step.

This is evidence only. A copy never counts against censorship, no sign never means not
blocked, and a failed search is never "nothing found": failed searches and unread texts are
said plainly. Nothing here changes a verdict, flag, alert or later step. No model is asked.

The step line has at most two sentences: signs, then copies. The result text carries the
kind of sign, outlet, date and link; the step line leaves the link out and, when it would not fit
the audit record, the outlet and date too. Quotes and headlines
stay in the step's private details. "Online at the archive's last check" means the archive's last check of that
page answered 200 and its availability was absent or `available`.

The step makes at most three searches. Its reads wait once when the archive's limit is
reached (`Retry-After`, at most 60 seconds) and then ask once more; a second refusal is a
failed read. Other archive reads do not wait. A refused sign-in is not renewed here, so this
step cannot cost a later step its own archive reads.
