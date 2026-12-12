# Guided ListenBrainz connection: backend implementation plan

Status: reviewed plan; backend implementation authorized.
Updated after independent Astra reviews of architecture and lifecycle decisions.
Baseline: fetched `origin/main`, commit `30cd3091b433bd9f448e2e2d7b06dcfbccca196b`, December 10, 2026.
Implement against current remote main, not the older local checkout.

## Goal and agreed scope

Let a profile owner connect a ListenBrainz user token after enabling Spotify
collection on ListenBrainz. Acquire Spotify-origin listens from the connection
boundary onward and feed Albumary's existing listening pipeline. Albumary owns
album resolution, artwork, completion, and library publication.

Confirmed by the maintainer:

- Guided setup on ListenBrainz, rather than restricted third-party OAuth onboarding.
- Spotify-only acquisition for the first version.
- Start at connection time; no initial recent-history or full-history import.
- Backend first; reuse existing architecture and shared rules.
- Verify the user token once, retain the verified username, discard the token.
- Explicit reconnect/account switches start fresh; ordinary downtime and active
  same-account re-verification preserve coverage.
- Empty disconnect is a no-op and does not cancel initial token validation.

Exclude frontend work, history exports, other music services, upstream edit/delete
mirroring, and changes to album completion or cross-source reconciliation policy.
Keep direct Spotify sync available under its current eligibility rules. Those
rules do not gate this ListenBrainz connection. Do not introduce a restriction
preventing direct Spotify and ListenBrainz connections from coexisting.

## Existing foundations and ownership

| Concern | Existing owner | Planned change |
| --- | --- | --- |
| Owner authorization | `dependencies.py`, `authorization.py`, `services/auth/entrypoints.py` | Reuse detached owner identity and recheck current authority before committing. |
| Connection lifecycle | `database/repositories/ingestion_source_repository.py` | Generalize Spotify-specific connect/find/disconnect methods just enough for both providers; preserve existing semantics. |
| Scheduled polling | `services/tracking/entrypoints.py`, `tracking/models.py` | Register a ListenBrainz handler using `ScheduledPollTarget` and `PollAcquisition`. |
| Parsed play contract | `services/listening/plays.py` | Reuse `OriginalPlay`, `PlayCandidate`, and `validate_play`. |
| Event/checkpoint persistence | `listening/ingestion.py`, `SongEventRepository`, `listening/transaction.py` | Call `stage_acquisition` inside `listening_write`; do not create another ingestion writer. |
| Retryable metadata work | `listening/resolution.py`, `resolution_inputs.py`, `services/metadata/` | Reuse due-work selection, caches, matching, and retry policies. |
| Album completion | `listening/completion.py`, `listening_rules.py`, attempt/library repositories | Reuse unchanged: distinct eligible positions, pinned reference, inclusive 48 hours, exact 90% threshold, sealed-prefix restart rules. |
| Public history origins | `ListeningLibraryRepository.PROVIDER_ORIGINS` | Add a ListenBrainz connection origin through existing projection. |
| Observability | `backend/app/observability/`, `docs/logging.md` | Use existing operation, stage, provider-attempt, and committed-count conventions. |

`backend/app/clients/listenbrainz.py` currently performs optional recording lookup
using `ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN`. That application token is distinct from
the transient history-verification token. Share HTTP pacing/transport where useful;
never substitute one token purpose for the other.

## Architecture constraints

- Add a provider client, pure source adapter, thin connection service/router,
  and polling orchestration. No credential persistence is needed for v1. Split only where these
  responsibilities require it; filenames below describe responsibilities, not a
  mandatory large module tree.
- Generalize the existing repository lifecycle methods instead of cloning them.
  Keep provider-specific authorization/account checks in their services.
- Extract a shared polling helper only when the two implementations demonstrate
  the same sequence. Do not build a connector superclass, plugin framework, or
  configurable workflow engine.
- Retain existing source generations/incarnations and compare-and-swap guards.
  No separate leases, fencing tables, job queue, run table, or worker daemon.
- Ordinary bounded manual sync follows the existing request/response pattern.
  No new 202/queued-job contract just for this provider.
- Retained events remain eligible for shared metadata resolution after disconnect,
  as with current sources. Disconnect stops new acquisition, not local processing.

## Domain rules and acceptance boundaries

