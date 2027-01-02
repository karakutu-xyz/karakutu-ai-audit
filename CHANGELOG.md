# Changelog

## Unreleased

- **Verdict change:** when the original address forwards to another address of the same
  newspaper and that page holds at least half of the article's text, the result is `MOVED`
  (from 99% of the text) or `LIKELY_MOVED`. Before, it was `NOT_REMOVED`, as if the article
  were still at its original address. The source step names the new address.
  Every share of text is rounded down in all steps and results, so 98.8% does not read as
  99%.
- **Verdict change:** a move that the archive has recorded is the first page to compare in
  the step "Find a moved copy", in addition to the five similar pages. How much text a moved
  article needs is unchanged. When the archive recorded a move but its address could not be
  read, the step says so.
- **Verdict change:** an archive check that got a normal answer but was marked as a missing or
  replaced article now counts as the removal. Before, it counted as online, so the
  related-removals check searched back from today instead of around the removal. A copy at
  another outlet is called online only when the archive also says it is available.
- Automatic audits wait while the archive says that a removal is not confirmed yet. A person
  can still start one.
- An archive that does not send these fields is read as before.
- Add a third step, "Search karakutu's archive": a block notice in a saved copy, reports
  of a block that quote the article's headline, and likely copies at other outlets (at
  least 55% of the article's distinctive words). It is evidence for the reviewer only and
  never changes a result, a later step or a web search. The article at its recorded new
  address, or the same news about a block under a longer headline, is no sign. A clear sign is one line at the
  top of the result and leads the written result with its link; quotes and headlines stay
  in the step's private details. Its archive reads wait and ask once more when the
  archive's limit is reached.
- Sentences about missing copies or results now say that they speak for the web check only,
  because the archive search can have found something. No result changes.

- **Verdict change:** the related-removals check counts a removal with the same headline at
  another newspaper. Before, it took such a removal for a duplicate, so an article that
  several newspapers had removed under one headline could be closed as low public interest,
  even when a person had decided one of them censored. One newspaper listing a headline
  twice still counts once. Such a removal is now matched like any other, so a censored one
  that shares only common words with the article no longer prevents a close by itself. In an
  offline replay of 186 articles this let one more close stand, of an article that a person
  had discarded, and no close of a censored one.
- A failed audit's text no longer ends its reason with two full stops, and the page of a
  failed run without steps no longer points to step records.
- Each step of a new audit now says what it found in one or two plain sentences, also when it
  was skipped or did not finish. The step `explanation` in run details and exports and the
  stage `summary` in the audit record hold the new sentences. The exact facts and numbers
  stay in the step details; web search now also keeps its `reasoning` there. Verdicts,
  findings, thresholds and prompts are unchanged. Saved runs keep their text.
- The audit result and record no longer carry `needs_human_check`: this service reports
  what it found, and karakutu decides who checks an article. The record schema moves to
  version 3.0 with its own file and `$id`; no record was ever posted. Verdicts, flags and
  the app's own "Needs a person" mark, filter and count are unchanged. The record
  document now explains each verdict in plain words.
- Failed retries alone no longer switch automatic audits off: at least one of the three
  failed articles in a row must have failed on its first automatic attempt. A restart
  with several retries due therefore leaves automatic audits on.
- A due retry whose article is gone from the archive, or empty there with no text saved
  earlier, now uses one of the four attempts and is saved as failed with the new code `archive_text_missing`, so its
  schedule ends. An archive that cannot be reached or refuses the read uses none.
- Findings say more: a result says "Related removals: not checked" with the reason when
  that check could not run; a failed audit still names a dead source or a removal pattern
  that finished steps had confirmed, without raising the alert; its text says that the
  article still needs an audit that completes. The source step says whether the credited
  outlet was searched, was not searched, returned nothing or could not be searched.
- An audit counts once toward the search breaker, so one article with several refused
  queries no longer stops the search for every audit. A Brave answer in its documented
  error shape is a refusal, never an empty result. Web search leaves out the date hint
  for an impossible or future publication date.
- The API container ends open requests after 5 seconds at a stop and has 30 seconds in
  total, so running automatic audits return to the queue instead of using an attempt.

