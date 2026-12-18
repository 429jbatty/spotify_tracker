# Logging and observability

This is the application logging guide for contributors and agents. For setup,
service management, access, and recovery, see the
[observability runbook](../deploy/observability/README.md).

For the provider-neutral operation logging and Grafana implementation plan,
see the [implementation plan](operation-observability-implementation.md). The plan separates implementation gates from deployment verification.

## Status and infrastructure

The API and worker configure structlog and Python logging to emit JSON lines.
Request, Spotify sync, and import boundaries bind correlation context. Existing
standard-library messages are rendered as JSON; some legacy `print` output
remains plain text. Event coverage is evolving and not all fields below appear
on every event. Configuration lives in `backend/app/logging_config.py`.

Production flow: **API or worker → systemd journal → Grafana Alloy → Loki →
Grafana Explore**. Alloy attaches `app=albumary`, `environment=production`,
and `service=api` or `service=worker`. It forwards journal messages without
converting them to JSON.

Local development normally logs to the terminal. An
[optional Alloy collector](../deploy/observability/README.md#optional-local-development)
can forward local files to the same Loki with `environment=development`; it is
not required for normal development. Loki is configured for 30-day production
and 3-day development retention. Recovery after an outage is best effort, and
the app must continue working when observability services are unavailable.

Schema startup failures emit `database_schema_initialization_failed` with the
sanitized database error fields used by the maintenance dashboard. An Alembic
command failure or migration-lock timeout reports its error type.

## Logging practices

Use one JSON object per event and one physical line per record, including
exception details. Prefer UTC timestamps, stable `snake_case` event names, and
consistent field types. Common fields to consider:

| Field | Purpose |
| --- | --- |
| `timestamp`, `level`, `event` | When it happened, severity, and stable event name. |
| `logger` | Module or logger name, when useful. |
| `user_id`, `request_id` | User and request context when needed. |
| `sync_run_id`, `import_session_id` | Correlate a sync run or import session. |
| `duration_ms` | Completed operation duration in milliseconds. |

Use these names for new events. Include only relevant fields, use internal IDs instead of
personal details where practical, and avoid unbounded lists or whole objects.
For example:

```json
{"timestamp":"2026-01-01T12:00:00Z","level":"info","event":"spotify_sync_completed","user_id":42,"sync_run_id":"example-run","tracks_fetched":12,"completed_albums":1,"duration_ms":842}
```

Log meaningful starts, outcomes, failures, and summaries—not every row or
track. Use `debug` for normally disabled diagnostics, `info` for operation
summaries, `warning` for recoverable problems, and `error` for failures. Log a
traceback at the boundary that owns a failure, without duplicating it at every
layer. Expected validation failures do not automatically need error tracebacks.
Persistent import status and user-facing progress belong in the application
data model, not exclusively in logs.

Choose events by the question they answer: record boundaries, significant
branch decisions, fallbacks, and outcomes that help diagnose failures or explain
why data changed. Prefer one summary with measured counts over repeated progress
messages. Use `warning` for degraded behavior such as a catalog fallback or a
possibly truncated Spotify page; use `error` for an operation that failed, and
`info` for expected outcomes and resumptions. Do not promote normal partial
listens or review candidates to errors. Include the failing stage and elapsed
time when known; emit a traceback once at the owning boundary.

Name counts for their actual units. In the listening-model acquisition flows
`import_acquired` reports accepted and duplicate source rows and a bounded pending
batch count. Durable receipt progress records fixed-category skip counts. Source
transport failures record the error type without native payloads, artifact paths
or provider exception text. Spotify attempts bind the known target profile before reading sync state, so
early failures retain user attribution. The dashboard attention list and run
summary show Profile ID alongside the recorded failed step/reason.
The Spotify poll workflow emits
`spotify_recent_plays_page_full` when all 50 fetched plays may fall on or after
the saved checkpoint. Sync outcomes include `sync_phase` and
`checkpoint_committed`. The checkpoint commits accepted plays, counts, cursor
and success status together. Expected conflicts use `failure_category=conflict`.
An error-status write failure emits `spotify_sync_error_status_write_failed`.
A scheduled failure emits `poll_source_failed` with internal profile and source
IDs, provider and error type. `poll_batch_completed` reports distinct profiles,
selected sources and failed sources.

Persisted metadata refresh emits `album_metadata_refreshed` after commit with the
selected album ID and warning count. A failed lookup or update emits
`album_metadata_refresh_failed` with the selection key, status, error type, and
sanitized database diagnostics when available. Maintenance commands log to
stderr and write reports to stdout or their documented output files.

Manual album lookup emits `metadata_lookup_completed` at info level. It records
the source, canonical intent, outcome, and confidence when a match is returned.
The MusicBrainz client emits one
`musicbrainz_request_failed` warning when a Cover Art Archive request exhausts
its network retries. This warning omits the original query and provider payload.

## Operation measurements

`backend/app/observability/` provides provider-neutral `operation`, `stage`,
`provider_call`, `wait`, and bounded counters. It does not import feature services.
An operation is one attempt, with a new UUID; import receipts remain stable across
attempts. Acquisition, metadata resolution, and refresh have separate outcomes.
Mixed-source resolution omits singular origin fields; `caused_by_operation_id`
links the initiating attempt when known. Import threads receive context explicitly.

Schema v1 emits `operation_started`, `operation_finished`, coarse stage boundaries,
throttled committed progress, and bounded `operation_*_summary` rows for stages,
providers, statement categories, caches and resolution reasons. Terminal records
include elapsed time and committed-effect counts. Query `operation_finished` for
attempt totals; compatibility events remain and must not be counted a second time.
Repeated stages/queries aggregate in memory, with no per-row info logs. New records
are limited to 16 KiB after context merging/redaction and optional detail is omitted
with `detail_truncated=true`. New IDs remain JSON fields, never Loki stream labels. Set
`ALBUMARY_OPERATION_LOGGING_ENABLED=false` to disable new operation records and
measurements while retaining existing application logs; this also supports
controlled overhead comparisons.

Acquisition counters are attempt deltas recorded after successful transaction exit;
`receipt_total_*` fields are cumulative and must not be summed across attempts.
Status-only writes are not acquisition checkpoints. A failed attempt can retain
prior committed batches. Commit-exit exceptions record unknown checkpoint state
without querying/retrying writes; logs can undercount a crash after commit. Pending
metadata decisions are counted separately from resolved events and completed listens.

Statement timings measure cursor execution, not row counts or complete DB latency.
Lock-acquisition, pool checkout, flush and transaction-exit timings are distinct.
Stage, provider and database durations overlap and are not additive. Opaque SDK
retries remain unmeasured HTTP attempts; explicit HTTP attempts and waits are
separate. Durable cache summaries describe stored envelope freshness/status, policy
summaries describe usable results, and memo summaries describe in-pass reuse.

The `release_tracklist` cache uses `cache_outcome=hit` for a supplied release
whose cached tracklist avoided a MusicBrainz fetch, and `cache_outcome=miss`
when matching requests a fetch. The `operation_cache_summary` rows count these
outcomes in `lookup_count` at most once per supplied release per pass. Reuse
within the pass does not increment either outcome. Release IDs remain outside
the cache summary.

MusicBrainz listening requests group failed HTTP and transport attempts in
`operation_provider_failure_summary` by operation, stage, endpoint and
`failure_kind`. HTTP failures carry an integer `status_code` and a boolean
`retry_after_present`. Transport kinds
are `timeout`, `tls`, `proxy`, `connection` and `transport` (other).
`failure_count` breaks down the existing failed attempt total. Do not add
the two counts together. Local pacing waits, 404 misses, response parsing
and plays deferred during cooldown do not count as failed HTTP attempts.
No queries, headers, response text or exception messages are included.

Manual and scheduled Spotify and ListenBrainz polling, import acquisition, retained
resolution, and owner/operator refresh use this contract. ListenBrainz token
verification emits a `connection_verification` operation. History acquisition
reports bounded counts and `checkpoint_committed` with the profile and source IDs.
The ListenBrainz HTTP client records actual attempts, pacing waits and retries for
verification, history and recording lookup. Provider failures emit only bounded
codes or error types. Username, proof token and native reports stay out of those
logs. The [ListenBrainz backend contract](listenbrainz.md) describes the owner API
and persisted status. A scheduler pass can resolve retained work without any
connected source. Operator command JSON goes to stderr and requires opt-in
collection as described in the observability runbook. A missing
terminal log means “no terminal observed,” not a durable active/failed job state.

## Listening backlog

The matcher emits one snapshot after each pass, including empty and failed
passes. Its independent read session measures active profiles outside the
matching operation. Only polling emits `poll_batch_completed`. Separate
absence alerts detect either stopped job. Older combined workers emit both.
Individual imports and profile-specific commands do not run this query.
Setting `ALBUMARY_OPERATION_LOGGING_ENABLED=false` skips it.

A successful read emits `listening_backlog_source` for each active profile's
source, including zeroes for cleared sources, followed by a single
`listening_backlog_snapshot` for the entire system. Empty internal migration
guards with no song reports are omitted. Source events contain internal
`user_id`, `source_id` and `workload` fields. Workload describes origin, regardless
of import completion or connection status. Migrated receipts and internal
legacy plays are `migrated`, other imports are `import` and connections are
`live`. The global record splits active work into `import_count` and `live_count`, reports
nonparked deferred migration work as `migrated_count` and all parked work as
`parked_count`, and includes `snapshot_duration_ms` for the read. Migrated
sources are deferred from automatic matching; parked events are also excluded.

Both events report gauges at `snapshot_unix_seconds` (UTC). Use the latest
sample instead of adding successive samples. No sample means unknown.
A failed query emits `listening_backlog_snapshot_failed` with the error type
and leaves the scheduled worker outcome unchanged.

| Field | Meaning |
|---|---|
| `outstanding_count` | Actionable pending and no-match plays on active profiles, including future retries; excludes migrated and parked work. |
| `untouched_count` | Outstanding plays with no next-check timestamp. |
| `retry_due_count` | Outstanding plays with a next check at or before the sample. |
| `due_count` | Untouched plus due retries, before applying the worker batch limit. |
| `scheduled_count` | Future retries. Due plus scheduled equals outstanding. |
| `oldest_due_age_seconds` | Age since receipt of the earliest received due play, zero if none. This includes previous retry waits. |
| `oldest_live_retry_age_seconds` | Time since the earliest due live retry’s next-check timestamp, zero if none. |
| `migrated_count`, `parked_count` | Deferred nonparked migrated plays and parked plays, respectively. |
| `budget_count`, `provider_count` | Subsets of outstanding plays whose latest reasons are `batch_budget` or `provider_unavailable`, including future retries. |

## Bind context to a unit of work

Structlog's `merge_contextvars` processor and a context manager attach identifiers to compatible log events
throughout a request, sync, or import:

```python
import structlog
from structlog.contextvars import bound_contextvars

log = structlog.get_logger(__name__)

with bound_contextvars(user_id=user_id, import_session_id=session_id):
    log.info("import_started", source="spotify_zip")
    process_import()
    log.info("import_completed", imported_count=imported_count)
```

The context is restored on exit. Reset it for independent operations and test
that concurrent users cannot leak context to one another. FastAPI sync/async,
thread, and background-task boundaries can affect propagation; pass IDs
explicitly to independently scheduled work and bind them there.

`backend/app/logging_config.py` configures JSON formatting, context merging,
redaction, and Python/Uvicorn logging for both the API and worker.
`backend/app/request_logging.py` is API middleware: it binds a request ID and
records the method, matched route template, status, and duration. Legacy
`print` output remains plain text.

Uvicorn's default access log is disabled because it can include query strings;
the request middleware supplies the safer request event. For an unhandled
request exception, the middleware logs the traceback while the request ID is
bound, then re-raises it. A filter in `logging_config.py` suppresses Uvicorn's
second copy of that traceback; other Uvicorn errors still use the JSON logger.
Keep both sides covered by tests when changing this behavior.

## Sensitive data

Never log passwords, tokens, authorization codes or headers, API keys,
cookies, session secrets, or credential-bearing URLs. Avoid raw request and
response bodies and full external API payloads. Query strings and exception
messages can also contain secrets, including in Uvicorn and third-party logs.
Allowlist useful fields and apply redaction where needed; do not rely on
redaction or LAN restrictions alone.

## Querying and testing

Loki indexes the small set of stream labels above. Parse JSON fields at query
time; do not add high-cardinality IDs or URLs as indexed labels. For example, a Grafana Explore query is:

```logql
{app="albumary", environment="production", service="worker"}
| json
| event="spotify_sync_completed"
```

Legacy plain-text lines will not match that structured query. Before adding
or changing logs, inventory the affected flow and define useful events rather
than converting messages mechanically. Verify:

- Success and failure records have the expected fields, types, severity,
  context, and exception details without duplicates.
- Context stays isolated across users and relevant async, thread, and
  background-job boundaries; sensitive values do not appear in logs.
- API and worker entry points emit the intended levels and JSON, and logging
  or collector outages do not break app behavior.
- A representative JSON event passes through the production journal or optional
  dev collector and can be queried in Grafana. Unit tests must not depend on
  live external APIs or observability services.

Update this guide when the logging configuration or event contract changes.
Use the runbook for infrastructure and recovery checks.