| Input/condition | Required behavior | Owner |
| --- | --- | --- |
| First successful connection or reactivation | Persist the activation lower bound, unchanged while continuously active. Use the first whole UTC second at or after the successful connection instant, matching ListenBrainz precision. | Connection service/checkpoint |
| Listen before lower bound | Do not admit an event, even during overlap reads. Test immediately before and exactly at the bound. | ListenBrainz adapter/acquisition |
| Spotify origin | Admit only an explicit recognized Spotify service marker, initially `music_service=spotify.com`; validate any additional accepted representation against fixtures. | Adapter |
| Other or unknown origin | Count as source-filtered and do not persist an ordinary song event. Spotify-looking metadata alone is insufficient proof of service origin. | Adapter |
| Playing-now payload | Never create a counted song event. | Existing skip category/adapter |
| Missing optional album/IDs | Retain a valid named song using the existing contract; shared resolution determines its outcome. | Adapter/shared resolver |
| Missing title/artist or malformed listen time | Existing invalid-input diagnostics; no invented names or timestamps. | Shared validator |
| Track duration, no elapsed duration | Populate `duration_ms`; leave `played_ms` absent. | Adapter |
| Active same-account re-verification | Preserve boundary/checkpoint; increment generation to fence in-flight work. | Generalized source lifecycle |
| Reconnect after explicit disconnect | Reuse source/history, reset acquisition boundary and coverage to reconnection time. | Connection service/repository |
| Disconnect with no active source | Idempotent no-op; initial validation may still finish afterward. | Connection service |
| Different-account connection | Disconnect the previous ListenBrainz account, create/reuse the appropriate namespace, and retain history. One active ListenBrainz account per profile. | Connection service/repository |
| Disconnect or ownership change during fetch | Reject stale acquisition and stale status writes. | Existing source/authority fences |
| Successful empty acquisition | Record a successful check; do not infer Spotify collection health. | Poll/status |

Use named source-filter diagnostics through the existing bounded-count mechanism.
Do not convert filtering outcomes into review items or add another stored status
system. Use the existing `connected|disconnected` states. Reject invalid proofs at
connect time and record sanitized public-history failures on the checkpoint.

## 1. Establish fixtures and the adapter contract

Create synthetic, source-shaped fixtures for Spotify listens with/without IDs,
positions, album artist, and inferred mappings. Include multiple submitters, other
services, missing provenance, now-playing, invalid fields, and changed enrichment.
Use consented sanitized real samples if available; account access is not required
to implement mocked tests. Record any payload assumption still awaiting a pilot.

Implement a pure adapter under `services/listening/adapters/`:

- Normalize Spotify URL-form track/album identifiers into the existing ID namespace.
- Preserve submitted track and release text, album artist, disc/track position,
  original timestamp, and namespaced MSIDs with provenance.
- Represent `listened_at` in UTC microseconds with second precision. Do not infer
  start/end semantics from track duration; retain unspecified semantics unless the
  source proves more.
- Define stable playback keys from account, timestamp, and original track identity.
  Recording MBIDs/MSIDs alone are not playback IDs; later repeats must survive.
- Separate returned `mbid_mapping` enrichment from native submitted claims. For v1,
  retain it as labeled evidence without promoting its representative release to
  the album the user played. Reuse the current resolver rather than adding a
  parallel mapping pipeline.

Put stable submitted evidence in `OriginalPlay.payload` (`source_payload`) and
first-seen `mbid_mapping` in labeled `source_metadata`. The existing verifier
compares only `source_payload`; keep it unchanged. Absent-then-present or changed
mapping on replay must retain one event and its first report. Do not introduce
export wrapper compatibility before exports are in scope.

Exit: pure behavior tests establish filtering, boundary precision, stable replay,
repeat preservation, supplied-ID provenance, and duration semantics.

## 2. Add lifecycle through existing persistence

Use `provider=listenbrainz`, `kind=connection`, `transport=poll`, and verified
ListenBrainz username as account namespace. Generalize current Spotify lifecycle
methods just enough for both providers; preserve Spotify callers and semantics.
Enforce one active ListenBrainz account in the existing serialized repository
write and test concurrent connects. Add an index-only forward migration only if
an actual invariant requires it. Do not modify frozen migrations.

Validate the token once and discard it. Read public history by verified username.
No credential table or credential migration is required. Never put tokens in
source JSON, responses, logs, exceptions, or retained request objects. Resetting
an upstream token does not revoke Albumary sync: disconnect in Albumary to stop
polling. Upstream account-not-found requires re-verification, not empty success.
Anonymous quotas can be lower; obey returned rate headers. Exports remain later.