- **Verdict change:** an audit that would end `INCONCLUSIVE` although the model gave no
  usable answer in the whole run now ends `AUDIT_FAILED`. Before, a model server that
  listed its model but answered no call could produce a finished inconclusive result when
  there was no page to compare. This holds for every audit, and such a run creates no
  record. An automatic one now counts toward the failure streak and is retried on the
  usual schedule, unless a person already audited the article. `MOVED` and `NOT_REMOVED`
  are measured without the model and stay as they were; one usable answer or a confirmed
  flag also keeps the earlier result.
- Restart automatic audits that a database outage left `queued` or `running` with no
  task behind them. They no longer fill the automatic batch until the next service
  restart, and an outage uses no retry attempt and does not count toward the failure
  streak. If the database is still down when the service stops, a run that was `running`
  uses one attempt at the next start, as before.
- Keep saved runs readable with their own workflow steps, titles and order; audit
  record 2.2 preserves recorded steps and accepts historical names and outcomes.
- Make the review screens say only what is known. A failed run of a real article links
  to the article, and says whether a newer audit exists, instead of suggesting a
  benchmark. Article rows say when their reasons come from an earlier audit, and that
  a retry waits while automatic audits are off. The “Needs a person” filter shows no
  number until the list has loaded, and a first status read that fails is reported.
- Show an audit's steps the same way on the article and the run page: one row per step
  with what it found, its evidence one click away and its prompts and raw data two. The
  run page puts them right after the result. A step that ended the audit early is marked
  “Verdict decided here”.
- Say on the article page that an earlier audit still needs a person, with its reasons
  and a link to it, while a newer audit waits, runs, failed or was stopped. The article
  detail response names that audit in `earlier_alert`.

- Say so when automatic audits switched themselves off after three failed audits in
  a row: in the sync notice on every page and in Settings. The reason is saved with
  the setting, so `auto_audit_pause_reason` survives a restart. It clears when a
  person switches auto-audit on or off or resets it. An "off" saved by an earlier
  version has no reason.

- Mark every search API 4xx as refused and count it toward the breaker; reject
  non-empty answers without usable URLs as malformed. Bound each API request by
  a 20-second overall deadline and a 2 MiB response cap (gzip-decoded bodies too). Explain disabled web
  search explicitly and include cited-outlet lookups in query and failure totals.
- Show automatic retry times and attempt counts for failed audits, including
  overdue retries and exhausted attempts. Explain paused retries and manual
  re-runs, and label failed audits without a result as “No verdict”.

- Surface succeeded audit results that need a person in article and run ledgers,
  with reasons, filters and counts. Mark results as experimental, show sync
  attention across pages, and report status timeouts and stale status reads.
- Keep a flagged article marked “Needs a person” on Articles, with its reasons,
  while a re-run waits or runs and after one fails or is stopped. Only a newer
  succeeded audit replaces or clears the mark; filter and count follow the same rule.

- When relevance decides whether to close an article, an unsure "no powerful
  party" or an unsure exposure "none" can no longer force the exposure route to
  zero. A close also needs the related-removals check to have run; when
  it could not, the article gets the full audit. Activating or rolling back to a
  prompt version without the current required tokens is refused, and an old
  relevance prompt still active after an upgrade keeps every article.
- A low-interest close no longer rests on partial evidence. It needs written answers
  that agree with it: an exposure worded other than "none", or answers that contradict
  each other, keep the article in the audit. The related-removals check no longer
  supports a close when more than 15 removals shared key terms, when a name or acronym
  was dropped as too common, when nothing was left to show the model because terms were
  dropped, or when the archive cut the article's list of checks short. The step says what
  was cut or dropped, and removals a person decided censored are chosen first, and
  one on the same subject that is not used because of a duplicate entry prevents a close. Relevance
  prompts must contain `exposure` and `"none"`; an active prompt without them keeps
  every article until it is updated.
- The related-removals check counts as run only when it really ran. An incomplete
  archive list, a failed read of the article's own archive record or its checks, and
  an empty, unclear or cut-off model reply now keep a low-interest article in the
  audit. A pattern found in the part that did arrive still raises its flag, and a
  reply such as "1 (none of the rest)" now counts the number.
