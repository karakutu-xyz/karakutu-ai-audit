# Audit result and record v2

Callers receive a lean **audit result**. Only a succeeded live run with output can
also become an **audit record** for karakutu: the same shape, with a non-null record ID
and lineage. No route posts records yet; posting identity, endpoint and retries remain
open. Nothing edits archive articles, tags, audit status or decisions.

For the posting agreement with karakutu: every record carries `experimental` and
`needs_human_check` (see [Experimental results and alerts](#experimental-results-and-alerts)),
so karakutu can store results as experimental and raise an alert where a person must check.

The machine-readable record contract is
[`audit-record.v2.schema.json`](audit-record.v2.schema.json), draft 2020-12,
`$id` `urn:karakutu-ai-audit:audit-record:2`. The `AuditResult` models and builders in
`backend/audit/record.py` are the source of truth. Generate the record schema with
`uv run python scripts/export_record_schema.py`; `--check` verifies it is current.
The API's nullable result contract is also included in `openapi.yaml`.

## Shape

Every object rejects unknown fields, and numbers cannot be infinite or NaN. All listed
fields are required; nullable fields explicitly carry JSON null when unavailable.

| Field | Contents |
| --- | --- |
| `schema` | Always `karakutu-ai-audit/audit-result`. |
| `schema_version` | Always `"2.2"`. |
| `record_id` | `run_<32 hex>.r<revision>` for a record; null otherwise. |
| `lineage` | Initial, re-audit or correction relationship; null without a record. |
| `article` | Local `ref`, nullable `archive_id`, original `url`, and `content_sha256` of the exact submitted text before redaction. No title or text. |
| `run` | `id`, `origin` (`article`, `poll`, historical `api`/`webhook`; `benchmark` in review responses), `category`, `status`, `created_at`, nullable `finished_at`, and `workflow_id`. Times are RFC 3339 with an explicit offset. |
| `verdict` | Stored verdict, or null until an output is stored. |
| `flags` | Stored `AuditFlag` values, or an empty list. |
| `experimental` | Always `true`; `run.workflow_id` names the producing workflow. |
| `needs_human_check` | `true` when a person must check the article (below). |
| `findings` | Stored findings, capped at 2,000 UTF-8 bytes, or null. |
| `classification` | Stored `subject_tags` (notation and label), `genre`, `geographic_scope`, and `gist` capped at 300 UTF-8 bytes; null when absent. |
| `stages` | Stored output steps in their recorded order: plain-string `stage` and `outcome`, and `summary`. Missing steps are absent; the count is bounded by the 32 KiB record limit. Each summary is the stored explanation with whitespace collapsed, capped at 300 UTF-8 bytes. Empty without output. |
| `evidence` | Typed facts from stored output stage `details`, described below; null without output. |
| `error` | Always null in records. API results retain the stored fixed `audit_failed`, `interrupted`, `cancelled` or `archive_text_missing` code and message. |
| `notice` | The fixed machine-triage notice, unchanged. No verdict, including `POSSIBLE_CENSORSHIP`, is a finding of censorship; a person decides on independent evidence. |

### Experimental results and alerts

Results go live directly, marked experimental (decision of 2026-12-17). karakutu treats
every result with `experimental: true` as an experimental machine result and keeps the
`workflow_id` beside it, so it can tell which workflow version produced it.

`needs_human_check` is a pure function of the verdict and the flags, defined once as
`needs_human_check()` in `backend/audit/domain.py`:

| Verdict | Without flags | With any flag (`SOURCE_DEAD`, `RELATED_REMOVALS`) |
| --- | --- | --- |
| `POSSIBLE_CENSORSHIP`, `INCONCLUSIVE` | `true` | `true` |
| `LIKELY_LOW_PUBLIC_INTEREST`, `NOT_REMOVED`, `MOVED` | `false` | `true` |
| `LIKELY_MOVED`, `FOUND_ONLINE` | `false` | `true` |
| API results only: `AUDIT_FAILED`, or null (no stored output) | `false` | `true` |

`INCONCLUSIVE` is an alert just like `POSSIBLE_CENSORSHIP`: both mean a person must check
the article. Every flag is a pointer for a person, so a flag raises the alert on any
verdict. `false` is not a clearance and never a finding: `AUDIT_FAILED` and a null verdict
carry no audit result at all. Read `run.status` and `error` for why: the run is queued or
running, was cancelled or interrupted, or failed. After a failure the article still
needs an audit that completes: failed automatic audits can retry on their own schedule,
any other failed run needs a new one. No verdict logic changed to add these fields. The
record JSON schema encodes this rule with
`if`/`then`/`else`: alert verdicts or non-empty flags require `true`; a close verdict
without flags requires `false`.

Benchmark, queued, running, failed (including interrupted) and cancelled runs
produce **no record**. Failed and retrying audits are never sent to karakutu through
record export or any future write-back.
Their API result has `record_id: null` and `lineage: null`. A completed benchmark can
still have a verdict and summaries in its API result. Seeded demo rows use
descriptive fixture IDs rather than portable run IDs and also have null record identity.

### Evidence and limits

Evidence comes only from the stored output, never step evidence or upstream responses.
Missing `details` and missing keys in older rows become null or empty lists.

| Evidence field | Source |
| --- | --- |
| `relocated_to`, `old_in_new`, `new_in_old` | Web-search relocation details, falling back to similarity details when web search has no relocation. |
| `covers_key_facts` | Web-search `covers_key_facts`, or null if no comparison was stored. |
| `original_url_status` | Source `self_status`: `live_intact`, `live_other`, `dead_or_unreachable`, `not_probed`, or null. |
| `live_copies` | Web-search `matches`. |
| `dead_copies` | Web-search `dead_same_story`, reduced to `url` and `reason`. |
| `related_same_publisher` | Web-search `related_same_publisher`. |
| `search_queries`, `search_queries_failed` | Stored web-search counts, or null. |

Each evidence list keeps at most five eligible items after redaction and full-text
scans. Evidence URLs longer than 512 bytes (UTF-8) are skipped, including the singular relocation URL; URLs are never cut into
misleading links. Every text cap counts UTF-8 bytes, not characters: findings 2,000, each
stage summary 300, the gist 300, each tag notation and label 120, each dead-copy reason 120.
Classification retains at most five subject tags. A cut text ends with `…`.

A typical result is a few KB. The article URL is at most 8,192 UTF-8 bytes;
submission validation rejects longer URLs with 422. The store accepts unbounded archive
identities, so results cap each of `article.ref` and `article.archive_id` at 512 UTF-8
bytes, refusing longer identities with `too_large` rather than cutting them.
Each recorded step adds its name, outcome and bounded summary; there is no fixed
step-count limit. JSON escaping and metadata add overhead; `build_result` enforces the hard
`RESULT_MAX_BYTES` limit of **32,768 UTF-8 JSON bytes** on every outgoing result and
record. Oversized older rows are withheld with `too_large`.

## What stays on this service

Article text, similar articles, fetched page text, exact step input/output, prompts and
model calls remain in private storage behind the explicit
`GET /api/runs/{id}/details` review route. The explicit full download remains
`GET /api/runs/{id}/export`. Both retain the service's existing authentication rules.
They are full review data, not the portable record.

The result has no request echo, step dumps, confidence values, provenance dump, prompt
hashes, model-call dumps, producer timestamp or redactions list. The stable
`run.workflow_id` points to the full preserved snapshot at `GET /api/workflows/{id}`.
Keeping one pointer avoids duplicating implementation and prompt data in every result.

## Redaction and refusals

`build_result(run, ..., secret_values=())` is the shared fail-closed builder for
results in every category and state. It projects untruncated stored result text,
collapses stage explanation whitespace, scrubs credentials, and scans complete strings
and serialized JSON for credentials and supplied secrets before applying text and list
caps. It scans capped strings for credentials again, enforces byte limits, validates
the shared model, and returns plain JSON. `build_record(run, workflow, ...)` additionally
checks record eligibility, workflow identity, timestamps and lineage, then delegates
to that builder with the supplied secrets.

The refusal codes are `not_live`, `not_finished`, `no_output`, `workflow_mismatch`,
`invalid_timestamp`, `invalid_verdict`, `run_error`, `invalid_lineage`, `credential_detected`,
`secret_detected`, `too_large`, and `invalid_result` (the projection cannot satisfy
the shared model).
Failed, interrupted and other non-succeeded runs return `not_finished`. A succeeded
run carrying a non-null error returns `run_error`; one without output returns
`no_output`. Missing, `AUDIT_FAILED`, unknown or non-string output verdicts return
`invalid_verdict`. These same eligibility rules govern API record identity and
predecessor selection: rejected runs have no record ID or lineage and are skipped
when selecting the next record's predecessor. API result verdicts remain nullable.
API result refusals return HTTP 409
`result_withheld` with the fixed reason and run ID; details remain available.

Credential-like keys (`authorization`, `cookie`, `api_key`, `token`, `wallet`, `jwk`,
`traceback`, and similar exact names) have their values replaced with `[redacted]`.
In every string, absolute and scheme-relative URLs lose userinfo and the values of
credential query or fragment parameters such as `access_token`, `key` and `sig`.
A parameter containing an encoded credential URL is redacted as a whole. Semicolons
and HTML-escaped separators are covered. Other URL bytes are retained.

The credential scans cover every string, including keys, through every state
reachable by up to five single URL-decoding or HTML-unescaping steps, with and without
`+` as space. Remaining credentials or still-expanding encodings refuse the result.
Only an exact `[redacted]` value counts as redacted. Supplied configured secret values,
of any nonzero length, appearing anywhere in any decoding state refuse the result with
`secret_detected`; the final serialized JSON is checked too.

### What the guards promise

- **Fail closed for supplied secrets:** the future poster must pass every configured
  model/API key, bearer token and wallet secret to `build_record`. Any surviving value
  in the portable result refuses it. API result routes pass the service's configured
  API token, model key, search-provider keys, database password and wallet material through the same builder.
  Wallet material includes private JWK components from inline JSON or the configured wallet
  file, resolved like archive sign-in on every check (a keyfile added after start is covered),
  plus the key sign-in currently holds; wallet material once seen stays covered for the life
  of the process. The database password counts whether it is in the URL's userinfo or a
  `password` query parameter.
  The service does not read SearXNG's server secret.
- **No raw diagnostics or transcripts by projection:** the portable result copies only
  the named stored result fields and fixed service errors. Article text, upstream bodies,
  prompts and raw model completions have no field in this contract. Findings and summaries
  remain model-derived audit prose, subject to caps and the credential/secret scans.
- **Best effort for unknown third-party credentials:** URL scrubbing and the final
  credential scan catch common and encoded forms and refuse when decoding stays ambiguous.
  They do not recognize every possible spelling or browser interpretation. A URL split by
  a tab or line break, for example, is not recognized as one URL.

## Lineage and storage keys

The article is filed under `article.archive_id`, or `article.url` when that is unknown.
Archive identity comes from the linked article row, including a `u-` reference enriched
by import; a `ka-` reference supplies the fallback. An explicit `build_record` archive
ID overrides both.
`article.ref` links to this service's local article history. The record ID is the future
post's idempotency key: repeating the same ID should keep one copy; a different ID is a
new record. Serialization does not change historical run input or workflow snapshots.

| Kind | Revision | Relationship |
| --- | --- | --- |
| `initial` | 0 | No earlier eligible live record for this article. |
| `re_audit` | 0 | `previous_record_id` points to a different run's record. API reads select the latest succeeded live run with output created strictly before this run, for the same `article_ref`, and point to its `.r0`. |
| `correction` | 1 or greater | Same run; points to its immediately preceding revision, with reason `record_error` or `redaction`. |

Runs without an article reference have initial lineage. The API always uses revision 0;
corrections are an explicit serializer operation. Invalid revision/relationship pairs
refuse with `invalid_lineage`. A correction supersedes an earlier record; it cannot erase
bytes already held in permanent storage.

## Versioning

Version 2 is a new major contract. Version 2.1 added the required `experimental`
and `needs_human_check` fields. Version 2.2 keeps the saved output's steps in order,
accepts plain-string step names and outcomes, and removes the fixed step-count limit.
No record was ever posted, so the v2 schema file describes 2.2 only and keeps its
v2 filename and `$id`. Records are limited to succeeded runs: `run.status` is always
`succeeded`, `error` always null, and `verdict` a real verdict (neither null nor
`AUDIT_FAILED`). The API result remains nullable.
The schema also encodes the `needs_human_check` rule. Version 1 was never posted and is removed outright;
there is no compatibility serializer or parallel old schema. A future major change that
removes or changes fields needs a new schema file and `$id`. A minor change can add
optional fields within the major version; consumers validating closed objects must
update their schema before accepting new fields. Karakutu should retain each record's
`schema_version` and store its bytes unchanged.