Use a typed existing source checkpoint: activation lower bound, covered boundary,
last attempt/success, bounded counts, sanitized error, and retry eligibility.
Do not duplicate facts in another table or introduce additional lifecycle states.

Authorize and capture existing provider source state, release the DB unit, validate
upstream, then recheck profile UUID/owner and observed provider source state inside
fresh `listening_write`. Changes to established sources or competing connects
reject stale validation. Empty DELETE is a no-op and does not cancel a first
connection still validating. No pending source, nonce table, or onboarding state
machine. Save identity, boundary, and lifecycle atomically.

Re-verifying the active same account preserves coverage. Explicit reconnect or
account switch (including switch back) starts a fresh whole-second boundary at or
after successful connection time. Exclude plays during disconnection while retaining
source identity/events/history. Existing retained events may still finish local
resolution after disconnection or reactivation.

Exit: ownership, empty disconnect, concurrent connects, active re-verification,
reconnect gap, account switch-back, and established-source disconnect races tested
on SQLite. Verify schema changes are absent unless specifically justified.

## 3. Implement bounded acquisition and register polling

Add history/token-validation methods beside the existing ListenBrainz lookup.
Use explicit timeouts, identifying User-Agent, response validation, and bounded
retry/backoff. Check token-validation `valid`, not just HTTP 200.

Use one ListenBrainz request pacing boundary for history, validation, and metadata
lookup, respecting the documented one-request-per-second application limit and
rate headers. A process-local mutex alone does not coordinate API and worker
processes. For the existing single-host deployment, use a small shared file-lock
and request-time/cooldown record under `DATA_DIR`, or an equivalent existing
cross-process primitive found during implementation. Keep rate waits/network I/O
outside database transactions. Do not introduce Redis or distributed scheduling.

Polling sequence:

1. Load an authorized/exact scheduled target snapshot and verified account identity.
2. End the read transaction before provider work.
3. Freeze an upper bound and page forward using exclusive `min_ts`. Upstream
   selects earliest matching rows then returns them descending. Clip locally at
   the fixed upper bound; never send both min/max parameters.
4. Bound requests, rows, and elapsed work. Commit only a completely acquired
   chronological prefix ending on a proved-complete timestamp second. Later polls
   catch up from saved coverage; no recursive interval subdivision or catch-up job.
5. Re-fetch/dedupe split boundary seconds. A page filled entirely by one second at
   the upstream maximum is ambiguous even if exactly that many listens exist.
   Report incomplete and preserve the last proved cursor; never silently skip it.
6. Apply bounded overlap, initially 72 hours and clamped to activation time, to
   catch recent late arrivals. Budget overlap so it cannot starve forward progress.
   Keep any necessary continuation in the existing checkpoint, not a new table.
7. Prepare each complete prefix oldest first. Recheck profile/owner, verified
   account, generation, and checkpoint inside fresh `listening_write`; invoke
   `stage_acquisition` and commit accepted events/counts/coverage atomically.
8. Return `PollAcquisition` for existing scheduled resolution; manual sync uses
   the same shared resolver and acquired preferred IDs.

Guarantee complete acquisition of the committed prefix, not chronological metadata
resolution/publication. The existing selector prioritizes the highest 100 current
IDs; keep that policy and test more than 100 events and delayed metadata across
subsequent passes. Do not add a new publication-order guarantee. Before commit,
interruption retries acquisition; after commit, shared resolution resumes locally.
Coverage is independent of newest accepted Spotify listen: empty, filtered-only,
and invalid-only intervals can still be completely checked. Never admit overlap
rows before the activation lower bound.

Register the handler in `POLL_HANDLERS`; reuse the current worker/timer. Existing
source CAS provides write safety for concurrent manual/scheduled calls. If duplicate
network work occurs, report/retry a conflict without inventing a separate lease.
Upstream request failures record bounded sanitized status only against a still-current snapshot.
A local pacing deferral before a page's first request can commit the already proved
prefix and its retry time. Give a deferred overlap page priority for the next pass.

Exit: multi-page/tied-time fetches, filtered-only and empty intervals, outages,
partial failures, 429 cooldown, disconnect races, and shared scheduling verified.

## 4. Expose a small backend contract

