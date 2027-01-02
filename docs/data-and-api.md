# Data, API and local operations

## Storage

SQLite is the default: `data/audit.sqlite3` plus its WAL/SHM files, through SQLAlchemy 2.
Live mode also supports PostgreSQL with psycopg v3 through `DATABASE_URL`; JSON columns
use PostgreSQL `json` there (not `jsonb`), which keeps the saved text verbatim: exact
number formatting, key order and `\u0000` escapes. Test mode and demo seeding remain SQLite-only. The database stores:

| Table | Contents |
| --- | --- |
| `workflows` | Immutable fingerprint and source/configuration/dependency snapshot. |
| `articles` | Stable URL identity, title/source/host, publication/removal/detection dates, content and bounded archive version metadata; category and origin (`run`, `archive`, `demo`). |
| `runs` | Nullable indexed `article_ref` links an article; immutable submitted input and workflow ID; category/origin; execution lifecycle; prediction; step/model/evidence traces; optional expected verdict. |
| `reactions` | Append-only reviewer reaction, note, optional expected verdict, run ID and the same workflow ID. |
| `prompt_versions` | Append-only prompt name/version, exact text, UTF-8 SHA-256, origin (`default` or `api`), author, note and timestamp; unique name/version. |
| `model_assignments` | Append-only step, nullable model override, author, note and timestamp. Newest insertion per step wins. |
| `poll_state`, `poll_cycles` | Successful sync position and the last 20 metadata polling cycles. |
| `archive_decision_changes` | Append-only archive human decision observations: article reference, audit ID, previous/new decision, archive update and local observation times, and listing/refresh source. |
| `poll_gaps` | All open sync gaps; status shows the newest 20 by insertion order. |
| `archive_identity` | Singleton archive address hash and adoption time, set by the first poll, Import, archive article text read or manual audit. |
| `poll_setting_overrides` | Local polling overrides; one JSON scalar per setting name, with a nullable reason when the service saved it itself. |
| `prompt_activations` | Append-only name/version reference, kind (`seed`, `activate`, `rollback`, `default_update`), author, note and timestamp. The newest activation selects the active version. |
| `search_usage` | Request count per provider and UTC month, reserved before each outbound paid-search attempt. |

Articles also hold nullable `archive_audit_id`, `archive_decision` (unbounded
text), `archive_decision_checked_at` and `archive_decision_updated_at` (ISO UTC, up
to 40 characters; the newest archive revision seen, changed or not). The
archive's `decision` is its human judgement: `censored`, `not_preserved`
(discard), `preservation` (historical record), `relocated`, or null (undecided).
Its numeric workflow `status` never supplies a decision. Every listing row that
matches or creates an archive article and carries a decision key fills these
fields, even when the article's own metadata is unchanged; rows skipped for
identity, duplicate or invalid input, and older callers without that key, leave
them unchanged. Decisions are stripped non-empty
strings; other values become null. Each read or failed refresh stamps the check
time without changing the article's `updated_at` or import classification.
A changed value appends an `archive_decision_changes` row; repeated values and a
first null do not. Rows include UUID `id`, portable append `seq`, indexed
`article_ref`, nullable `audit_id`, `previous`, `decision` and
`archive_updated_at`, plus `observed_at` and `source` (`listing` or `refresh`).

After a successful listing, paced GET-only refreshes cover undecided and decided
non-censored archive-linked articles (any article with an archive id, including
run-owned ones linked by URL) with a succeeded live run or a failed live poll run,
including articles outside the listing
window; a stored value outside the four known decisions also stays eligible. An
observation whose archive `updated_at` is older than the newest revision already
seen, or that has no usable `updated_at` once one is known, is ignored; an undated
refresh answer is also dropped if the article was observed again (for example by an
import) while it was in flight. An older answer never wins. At most ten reads run
sequentially, one second apart, oldest check first (unchecked first). Undecided
and unknown decisions wait at least 24 hours between checks; known non-censored
decisions wait at least seven days. Censored decisions are not refreshed.
Archive failures stop that refresh without changing the listing outcome or retry backoff. Auto-audit may
remain off. No decision is written back to the archive.

The private, read-only `uv run python scripts/decision_agreement.py --weeks 8`
report compares current archive decisions with each article's latest succeeded
live run within each UTC Monday-to-Monday week, newest first, plus an all-time
total. Add `--json` for machine-readable aggregates. It uses `Settings` and
`DATABASE_URL`, refuses a schema version mismatch (restart the service first),
and never migrates or writes the database. It exposes no UI or API. Output holds
counts and rates only, with one-sided 95% exact binomial upper bounds. Each
summary reads succeeded and unaudited counts from one stable snapshot (an
explicit SQLite read transaction or PostgreSQL REPEATABLE READ). Alert flags
come from the persisted flags column without extracting saved output JSON. The
`unaudited` block covers live archive articles with a failed poll run and no
succeeded live run, whose latest failed poll run finished in the reporting window.
It contains `articles`, `by_state` (`retrying`, `retries_exhausted`, `stopped`, each
split by current decision label), and `censored` (the current censored count).
`stopped` means the automatic schedule ended without a successful live audit,
including a manual audit or a person's stop. A queued or running automatic retry
counts as `retrying`; a queued or running manual audit counts as `stopped`.
A stored decision outside the four known values is counted as `unknown`, never printed;
undecided and unknown articles are excluded from rate denominators. Alerts follow the app's
`needs_human_check` rule (`POSSIBLE_CENSORSHIP`, `INCONCLUSIVE` or any flag); other
succeeded results count as closes. A censorship
decision after a close uses the latest local observation of a change to
`censored`, so a decision withdrawn and given again after the run still counts as
late; archive update times remain available in the private history.
Weekly totals can include the same article in different weeks; the all-time
total counts it once. These aggregate comparisons do not make a finding of censorship or excuse a removal.

`benchmark` and `live` are separate categories in the same local database. Routes assign the category; a caller-supplied category is rejected. A benchmark may exercise real LM Studio and search without becoming live data. Manual audits use `POST /api/articles/{ref}/audit` (origin `article`), which keeps the article's category. Opt-in archive auto-audits use origin `poll` and category `live`. Historical runs with origin `api` or `webhook` remain readable and filterable. Export does not reclassify data. Karakutu intake uses background polling; manual archive import remains available.

The in-process task queue persists a queued record before starting work, then each
finished step. One process owns it; `MAX_CONCURRENT_RUNS` bounds simultaneous model
workflows. Run one API container and one worker process; do not scale replicas or
add uvicorn workers, because separate processes cannot coordinate this in-memory
queue. At graceful shutdown, automatic (`poll`) runs return to `queued`,
clearing partial execution evidence. On startup, queued poll runs resume oldest
first with their captured input and stored workflow definition, but execute only
if that workflow ID still matches the current workflow. Once current models are
ready, a mismatch withdraws the queued run without a result or failure count. The
next intake cycle may queue the article under the current workflow after a fresh
archive read. Withdrawal deletes only queued poll rows without reactions; if a
reaction prevents deletion, a still-queued run fails with `interrupted` instead.
Running or terminal rows are preserved.
A poll run still `running` after a process crash becomes failed with `interrupted`
and counts as a failed automatic attempt in the durable retry schedule below.
Other incomplete runs become failed with `interrupted`, preserving completed step evidence;
re-submit explicitly to retry. Operator stops
instead become terminal `cancelled` runs, keeping recorded steps with no verdict
or output. Queue pause is in memory, leaves running work alone, and resets to open
on every restart. Benchmark POSTs create distinct runs; saved-article audits reject
concurrent audits of the same article. An external durable worker is not implemented.

### Archive polling

In live mode with an enabled archive client, the lifespan starts one background
task even when polling is paused. An enabled schedule starts after a one-second
startup delay. It runs one cycle at a time and waits the effective interval after
each cycle. Shutdown cancels it with the other tasks. Test mode never creates a
poller task, regardless of saved controls.

Settings can override five environment defaults without a restart:
`polling_enabled` (boolean), `interval_minutes` (1–1440), `lookback_days` (1–30),
`auto_audit_enabled` (boolean), and `auto_audit_max_per_poll` (1–50).
Overrides persist in the database on SQLite and PostgreSQL. Each setting reports
`value`, `default` and `source` (`env` or `ui`). An environment interval of 0
means paused by default; its usable interval defaults to 5 minutes until overridden.
Resetting one override, or all overrides, restores the current environment defaults.
The environment Settings object stays unchanged; `poll_controls.py` owns effective
values, and the poller owns their application and scheduling.

Pausing interrupts normal and backoff waits immediately. A running cycle finishes
its metadata listing and registration but stops automatic submissions at the next
decision point. Queued and running audits continue. Resuming or changing the interval
interrupts the wait and schedules from now. Lookback and batch changes apply to the
next cycle; turning auto-audit off stops submissions at the next decision point.
`POST /api/polling/run` runs one cycle immediately, including while paused, and
returns the full cycle record with `updated`. It leaves pause unchanged and resets
archive backoff on success. Concurrent requests receive 409 `poll_running`; unavailable
polling receives 409 `test_mode` or `archive_disabled`. Manual cycles still honor the
pause on automatic audit submissions.