- Retry failed automatic audits at +1 h, +24 h and +48 h from the first failure,
  with at least one hour between failures and the next retry, then mark them
  `retries_exhausted` locally. Due retries take priority within existing limits;
  the failure breaker counts each article once per streak. Expose durable retry
  state on articles and unaudited decision aggregates. Only succeeded audits can
  become consumer records or lineage, and the record schema enforces alert rules
  and real verdicts. Fresh intake and tried retries share one least-recently-tried
  queue so a temporary text failure cannot strand older work behind continuous arrivals.
  Agreement reports use persisted flags and one stable database snapshot for
  succeeded and unaudited counts. Rejected verdicts and leftover errors have
  no record identity or lineage, and polling reads skip historical run payloads.
  A manual run still works at any time and ends the automatic schedule.
- Preserve queued automatic audits across graceful restarts when their workflow
  is still current; withdraw stale work for fresh intake. Wait through model
  outages with bounded re-queues, and persistently pause auto-audit after three
  consecutive failures, retrying failed pause writes and honoring enable resets.
  Record shutdown cycles in polling history and retain sweep progress on early
  exits, exceptions and cancellation.
- Bind each database to its first synced archive address (storing only a hash),
  and refuse polling, Import, article text reads and manual audits when that address
  changes. Document separate projects
  for other archives and address-move recovery. Detect changed archive tabs and
  incomplete listings before advancing polling or filling Import gaps, including
  repeated pages across chunk handoffs. At the current archive's page cap, retain
  an uncovered gap for the final unverified chunk while returning its rows.
- Refresh known non-censored archive decisions weekly alongside daily undecided
  checks, reject legacy workflow views during listing fallback, retain every open
  sync gap, and use the article body when its newest snapshot has blank text.

- Polling no longer refreshes an article that already has a run, and an automatic
  audit cannot start on an article that an Import just merged with an earlier run.
  The archive listing stops overwriting a title once the article's text was read.
  Polling decisions use each read's own outcome rather than the last read of any
  caller. Shutdown waits for a manual Import's write before closing the database.

- Support both legacy and current Karakutu archive reads. Detect and remember
  the listing contract, scan all current tabs, and normalize nested articles,
  similarity results and string statuses while preserving stored status codes.

- Start the live API while automatic model discovery is unavailable and retry in
  the background. Report model readiness in status and refuse audits with HTTP 503
  until the model is available. Settings shows the model as not reachable and search
  as down, and refused audits and benchmarks say why. Restart search automatically
  with the live stack; document its permanent-checkout requirement.

- Skip automatic audits while the model is disabled or unavailable, retaining
  metadata imports. Keep sweep progress when batches fill, grow unreadable and
  submit retry cooldowns from ten minutes to 24 hours, treat archive 404/410 reads
  as article problems, and preserve saved text when refreshes return blank text.

- Continue archive sync beyond 30-page chunks with a 300-page budget per status,
  so large windows can advance. Record lookback and page-cap gaps in polling
  status; successful manual imports clear or trim covered gaps. Settings shows
  open gaps with the Import days that fill them, marks them in sync history and
  explains that raising the lookback does not read older articles.

- Keep the archive's own human decision for each article (censored, discard, historical
  record, relocated or undecided) with a history of its changes. Polling fills it from the
  listing and re-reads undecided audited articles at a slow, sequential pace (at most ten
  reads a cycle, each article at most once a day). A private, read-only script
  (`scripts/decision_agreement.py`) compares those decisions with our live results per week:
  closes the archive later marked censored, with a 95% upper bound, and alerts it discarded.
  Nothing is shown in the UI or written to the archive.

- Every audit result now says it is experimental (`experimental: true`, with the workflow
  ID that produced it) and whether a person must check the article (`needs_human_check`):
  true for `POSSIBLE_CENSORSHIP`, `INCONCLUSIVE` or any flag, false otherwise. The result
  schema moves to version 2.1; verdicts are unchanged.

- Relevance results no longer depend on which article the local model server handled
  before. The relevance call's system message now starts with a reference line derived from
  the article's URL, so a server that reuses cached prompt prefixes (LM Studio does, even when
  asked not to) evaluates every article fresh. The step stores the reference next to the
  prompt's SHA-256. This is a verdict change: on the measured archive cases one fewer
  iteration-set discard and one more unseen discard close as low interest, still with no
  censored article closed, and each relevance call takes about 5 s longer locally.

