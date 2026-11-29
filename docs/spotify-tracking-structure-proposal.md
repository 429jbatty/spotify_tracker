# Spotify tracking implementation plan

**Status: implemented.** This plan records the tracking portion of group 3 in
the [review plan](spotify-tracking-code-review.md). Baseline:
PR 59, commit `3bf6f9a524ce722546e3776d16c1f32429ab9054`. Account for subsequent
changes before implementation. The [implementation prompt](spotify-tracking-implementation-prompt.md)
is the short execution handoff; this plan owns the design and acceptance criteria.

Make live tracking easier to follow and modify by exposing side effects,
consolidating responsibilities, and deleting replaced mechanisms. Apply the
[service simplification principles](services-structure-review.md#workflow-redesign-principles).
Relocating code alone does not complete this work.

## Scope and preserved requirements

Keep the implemented sequence: consistent snapshot read, provider work outside
database sessions, validation under the write lock, and one atomic successful
commit. Tracking already has suitable commit ownership; finish its preparation
and module boundaries without replacing the transaction architecture.

Preserve these product and data-integrity requirements:

- Completed listens, memberships, feedback, shared metadata, and profile isolation.
- Album identity safeguards, including ambiguity and stale membership rejection.
- Protection against overlapping syncs, profile replacement, connection changes,
  revoked manual authority, and stale failure-status writes.
- Atomic listens, credit facts, progress, account attribution, generation, and
  successful-sync status. Existing resolved albums retain their shared metadata.
- One shared manual/scheduled tracker; active, eligible scheduled profiles do
  not acquire a manual-owner requirement.
- The completion threshold, distinct-track counting, Spotify album eligibility,
  48-hour stale policy, and completion after processing the entire fetched batch.
- Cleanup and completion checks on empty fetches; completion timestamps remain
  the partial's `last_played`.
- MusicBrainz matching, repeat-enrichment shortcuts, no-match fallback, and
  propagation of provider failures to the existing sanitized error boundary.
- Timestamp filtering by instant, single-page fetching, and its full-page diagnostic.
- Count meanings: fetched plays, completion candidates including duplicate stored
  timestamps, and newly added profile memberships.

Internal interfaces, incidental behavior, and obsolete representations may
change. Existing tests are evidence, not additional immutable requirements.
The deliberate changes below govern conflicting tests and older plans.

Do not add pagination, per-track completion emission, multiple listening
sessions within one fetched batch, automatic retries, a play ledger, queue,
lease, or general workflow framework.

## Final ownership and module layout

Paths below are relative to `backend/app/`.

```text
clients/
  spotify_user.py
services/
  spotify_tracking/
    entrypoints.py
    workflow.py
    preparation.py
    completion.py
    models.py
```

| Owner | Responsibility and boundary |
| --- | --- |
| `spotify_tracking/entrypoints.py` | Existing public manual/scheduled functions, standalone job database lifetime, batch dispatch, correlated outcomes, and sanitized public errors. Calls one shared workflow. |
| `spotify_tracking/workflow.py` | Session lifetime, consistent snapshot, initial validation, conditional generation initialization, preparation outside the session, final locked commit, and guarded failure status. Rename `_checkpoint` to `_commit_tracking_result`. |
| `spotify_tracking/preparation.py` | Effective starting progress, recent-play and album-fact fetching, calculation orchestration, repeat hints, and shared metadata enrichment. Provider work is explicit; no application database access. |
| `spotify_tracking/completion.py` | Supplied-data stale expiry, chronological play application, distinct-track accumulation, album eligibility, and completion candidates. Explicit processing time; no clients, database, logging side effects, or internal clock. |
| `spotify_tracking/models.py` | Existing intents, prepared results, expected errors, and the scheduled execution target. Entry points no longer import a private target from workflow. |
| `clients/spotify_user.py` | User-token authentication, recent plays, album facts, timestamp filtering, and provider normalization. No application persistence or workflow policy. |

Keep `TrackingSnapshot` and detached repository projections in their current
layer unless a concrete dependency problem requires a change. Repositories must
not import service orchestration. Reuse data shapes rather than adding DTOs for
every phase. Preserve public entry-point names while migrating import paths.

```text
router/job -> entrypoints -> workflow -> repositories + transaction helpers
                                   -> preparation -> user Spotify client
                                                  -> completion rules
                                                  -> shared metadata service
```

This layout is an ownership map, not a reason to add forwarding functions.
Preparation remains one readable orchestration function using a small calculation
API. Remove the full-state envelope used only to adapt root tracking helpers.
Avoid repeated copying and normalization of equivalent data; the captured
snapshot must remain unchanged.

## Preparation sequence

1. **Resolve starting progress in one named helper.** Recorded attribution reuses
   the cursor and copied partials. Missing attribution retains a valid legacy
   cursor but discards unattributed partials. With no valid cursor, establish a
   baseline without historical listens. Missing attribution and an explicit
   NULL account ID remain distinct. Keep this necessary policy in one place.
2. **Fetch recent plays.** Preserve timestamp filtering and cursor advancement.
   Baseline-only runs return before album-fact fetching or calculation. Capture
   the empty-page baseline timestamp before the request, as currently implemented.
3. **Prepare calculation inputs.** Capture normal processing time after recent-play
   fetching, at stale cleanup, and supply it to pure calculations. Expire partials
   before determining which albums need facts. Request facts for played IDs
   without surviving partials, in first-appearance order after chronological sorting.
4. **Calculate progress and candidates.** Use supplied partials, plays, facts,
   time, and threshold. Check completion after the entire batch, including empty
   fetches. Album eligibility has one calculation owner; selecting IDs needing
   facts must not become another eligibility algorithm.
5. **Enrich candidates.** Use the existing unambiguous repeat hint or call the
   shared metadata service. Build the existing prepared result for the writer.
   Keep metadata matching outside this feature.

**Album-fact deduplication is decided:** fetch at most once per distinct required
album per run, including rejected singles and other non-albums. At baseline,
two plays of one rejected single cause two requests; the new expectation is one.
A local dictionary suffices. Add no cache class, persistent cache, planner
framework, parallel requests, or swallowed provider errors.

## Transactions and identity

| Workflow phase | Transaction owner and effect |
| --- | --- |
| Snapshot read | Workflow opens a short consistent read and closes it before providers. |
| Missing-generation initialization | Workflow uses a separate guarded write transaction, commits initialization only, then reads a fresh snapshot. |
| Successful result | Workflow locks before guards and stages listens, new-album credits, progress, account, status, and generation in one commit. Checkpoint repository methods do not commit. |
| Unexpected failure status | Workflow conditionally commits status in a fresh locked session only while the captured guard still matches. |

Retain shared transaction helpers, tracking-state persistence, and credential/
restore invalidation. Do not add a unit-of-work layer, combine repositories
solely to reduce their count, or rewrite unrelated `AlbumLibrary` command commits.
See the existing [transaction contracts](data-layer.md#transaction-boundaries).

Keep integer profile IDs for relationships, UUIDs for profile lifetime, slugs
for URL selection, and account IDs for ownership. Generation invalidates a
tracking checkpoint; Spotify account attribution governs retained progress.
These responsibilities are distinct. Preserve final profile, eligibility,
credential/account, generation, and catalog/membership checks. Manual runs
recheck ownership; scheduled runs remain trusted eligible jobs.

## Replacement and removal contract

| Existing mechanism | Required replacement and removal |
| --- | --- |
| `spotify_tracking_service.py` | Move actual entry-point responsibilities into the package, migrate callers, delete the old module. |
| `spotify_tracking/derive.py` | Replace mixed preparation with the sequence above; delete the old module. |
| Root `tracking.py` | Move the one rule implementation to supplied-data completion functions; remove hidden I/O, clock reads, adapter envelope, and the root module. |
| Root `spotify_manager.py` and `CredentialsManager` | Move the adapter and replace the stateless, one-use manager with a direct `create_user_spotify_client(refresh_token)` factory; delete both old paths. |
| `_spotify_client` and credential dictionary assembly | Use the direct factory with existing `config.py` settings infrastructure and environment precedence. Do not layer a factory over old machinery or add a configuration hierarchy. Token refresh occurs after the snapshot session closes. |
| `utils.get_local_credentials`, `load_state`, and `save_state` | Move configuration to its actual owner; migrate test-only state callers to test support using real repositories; delete root `utils.py`. Preserve meaningful restore/configuration coverage. |
| Runtime `completion_logged` | Migrate stored state and normalize old restore input as below, then remove the field and normal-path branches. |

Migrate routers, jobs, fixtures, mock targets, operational logging references,
and documentation together. Leave no forwarding facades or compatibility
re-exports for removed imports. Keep root `main.py` as the thin job launcher.
Update `AGENTS.md` navigation when implementation lands.

## Retiring completed partial state

At the baseline, no production path set `completion_logged` true. Successful
tracking removed completed partials. Retire the flag in a separately reviewable change
from structural extraction, within this tracking task.

- Add an incremental Alembic migration after existing revisions. Remove persisted
  completed partials, preserve unfinished partials and completed history,
  memberships, cursor, and account attribution, then drop the column. Leave
  historical migrations unchanged.
- At snapshot restore, accept old input but discard completed partials and
  ignore false/null flags on unfinished partials. Normalize before calculating
  which persisted partials to retain or delete. Do not carry the flag through
  normal calculations or shared persistence staging.
- Remove the field from the ORM model, normal persistence, calculation, and
  declared API output schema. The current frontend has no references to it.
- Completed partials disappear from emitted progress. In
  `test_empty_fetch_completes_eligible_partials_and_removes_stale_ones`, replace
  the assertion retaining `already-logged`; its removal is intentional. Verify
  no extra listen is created.
- Test populated/fresh migrations, failure rollback, unfinished work and history
  preservation, and old snapshot input. Document downgrade limitations; a
  restored column does not reconstruct discarded completed partials.

Keep old-input handling at restore. Missing-generation and account-attribution
initialization remain necessary for supported states, new profiles, and restores.
Do not upgrade existing development or production databases during this task.

## Excluded workflows

Leave password-authentication scaffolding, app-wide auth packaging, disconnect
response policy, manual-album locking wrappers, imports, shared metadata/root
relocation, artwork, and Connections for separate work. Necessary caller and
fixture migrations are included. OAuth connection lifecycle and application-
credential Spotify catalog lookup remain outside live tracking.

The broader root-module inventory remains a backlog; it does not expand this
task. Do not move shared MusicBrainz or metadata logic beneath tracking. Update
documents to distinguish this completed slice from later work.

## Validation and completion

Retain or rewrite meaningful file-backed concurrency, identity, account-transition,
rollback, authorization, and profile-isolation tests. Delete tests whose only
purpose was maintaining obsolete wrappers or behavior. Explain intentional
changes and cover the supported result. A failing test warrants investigation,
not automatic restoration of old code.

Add focused coverage for supplied-data calculation with fixed times; stale
cutoff boundaries; ordering and unique tracks; per-run fact deduplication;
no fact requests for surviving partials or baseline runs; empty-fetch behavior;
unchanged snapshot inputs; provider failure without a successful checkpoint;
and completed-state migration/restore normalization. Preserve count meanings.

Run `make test` with an available Python environment and `git diff --check`.
Use temporary database/media directories and remove inherited `DATABASE_URL`
when running discovery so app startup cannot migrate an existing database.
Mock providers. The historical full suite had 413 tests, one skipped; test
count is not an acceptance target. Follow `docs/logging.md` when changing logs.

Completion requires:

- One completion-rule implementation, user provider adapter, client-construction
  path, shared manual/scheduled tracker, and successful checkpoint owner.
- No stale runtime callers, duplicate implementations, forwarding facades,
  parallel DTO hierarchies, or adapters retained only for deleted tests.
  Historical migrations and deliberate old-input tests may retain old names.
- A final call path whose every hop contributes identifiable work.
- Separate reporting of code relocated, mechanisms eliminated, and mechanisms
  introduced. File deletion alone is not evidence of simplification.
- Ordinary runtime tracking code approximately flat or smaller than PR 59;
  explain material growth through a specific requirement. Do not compress
  readable code to meet a quota. Separate runtime changes from tests, migrations,
  and documentation.
- One independent review against these simplification criteria. Address concrete
  findings without restarting an open-ended redesign loop.

Report the final path, actual removals, intentional behavior/test changes,
necessary remaining compatibility, validation, and unmet criteria. Passing
tests alone does not establish that the redesign is complete.
