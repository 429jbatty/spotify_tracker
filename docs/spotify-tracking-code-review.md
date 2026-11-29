# Spotify tracking code review and action plan

Reviewed November 28, 2026, against the current code, including uncommitted
changes, in `spotify_tracker-router-boundaries`.

The initial assessment below records the review baseline. See the action groups
for implementation status.

The review comments point to three related improvements: explicit execution
authority, clear transaction ownership, and clearer preparation boundaries.
Keep the core workflow: read consistent state, close the session, perform
provider work, recheck under the write lock, and commit all tracking changes
atomically. Work through the three action groups below in order rather than
treating every comment as an independent redesign.

## Original comments and initial assessment

### Auth and router flow

#### C1 Centralize authorization and session handling

> Check auth flow through routers - should it be more centralized? Should routers not need both session and session factory?

**Partly agree.** Authentication logic already lives in `auth_service`, but
routers repeat its invocation and HTTP error handling. Both dependencies serve
a purpose: the request session authorizes the caller, while the factory provides
fresh tracking transactions. The awkward part is the router explicitly closing
its injected session. A reusable dependency could return detached authorized
profile information after closing its own short session.

Evidence: `backend/app/routers/spotify.py`, `backend/app/dependencies.py`, and
`backend/app/services/auth_service.py`.

#### C2 Spotify client factory

> Is the way _spotify_client is used in the tracking workflow a design smell?

**Mostly disagree.** Passing a factory into the workflow is useful dependency
injection. It combines application settings with the profile refresh token and
creates the client after the database read session closes. The naming and
root-level configuration dependency are less clear: `_spotify_client` creates
a client, and the `SpotifyClient` type alias actually describes a factory.
Prefer `create_spotify_client` and `SpotifyClientFactory`.

Evidence: `backend/app/services/spotify_tracking_service.py` and
`backend/app/services/spotify_tracking/workflow.py`.

#### C3 Profile and actor identity

> The way that user slug, profile id, and actor profile id are all required throughout the flow seems like a bit of a design smell. I wonder if we need some lightweight but more robust authentication object/framwork?

**Agree with a lightweight typed context.** The identities have different
purposes: the slug selects a profile, the profile ID protects the exact
authorized profile against deletion/recreation, and the actor account ID
identifies its initiating owner. The code uses an actor **account** ID, not an
actor profile ID.

The concrete weakness is that optional arguments implicitly select manual or
scheduled execution. A direct check confirmed that supplying an actor account
ID without a profile ID silently skips ownership checks, including after an
owner change. The current HTTP route supplies both, so this is an internal API
footgun rather than a demonstrated endpoint bypass. Use explicit manual and
scheduled contexts with required fields; a new authentication framework is
unnecessary.

The previous entry point was `run_tracking_for_user`. The shared validation
functions now check `AuthorizedProfile` or a scheduled target.

### Data boundaries

#### C4 Transaction helpers in the tracking repository

> Boundary smell with the way the data repository needs a begin_read method and associated stuff and how it is in charge of this stuff. I think a centralized or shared area or helper or something might make more sense?

**Agree about location; retain the transaction behavior.** Explicit SQLite
transactions provide a consistent multi-query read and serialize final guard
checks with writes. Credentials and snapshot restore reuse the tracking
repository for locking and tracking-state operations, making it a shared
infrastructure dependency. Extract transaction helpers into database
infrastructure and clarify the shared progress/account/generation operations.
Preserve the existing locking semantics.

Evidence: `SpotifyTrackingRepository.begin_read` and `begin_write`,
`SpotifyCredentialsRepository`, and `AlbumStateRepository.replace`.

#### C5 Repository count and weight

> I think maybe I have way too many repositories which causes the repositories in general to feel really heavy.

**The clearer issue is responsibility, not repository count.** Catalog identity,
profile membership/listens, credentials, and tracking progress are distinct
concerns. However, some repository methods stage changes, others commit, and
some coordinate other repositories. Callers must know those differences.
Clarify transaction ownership and staging contracts before deciding whether
specific repositories should be combined. Avoid a repository-wide consolidation
as part of this tracking change.