Each cycle uses the same Unix-second archive audit listing and metadata-only
`import_articles` as manual Import. The first window is `POLL_LOOKBACK_DAYS`
(default 7, range 1–30). Later windows start one day before the persisted successful
listing/import end, at least two days back but never beyond the lookback. A one-day
lookback caps that overlap at one day. Restarts resume from the database position.
Manual Import keeps its own `days` parameter. An overlapping manual import skips
the cycle with `import_in_progress`. Polling and Import continue beyond each
30-page chunk (100 rows per page), restarting page 1 with an upper date bound one
second after the chunk's oldest creation time. The overlap handles uncertain
archive date edges; audit IDs are deduplicated within each status. Each status has
a total budget of 300 pages. Related-removal workflow listings retain their
original 30-page behavior; one cut off by that limit counts as incomplete there
([workflow guide](workflow.md)).

Polling requires every page read to succeed. Each page must be an object with an
`items` list of objects; a failed page read retries that exact page once. Failed
or malformed listings register nothing, queue nothing and retain the sync
position. Failed reads report a fixed client state (such as `unreachable`,
`rejected` or `wallet_missing`); `archive_page_failed` is the fallback when the
client state is `ok` or `unchecked`. `archive_page_malformed` means a malformed
body or item. On the current contract, `archive_tabs_changed` means `counts` is
missing, is not an object, or has keys different from the five supported tabs.
`archive_total_mismatch` means a naturally ended chunk or tab received fewer
distinct audits than its first-page integer `total`, or a chunk handoff received
fewer audits above its boundary than the decrease in first-page totals requires.
These checks fail polling; Import
keeps readable rows but does not fill gaps. A chunk that cannot move its upper
bound (no usable creation times, or a full chunk within one second) keeps the coverage earlier chunks
proved; when the first chunk cannot move, there is no usable coverage. A cap with
no usable coverage reports `archive_page_cap` and also retains the position. Import keeps readable partial rows on these failures.

When the page budget is reached with usable coverage, polling imports all returned
rows, advances the position and continues automatic audits. The cycle remains
`ok` with a null reason. Its `gap` records the uncovered interval as
`{from, to, causes}` with cause `page_cap`; it starts no earlier than the saved
position, because the resume overlap before it was read already. Current listings
claim coverage only from one second after the last chunk's starting upper bound
(also when a later chunk stalls): without the next chunk's total, that final full
chunk cannot be verified, and audits created exactly at the handoff instant may
belong to it. Its rows are still returned, but its interval remains in the gap. Legacy listings retain coverage
from one second after the last chunk's oldest creation time.
A saved position older than the
lookback start records the interval from that position to the lookback start
with cause `lookback`; a lookback shorter than the resume overlap only trims the
overlap and opens no gap; contiguous intervals
from the same cycle merge with both causes. Gaps are saved atomically with the
position only after listing and import succeed. New cycles always include `gap`
(null when absent); older saved cycles default to null. Unknown saved cause labels
are omitted on read while their interval remains visible.

`polling.gaps` shows the newest 20 open gaps by insertion order, with `from`,
`to`, `causes` and `detected_at`. All open gaps remain stored. Manual Import fills
gaps only after its metadata import succeeds: a complete listing covers its whole
requested range, while a capped listing covers only its known covered suffix.
Covered gaps are deleted; partial coverage trims a boundary. If the imported range
lies strictly inside a gap, the older remainder is retained. The status view
refreshes after Import and after a cycle saves a gap; a failed refresh keeps the
last known list and retries on each later successful listing. Raising the lookback while a position is saved does not
backfill earlier time; use Import with the required `days` range to backfill.

After each archive skip the next wait doubles: twice the interval after the first skip, four
times after the second, up to one hour but never below the configured interval.
A successful listing resets the archive skip count, even if automatic audits are
then skipped because the queue is paused. Paused polling does not add archive skips.
Each cycle writes one log line with its outcome, reason label, counts and window
length. Listing failures preserve the client's specific failure state; unexpected
listing exceptions fall back to `archive_error`. Other cycle failures use `poll_error` and
the next cycle still runs. No upstream bodies or exception messages enter status
or logs. Listing counts include invalid/duplicate entries; `new` counts only
newly registered articles; `updated` counts changed metadata rows.
`GET /api/status` preserves `polling.last` and adds `polling.lookback_days`,
`polling.last_success_at` (ISO timestamp or null) and `polling.history`. History
holds at most 20 recent cycles, newest first: `started_at`, `finished_at`,
`outcome` (`ok` or `skipped`), fixed `reason` or null, `found`, `new`, `updated`,
`queued`, `unreadable`, `gap` and `history_error`. A failed history write sets
`history_error: true` on the cycle in `polling.last` and in-memory history without
changing its outcome or reason; that cycle is lost on restart. Older saved rows
default this flag to false. History still accepts the legacy `archive_incomplete`
reason, which new cycles never emit, and maps unknown saved labels to
`unknown_reason` without changing the stored rows.
Settings shows the lookback and history; Articles shows
the last successful sync when polling is enabled. While a gap is open, Settings adds
a "Sync gap" row: one gap's range and cause, or the gap count and oldest start,
with the Import days that reach back over the oldest gap (Import allows at most
90). History marks the cycle that found a gap. The lookback help says that raising
it does not read older articles. One log line per cycle contains
only outcome, fixed reason, safe counts and window days.
Both polling and manual Import persist metadata in a worker
thread under the shared import lock; candidate queries also run off the event loop.
Imports commit at most 100 listing rows per transaction, releasing the writer lock
and connection between batches so foreground reads and writes can proceed. URL
deduplication spans the whole listing and counts retain their existing meaning.
Earlier committed batches remain saved if a later batch fails; the poll window
advances only after the whole import succeeds. Each batch owns its session.
SQLite permits cross-thread connections;
in-memory SQLite uses one exclusively checked-out pooled connection rather than
sharing an active connection between sessions, so a store call on the event loop
waits for the import's current batch (at most 100 rows) to commit. In-memory
databases are for tests; no documented deployment uses one.
PostgreSQL uses its connection pool and transaction writer lock. Shutdown waits for
an in-flight worker operation before closing the store or releasing the import lock,
including a manual Import's write whose request was cancelled by a graceful-shutdown
timeout: the store closes only once the import lock is free.
Cancellation still exits the poller if that worker fails while shutdown is waiting.
A cycle cancelled at shutdown saves a skipped history row with reason `shutdown`
and a finish time before cancellation exits; a failed save sets `history_error`
and retains the row only in memory.

With `AUTO_AUDIT_ENABLED=true`, the store selects due automatic retries first,
ordered by retry time then article ref. Fresh live archive refs with no run follow,
ordered by numeric archive id (length, then id, then ref).
Archive ids increase as articles are detected, so this queues oldest detections first
even when a newest-first listing gives newer articles earlier local registration times.
The budget is `AUTO_AUDIT_MAX_PER_POLL` minus queued/running `poll` runs, keeping
that backlog at most N. At most N new runs are submitted in one cycle even if
older work finishes during it. Each cycle also allows at most N archive text reads
and 2×N candidate attempts outside cooldown, including failed or empty reads.
Candidates in cooldown consume neither a read nor an attempt. One in-memory
least-recently-tried queue orders all candidates. Due retries not yet read by this
poller take priority, in due order. Every other candidate (fresh articles and due
retries already tried) follows by its turn key, then numeric archive id and ref.
A newly seen candidate receives the current read counter as its arrival key;
each actual archive read increments the counter and assigns that higher key to
the candidate. Cooldown skips and reads skipped after waiting for a foreground
text-fill lock keep their keys and spend no read budget. Each cycle prunes turn
keys to current candidates; read membership lasts for this process.
With batch size one, a candidate waiting behind K unreadable candidates gets a
read within K+1 eligible cycles: later fresh arrivals cannot pass it. Other work
already ahead and newly due, untried retries can add to that wait; those retries
retain their explicit priority. A temporary
first-read failure therefore keeps its place ahead of later arrivals. Exceptions,
cancellation, archive refusal, pauses and budget exits retain completed read
turns. Restart loses this ordering and starts arrivals in numeric archive-id order.
A run of N unreadable texts can leave a cycle with nothing queued; later cycles
continue with the least recently tried candidates. Polling and refresh checks
read only current article identity and text; historical run payloads remain on
the API detail path.
Automatic audits wait while a fresh archive read says `removal_pending`. Text is stored,
but no run, retry attempt or cooldown is created, even for a due retry. The article
spends its read turn and is read again in a later cycle. Manual audits are unaffected.
The in-memory `waiting` count resets each cycle and appears only in the cycle log;
saved cycles and the API are unchanged.
The API log has one line per cycle with fixed labels and counts only: `outcome`,
`reason`, `found`, `new`, `updated`, `queued`, `unreadable`, `waiting`, `window_days`,
`decisions_checked`, `decisions_changed` and `queue_stop`, which says why queueing
ended: `batch_queued` (the budget was
filled), `batch_running` (earlier poll runs are still queued or running),
`read_limit` (the read or attempt bound was reached), `no_more_candidates`,
`auto_audit_off`, or the cycle's skip reason. The first failed read leaving the archive client unavailable
or rejected stops the sweep with its fixed failure reason; the completed read
moves that article behind older waiting work. An article read (exactly
`/articles/{id}`) returning 404 or 410 means the archive
answered (a 404 from the listing, a nested route such as `/articles/{id}/similar`
or another endpoint stays a failure): its client state remains `ok`, the article counts as unreadable, and
the sweep continues without archive backoff. Metadata import counts
and the successful import window remain saved. Queue pause allows metadata registration but skips
automatic submissions (`queue_paused`). After those queue checks and before budget
or candidate reads, a disabled model skips queueing with `model_disabled`; a failed
model discovery, or one that does not list every model the current workflow
uses (default and step overrides), skips it with `model_unavailable`. If the
model assignments change while the cycle reads archive text, the check runs again
before the next submission. Both are skipped cycles with
matching `queue_stop` labels; metadata import and its position still advance,
without archive backoff. Each candidate refreshes the latest archive
version through `fill_archive_text`, including when text is already cached, updating
changed title, text and version references without changing historical run inputs.
An empty or whitespace-only newest version falls back to the record's body,
then (on refresh) to saved non-empty text. Metadata and version references may
still update. The last readable body stays the audit input: an empty newest
snapshot usually marks the removal itself, which is what an audit checks. The poller then re-checks the article
and automatic attempt eligibility under the shared article lock before submission
with origin `poll`; the store checks eligibility again inside the run's own write.
An Import merging disqualifying history into a candidate prevents its automatic
run (the candidate is skipped, not counted as unreadable). Candidates that no
longer qualify are skipped before the archive read. Refresh saves new text and
titles for due retries as well as fresh articles. If a successful, manual,
cancelled or active run wins during the read, the refresh preserves the saved article. Historical
run inputs always retain the exact text and title each attempt audited.
The listing owns an article's title only until its first text read saves a
snapshot; from then on refreshes set it from the newest version, and Import keeps
it unless the article's URL changes.
Each failure decision (listing page, article text read, decision refresh) uses
that read's own outcome, not the client's shared archive label, which other
callers' reads (running audits) also update; Settings still shows that shared
label as the latest archive state. A failed refresh or missing text increments
`unreadable`, even when stale text is cached, and creates no run except for a due
retry without text (below). Failed reads share a
cooldown per ref/URL, including empty text: ten minutes initially, doubling after
each failure to a maximum of 24 hours. A readable result clears the failure count.
Deadlines and counts live only in memory and reset on service restart. An
article whose saved data cannot start a run (for example an unusable date) is
counted as `unreadable` and cooled down the same way, including growing waits for
repeated submit failures despite readable refreshes; the sweep moves on.