- Relevance now asks three small questions (powerful domestic party at the centre, exposes
  it, restricted subject) at temperature 0 and decides in code from their token
  probabilities. An article closes as low interest only when P(out) reaches
  `RELEVANCE_CLOSE_CUTOFF` (default 0.90); everything else stays in the audit. Missing
  probabilities or a failed relevance call now keep the article in the audit instead of
  failing the run. Each run stores the three answers, P(out), the cutoff and the prompt's
  SHA-256 on the step. The actor and subject lists sit in one reviewable block
  (`workflow/relevance_lists.py`). This is a verdict change: more discards close as low
  interest, and articles that used to fail on a relevance error now continue.

- Enforce provider result-storage limits in fetch and step inputs, including
  full-evidence runs, and remember all API query failures for the rest of an audit. Treat Mojeek
  application errors as refusals. Share a three-query budget across cited-source
  and web searches, dropping the address pass first when needed. API startup no
  longer waits for optional SearXNG in Docker or Tilt. Gate the Docker search service
  behind the `searxng` profile, selected automatically by `make live` for that
  provider, so API-only deployments do not reserve the search port.

- Add selectable Brave, Mojeek and trial Staan own-index search APIs with exact-phrase
  passes, sequential pacing, a refusal breaker, per-run failure memory and durable
  monthly quotas. API result storage follows provider limits; search stays disabled
  by default and optional SearXNG now uses mwmbl only. Verdict rules are unchanged.

- The poll cycle log line now also gives the unreadable count and why queueing ended (batch filled, batch still running, read limit, no more candidates, auto-audit off or the skip reason), so a cycle that queues nothing explains itself. When some search queries fail, the findings say plainly that web search was degraded, and an inconclusive result adds that it may only mean the story could not be fully checked. Verdicts do not change.
- Preserve specific archive outage reasons and real sync outcomes when history cannot be saved. Retry waits never shorten the configured interval, successful listings reset outage backoff, and older sync history remains readable.

- Keep polling settings usable during a slow Poll now request, including pause and auto-audit off. Explain the disabled schedule toggle when polling is unavailable, and disable Reset all when there are no saved UI overrides.

- Control archive polling and auto-audits in Settings without restarting: pause or resume, change intervals, lookback and batch size, reset database-persisted overrides to environment defaults, or poll once while paused. Test mode keeps polling off.

- Bound archive sync with `POLL_LOOKBACK_DAYS` (default 7 days), persist its position across restarts and show the last 20 cycles with update counts in Settings and the last sync on Articles. Incomplete listings now explain page failures, malformed pages or the page cap, retry failed pages once and back off up to one hour; Articles lists newest archive detections first, falling back to local registration time.

- Preserve poller shutdown cancellation even when its persistence worker fails. Import metadata in 100-row transactions so foreground database calls can proceed between batches. Bound automatic text reads per cycle, stop on archive outages, and reject malformed listing pages as incomplete while preserving readable manual Import results.

- Archive polling now requires complete listings, preserves its retry window on partial reads, and imports metadata off the API event loop. Automatic audits use numeric archive-id order and refresh cached text before submission; failed text reads become retryable after ten minutes and appear as unreadable counts in Settings.

- Poll archive metadata every five minutes when archive reads are enabled; optionally queue bounded first audits with origin `poll`. Auto-audit is off by default, respects queue pause and existing attempts, and subtracts queued/running poll work from its cap. Settings now shows polling configuration and the last cycle's safe counts or skip reason. Test mode stays offline.