Evidence: staging methods in `SpotifyTrackingRepository` versus committing
operations in `SpotifyCredentialsRepository`, `AlbumLibrary`, and
`AlbumStateRepository`.

### Workflow structure

#### C6 Workflows versus services

> Would it make sense to split up workflows from services? Not sure if the way a service is defined is a vague thing or pretty solid already.

**Partly agree.** There is already a useful separation: the public service owns
entry points, database lifetime, batch dispatch, and outcome logging; the
workflow coordinates transaction phases; preparation performs provider work and
builds proposed changes. Make those responsibilities explicit first. A new
top-level `workflows/` directory is optional and does not itself improve the
boundaries.

Evidence: `spotify_tracking_service.py` and the `services/spotify_tracking/`
package.

#### C7 Tracking snapshot name

> Tracking snapshot seems like a bad class name if it doesn’t represent any tracking data yet but only data needed to get the snapshot

**Disagree with the premise.** It contains persisted tracking data: cursor,
partial albums, membership identities, connection attribution, and the captured
guard. It represents state before the provider fetch. `TrackingRunSnapshot`
could make that distinction clearer, but this is optional naming cleanup.

Evidence: `TrackingSnapshot` in
`backend/app/database/repositories/spotify_tracking_records.py`.

#### C8 Snapshot loading and preparation

> Workflow seems like it could benefit a redesign from loading snapshot to prepare_tracking. The derive.py seems like an especially bad file name but maybe that would be cleaned up as part of this.

**Agree about preparation clarity; keep the overall transaction sequence.**
`prepare_tracking` applies the upgrade policy, fetches plays, invokes progress
rules that may fetch Spotify album metadata, retrieves MusicBrainz metadata,
and constructs completion intents. `derive.py` understates this network
activity. Rename it `preparation.py` and separate provider fetching, completion
calculation, and enrichment where that makes the rules independently usable
and testable. Keep provider work outside database sessions.

Evidence: `services/spotify_tracking/derive.py` and
`tracking.update_album_progress`.

#### C9 Root-level Python modules

> Some python files are at the highest level of the repo which doesn’t seem to make any sense? tracking.py, spotify_manager for example?

**Agree as organizational cleanup.** Both modules remain active: `tracking.py`
holds progress/completion rules, while `spotify_manager.py` implements the
Spotify adapter and token-refresh setup. Move them into deliberate feature and
provider locations, updating all imports and tests. Their current location is
not itself a behavioral defect.

#### C10 Checkpoint name

> The _checkpoint function is important and seems like it has a really bad name.

**Reasonable naming improvement.** It validates the run, resolves album identity,
appends listens, stages credits, updates progress/status, rotates the generation,
and commits. `commit_tracking_result` communicates its responsibility better.
Keep these writes atomic.

Evidence: `_checkpoint` in `services/spotify_tracking/workflow.py`.

#### C11 Repeated authorization and state checks

> Overall seems like due to a weird flow and breakup of functions we may re-validate auth and database state too often making the whole thing unintuitive + heavy.

**Mostly disagree with removing checks.** Request authorization authenticates
the caller; snapshot validation establishes starting eligibility; final locked
validation rejects changes during provider work. Legacy generation
initialization occasionally adds another locked check and fresh read. Tracking
rechecks captured identities and current database facts rather than repeatedly
authenticating the bearer token. Share policy and improve names, but retain the
checks at their transaction boundaries. No performance bottleneck was
established by this review.

Evidence: `_load_snapshot`, `_guard_matches`, and tests covering overlapping
syncs, owner changes, credentials, reconnects, and restore conflicts.

#### C12 Legacy behavior in preparation

> What is the legacy behavior doing in prepare_tracking? Do we need that?

**Retain for upgrade compatibility.** Older progress has no recorded Spotify
account attribution. The branch keeps a valid old cursor to avoid replay,
discards unattributed partials, and establishes a baseline without creating
historical listens when no valid cursor exists. The transition persists only
when the final commit succeeds. Isolate it behind a named starting-progress
policy; remove it only after supported databases are migrated and a replacement
policy is explicit.