A live archive article (`ka-` ref and non-null archive id) receives one automatic
attempt plus up to three retries at +1 h, +24 h and +48 h from its first failure.
Only articles whose entire run history consists of failed `poll` runs qualify,
including `audit_failed`, `archive_text_missing` and crash `interrupted` failures. The next deadline is the
later of that fixed offset and one hour after the latest failure. This one-hour
floor prevents catch-up bursts after downtime, auto-audit being off, or old saved
failures. Four failed attempts leave the article finally failed locally with
`reason: retries_exhausted` and no next retry. A success of any origin, a manual
audit (including a manual failure), or a person's stop ends the schedule. Queued
and running work also has no retry state and cannot queue another attempt.
When the archive answers a due retry without the article's text (article gone, or empty
text and none saved earlier), the attempt is saved as a failed `poll` run with error `archive_text_missing`, no
steps and no output, so the schedule ends after four attempts. An unreachable archive, a
refused login or a refused read uses no attempt, and a first audit without text saves
nothing. Such a run does not count toward the failure streak.
Retry state is derived from saved runs and survives restarts without a new table.
Article list and detail expose nullable `retry`: `state` (`scheduled` or
`exhausted`), `attempts`, `max_attempts` (4), nullable `next_retry_at`, and nullable
`reason` (`retries_exhausted` only on exhaustion). Retries obey the same readiness,
batch/read budgets, archive binding, text refresh and cooldown rules as fresh work.
Failed and retrying audits never go to karakutu. Manual audits may still re-run
articles. Automatic submissions capture the current workflow and
use the normal engine, including real model/search calls when configured; they
never write to the archive.