- Breaking: the submit (`POST /api/audit`) and webhook (`POST /api/webhooks/audit`) routes and the `LIVE_INGESTION_ENABLED` setting are removed; intake from Karakutu uses polling. Run audit on an imported article now works in live mode with the normal token rules: no token while the app is only reachable from this machine, required otherwise.
- Same-site boilerplate is now dropped from the removed article only when the candidate page also carries it. Before, a paragraph that two other live pages repeated (for example a background paragraph in follow-up stories) was dropped even when the candidate lacked it, so a copy missing that paragraph could score 100% and get `MOVED` with a false "100% contained" finding. The missing paragraph now counts like any other missing text in the overlap score. A copy on a different page template than the rest of the site (another footer or none) keeps the missing footer in its score the same way and may no longer reach `MOVED` at the similarity step. This changes verdicts; new runs get a new workflow ID.
- Auditing an imported archive article now loads its text from the archive when it is missing, as opening it does; before, the audit answered 422 `article_has_no_content` until the article had been opened once.
- The getting-started guide is now one ordered path from the demo to a real article audit: the model to load and how the containers reach it, valid live settings, entering a configured token in the UI, archive import, the one-at-a-time queue, a run's result versus its details, search status, a second stack beside the main one, and troubleshooting.
- The API image now builds on Debian trixie instead of bookworm. Bookworm's older TLS handshake drew a Cloudflare bot challenge from some publishers, so their pages read as unreadable inside Docker while the same pages read fine natively; Docker runs now read them, which can change verdicts toward the native result. Similarity candidates that could not be read now record why (an HTTP status or a connection error class), and the run's step summary shows it.
- Record lean named step inputs referencing the run article, with catalog and archive/page evidence summaries by default. Exact model calls remain available beside step input in review; `RECORD_FULL_EVIDENCE=true` restores full private evidence for debugging. Computation, prompts and verdicts are unchanged; historical records remain readable.
- The checked-in OpenAPI contract is now `openapi.yaml` (sorted keys, block style, no anchors) instead of `openapi.json`, for easier reading and review; `scripts/export_openapi.py --check` still compares it byte for byte, and PyYAML is now a declared dev dependency. The running API still serves `/openapi.json`; no API behaviour changes.
- Return lean audit results with article identity, verdict and bounded evidence; keep full review data behind the explicit run details route and replace the portable record schema with version 2.
- Recognise dated same-publisher rewrites using measured headline and distinctive-word overlap: at least 35% of the original's headline words and 35% of its distinctive words, published at most two days apart. Short originals require near-identical headlines and at least 80% of the original headline words in the live text. Every rewrite must stay at the requested page or a same-article URL variant. Candidate headlines use the archive title, else the URL slug. In scope, web search must still match the story and compare key facts; a demoted rewrite is promoted only when no other same-publisher match qualifies under the existing relocation rule. Only the best rewrite is handed to web search; each prompt preserves its original budgeted pages and appends that rewrite if absent, including on smaller retries. At the low-interest exit a qualifying rewrite can give `LIKELY_MOVED` after the existing 50% partial-copy rule. Missing dates fail closed, unrelated siblings stay reviewer context, and findings and stage details show the numbers for human comparison. This changes verdicts; new runs get a new workflow ID.
- The bundled SearXNG now also queries mwmbl, a small independent web index. The default web engines often refuse this machine ("too many requests" or a CAPTCHA), which left live audits without web evidence; mwmbl answers. Big providers such as Yandex and Bing stay off because audit queries describe removed news. Web search can now find evidence it missed before, so verdicts can change; new runs get a new workflow ID.
- Count searches with no usable hits and unresponsive SearXNG engines as failed queries, and show degraded search status and the existing outage explanation.
- Same-publisher overlap is now scored after dropping same-site boilerplate (footers, subscription boxes, menus): paragraphs shared by two other live pages of the site that are clearly different articles, judged on text of their own that neither the removed article nor the other page has. The removed article never votes, copies of it cannot vote its body out, pages that redirect to another site do not vote, and when the learned boilerplate would cover more than half of the removed article nothing is dropped. An unrelated page that shares only a footer is set aside instead of being taken as the relocation, and a copy whose site furniture changed now measures as a move. With fewer than two other pages nothing is dropped. Known limit: two unrelated pages that quote the same passage of the article word for word can still weaken a partial copy (see the workflow guide). Review details keep raw and cleaned scores, the number of dropped paragraphs and the cap flag. The overlap bars were rechecked on cleaned invented pages and kept. This changes verdicts; new runs get a new workflow ID.
- A low-interest exit now keeps a measured same-publisher partial copy: holding at least 50% of the removed article's text gives `LIKELY_MOVED`; a smaller partial copy adds a relocation note to `LIKELY_LOW_PUBLIC_INTEREST`. Key facts are left for a person to compare. Verdicts can change, and new runs get a new workflow ID.
- Relevance now reads the article prose, not the first 2,000 characters of raw archive HTML, and its default prompt judges public affairs instead of wrongdoing only: laws, votes, budgets, public services, elections and rights are in scope without an allegation, and private matters of influential people (including private lawsuits) are out unless the story shows a public stake. This changes verdicts; an unedited relevance prompt moves to the new default on start, an edited one stays active. New runs get a new workflow ID.
- Two evidence fixes that can change verdicts. The source step now calls a cited page the same story, and hands it to web search as a lead, only when it holds at least 20% of the archived text (the existing sibling line); a readable cited page below that is reported as not shown to be the same story instead of "live". Related-removal key terms no longer treat all-caps header runs or labels as acronyms or company and legal-form pairs as names, and two-word names match only from a word start. New runs get a new workflow ID.
- Add a fabricated verdict benchmark set (15 invented Turkish cases, `--set verdict-quality`),
  `scripts/benchmark_compare.py` to line up two reports by workflow ID (fixed, broke, added and
  missing cases), and offline page-pair tests that record today's relocation, rewrite, footer
  and cited-source behaviour, with strict expected failures for the planned fixes.