| Route under `/api/users/{user_slug}` | Contract |
| --- | --- |
| `POST /listenbrainz/connect` | Accept secret token; validate and atomically connect. Return safe verified identity and boundary. |
| `GET /listenbrainz/status` | Owner-only connection, identity, boundary, last check/success, newest accepted time, counts/error/retry facts. No secret or raw payload. |
| `POST /listenbrainz/sync` | Perform bounded acquisition and bounded shared resolution, following existing manual-sync semantics. Return counts and whether catch-up remains. |
| `DELETE /listenbrainz` | Disconnect/increment generation for established connections; empty disconnect is a no-op. Preserve sources, events, attempts, and history. |

Keep handlers thin. Use existing owner dependencies and error translation. Define
request/response schemas in `schemas.py`. Describe acquisition counts separately
from completed albums and pending metadata; do not promise all matching finishes
before a successful response. Long provider cooldowns should return a retryable
outcome rather than hold the HTTP request open indefinitely.

Add `listenbrainz_sync` to the existing backend origin projection and API contract
tests. Preserve first-origin semantics: a duplicate report does not create an
additional source attribution. Frontend labels/settings remain later work.

Exit: owner/non-owner API tests, correct disconnected/invalid-token/error responses,
no token exposure, and ordinary Spotify API behavior retained.

## 5. Validate shared behavior and document handoff

Extend meaningful cases in existing ingestion, connector-contract, resolution,
completion, migration, and operation-observability tests. Add provider-focused
client/adapter/API coverage where those boundaries are new. All providers mocked.

Required end-to-end checks:

- An album split across polls completes once through the shared writer.
- More than 100 events and delayed metadata drain through the existing resolver.
- Reconnect excludes disconnected-period plays; active re-verification/downtime
  preserve coverage. Test immediately before and exactly at second boundaries.
- Initial validation may finish after empty DELETE; competing connects and
  established-source mutations reject stale validation. No token is retained.
- Split ties, saturated seconds, and overlap-heavy polls never skip coverage
  or permanently starve forward progress.
- Retrying acquisition or failing after raw commit does not duplicate a listen.
- Repeats follow existing restart rules; no new same-day suppression.
- Wrong edition, missing album, and inferred representative release cannot bypass
  shared album/reference validation.
- Direct Spotify, Spotify ZIP, Last.fm, and ListenBrainz overlap fixtures establish
  exactly what existing five-field/timestamp dedupe does and does not collapse.
  Timestamp precision/text differences remain documented inherited limitations;
  do not add fuzzy global dedupe or block simultaneous connections without evidence
  and a separate shared behavior decision.
- Disconnect preserves user history and permits existing retained metadata work.
- Failed rate-limited/network calls cannot advance coverage; no provider call holds
  a SQLite transaction; tokens/raw payloads stay out of status and observability.

Run `make test` for backend implementation and migration checks appropriate to the
new revision. Evaluate failures against documented rules rather than preserving
faulty assertions. This planning change does not require a backend test run.

Update backend/logging docs with the new routes, source-specific checkpoint and
filter contract, proof-only tokens and disconnect semantics, cooldown/catch-up behavior, and known
upstream limitations. Keep the existing research and listening-model design as
shared references; this plan supersedes stale backend guidance in the local
`listenbrainz-sync-design.md`, without rewriting that working draft.

When opening a PR, calculate the required six-category LOC impact table using the
actual PR base/head merge base and include it in the PR and handoff. Implementation is authorized; publishing a PR is separate. Record validation
and independent review outcomes in the handoff.

## Remaining decisions and references

No immediate product decisions remain after the confirmed scope and reviewed
lifecycle choices above.
Implementation details (request budgets, checkpoint encoding, helper/file layout)
belong with the implementation and should be justified by fixtures and existing
conventions. Escalate only a demonstrated requirement to change shared domain rules
or the agreed scope. A real-account pilot can be performed later with explicit
account access; the plan does not assume one occurred.

- [Existing research](listenbrainz-albumary-research.md)
- [Shared listening design](listening-data-model-design.md)
- [Shared implementation history](listening-data-model-implementation-plan.md)
- [Logging conventions](logging.md)
- [ListenBrainz core API](https://listenbrainz.readthedocs.io/en/latest/users/api/core.html)
- [ListenBrainz JSON and mapping provenance](https://listenbrainz.readthedocs.io/en/latest/users/json.html)
- [ListenBrainz API pacing/authentication](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html)
- [Restricted integrated onboarding, outside v1](https://listenbrainz.readthedocs.io/en/latest/users/connect-music-services.html)