A saved poll run waits `queued` while the current workflow models are unavailable,
checking every 60 seconds before it takes a concurrency slot, so a slow or
missing model server never holds a slot. An answer older than five seconds when
the slot frees (the run waited behind other work) gives the slot back and probes
again. A disabled model (including test mode)
does not block execution. If a poll run raises or produces `AUDIT_FAILED` and the
models that run used (its captured workflow's, not the current assignments) are
not all listed at that point, it returns to
`queued`, clearing partial steps and model metadata but keeping its input and
workflow. Before every start, including after a re-queue, the workflow ID must
still match; otherwise the withdrawal rule above applies. Each run can re-queue
for this failure at most three times within a process; the next failure is
recorded normally. These continuations resume the same run, so they do not create
another automatic attempt.

#### Runs lost in a database outage

When a database call of a poll run fails because the database cannot be reached or
used (a lost connection, a refused or timed-out statement, a full or locked database),
its task ends and the row stays `queued` or `running`. This records no failure,
however often it happens: it uses no automatic attempt and does not count toward the
failure streak. Every 60 seconds the service looks for active poll rows that have no
task and restarts them, whether or not polling or auto-audit is on. A lost run starts again from its saved input, with its
partial steps cleared, under the same workflow and readiness rules as any queued poll
run; a result that could not be saved is computed again. A run that still has a task is
never started twice, and a scan that meets a stop request waits for the next one. If the same run is lost again after it had started, its next restart
comes no sooner than 2 minutes after the last one, then 4, 8 and so on up to an hour, so
it cannot keep the model busy. These waits live in memory. A graceful shutdown returns
lost runs to `queued` when the database is usable.
A lost run whose saved input or workflow cannot be read is closed as `interrupted`.
Two limits remain. If the database is still down at shutdown, nothing can be saved: the
next start cannot tell a lost `running` run from a crash, records it as `interrupted`, and
that uses one attempt. If the connection breaks after a result was committed but before
the service hears so, the result stands but is not counted in the in-memory streak.
A database error that would happen again on every try (for example an invalid or
oversized statement) is an ordinary failed attempt instead. Manual and benchmark runs are
not restarted: one hit by an outage is recorded as failed if the database answers again
in time, and otherwise keeps its last status until a person stops it or the service
restarts. Test mode never restarts demo rows.

At three or more distinct articles failing in the current poll failure streak, at
least one of them on its first automatic attempt, the poller attempts to turn auto-audit off through a saved settings override.
The same write saves the reason in the same row, and `auto_audit_pause_reason` then
reads `repeated_run_failures`; a failed write saves neither, stays silent, and the
next failed run retries. If auto-audit is already off, no write or
new pause reason is made. The threshold check and disable write share the controls
lock with enable requests, so an enable reset supersedes a pending failure pause.
Retries count toward that streak, but each article counts at most once per streak, and
failed retries alone never switch auto-audit off: after a restart several may be due at once.
A successful poll run resets the count and article set; waiting/re-queued runs,
operator stops and manual/benchmark runs do not affect it. Turning auto-audit on
again resets the count and article set. Each article is counted once even if
the disable write fails. The count and article set live in memory and reset on
restart; the saved off override and its reason survive. The reason goes away when a
person saves auto-audit, on or off, or resets it; saving or resetting only other
settings keeps it. The candidate read order also
lives in memory and resets on restart.

Registration adds no text storage. Opening or auditing loads only the latest
version's text; successful lazy reads still happen once per ref/URL, while automatic
submissions always require a fresh read. Default archive evidence remains
summaries and hashes, with full bodies only for `RECORD_FULL_EVIDENCE=true`.

`GET /api/status` includes `polling`: `enabled`, `interval_minutes` (0 when off),
`auto_audit_enabled` (false when polling is off), nullable
`auto_audit_pause_reason`, `auto_audit_max_per_poll`, and
`last` (null until a cycle finishes). `last` holds RFC 3339 `started_at` and
`finished_at`, `outcome` (`ok` or `skipped`), `reason` (a fixed label or null),
`found`, `new`, `queued` and `unreadable`. Counts remain visible on a partial failed cycle.
`last`, the failure counter and candidate read order reset on restart; the sync
position, saved controls, pause reason and 20-cycle history persist.
Status also includes `polling_enabled` (the requested schedule state), `paused`,
`running` (a cycle currently holds the lock), `next_poll_at` (ISO timestamp or null),
`reason` (`test_mode`, `archive_disabled` or null), and `source` (one `env`/`ui` entry
per setting). Existing `enabled`, interval and auto-audit fields retain their off-state
meaning. Settings displays the controls and history; Articles continues to offer
manual selection and Run audit.

### Schema changes

`db.py` maintains ordered `MIGRATIONS`: SQLite stores the version in `PRAGMA user_version`;
PostgreSQL uses a singleton `schema_version` table. Version 1 marks the original schema; version 2 adds prompt tables; version 3 adds `model_assignments`; version 4 adds `articles`, `runs.article_ref` and the article/activity indexes, then backfills existing runs. Migration 3 was already allocated, so articles use 4 without changing applied migrations. Version 5 adds nullable, unused `seq` columns to existing SQLite append-only activation
and assignment tables and widens unbounded archive metadata on PostgreSQL.
Version 9 adds the article decision fields and append-only
`archive_decision_changes` table. Fresh PostgreSQL tables generate `seq` with `Identity()`. A fresh database creates all tables at the latest version. Existing databases (including unversioned databases at version 0) apply each pending migration and version bump in one transaction, then create any new tables. Failures roll back that migration, including transactional DDL on either backend, and leave the last successful version. Databases newer than the code are refused.

Every migration runs under the global transaction writer lock: `begin_write` uses
SQLite `BEGIN IMMEDIATE` or PostgreSQL `pg_advisory_xact_lock` with one fixed application
key. The same lock protects article check-then-insert, import, prompt version numbering,
activation and model assignment/snapshot transactions. It serializes these writers until
commit or rollback. It does not coordinate the in-process execution queue across replicas.
`insertion_order` preserves SQLite rowid ordering and uses PostgreSQL `seq` for activation
and assignment selection, so timestamps and random IDs never select the newest row.

For every schema change, add a numbered migration; never edit an applied one. Test upgrades with retained rows, repeat startup, and failure rollback. JSON fields allow evidence formats to evolve without routine column migrations. Back up data before upgrading. Use a consistent SQLite backup (the SQLite backup API, or stop the service first); copying only a live `.sqlite3` file can omit WAL data.

Migration 10 adds `poll_gaps`, with UUID identity, portable insertion order,
interval bounds, JSON causes and detection time. Position and gap writes share
one transaction; Import trims gaps under the same writer lock. Open gaps are
retained until filled, even when more than 20 exist; status shows only the newest 20.

Migration 11 adds `archive_identity`: integer primary key `singleton` (always 1),
Text `address_key` and String(40) `adopted_at`. Adoption uses the writer lock and
preserves existing articles, decisions and poll positions.

Migration 7 adds `poll_setting_overrides` with a setting-name primary key and a
JSON scalar value. Updates and resets use the existing transaction writer lock;
prior article data, poll history and sync positions are preserved.

Migration 13 adds the nullable String(40) `reason` to `poll_setting_overrides`: why
the service saved that value itself. Existing rows keep null, because an earlier
version did not save who switched auto-audit off.

Migration 8 adds `search_usage` with a composite provider/month primary key and
an integer count on both dialects. The same writer lock protects quota checks
and increments, including first inserts. Attempts remain counted on failure;
open-breaker, per-run skips and cap denials reserve nothing. No query strings,
results, keys or request URLs enter this table.

### Article identity and history

`articles.ref` is `ka-<archive id>` for a newly imported archive article, otherwise
`u-<first 16 SHA-256 hex characters of normalized URL>`. Normalization strips outer
whitespace, lowercases scheme/host and drops the fragment; path and query retain their
case and spelling. The normalized URL has a unique index, and non-null `archive_id`
values have a partial unique index. An existing `ka-<id>` row is canonical when that
archive ID is imported again, including when its URL changes. `ref`, `source`, `host`,
`published_at`, `removed_at`, `archive_id` and `language` are Text because archive input
has no length bounds; `runs.article_ref` is also Text. Version 5 widens these on PostgreSQL;
SQLite already accepts arbitrary lengths and needs no physical width change.
`created_at`/`updated_at` are String(40), and `category`/`origin` String(20).
URL, title and content are Text; nullable `snapshot` is JSON (`json` on PostgreSQL)
containing version titles, check dates and hashes, never duplicated full text.
Source, publication/removal dates, archive ID and language are nullable.

Migration 6 adds singleton `poll_state` (the last successful metadata sync end),
`poll_cycles` (20 retained cycle records in insertion order), and nullable
`articles.detected_at`. Import stores the archive audit's `created_at` as the
normalized UTC detection date. Existing rows without it fall back to their local
registration time until imported again. Articles sort by detection date newest
first, falling back to registration time; running another audit does not reorder
the ledger. Removal dates retain their separate archive-check meaning.

Migration 4 processes runs in batches of 500 in creation order (SQLite insertion
order breaks ties), creates one article per normalized URL, and links runs with batch
updates. It extracts URL/title/publication metadata with SQLAlchemy JSON indexing and reads content only
for the first run of each new article. The first run supplies title, content and category.
The migration also backfills `search_text`, a text column containing NFKC-normalized,
Unicode-casefolded title, source, host and URL, separated by spaces. Article inserts and
updates maintain this value. Historical run inputs and workflow snapshots do
not change. Every submission route creates or selects its article in the same database
transaction as the run insertion. Subsequent runs retain the original article text;
each run still preserves its own submitted input. `runs.article_ref` is a nullable,
indexed plain column; the composite `(article_ref, created_at)` index supports history.

## Demo data (test mode)

Seed a test database with `uv run python scripts/seed_demo.py --db data/audit-test.sqlite3`,
or pass `--database-url sqlite:///data/audit-test.sqlite3`. The Python entry point is
`audit.demo.seed(database_url)`; test mode calls it on every start. It performs no
network/model calls and prints counts only. Exit 0 means seeded (or already seeded).
Demo data stays SQLite and test-mode only: live startup refuses any database, SQLite or
PostgreSQL, that holds a demo workflow, and the SQLite-to-PostgreSQL copy refuses a test
or demo source.

Only a test database is accepted: a file named `*-test.sqlite3`, a path under `data/demo/`,
or a database that already holds the demo workflows (`wf_demo_*`). The resolved path counts,
so a test-named symlink to `data/audit.sqlite3` is refused. The marker is read without writing and is trusted only while no non-empty `-wal` or `-journal` sits beside the file. Anything else, and SQLite URI
options, are refused before a byte is written (non-zero exit). Seeding restores the rows with
fixed demo IDs (`wf_demo_*`, `run_demo_*`, `rx_demo_*`, `pv_demo_*`, `pa_demo_*`;
articles use `origin=demo`) and timestamps, so reseeding is
idempotent; other rows in the test database (the API's own workflow, runs submitted in test
mode, reactions added to demo runs) are never touched.

**Startup order:** the API lifespan calls `store.interrupt_incomplete()`, retaining
queued poll runs and marking all other queued/running records failed with
`interrupted`. Poll runs still running after a crash count as failed automatic
attempts in the retry schedule.
Test mode seeds **after** that line, so every start restores the demo queued and
running rows. Once the workflow, submission path and poller exist, startup resumes
only the queued poll IDs returned before seeding, using each run's captured input
and stored workflow definition. Execution first waits for current model readiness,
then withdraws stale workflow runs as described above. Missing snapshots or invalid
stored inputs fail safely with `interrupted`; freshly seeded demo rows are never
resumed.

Prompt defaults are synced before demo seeding, including when using the standalone
script. Three append-only demo versions extend the source texts with short, clearly
fictional paragraphs: relevance v2 and v3, and web search v2. Their IDs start with
`pv_demo_`; origin is `api`, with invented editor names and fictional-change notes.
Version numbers follow any versions already present, so these v2/v3 labels describe
the story rather than guaranteed database numbers. Five `pa_demo_` activations, in
insertion order, select relevance v2, web search v2, relevance v3, and then restore
the selection that was active after the standard default sync. Dates span
October/November 2026. Seeding first runs that default sync, the same one every API
startup runs (an updated source default replaces an active default exactly as on a
normal restart); the demo history then never changes which prompt version is active.
On a fresh test database the active set therefore equals the source defaults and the
current workflow fingerprint is unchanged by the demo history; on an existing test
database an operator's selection stays active. The demo activations are appended
all-or-nothing, only when none exists yet, so reseeding (even over a partly removed
demo history) adds no activation.

The three demo snapshots use the current format 3 definition, with exact prompt
texts: `wf_demo_v1` has all source defaults, `wf_demo_v2` uses relevance v2, and
`wf_demo_v3` uses relevance v3 plus web search v2. Their IDs are fixed fictional
labels, not content fingerprints. Each snapshot records `demo-model-small` for
classification, relevance and related removals, and `demo-model-large` for source
and web search. Step model names and simulated call records agree with that mapping;
similarity and any step without a model call have `model: null`. No current model
assignments are seeded or changed. Upgrading an older seeded database refreshes
only demo-owned workflow snapshots and runs in place and appends the missing demo
prompt history; non-demo snapshots, versions, activations and run inputs are retained.

The Python dataset contains 28 clearly marked fictional runs, three workflow snapshots,
eight invented reviewer reactions and 19 articles. Runs of the same case across workflows
share an article. Three articles have fictional November 2026 publication/removal dates,
outlet names and content but no runs, allowing first-audit testing. All demo articles
include source and removal metadata; counting identifies them by `origin=demo`.
`GET /api/articles?status=not_audited` lists the three never-audited articles on a fresh
test-mode startup. `POST /api/articles/{ref}/audit` starts a first audit or re-run
through the offline `DemoEngine`, including demo articles in the `live` category.
In both run modes, article audits follow the normal token rules: they need no token
unless one is configured; with a configured token, missing/wrong bearer credentials return 401. Existing
queued/running demo examples still return 409 `run_in_progress` until completed,
interrupted or cancelled. Every new run keeps its own history and captured workflow/prompts/models.
Articles without a scripted case select an existing demo scenario deterministically
from their normalized URL-derived ref; all output is explicitly simulated. No model,
search, archive or Karakutu call occurs. Archive import returns 409
`archive_unavailable` in test mode, and lazy archive enrichment never runs.
On upgrade, reseeding repairs origin/source/removal/publication metadata only for
rows whose ref matches the demo URL ref and whose linked runs all have the literal
`run_demo_` prefix, or rows with a demo URL and no runs. Rows with non-demo runs keep
their metadata. Six labelled benchmark cases repeat across versions with
3/6, 4/6 and 5/6 matching expectations; the latest ribbon-column miss intentionally remains
for review. Coverage includes all eight verdicts, both red flags, measured and partial moves,
independent copies, a live original, low interest, a related-removal override, invalid model
output/retries, model-disabled failure, interrupted and person-stopped work, running/queued records, and API and
webhook live-category examples. Stored snapshots contain small fabricated source excerpts
for version comparison. All article text and evidence are invented; reserved hosts cannot
represent real sources. `synthetic` retains its production meaning of model disabled.

## API

The generated [OpenAPI contract](../openapi.yaml) (YAML; the running API still serves it as `/openapi.json`) documents validation schemas and endpoints; regenerate with `uv run python scripts/export_openapi.py`. The TypeScript client is kept aligned through the same documented route shapes and integrated browser checks.

| Method / path | Purpose |
| --- | --- |
| `GET /health` | Minimal local liveness and the run `mode` (`test` or `live`). |
| `GET /api/status` | Run `mode` and model/search/read/live posture; `search_provider` identifies configuration; `search` is the safe current search state; `archive` is the safe current archive state and `archive_reads_enabled` remains the configuration boolean; `writes_enabled` is always false for archive writes; `prompts_editable` reports whether a token is configured; `model_provider` and `response_format` identify the inference profile. |
| `GET /api/polling/settings` | Effective polling values, environment defaults and sources. |
| `PUT /api/polling/settings` | Partial override update; strict booleans/integers, ranges above; unknown fields and null values return 422. |
| `POST /api/polling/settings/reset` | Body `{ "names": ["interval_minutes"] }`; missing body, empty object or empty names resets all. Unknown names return 422. |
| `POST /api/polling/run` | One immediate cycle; 409 `poll_running`, `test_mode` or `archive_disabled`. |
| `GET /api/models` | Provider chat-model names (`available`), safe `error` code or null, resolved `default`, and per-step `override` (nullable), `effective` name and `source` (`config` or `api`). |
| `POST /api/models/steps` | Assign `{step, model: <name or null>, author, note?}` for new runs; return step/override/effective/source and `workflow_id`. |
| `GET /api/prompts` | List the six prompt names, stages, active summaries and version counts. |
| `GET /api/prompts/{name}` | Active text, required tokens, versions and activation history (newest first). |
| `GET /api/prompts/{name}/versions/{version}` | Read one immutable version with text. |
| `POST /api/prompts/{name}/versions` | Create a version with `{text, author, note?}`; 201, without activation. |
| `POST /api/prompts/{name}/activate` | Activate `{version, author, note?}`; return active summary and workflow ID. Already active is a no-op. |
| `POST /api/prompts/{name}/rollback` | With `{author, note?}`, restore the previously active distinct version and return its workflow ID. |
| `GET /api/prompts/{name}/diff?from=<v>&to=<v>` | Unified diff preserving line endings. |
| `GET /api/workflow` | Current immutable workflow snapshot. |
| `GET /api/workflows/{id}` | Snapshot used by a historical run. |
| `POST /api/benchmarks/runs` | Submit a benchmark, return 202 and its lean queued `AuditResult`. |
| `GET /api/articles` | Paginated articles, newest detection first, with latest audit status/verdict and run count. |
| `GET /api/articles/{ref}` | Stored content, archive metadata/links and newest-first run history with computed summaries; unknown refs return 404. |
| `POST /api/articles/{ref}/audit` | First audit or re-run; 202 `AuditResult`, origin `article`; preserves every previous run. |
| `POST /api/articles/import?days=30` | Read archive audit listings and upsert local article metadata; 200 `{imported, updated, skipped}`. |
| `GET /api/runs` | Filter/paginate by category, origin, status, verdict and workflow ID. |
| `GET /api/runs/{id}` | Read the lean `AuditResult`; full review data requires `/details`. |
| `GET /api/runs/{id}/details` | Read full `RunDetail`, including input, output, steps, evidence and model calls. |
| `POST /api/runs/{id}/cancel` | Stop a queued/running audit; return 200 `AuditResult`. |
| `GET /api/queue` | Queue pause flag, concurrency limit and oldest-first running/queued run IDs. |
| `POST /api/queue/pause` | Hold queued and new submissions; running audits continue. Return `QueueState`. |
| `POST /api/queue/resume` | Release queued work; return `QueueState`. |
| `POST /api/queue/cancel?include_running=false` | Stop queued audits; optionally include running audits. Return `{cancelled: [run IDs]}`. |
| `GET /api/runs/{id}/export` | Download the full local review record, including exact transcripts. |
| `POST /api/runs/{id}/reactions` | Append `agree`, `disagree` or `needs_review`, reviewer and note. |

Run submission accepts `removed_article: {url, title, content, published_at?}`, `similar_articles` (up to five), optional `label`, and optional `expected_verdict`. Poll `GET /api/runs/{id}` using the returned `run.id` until `run.status` is `succeeded`, `failed` or `cancelled`. `AUDIT_FAILED` is a failed execution, not a substantive finding.

`GET /api/status` includes `model_state`: `disabled` when model use is off or
the service is in test mode, `ready` when all current workflow models are listed
by the provider, and `unavailable` otherwise. Model-list requests have a ten-second
timeout. The API starts even when `MODEL_NAME=auto` cannot resolve a chat model;
discovery retries after 10 seconds, doubling the delay up to 300 seconds. Until
resolution, the workflow retains `auto`; successful discovery saves a new snapshot
with the resolved model and current prompts and step assignments.

When `model_state` is `unavailable`, `POST /api/articles/{ref}/audit` and
`POST /api/benchmarks/runs` return HTTP 503 with
`{"error": {"code": "model_unavailable"}}` and create no run. Article audits
check this after confirming the article exists and before reading archive text.
Disabled models retain synthetic runs recording that the model is disabled;
test mode remains offline with its demo engine.

Every `AuditResult` carries `experimental: true` (results go live marked experimental;
`run.workflow_id` names the producing workflow). It does not say whether a person must
check the article: `needs_human_check` belongs to the run and article rows below. See
[what each verdict means](audit-record-schema.md#what-each-verdict-means).

### Run and queue controls

Runs move from `queued` to `running`, then `succeeded` or `failed`. An operator
can stop either active state with `POST /api/runs/{id}/cancel`. Unknown IDs return
404; an already terminal run returns 409 `{"error":{"code":"run_not_active"}}`.
If completion wins the race, the real result remains saved and cancellation returns
that 409. Successful stops retain all steps already recorded, set `finished_at`,
clear verdict/output and return error code `cancelled` with the message:
"A person stopped this audit before it finished. Submit a new run to retry."
Cancelled is a lifecycle status, never a verdict or a finding. Terminal records
cannot be overwritten by late starts, completion or failure writes.

`QueueState` contains `paused`, `max_concurrent_runs`, `running` and `queued`.
The ID lists come from saved statuses, oldest first, including active demo rows.
Pause prevents queued runs from taking a slot, accepts new submissions as queued
and lets running runs finish. Resume reopens the gate. Pause is process-local and
resets on restart. Queued poll runs resume only while their captured workflow ID
matches the current workflow; stale queued runs are withdrawn as described above.
Graceful shutdown returns active poll work to queued. Crash-interrupted running
poll runs and incomplete manual/benchmark runs become `failed` / `interrupted`.
Bulk cancellation considers the active IDs at request time and reports only runs
successfully stopped; completed results are preserved. Queued demo seed rows can
also be stopped even though they have no in-process task (demo reseeding restores
them on restart). These routes use the existing bearer and browser-origin guards.

The Runs page shows queue counts, Pause/Resume and a confirmed Stop queued action.
Run detail and active ledger rows share the reusable confirmed Stop audit button. Cancelled
runs show a neutral status and no verdict chip; unrecorded steps remain pending.
The shell indicator links to the Runs controls and shows counts, Queue paused or
Idle on every page. Queue reads poll every 1.5 seconds while queued/running or
paused, and every 30 seconds while idle, when the tab is visible. Successful
controls refresh queue reads immediately. Token/service epoch changes clear old
queue data and restart reads; Refresh also reloads the queue.

### Article reads and audit submissions

Both `GET /api/runs` and `GET /api/articles` accept the optional boolean
`needs_human_check` filter. Their rows include `needs_human_check` and
`needs_human_check_reasons`: the `POSSIBLE_CENSORSHIP` or `INCONCLUSIVE` verdict
code first, then flag codes. Only succeeded runs with a result can raise this
alert. A run row describes that run. A row in `GET /api/articles` takes the alert
and its reasons from the article's latest succeeded run, so a flagged article keeps
them while a re-run waits or runs, and after one fails or is stopped; only a newer
succeeded run replaces or clears them. Its status, verdict and time are still those
of the latest run, so `INCONCLUSIVE` can be a reason while `latest_verdict` is null.
`GET /api/articles/{ref}` describes the latest run only, alert included. While that
run is unfinished, failed or stopped and the latest succeeded run raised an alert,
`earlier_alert` names that earlier run: its `run_id`, `created_at` and `reasons`.
Otherwise it is null. The article page shows it as "An earlier audit still needs a
person", with a link to that run. A failed or retrying automatic audit never raises an alert:
its article row shows the state through `retry` instead. Each list response includes
`needs_human_check_count`, counting alerts matching all other active filters
before pagination and ignoring the needs filter itself. False is not a clearance.

`GET /api/articles` accepts `status`, `verdict`, `category` (`live` or `benchmark`,
omit for both), `q` (at most 200 characters), `limit` (1–200, default 50) and `offset`
(nonnegative). Search normalizes `q` with NFKC and Unicode casefolding, then matches
a literal substring of the stored `search_text` over title, source, host and URL.
Non-ASCII case variants match consistently; percent, underscore and backslash are
escaped as literal characters. Results sort by newest archive detection date
(the audit listing's `created_at`), falling back to local registration time; refs
break ties. `total` counts all filtered matches before pagination. A SQL window query selects the latest run
and the latest succeeded run's alert, and counts runs, without reading their input/output/step JSON. Run ID breaks ties
between equal creation timestamps.

Statuses refer to the latest run: `not_audited` means no runs, `in_progress` means
queued/running, `audited` means succeeded, `failed` means failed, and `cancelled`
means stopped by an operator. Verdict filters also match only that latest run. `AUDIT_FAILED` is a failed execution, never a finding.
`ArticleSummary` includes ref/title/source/host/URL, publication/removal dates,
category/status, latest run ID/status/verdict/time and run count. `ArticleDetail` adds
content/language/archive ID/snapshot, `links.original_url`, nullable `links.archive_url`
(always null until a public archive page base is configured), and runs newest first.
Archive connection URLs are never exposed as reader links. Each history entry
contains ID/status/verdict/timestamps/origin/category/workflow ID/label and summary.

The article audit route uses the saved URL/title/content/publication date, no similar
articles, the article's category, and origin `article`. Benchmark re-runs inherit label
and expected verdict from the latest benchmark run. Submission uses the same current
workflow/prompt/model capture and task bookkeeping as other run routes. An app lock
serializes article submissions; the database writer lock checks for **any** queued/running
run and inserts atomically. A conflict returns 409
`{"error":{"code":"run_in_progress","run_id":"<existing id>"}}`.
Missing content returns 422 `{"error":{"code":"article_has_no_content"}}`;
unknown articles return 404. All article routes pass through `RequestGuards`:
configured tokens are required (missing/wrong gives 401), writes reject untrusted
browser origins (403). Article audits in either category follow these normal token
rules in both run modes. Local article audits and benchmark submissions need no token
when none is configured; non-loopback binds or allowed hosts require a token at startup.
Test-mode article audits use the offline engine, as described above.
Lazy archive fill stores text only if the article still has the URL and archive id it
was fetched for; a response that arrives after a concurrent import moved the article is
dropped, and the next detail read fetches again.

Both run detail/export and article run history compute `summary` on read, never
persist it. `RunStory` contains verdict, fixed verdict label/headline, up to three
short factual sentences (first a clear sign of a block from the archive search, then the
flags), step lines, failed/skipped titles and a human-review
note. Step names, titles and order come from the workflow saved with the run; a
recorded step it does not name follows with a readable name, and a workflow without a
step list leaves just the recorded steps. Long findings are available separately and
are never pasted into the summary. Step lines retain stored explanations (at most 500 characters,
including an ellipsis when truncated), stored skip reasons, outcomes and execution
status; a running audit marks the next unrecorded step running and subsequent steps
pending. Queued runs have pending steps. Failed executions without a verdict receive
the audit-failed story. Every substantive verdict says: "This is not a finding of
censorship; a person decides." Failed/in-progress stories have no review note.
Cancelled runs have verdict label "Stopped by a person" and headline "A person
stopped this audit before it finished. This is not a result." Their verdict and
human-review note are null, with no such sentences. Reached steps retain their
recorded status, except a failed step with `output.details.error_type` equal to
`CancelledError`: its story status is `stopped`, with neutral UI label "Stopped",
and it is omitted from `failed_steps`. Exact stored step records remain unchanged.
Unreached steps are `pending`. Test-mode cancellation interrupts the demo step
delay and keeps already-emitted steps; the seed includes one cancelled example.
The run-list metadata schema is named `RunSummary`; its existing fields are unchanged.

### Private step records

Run details and export retain permissive step input/evidence JSON, accepting both
historical cumulative records and new lean inputs by name. Article-reading inputs
refer to `run.input.removed_article`, with URL, title, publication date, character
count and content SHA-256. Classification stores a catalog count/byte/hash summary;
other steps record only their own dependencies, never full earlier stage objects.
Skipped inputs carry the reason. See [the step contract](workflow.md#exact-review-record).

By default archive outputs are byte/hash summaries plus item counts or article
identity and text length/hash. Fetch events retain requested URLs and page metadata,
text lengths/hashes and dead/unreadable reasons. Search events remain unchanged.
An archive search keeps its query (the headline, the article's first long sentence or a few
names from its text) and only the count and ids of its answer, in both recording modes.
`RECORD_FULL_EVIDENCE=true` restores the other private archive/fetch evidence bodies;
inputs stay lean. Exact model requests/messages, parsed output and usage are always
retained. The review panel shows Step input beside exact system/user messages.
Article text stays in the run request and exact model prompts, without extra copies
in default step inputs, evidence or details, apart from those queries and the
first 300 characters of a saved copy that starts with a block notice. No database migration or response
schema change is needed; historical runs keep their saved shape. The portable audit
record and computed run story continue reading output fields, not step input state.

### Search status and evidence

Status `search` is one of `disabled`, `unchecked`, `ok`, `degraded`, `unreachable`,
`rejected`, or `capped`, with no URL or upstream error text. Test mode always reports
`disabled` offline. API providers report remembered health without spending a
query; any 4xx marks them `rejected`, and a later successful query restores `ok`.
SearXNG status probes `/healthz` with a two-second bound and a 30-second cache.
Any HTTP answer proves reachability but cannot clear degradation or rejection
learned from a real search query. Settings labels unreachable search as down,
rejected search as refused, and capped search as monthly cap reached.
`degraded` means a query returned no usable hits and reported unresponsive engines; only engine names are retained, never upstream reasons.

New web-search evidence and step `details` include `search_queries` (queries
attempted, including the source step's cited-outlet lookup), `search_queries_failed`,
`search_disabled`, `web_hits`, `archive_candidates`, and `cited_source_leads`.
The three candidate counts partition the merged,
de-duplicated, capped list; an archive candidate independently returned by web
search retains its existing upgrade to web evidence. `hits_searched` remains
the merged total for saved-run and audit-record compatibility. Historical records
stay unchanged; absent new counts are not inferred as web hits in the UI.
Demo counts describe simulated queries, never real network calls.

When web search is disabled and the web-search step runs (it is skipped when the
removed URL is live or the article is of low interest), the verdict's findings (after any
clear sign from the archive search) and the step's `details.reasoning` start with
"Web search is disabled, so the web was not searched. Only similar-article leads (2)
and cited-source leads (0) were available." The counts reflect the available leads.
This takes precedence over failure notes. An INCONCLUSIVE verdict then adds
"With web search disabled, only archive and cited-source leads could be checked, so
this inconclusive result does not mean the story is absent." If live pages were
read, the usual top-results recall caveat is left out. If every lead was unreadable,
both say no readable page came back from the earlier leads, not that
search quality failed. The step's own sentence says in plain words that the web was not
searched, that the search failed, or that part of it failed.

The same two texts prefix total failure with "Web search failed: all
3 search queries failed, so the web was not searched. Only similar-article leads (2)
and cited-source leads (0) were available." Partial failure says "Web search was
degraded: 1 of 3 search queries failed, so part of the web was not searched." When
any query failed, an INCONCLUSIVE verdict adds "With search degraded, this
inconclusive result may only mean the story could not be fully checked, not that it
is absent." The verdict itself does not change. Page counts distinguish similar-article leads, cited-source leads
and search hits. When the web-search model then fails as well, the step stays failed
and the audit `AUDIT_FAILED`, but the step keeps these counts, its sentence says the
search failed and the findings still carry the search note. A search answer without a `results` list counts as a
failed query. API answers with non-empty hits but no usable HTTP(S) URLs also
count as malformed failures. API requests have a 20-second overall deadline and
a 2 MiB body cap that also bounds gzip-decoded bodies (other encodings are
refused); deadline failures are `unreachable`, oversized or undecodable bodies
are `rejected`, and both are remembered for the audit. These descriptions do not
change verdicts, thresholds or prompts.

### Read-only archive import and detail enrichment

The read-only client supports Karakutu Server 0.2.81-beta (legacy, production)
and 0.2.92-beta (current). Each client starts with an unknown listing contract.
It first requests `/audits` with legacy `view=public` and an integer `status`,
the date window, page, page size 100 and descending `created_at` order. Legacy
also accepts `tab` and defaults to `view=workflow`, returning HTTP 200 inbox
rows with `audit_status` instead of public audit rows with `status`. Starting
with legacy parameters avoids mistaking that workflow view for the current
contract; a current archive rejects those parameters with HTTP 422.

Each listing call keeps its own contract and request outcomes, independently
of concurrent listings and article reads. HTTP 422 triggers one fallback on
that page while the call has no accepted contract, or on its first request
with a cached contract. A cached current contract also falls back when a
legacy workflow response is recognized, including an empty inbox's legacy
tab counts. An accepted HTTP 200 body selects and caches the contract and
restarts its partitions. This lets a client heal after an archive upgrade or
downgrade in the same call. Against a stable current archive, sequential
calls incur one HTTP 422 per client lifetime; concurrent first-use calls
each negotiate independently. Later calls use cached tabs.
If neither contract answers, an unknown contract stays unknown and the
existing failure reason applies. Polling still retries a failed page once,
using the fallback parameters if that request failed; the retry does not
repeat the contract fallback. A fallback current body that is a legacy workflow
view is rejected on both the first attempt and retry, without caching it.

Current listings read every tab, without a status filter: `to_review`,
`in_progress`, `ready_to_publish`, `republished`, then `closed`. Tab membership
is undocumented, so the client de-duplicates audit IDs across tabs, keeping
the first observation. Each accepted current page must have a `counts` object
with exactly those five tab keys, or the listing reports `archive_tabs_changed`.
Counts values are not compared with rows because their date-filter behavior is
unknown. Each chunk of a tab is its own window: when it ends naturally (a page
with fewer than 100 items), the integer `total` on its page 1 must not exceed the
distinct audits received across its pages (repeated pages count once; cross-tab
de-duplication is separate), or the reason is `archive_total_mismatch`. The
first chunk's total covers the whole tab window, so when the tab's last chunk ends
naturally, the distinct audits across all its chunks must also reach that total.
At a continuation handoff to boundary `b`, the decrease between the two chunks'
first-page totals counts the rows the next window no longer lists. The preceding
chunk must have received at least that many distinct audits created after second
`b`, plus those created exactly at `b` when the next chunk's first page
(newest first) does not list that instant again; otherwise the listing reports
`archive_total_mismatch` and stops that tab. An archive whose `date_to` is
inclusive re-lists the boundary second, so those audits count for the next window
and cannot vouch for missing rows above it. Rows without an ID or usable creation
time count above the boundary so uncertain rows cannot cause a false failure. The handoff check is skipped if either total is not an integer; natural-end
checks still apply wherever their first-page total is an integer.
Legacy listings continue to iterate the requested
integer statuses. Page caps, continuation chunks and coverage diagnostics
apply independently to each tab or legacy status. Current status strings map
to the existing stored codes: `pending` = 0, `skipped` = 1, `in_review` = 2,
`investigated` = 3 and `published` = 4. Publisher objects become their display
name, falling back to their slug; legacy publisher strings pass through.

Article and similarity reads accept either response shape independently of
the listing contract. Current article reads nest identity and metadata under
`article`, with body text in `latest_version.news_text`; the client projects
them onto the existing article fields and maps version `id` to `details_id`.
Nullable text becomes empty text, and expanded checks remain at the top level
for removal-date detection. Current similarity responses use `items`, with
each candidate under `article` and its scores alongside it; legacy responses
use flat `articles`. A malformed similarity item is skipped individually.
By-article audit reads also normalize string statuses to the stored integers.

Current listing items have no `updated_at`. Their initial decisions can be
imported, but once a dated decision revision is known, an undated listing
cannot replace it. Later dated revisions come from by-article decision reads:
undecided and unknown articles are re-read at most daily, decided non-censored
ones at most weekly, oldest check first, within ten reads per cycle. Both groups
require a succeeded live run or a failed live poll run. Keeping legacy support
matters: current-only listing
requests can select the legacy workflow view or receive HTTP 422 on production,
breaking polling and Import.
A reader that only accepted nested current bodies would also reject flat
production article reads, silently losing archive text, similarity leads and
related-removal evidence.

The first poll, Import, article text read or manual audit adopts the configured
archive address, including on an existing database without a stored identity.
Polling and Import hold the import lock; all these paths share the same binding
check. Only its SHA-256
hash is stored: normalization trims outer whitespace, lowercases scheme and host,
drops default ports and trailing path slashes, and preserves the path. Later address
mismatches stop polling with `archive_changed` before listing, importing, advancing
the position, refreshing decisions or queuing audits. Import returns HTTP 409
`{"error":{"code":"archive_changed"}}` without listing or filling gaps.
Article text fills and refreshes also refuse reads from another address without
recording a failed attempt: article detail still returns the saved article,
and refresh callers receive no article. Manual audits return the same HTTP 409
after the article lookup and before model readiness, text reads or submission,
even when the article already has saved text.
Use another `PROJECT` to target another archive with a separate data volume;
an explicitly configured `DATABASE_URL` must also select a separate database.
If the same archive genuinely moved to a new address, back up first, then delete
the one `archive_identity` row and restart so the next binding check can adopt
the new address.

`POST /api/articles/import` accepts a `days` query parameter (default 30, range 1–90).
It calls the archive's paginated `audits_created_between` listing for that date window
and imports URL/title/publisher display name/publication date and archive ID as live
metadata, with origin `archive`. It retains its existing partial-list behavior when
some archive pages succeed. It does not fetch full article text or start audits.
Changed URLs/hosts are refreshed for an existing `ka-<id>` row. Import resolves both
the archive identity and normalized URL in one transaction. An existing `ka-<id>`
row takes priority: if a URL-derived row already holds its new URL, that row's runs
move to the canonical archive ref and the URL-derived row is deleted. Run inputs
and workflow snapshots remain unchanged. A URL change clears stored content,
snapshot, language and removal date for fresh lazy enrichment. Conflicts with a
different archive ID are skipped; archive IDs cannot be shared by two rows. If an
archive ID was first attached to a run/demo URL-derived row, importing that ID at a
different URL is skipped to preserve the run-owned article fields.
Duplicate, invalid or unchanged items count as skipped; changed metadata counts as
updated. Archive disabled/unavailable returns 409
`{"error":{"code":"archive_unavailable","reason":"not_configured"}}` when disabled.
Otherwise `reason` is the latest `archive` state from `/api/status`:
`wallet_missing`, `wallet_unreadable`, `auth_unavailable`, `unreachable` or `rejected`.
Status also permits `unchecked`
before a call and `ok` after successful JSON. These fixed labels contain no source
metadata or upstream text; see [state semantics](configuration.md#archive-read-state).
Startup catalog reads and silent lazy fill update the same state without blocking
startup or showing enrichment errors to readers. When no archive identity exists yet,
import retains an existing normalized URL's ref, category, title and content when
that article originated from a run/demo, adding archive/source metadata without
breaking run links.

Opening an empty `ka-*` article requests the archive article with checks and versions
expanded. A successful lazy read happens once per ref/URL pair per service lifetime;
a failed read becomes retryable after a cooldown starting at ten minutes and
doubling on repeated failures up to 24 hours. Readable results clear the failure
count; a restart clears both counts and deadlines. A changed URL permits a fresh
attempt during the same service lifetime. It stores the latest version's `news_text` (or
top-level text when no versions exist), language, version title/check date/hash
metadata and the first dead-check date after the last time the article was online, using
the shared archive check logic (a 200 marked `soft_404` or `replaced` is a dead check). The archive's timestamp representation is retained as a string for
`removed_at`. Failed reads return the saved article with empty content and no upstream
error text. Concurrent detail reads share a lock and the attempt cache. Manual Run
audit keeps its missing-text behavior with the same retry cooldown; only automatic
audits explicitly refresh already-cached text. A service restart clears the cache.
Archive reads use GET plus the read-only POST `/search`; neither searches nor
local import/enrichment mutate the archive. Search accepts legacy `hits` with
`_source` rows and current `items` with `article` rows. Empty answers are distinct
from refused, unreadable or malformed answers. Search events retain bounded
request bodies, response size/hash, answer count and article IDs.

Audit runs are asynchronous and persisted. Start live runs from saved articles or
submit fabricated cases through the benchmark route. Push intake and article publishing
jobs are removed; no route writes back to Karakutu. Background polling registers
metadata and optionally queues first audits and due retries
(see [Archive polling](#archive-polling)).

All audit-submission POSTs, benchmark submission and individual cancellation return the
lean `AuditResult` defined in [the v3 result contract](audit-record-schema.md).
`GET /api/runs/{id}` returns the same shape: article identity and content hash, run
metadata with a workflow pointer, nullable verdict, bounded findings, classification,
stage summaries and typed evidence. It has no article text, input, steps, prompts or
model calls. Submission returns 202 with queued metadata under `run`, `record_id: null`,
`verdict: null` and `stages: []`. Clients navigate using `run.id`. Record identity
and lineage require a succeeded run with no error, output present and a real
verdict (excluding `AUDIT_FAILED`).
Exports refuse missing, failed or malformed verdicts with `invalid_verdict`, and
succeeded runs carrying a non-null error with `run_error`. Predecessor selection
skips these runs; the API result verdict remains nullable. It streams candidate
IDs, status, error presence and decoded output newest first, stopping at the first
eligible predecessor. It uses no SQL JSON operators, so saved output containing
escaped NUL characters remains eligible on PostgreSQL. Historical inputs and
steps are not loaded for this lookup.

Every result route can instead return **409** with
`{"error": {"code": "result_withheld", "reason": "<fixed refusal code>", "run_id": "<id>"}}`.
The shared builder scrubs and scans full projected text before truncation, using the
configured API token, model key, database password and wallet material (the wallet is
resolved like archive sign-in on every check, so a keyfile added after start is covered). Credentials or secrets that survive
scrubbing cause `credential_detected` or `secret_detected`; oversized stored URLs,
identities or serialized results cause `too_large`. An invalid projection causes
`invalid_result`. These responses contain no stored prose. Withholding affects only
the response: a submission still creates and queues its run, and cancellation still
cancels it, so a caller must not resubmit: follow `run_id` instead (the review UI opens the
run or refreshes and shows no error). Full data remains at `/api/runs/{id}/details`. Submitted article URLs over
8,192 UTF-8 bytes fail validation with the existing 422 error shape before creating a run.

Only a succeeded live run with output can serialize to the v3 record for karakutu.
Benchmark, queued, running, failed (including interrupted) and cancelled runs
produce no record; their API result has `record_id: null` and `lineage: null`.
API errors retain the stored fixed `audit_failed`, `interrupted`, `cancelled` or
`archive_text_missing` code and message. Failed and retrying audits are excluded from record export and
any future consumer write-back. Records use initial lineage or point to the latest
earlier succeeded live run with output for the same article, skipping failures.
No route posts records yet.
Full `RunDetail` review data is available only through `GET /api/runs/{id}/details` and
the explicit `GET /api/runs/{id}/export` download. The review UI polls `/details`.
Authentication, rate limits and unknown-ID 404 behavior are unchanged.

The editable names are `relevance`, `classification_coarse`, `classification_fine`, `source`, `web_search`, and `related_removals`. Prompt text must be a valid UTF-8 string, nonblank, at most 20,000 characters, without NUL, and retain the registry's required output tokens and `GUARDRAIL` section marker (or `NONE` for related removals). Author is 1–120 characters; note is at most 2,000. Validation returns 422 with safe codes, including `missing_token:<token>`; it never echoes prompt text. Duplicate text for the same name returns 409 `duplicate_version`; activate the existing version instead. Rollback without a previous distinct version returns 409 `no_previous_version`. Activation and rollback run the same validation on the target version: a stored version that fails it (for example one written before the current required tokens) returns 409 `prompt_fails_validation` and nothing changes. Unknown names/versions return 404. Prompt summaries omit text; individual versions and the current/historical workflow snapshots contain exact text.

### Model assignments

Supported steps are `classification`, `relevance`, `related_removals`, `source`, and `web_search`. Similarity makes no model call. Unknown steps (including similarity) return 422 `unknown_step`; names missing from an available provider catalog return 422 `unknown_model`. Provider discovery excludes IDs containing `embed` or `rerank`; a failed discovery returns an empty list and `models_unavailable`, never exception text. When discovery is unavailable, names are accepted. Synthetic/model-disabled mode makes no discovery call, returns an empty list without an error and accepts configured names. Clearing an override uses JSON null; blank names are invalid. Author is required and nonblank (1–120 characters); note is optional (up to 2,000); model names are at most 200 characters.

At startup the newest persisted assignment for a step takes precedence over
`MODEL_NAME_<STEP>`; without an assignment, the environment applies. An API null
clears the override and selects the resolved default, overriding any environment
step value across restarts. `source` remains `api` after a clear. Assignments
are append-only, ordered by insertion (SQLite rowid or PostgreSQL seq), and
atomically committed with the new workflow snapshot under the prompt activation
lock. Each submission captures its workflow before queueing. Running audits and
queued manual/benchmark runs retain their earlier mapping. A queued poll run
waits for current model readiness, then withdraws if its workflow ID is stale,
as described in Archive polling above. Prompt activation preserves current model
assignments, and model assignment preserves current prompts. Model keys never
enter public configurations or fingerprints.

Definitions now use `format_version` 3; unchanged setups receive a new workflow ID on restart. Effective model mapping, provider and response mode affect the ID; assignment metadata and credentials do not. Historical workflows, runs and inputs stay immutable.

## Privacy and access

Every `/api` call requires the bearer token when `API_AUTH_TOKEN` is configured.
Auditing a saved article follows these normal token rules. Startup refuses a
configured token shorter than 32 characters. On the default loopback workstation, article
audits and the benchmark/review UI are available without a token. Non-loopback
`KARAKUTU_BIND_ADDRESS` or `ALLOWED_HOSTS` entries require a token at startup;
Tilt binds only to loopback.

`ALLOWED_HOSTS` and `ALLOWED_ORIGINS` add comma-separated entries to the loopback defaults. Whitespace around entries is trimmed and empty items are dropped. Hosts always include `localhost`, `127.0.0.1` and the existing `testserver` test host. Origins always include `http://localhost:2200`, `http://127.0.0.1:2200`, `http://localhost:2201` and `http://127.0.0.1:2201`. Empty environment values preserve those defaults exactly.

Hosts are normalized to lowercase and must be plain hostnames or IP literals (unbracketed for IPv6; request hosts are compared after the same IP canonicalization); wildcards, schemes, ports, paths, userinfo, whitespace, empty labels and non-canonical numeric IPv4 spellings (leading zeros, hexadecimal, abbreviated, or a numeric last label) are rejected. Origins normalize scheme/host case, write ports as numbers and drop the scheme default (`:80` for HTTP, `:443` for HTTPS) as browsers do, and must be exactly `http://host[:port]` or `https://host[:port]` (bracket IPv6 hosts; they are stored in the browser's hexadecimal form, so `[::ffff:192.0.2.1]` becomes `[::ffff:c000:201]`). Wildcards, `null`, userinfo, paths including a trailing slash, query strings and fragments are rejected. Invalid entries stop startup without echoing their values. Any non-loopback host requires `API_AUTH_TOKEN`; startup fails with `Non-loopback ALLOWED_HOSTS require API_AUTH_TOKEN` if it is absent. Token length validation still requires at least 32 characters. Origins permit mutation requests; they do not enable cross-origin browser reads or change authentication.

Docker reads `.env` at runtime, stores default SQLite under `/data` in a named volume
(or connects to PostgreSQL through `DATABASE_URL`), and overrides local search/model paths for the container network. `KARAKUTU_BIND_ADDRESS` controls published API/UI interfaces (default `127.0.0.1`), independently of the allowed Host list. `CONTAINER_MODEL_BASE_URL` selects the container's model endpoint; `MODEL_BASE_URL` remains the local/Tilt setting. Preserve Host through reverse proxies so the backend can validate the browser's actual host. Remote use should terminate TLS before the API/UI. SearXNG remains loopback-only on port 2202.

Polling routes use the same request guards as audit runs. Loopback without
`API_AUTH_TOKEN` needs no token. With a token configured, every call requires it;
writes also require a trusted host and origin. Polling controls do not use the
additional token-only rule for prompt writes.

Prompt POST routes always require a configured `API_AUTH_TOKEN` and matching bearer token, including on a loopback service with other reads open. With no configured token they return 403 `prompt_writes_require_token` before parsing the body; a missing/wrong bearer token when configured returns 401. Model assignment POSTs use the same guard; without a configured token they return 403 `model_writes_require_token`, and missing/wrong bearer tokens return 401. The same browser-origin check applies. Prompt edits change verdict semantics: benchmark before relying on a new version. `writes_enabled: false` continues to describe archive writes only.

The UI holds an optional token in memory, never local storage. Mutations reject unexpected browser origins; Host validation rejects rebinding hosts. API responses use `Cache-Control: no-store`. Validation and unexpected errors omit submitted values and raw exception text. Requests have a 2 MiB cap and bounded fields. Page fetching checks URL, redirects, DNS and connect addresses; only public HTTP(S) destinations pass. Trusted configured model/search/archive endpoints are operator configuration, never caller-selected fetch targets.

Optional archive reads use `ARCHIVE_BASE_URL` and, if required, `ARCHIVE_WALLET_PATH` or `ARCHIVE_WALLET_JSON`. Keep keyfiles outside the repository. Authentication only obtains a cached read token; the client offers no tagging, commenting or decision mutation methods. Archive connectivity is not required to start a local benchmark, but catalog-based classification and archive removal signals require access.

## Git hygiene

Use ignored paths:

```text
data/benchmark/  private benchmark inputs and labels
data/live/       optional ingestion inputs/exports
data/reports/    batch summaries and detailed exports
data/audit.sqlite3  all stored runs, reactions and workflow snapshots
```

The ignore rules also cover `reports/`, `exports/`, `fixtures/`, `datasets/`, `private/`, `runs/`, `.env*`, wallet files, database sidecars, JSON/JSONL/CSV/TSV/Parquet files. Only explicit configuration manifests and the audit-record schema are allowed JSON files. Documentation stays tracked under `docs/`; generated reports do not belong there. Tests generate fabricated inputs inline. `scripts/check_data_hygiene.py` catches tracked/staged private paths, including forced Git additions. It also scans the staged content of every file for home-directory paths, email addresses, private keys, keyfile members and common API tokens, URLs on real hosts, and bare real hostnames in prose, comments and string literals. Reserved names pass: `.example`/`.invalid`/`.test`/`.localhost`, `example.<tld>`, internal suffixes such as `.local`/`.internal`, single-label and numeric hosts, and IP literals. Outlet domains are reference data and may appear only in the lookup tables named in the script (`workflow/source.py`, `search/urls.py`, `workflow/web_search.py`); `LICENSE` and lockfiles are exempt from the host rules only. The required pinned uv build-image reference is allowed only as the exact backend Dockerfile `FROM` directive; comments, URLs and other image references remain scanned. Likewise, the project's public repository URL is allowed only as the exact `git clone` line of the README quick start. Fixed Brave/Mojeek API endpoint assignments are allowed only as exact lines in the search adapter, with tests rejecting other paths, files and appended content. The patterns are heuristics: they cannot detect real article prose or real names, so never paste either into source, prompts, tests or docs.

### String length contract

The storage width audit retains bounded columns where all writers fit: generated
workflow IDs use at most 67 of 80 characters; generated run/reaction/prompt/activation/
assignment IDs fit 40; registered prompt/step names fit 80; SHA-256 uses exactly 64.
Enums (category, origin, status, reaction and activation kind) fit 20, and verdicts fit 50.
API labels and model names are bounded to 200; reviewers and authors to 120. Internal
UTC timestamps fit 40. Prompt texts, notes, article URLs/titles/content and search text
are Text. Unbounded archive metadata uses Text as listed above. No allowed API input
is truncated. Submitted text fields reject NUL characters before database access with
the existing 422 codes-only validation envelope; submitted values are never echoed.
Archive article data is upstream text written into text columns, which PostgreSQL cannot
hold with NUL characters, so NUL is removed from it (and from its snapshot) before the
write, on both backends. Run and workflow records, including captured evidence and model
output, are JSON and stored exactly, NUL included.
