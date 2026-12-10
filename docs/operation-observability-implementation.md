# Operation observability implementation plan

**Status:** implemented and reviewed; PR preparation complete. Backend rollout remains separate. Development Grafana verified. Worktree:
`codex/sync-import-observability`, based on `5759099`. Existing dashboard edits
repair stale import queries.

## Goal and scope

Explain what ran, what committed, why metadata remains pending, and where time
went during Spotify sync, Last.fm/Spotify ZIP imports, metadata resolution, and
manual/operator refresh. Extend the existing JSON → journal → Alloy → Loki →
Grafana pipeline; deliver dashboard views alongside backend instrumentation.

Keep acquisition, resolution, and refresh independently observable. Future
providers use the same contract. Preserve matching rules, transactions, retry
policies, and receipt semantics. No trace backend, telemetry tables, or schema
migration is required. App data remains authoritative for job state and backlog.
Follow [logging conventions](logging.md) and [application boundaries](architecture-boundaries.md).

The shared layer supports any workflow, including artwork caching, credit sync,
maintenance, and future background jobs. It owns identity, timing, context,
bounded measurements, and safe emission; it must not import feature services or
require a provider, profile, receipt, or album. Features supply stable operation/
stage names and their own count definitions. Adding a workflow means wrapping its
entry point and declaring its fields, not changing the shared helpers. Generic
overview and attempt-detail panels must discover new operation types; specialized
panels remain optional. Initial delivery covers the workflows listed above.

## Implementation

| Area | Change and location |
| --- | --- |
| Shared helpers | Add a small `backend/app/observability/` package for operation context, stage timers, and bounded counters; integrate with `logging_config.py`. |
| Acquisition | Instrument `services/tracking/{spotify,entrypoints}.py` and `services/imports/`; use `listening/ingestion.py` results for source-row counts. |
| Dispatch | Instrument upload copy/hash, receipt creation, and dispatch in `routers/imports.py` / `imports/spotify_source.py`; explicitly pass request/cause/trigger/enqueue time into worker threads. |
| Metadata | Instrument `listening/resolution.py`, `resolution_inputs.py`, `completion.py`, and `metadata/{entrypoints,refresh}.py`; capture initial target reads and failures. |
| Database | Add SQLAlchemy execution hooks in `database/engine.py`; measure lock acquisition and transaction phases in `repositories/listening/transaction.py`. |
| Providers/caches | Instrument `clients/{spotify_user,spotify_catalog,lastfm,musicbrainz,listenbrainz}.py`, actual Cover Art calls, and metadata cache/budget decisions. |
| Grafana/docs | Update `deploy/observability/grafana/dashboards/albumary-operations.json`, its runbook, and `docs/logging.md`. Other paths above are relative to `backend/app/`. |

### Operation contract

- Generate a new `operation_id` UUID per attempt. Initial types: `poll_batch`,
  `import_dispatch`, `acquisition`, `import_preview`, `metadata_resolution`,
  `metadata_refresh`. Triggers: manual, scheduled, import, recovery, operator.
  Type/stage names are extensible, code-defined vocabularies, never input-derived.
- Bind applicable request/profile/source/album IDs; retain `import_session_id`
  across resumptions. Use `caused_by_operation_id` only when known. Distinguish
  `source_provider` from `remote_provider`; mixed-source/profile resolution must
  not inherit a misleading singular source/profile.
- Emit `operation_started` and one `operation_finished` on handled exit, with
  duration, outcome, safe failure category/stage, and committed-effect summaries.
  Outcomes distinguish success, no work, deferral, conflict, failure, cancellation.
  Mixed resolution may succeed while some events defer. A missing terminal record
  means “no terminal observed,” not proven failure or active work.
- Use contextvars with restoration; explicitly hand immutable context to threads.
  Recovery gets a fresh attempt ID. Queue delay measures dispatch-to-start only.
  Scheduled resolution links to its polling batch; manual/import resolution gets
  its own attempt. Instrument the shared resolution entry point without adding
  scheduling. Respect actual preferred-event/source-fallback selection scope.
- Version the JSON contract. Keep key fields scalar, missing values distinct from
  zero, and IDs out of Loki index labels. Freeze fixtures before writing queries.
  Bound record size (initial target 16 KiB); omit optional detail safely rather
  than truncating JSON. No secrets, SQL parameters, payloads, queries, or paths.

### Measurements and correctness

| Measurement | Required semantics |
| --- | --- |
| Stages | Acquisition: snapshot, fetch/archive, prepare/hydrate, persist, cleanup. Resolution: select, prepare, apply, rebuild. Refresh: read, prepare, persist. Measure actual streaming/interleaved boundaries. |
| Database | Successful/failed statement counts and cursor execution time by bounded SQL category; separately measure pool checkout, `BEGIN IMMEDIATE`, flush, transaction hold and exit. These are not row counts, complete database latency, or exact contention-only time. |
| Providers | Logical calls, measured duration, visible attempts, timeouts/429s, pacing/backoff by safe provider operation. Distinguish OAuth/catalog/data, page requests, and no-I/O shortcuts; mark hidden SDK retries unavailable. |
| Caches | Separate durable positive/negative/expired/miss outcomes from per-pass memo reuse, plus budget used/deferral reasons. Keep cache populations distinct. |
| Acquisition counts | Rows seen/prepared and committed accepted/duplicate/conflict/skip deltas; committed acquisition batches/checkpoint. Label cumulative receipt totals separately and never sum them across attempts. |
| Metadata counts | Due events, prepared/applied/stale plans, committed resolved/no-match/conflict/pending decisions and reasons; refresh successes/skips/conflicts/failures. Applied does not mean matched, and resolved events are not completed album listens. |