Evidence: the account-transition policy in
[the redesign](spotify-tracking-redesign.md) and legacy transition tests in
`tests/test_spotify_tracking_transitions.py`.

## Action plan

The [authorization design](authorization.md) and
[route inventory](authorization-route-inventory.md) document the app-wide
implementation for group 1. Groups 2 and 3 follow group 1's acceptance review.

| Order | Work group | What we will do | Comments addressed | Status |
| --- | --- | --- | --- | --- |
| 1 | Explicit execution authority | Migrate all applicable routers to shared owner/account dependencies, using session-bound or detached authority as appropriate. Make tracking execution explicit, close post-I/O authorization gaps, and remove obsolete auth plumbing. Preserve public/OAuth policies and final guards. | C1, C3, C11 | Complete; independently reviewed |
| 2 | Clear transaction ownership | Extract SQLite transaction helpers into database infrastructure. Clarify shared progress, checkpoint-account, and generation operations. Document which tracking-related operations stage and which commit; preserve atomicity without consolidating repositories broadly. | C4, C5 | Complete; independently reviewed |
| 3 | Clear preparation and module layout | Implement the agreed tracking plan, retiring replaced modules and completed-partial state. Shared metadata/root relocation remains a separate later slice. | C2, C6, C7, C8, C9, C10, C12; remaining C11 clarity | Tracking implemented. Shared metadata and MusicBrainz relocation remain open. |

### Group 1 acceptance criteria

- Complete the authorization blueprint's app-wide route inventory, cleanup audit,
  post-I/O regression checks, and independent implementation review.
- Manual execution requires the authorized profile ID, UUID, canonical slug, and actor account ID.
- Scheduled execution is selected explicitly rather than inferred from omitted IDs.
- Incomplete identity combinations cannot silently disable ownership checks.
- Owner-only API behavior, scheduled eligibility, and commit-time ownership
  checks remain covered by tests.
- Request authorization releases its database resources before provider work.

### Group 1 implementation review

Group 1 review found no blockers. Validation covered all 50 registered routes,
the full backend suite (407 tests, one skipped), an independent 47-test focused
run, and fresh/populated Alembic upgrade and integrity checks. Superseded router
auth helpers and optional tracking identity APIs were removed. The implemented
[authorization reference](authorization.md) documents the field-validation
precedence change from shared dependencies.

### Group 2 acceptance criteria

- Generic SQLite transaction helpers no longer belong to the tracking repository.
- Shared tracking-state operations have a clear owner and staging contract.
- Reads remain consistent across credentials, cursor, partials, and memberships.
- Listen, credit, progress, status, and generation writes still commit or roll
  back together, and stale runs cannot overwrite newer work.
- Credential transitions and restore still invalidate in-flight tracking runs.

### Group 2 implementation boundaries

| Owner | Current responsibility |
| --- | --- |
| `database/transactions.py` | Explicit SQLite read snapshots and write-lock acquisition for caller-owned sessions. |
| `spotify_tracking_state.py` | Shared reads and staging for the cursor, partials, checkpoint account, and generation. |
| `SpotifyTrackingRepository` | Tracking-specific guard and composite snapshot reads, album identity, and listen staging. |
| `SpotifyCredentialsRepository` | Credential status staging and existing credential and OAuth state commits. |
| Tracking workflow | Separate generation initialization, atomic checkpoint, and conditional failure-status commits. |
| `AlbumStateRepository`, `AlbumLibrary`, and auth and OAuth services | Existing command commits and explicit read releases at their original boundaries. |