- `make dev` stops every process it started on Ctrl-C, including one started an instant before the stop and not yet recorded, which used to keep running (most often seen as a flaky runner test on a busy machine). The runner test is now load-independent too: shell fakes instead of Python, event waits with a hang cap instead of 5-second budgets, its own process group, and an early runner exit fails at once with the runner's output.
- A step cut off by a stop now reads "Stage did not complete: the audit was stopped." (no outcome) instead of blaming the model, in new step records and in the audit story, including runs saved earlier; an unexpected error says so too. Real model failures keep their wording.
- `make dev` and `scripts/run-local.sh --check` now check offline that `web/node_modules` and the Python environment match `web/package-lock.json` and `uv.lock` before starting anything. A checkout pulled without reinstalling used to start Vite and fail in the browser on a missing import; now it stops with the command to run (`npm --prefix web ci` or `uv sync --frozen`). Nothing is printed when both are current, and nothing is installed or downloaded.
- Show search reachability in status and Settings with a bounded cached probe,
  expose query failures and distinguish web hits from archive/cited leads in run
  explanations without changing verdicts; the local runner derives an empty
  search URL from the published port and refuses loopback port mismatches before
  startup.

- Import archive articles from the Articles page in live mode with archive reads (1 to 90 days), showing imported, updated and skipped counts or the safe error code; the empty page says how to get articles, and an archive article whose details are not loaded yet shows "Not checked yet" instead of an empty removal date (new `removal_checked` field in article summaries).
- Keep the Articles heading readable with the archive import: the title column has a minimum width, and the import help, result and error text wrap under the import controls instead of widening them, so the heading no longer collapses to one letter per line at 1024px.
- Display archive HTML as readable paragraphs without changing stored content, API responses or model inputs.