Count effects only after commit; rollback discards staged effect counters. Status
writes and receipt finalization are not acquisition batches. Expose batch deltas
without replacing existing cumulative counts; `missing_album` overlaps accepted
rows. Preserve partial ZIP commits and acquisition commits followed by later
failure. Mark uncertain commits unknown; telemetry must not query/retry writes to
resolve uncertainty. A crash between commit and logging can undercount effects.

Aggregate repeated stages/requests/queries in memory; emit coarse stage events,
terminal summaries, and throttled progress (initial target once per 10 seconds).
Do not emit per-row/query info logs or perform log I/O under the SQLite write
lock. Nested timings overlap and must not be stacked or counted twice. Telemetry
must preserve application results, exceptions, transaction order, and interrupts.

## Grafana requirements

| View | Questions answered |
| --- | --- |
| Overview | Outcomes stacked by workflow, recent attempts needing attention, committed source plays, and observed matching decisions. Matching reasons and terminology are expandable. |
| Performance | Individual run durations, separate stage/provider/database timing charts, optional source/trigger cohorts, and expandable API/cache measurements. Durations compare similar workloads; overlapping timings are never stacked as a total. |
| Run details | Visible only after selecting a run, receipt or profile. Result, elapsed time, saved changes, recorded reason, stage chart and chronology; related attempts and raw fields are expandable. |

Filter by environment/time, operation type, trigger, outcome, and accurate source
scope. Use exact-match text filters for operation/receipt/profile IDs; links carry
environment and sufficient time range. Distinguish no samples from zero. Prototype
bounded start/finish matching by ID; window boundaries/log loss are not job state.
Use terminal summaries for aggregates and avoid counting compatibility events twice.
Keep environment, workflow, outcome and an optional Profile ID visible in the toolbar.
Profile filtering includes only explicitly attributed work; shared matching runs
without a singular profile are excluded. Application
warnings remain available through a scoped Explore link. See the runbook for
the implemented layout; omit percentile trends until comparable samples justify them.

Preserve dashboard/datasource UIDs. Reconcile the original checkout’s uncommitted
Grafana 13.0 variable-scope fix before deployment. Operator stderr is not collected
by production Alloy: document and verify opt-in forwarding or explicitly mark
operator dashboard visibility unavailable.

## Delivery and validation gates

1. **Spotify vertical slice:** shared contract, manual/scheduled acquisition,
   independent resolution, database/provider summaries, overview and drilldown.
   Prove representative fixtures through real Loki/Grafana before expanding.
2. **Imports:** submission, Last.fm preview/pages, ZIP batches/hydration, recovery.
   Prove distinct attempts per receipt and correct deltas after partial failure.
3. **Refresh and remaining coverage:** owner/operator refresh and cache/provider
   views. Prove useful telemetry without a source/import ID; verify collection.
4. **Operational handoff:** query cost, bounded output/overhead, rollout/runbook.
   Report unavailable live checks explicitly. Deployment is separate.

Run `make test` for backend changes. Mock project provider boundaries. Test context
isolation across threads/profiles, empty work, deferrals, stale plans, and failures
before/during/after commit. Verify rollback/partial-commit counts, session/pool
reuse, safe errors, and telemetry failure isolation. Compare a large synthetic ZIP
with telemetry enabled/disabled for log volume, memory and overhead. Validate
JSON/UIDs plus real LogQL, links, percentiles, incomplete windows, and missing data;
JSON parsing alone does not establish dashboard correctness.
Include a synthetic non-music workflow with no source/profile/receipt fields to
verify the shared API and generic dashboard queries accept it without special cases.

## Review and execution

An independent Sol review at medium reasoning endorsed logging first; its key
corrections are incorporated above. Terra can reasonably implement the full scope
in these slices, with independent transaction/context and import-recovery reviews,
and real dashboard validation. This is a task assessment, not a capability guarantee.
Add tracing later if investigations repeatedly need exact call order, parallel
critical paths, or cross-service timelines; consider metrics if log queries become
unsuitable for frequent alerts or long-range trends.

## Final validation and rollout

- `make test` passes 419 tests, including real SQLite regressions for summary
  profile attribution, early manual/scheduled Spotify failures and no-work import identity.
- Isolated development exercised actual HTTP sync/import routes, real worker
  threads, scheduled polling, matching outage/retry and successful owner refresh.
  Provider boundaries were mocked; zero live HTTP attempts. Seven source events
  belonged to profile 1, none to profile 2; refresh preserved its completed listen.
- Production JSON formatting produced 362 records (19 terminal attempts), maximum
  1,301 bytes. Optional development Alloy forwarded these to Loki; Grafana
  overview/profile filter and operation detail were checked against real output.
- Dashboard queries passed with All, blank, a known profile and an absent profile.
  Provider detail labels are rendered in Grafana to keep query URLs within the
  deployed reverse proxy limit. Independent reviews found no remaining blockers.

Backend deployment remains separate. After merge, use the normal deployment
procedure; watch one sync and a small import in production, including matching,
then verify terminal counts, source/profile attribution and database/API timing
against the application result. The dashboard is already provisioned but new
operation panels require this backend version to populate. Operator commands
require opt-in stderr collection. Disable new telemetry with
`ALBUMARY_OPERATION_LOGGING_ENABLED=false` in both API and worker service
environments and restart through the normal procedure if needed. Existing logs
continue. Revert/redeploy the application commit for a full rollback; restore
the prior dashboard JSON and rerun `update-dashboard.sh` for dashboard rollback.