The [commit matrix](data-layer.md#transaction-boundaries) records when each
transaction ends. The observations in C4 and C5 describe the original code.

### Group 2 implementation review

- No blocking findings. Commit/rollback ownership and the album identity,
  listen staging, and authorization guard rules were verified unchanged.
- Validation: 93 focused tests passed; the full suite ran 413 tests with one
  opt-in live-provider test skipped. The independent reviewer passed 47 tests.
- Real file-backed SQLite checks cover snapshot consistency, deferred write
  conflicts, lock reacquisition after commit/rollback, staged/flushed work,
  shared-state rollback and profile isolation, and locking before guard reads.
- Old transaction/state forwarding methods were removed. Production use of
  `SpotifyTrackingRepository` is confined to the tracking workflow.
- No route, schema, migration, or frontend changes. Production Python grew
  by 43 physical lines, including the two shared modules, against `1deb207`.

### Group 3 scope and relocation inventory

The [tracking implementation plan](spotify-tracking-structure-proposal.md) owns
the agreed boundaries, explicit requirements, removals, intentional behavior
changes, and acceptance criteria for the completed tracking slice. Its decisions
supersede the initial assessment where they conflict. The [short implementation
prompt](spotify-tracking-implementation-prompt.md) records the handoff.

The isolated backend suite ran 421 tests on Python 3.10.6 with one opt-in live
provider test skipped. An independent review approved the implementation after
a test fixture portability fix and passed 19 focused tests. Ordinary runtime
Python shrank by 80 physical lines from the PR 59 baseline. Revision `0003`
adds 18 migration lines.

The inventory below records the original group-3 scope. The tracking slice
moved its calculations and the user Spotify adapter, removed `utils.py`, and
kept `main.py` as the job launcher. Shared metadata and MusicBrainz relocation
remain later work.

| Current root module | Intended responsibility and destination |
| --- | --- |
| Former `tracking.py` | Superseded by supplied-data rules in the tracking package. |
| Former `spotify_manager.py` | Superseded by the user-token adapter in `backend/app/clients/spotify_user.py`. |
| `musicbrainz_client.py` | Backend MusicBrainz client, preserving retries and rate limiting. |
| `musicbrainz_resolver.py` | Backend metadata matching/search feature. |
| `album_metadata_service.py` | Backend metadata service. |
| `metadata_refresh_service.py` | Backend metadata refresh service. |
| Former `utils.py` | Credentials moved into application settings. Snapshot fixture helpers use repositories from test support. |
| `main.py` | Remains the thin default-user tracking job launcher. |

- Update production imports, jobs, maintenance scripts, tests/mock targets,
  logger-name references, and documentation together.
- Remove superseded root modules after migrating callers; do not leave
  forwarding wrappers merely to preserve old imports.
- Preserve metadata matching, retry/rate-limit, refresh, and persistence behavior
  during relocation. Moving these modules does not authorize redesigning their
  algorithms or the separate import/maintenance workflows.
- Treat root entry points and package markers separately from application logic;
  placement alone is not a reason to remove them.

### Tracking slice acceptance

- Names and module boundaries reveal which operations perform network calls.
- Completion calculation uses supplied data without hidden provider/clock calls.
- Remove superseded tracking modules, credentials scaffolding, state wrappers,
  and completed-partial flags as specified in the implementation plan. Do not
  expand this task to finish the broader relocation backlog.
- Client creation still happens outside the database read session.
- Legacy cursor, partial-discard, baseline, and retry behavior remain covered.
- Existing API count fields and completion rules remain unchanged.
- Rewrite or remove tests that protect obsolete behavior, including retaining
  already-completed partials. Preserve the plan's explicit integrity requirements.
- Report actual mechanisms eliminated separately from code moved. The plan's
  simplification criteria govern completion, not the old test count or filenames.

## Validation baseline

The initial investigation passed 52 focused tests across these modules, using
the main checkout's Python virtual environment because this worktree has none:

```sh
/Users/jacobbattenberg/Documents/github/spotify_tracker/.venv/bin/python -m unittest \
  tests.test_spotify_tracking_service \
  tests.test_spotify_tracking_checkpoint \
  tests.test_spotify_tracking_transitions \
  tests.test_api_profile_authorization \
  tests.test_spotify_oauth_service \
  tests.test_tracking -q
```

For implementation, add focused regression coverage for each changed contract
and run the full backend suite (`make test`, with `PYTHON` overridden to an
available environment if needed). Preserve mocked provider boundaries.

The broader workflow inventory remains in
[router-boundary-inventory.md](router-boundary-inventory.md). This plan covers
the Spotify tracking review, not the remaining import and maintenance redesigns.