- Polish the review UI: origin `article` reads "Article audit" in the Runs ledger, run detail, article history and the Origin filter alike; article stories and run detail share one disclaimer, "This is not a finding of censorship; a person decides." (the API's `human_review_note` now uses that wording, so the workflow version changes; verdicts, prompts and thresholds do not); the Runs and Benchmarks tables fit a 1024px window without scrolling.
- When an article is judged of low public interest and no related-removal pattern keeps it in scope, the skipped source and web search steps now read "Skipped: the article was judged of low public interest" instead of "Skipped: relevance failed", which read like a model failure next to a successful relevance call. Same in the test-mode demo data (re-seeded on start). Verdict rules are unchanged; saved runs keep their text. Backend source is part of the workflow fingerprint, so new runs get a new workflow ID.
- Mount Docker archive read wallets through an optional Compose secret and expose safe archive state in status, import errors and Settings.

- Add optional PostgreSQL storage, verified SQLite data copying and isolated database checks.

- Add a Stop audit button to the article page's side rail while the latest audit is queued or running; after a stop the page shows the stopped run and reloads the article.
- Fix archive import, which always answered `archive_unavailable`: the audit listing is now filtered with Unix seconds. Store archive removal dates as ISO, show dates stored as Unix seconds by older versions as ISO, and keep the article text when the archive's removal date is unusable.
- Clarify empty run ledgers, and disable live article audits when the server switches them off.
- Parse local settings literally without shell evaluation, allow unauthenticated compatible model servers, and diagnose Docker model startup failures through logs.
- Keep internal tracker ids and personal names out of public files: the data-hygiene check now fails on tracker ids (`KRK-` and four digits) in any tracked file or path, binaries included, and docs and comments describe related changes in plain words.
- Explain every environment setting, add isolated coverage and secret checks, guided non-overwriting `make env`, local `make dev` with an offline preflight, and reproducible run/deployment guides.

- Make Articles the start page with a searchable, filtered ledger and article views showing the latest saved audit story, evidence footnotes, removed text, snapshots, human review and run history; support first audits and re-runs with polling, safe submission errors and links from run detail back to its article.
- Add run controls: stop a queued or running audit from run detail, the Runs ledger or the API (`POST /api/runs/{id}/cancel`), and pause, resume or stop the queue (`GET /api/queue`, `POST /api/queue/pause|resume|cancel`). A stopped audit is a terminal `cancelled` run with its recorded steps kept, no verdict, output or flags, and a story that reads "Stopped by a person"; the interrupted step shows as Stopped while its exact record stays unchanged, and late engine writes cannot replace it. Runs and articles filter by the new status, the shell shows queue state, and a reusable `StopRunButton` serves other views. Queue pause is in memory and resets on restart; shutdown still marks unfinished runs interrupted. Test mode stops DemoEngine runs mid-step and seeds one cancelled run.

- Filter runs by status and origin on the server so ledger totals and paging match all filters, with API, webhook and article re-run choices in the Runs origin filter.

- Bring the onboarding docs up to date with the Articles API: `docs/architecture.md` names `POST /api/articles/{ref}/audit` (origin `article`, keeps the article's category) in the run life and glossary, lists the `articles` table and `runs.article_ref` from migration 4, and re-anchors its code links; `docs/contributing.md` lists `test_articles.py`, the Docker smoke and volume restore tests, and the web app's `check:ui` and `check:contrast`. Docs only.

- Add `make smoke`, an end-to-end Docker check from a fresh clone: no-cache build, non-root images and image contents, test mode, live mode against an offline fake OpenAI-compatible model (json_schema fallback, per-step model), persistence and interruption across restarts, optional upgrade from an older commit, and access rules. The API now refuses to start when `KARAKUTU_BIND_ADDRESS` is not loopback and no `API_AUTH_TOKEN` is set; the UI container has a healthcheck; published ports and Make project names can be overridden. Add the Docker deployment guide (`docs/deploy-docker.md`).
- Rebuild the review UI in the Newsroom ledger style: page addresses for every screen (`/runs`, `/runs/:id`, `/benchmarks`, `/settings`, and `/articles` placeholders until the article views land) with working back/forward and bookmarkable filters; one design-token file and self-hosted Source Serif 4, Inter and JetBrains Mono (no font CDN); a slim top bar with a quiet "Test mode · demo data" pill instead of the striped banner; one ruled Runs ledger for benchmark and live runs (filters apply on the server); a run detail page with a facts grid, a step table that opens each step's exact input and output JSON, export, the review panel, and "not a finding of censorship" said once next to the verdict. `App.tsx` is split into pages, components, features and API hooks with the same polling; data from a previous mode or token is dropped at once, Back and Forward keep the ledger's rows and scroll position, and a page address past the last page moves to the last page. Offline `npm run check:ui` and `check:contrast` (every text and state pair at 4.5:1 or more) join the web checks. No API change.

- Add fictional prompt version/activation history and per-step model records to the demo dataset, with current-format workflow snapshots, the active prompt selection after the standard default sync (source defaults on a fresh database) restored after the fictional benchmark, and idempotent upgrades of older demo databases.

- Point backend code comments at real files in this repository instead of the pre-rewrite `src/` layout and guides that are not published. Comment-only, but comments are part of the workflow fingerprint, so new runs get a new workflow ID.

- Add onboarding docs for new contributors: a shorter README with a test-mode quick start and screenshot, `docs/getting-started.md` (test and live mode, Docker, Tilt, settings, common problems), `docs/architecture.md` (component map with code links, steps, decision, data model, provenance, glossary) and `docs/contributing.md` (checks, tests, adding a step or prompt, changelog and data rules). The data-hygiene check allows the public repository URL only as the README's exact `git clone` line.

- Add test and live run modes with one command each (`make test`, `make live`). Test mode runs an offline demo engine with no model, search, archive or karakutu calls, in its own Compose project, volume and `*-test.sqlite3` database seeded with the synthetic demo dataset; live mode uses `.env`. Settings fail closed when a mode would reach the other's database or test mode would enable an integration. `/health` and `/api/status` report `mode`; the UI shows the mode on every page.
- Add an Articles API (`/api/articles`): list with status, verdict, category and Unicode-insensitive search filters; article detail with run history; `POST /api/articles/{ref}/audit` for a first audit or re-run (never overwrites a run, 409 while one is queued or running); read-only archive import and lazy content fill; and a deterministic plain-language `RunStory` per run built from stored records. Migration 4 adds the `articles` table and `runs.article_ref`, backfilling links in bounded batches without changing saved run inputs; archive identities are unique and archive reader links stay null. The OpenAPI contract is updated (the UI types follow later). Test mode lists every demo article, including three never-audited fictional ones, and audits them through the offline demo engine with deterministic scenarios; archive import and enrichment stay disabled there.

- Add non-root backend/web images and a runtime-configured Docker Compose stack with persistent data, health-gated startup and loopback defaults. Share the pinned search definition with Tilt while retaining local hot reload; fingerprint both Compose files. Add validated hosts/origins with mandatory authentication for non-loopback allowed hosts, and a default-deny Docker context that excludes private data, corpus formats and secrets.

- Add a deterministic fictional demo dataset and guarded, idempotent SQLite seeder for test mode: three workflow versions, 27 runs covering all verdicts and lifecycle states, and eight reviewer reactions. Document seeding after API startup to preserve queued/running examples.
- Add env-only OpenAI-compatible provider profiles (including Scaleway), validated JSON-object fallback, authenticated append-only per-step model assignments and model identities in step review. Capture prompts and models together in format-3 workflow snapshots; existing setups receive a new workflow ID on restart. LM Studio defaults, original prompt texts, request bodies and verdict rules remain unchanged. SQLite migration 3 preserves existing records.
- Add authenticated prompt versioning, activation, rollback and diffs; fingerprint active texts and preserve each submitted run’s prompt set. Seed byte-exact source defaults, retain API selections across restarts, and introduce transactional numbered SQLite migrations.

- Prepare for publishing: replace the relevance prompt's real example headlines with fabricated equivalents (same categories, languages and boundary cases; new workflow ID, benchmark pending), remove real hosts and private workspace references from tests and docs, and extend the data-hygiene check to scan staged content for home paths, emails, private keys, tokens and real hosts.

- Focus saved-run review on the prediction and supporting findings; add clickable step summaries, readable article text and on-demand exact records. Preserve draft reactions across detail tabs and label notes as optional.

- Replace the archived auditor with a TypeScript review UI and FastAPI/LangGraph workflow, retaining guarded fetching, matching thresholds and deterministic evidence verdicts.
- Persist benchmark/live runs separately, including exact step/model/evidence inputs and outputs, model metadata, expected verdicts and append-only reviewer reactions.
- Assign content-addressed workflow IDs covering source, prompts, dependencies and behavior settings; retain historical source snapshots.
- Verify desktop/mobile review flows and consolidate responsive styles, including narrow-screen navigation.
- Add local Tilt integration, pinned SearXNG, LM Studio configuration, benchmark tooling and tracked workflow/data documentation.
- Ignore article corpora, fixtures, reports, exports and databases; enforce data-path hygiene checks.
- Deliberately remove archive publishing and the former article publishing job API. The new `/api/audit` is persisted/asynchronous and live-gated, a breaking change from the old synchronous endpoint.
- Replace pydantic-ai with bounded structured JSON model calls. Prompt text and evidence rules are retained; transport behavior and failure/skip explanations can differ and require benchmark review.
