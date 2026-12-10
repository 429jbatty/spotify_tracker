# Application boundaries

This guide defines the intended application boundaries. Some existing workflows
still cross them in the ways noted below; it is not a claim that every module
already conforms. Preserve current behavior while improving a boundary, and make
deliberate transaction or product changes explicit. For the current service
inventory and entry points, see [Backend services](backend.md#services).

## Intended flow

```text
React view → frontend API service → HTTP router → application workflow
                                                 ├→ domain calculations
                                                 ├→ external-service client
                                                 └→ repositories → database
```

Jobs and commands enter the same workflows at their own entry points. Dependencies
are supplied at the edge; lower-level persistence code does not call back into
application workflows. Shared album metadata and user-scoped library data remain
separate concepts across every layer.

| Level | Knows and does | Should not own |
| --- | --- | --- |
| Frontend views | Interaction, presentation, and page-level refresh | SQL, database sessions, or direct provider access for stored album state |
| Frontend API/normalization | HTTP requests and consistent frontend album shapes | UI-specific state or database implementation |
| HTTP routers | HTTP validation, authentication/authorization, dependency setup, responses and expected error translation | SQL, provider calls, or detailed business workflows |
| Job/command entry points | Configuration, resource lifetime, starting a workflow, reporting outcomes | Duplicate business rules or ad hoc runtime persistence |
| Application workflows/services | Coordinate use cases, permissions already established by the entry point, domain rules, external lookups, and meaningful transaction checkpoints | SQL, engine construction, connection pragmas, or provider-specific HTTP details |
| Domain calculations | Transform inputs into results, such as credit facts or matching decisions | Opening sessions, writing data, HTTP or hidden external calls |
| Repositories | User-scoped and shared data access, queries, persistence operations and SQLite-specific implementation details | HTTP responses, external API calls, or orchestration of unrelated workflows |
| Database models/infrastructure | Table definitions; engine/session creation, schema initialization and SQLite settings | Product workflows or presentation |
| External clients | Provider-specific requests, retries, rate limits and responses | Direct application database writes or decisions belonging to a workflow |

`backend/app/observability/` is shared infrastructure without feature dependencies.
Workflows declare operation/stage names and counters; clients and database hooks
contribute measurements only inside an active operation. Listening write units
confirm or discard staged effect counters after transaction exit. Observation does
not own transactions, retry writes, or change domain decisions.

## Feature package convention

Listening source acquisition eligibility belongs to `IngestionSourceRepository`;
event staging delegates that check, while retained resolution work remains independent
of source lifecycle. `AlbumAttemptRepository` owns working attempts and progress;
`ListeningLibraryRepository` owns membership and completed-history commands,
including automatic publication within the existing atomic listening write.

The application uses one runtime model registry and schema `0005` for API,
imports, jobs, and maintenance. `database/models/listening` maps the listening
entities onto the same `Base` as account/profile infrastructure. Older table
layouts exist only in frozen migration code and migration test fixtures; there
is no old completion engine or schema-selection fallback. See the
[data-layer guide](data-layer.md#schema-migrations).

`services/` owns application use cases and feature-specific logic. Provider
transport belongs in clients, persistence in repositories, and HTTP handling at
the application boundary. Small cohesive operations may remain single modules.

- Default to `entrypoints.py` for multi-file feature packages whose operations
  are called from outside the package. Put supported operations and dependency
  setup there so callers can provide configuration and session dependencies
  without assembling internal helpers. Small single-module services can expose
  their operations directly. Use an entry point for actual coordination or
  dependency setup.
- Name internal modules for their responsibilities. Use `workflow.py` for a
  coordinated workflow when it warrants a separate module, and `models.py` for
  types shared across the feature. Neither file is mandatory.
- Make external calls, file operations, session lifetime, and commit/checkpoint
  ownership visible at the relevant boundary. Pass loaded data to calculations
  where practical. Workflows may have different transaction shapes.
- Callers use the feature's operations rather than its internal helpers.
  Repositories and provider clients do not call back into workflows. Keep
  HTTP-specific validation and error translation at the HTTP boundary.

Connections exposes its reads in `connections/entrypoints.py`. Its other
modules own aggregation, path search, and response shaping.
`artwork/entrypoints.py` exposes backfill and catalog caching and assembles
their dependencies from the supplied session and media directory.
The [artwork workflow](musicbrainz.md#artwork-workflow-design) uses a single
guarded checkpoint per album. A discovered remote URL can still be saved when
local caching fails.

Small standalone services can remain at the top level: Spotify OAuth and sync
eligibility, public activity, and credit-fact maintenance each have distinct
responsibilities. Provider HTTP clients, including Last.fm, live in `clients/`.
`LastfmImport`, `SpotifyZipImport` and `SpotifyPoll` compose provider clients
and pure parsers with the common writer. A factory creates a fresh workflow
for each dispatch. The finite import dispatcher owns receipt lifecycle and
invokes handler cleanup even during recovery from an already-acquired receipt.
The ongoing scheduler selects supported connected poll sources and returns one
outcome per exact source. Owner-initiated Spotify sync uses the concrete
Spotify workflow with an authorization context.

I/O-free source conversion lives in `services/listening/adapters/`.
`listening/plays.py` validates candidates and retains immutable original and
hydration evidence. `listening/ingestion.py` stages accepted plays, skip
counts and checkpoint updates in the caller's write unit.

`listening/resolution.py` coordinates short reads, off-lock provider work and
fenced writes. `resolution_inputs.py` detaches immutable facts and records their
dependencies; SQL remains in repositories. `metadata/` owns recording, group,
standard reference and position policy; clients own HTTP and parsing. Before application,
the workflow reloads database values beneath the write lock and validates all
plans before writing any of them. Album-derived recording results retain their
own plan's dependencies and are not reused as independent batch evidence.
`resolve_due_events` applies the fenced matches and calls
`listening/completion.py::rebuild_affected` in the same `listening_write`.
Completion groups events against pinned attempt snapshots and delegates reads,
match replacement and publication to repositories. The shared pure
`backend/app/listening_rules.py` owns runtime completion policy; the publisher
still validates the final persisted prefix and repeat invariants. Frozen migration
policy and database constraints retain their historical definitions. Coverage
comes from credited positions, never from a mutable numeric counter. Published prefixes
remain fixed; late evidence can rebuild unpublished windows.

## Transactions and sessions

- The API app or standalone job owns the engine; each request, worker or job
  unit owns its session. Never share a session across concurrent threads.
- A workflow decides which related operations must succeed or fail together and
  where durable checkpoints occur. Repositories participate in the same unit of
  work; their methods must clearly state whether they stage, flush or commit.
- Prefer an explicit unit-of-work/transaction boundary over passing raw sessions
  through business logic. It may wrap SQLAlchemy; do not introduce a framework
  or duplicate data classes merely to hide imports. Decide the smallest useful
  interface from actual workflows before standardizing it.
- Spotify poll, Spotify ZIP and Last.fm acquisition normalize outside the write
  unit. A fresh `listening_write` transaction takes `BEGIN IMMEDIATE`. The source
  repository rechecks owner, incarnation, generation, state and checkpoint.
  The event repository stages first-origin reports. Source updates and those
  reports commit as one unit. The event repository bounds SQL batches within that
  transaction, without committing individual chunks. Resolution reads due events independently of
  acquisition state.
- Listening repositories stage and flush changes; the calling workflow owns
  commit/rollback. Acquisition commits raw evidence and its checkpoint before
  metadata work. The later write commits resolution, attempt links, publication,
  and initial library membership together. Owner mutations use the same write
  unit and recheck authorization beneath the lock.
- Historical listens use the same library and history operations. Their source
  and original date precision are retained data, not an alternate runtime path.
  Migration receipts also retain deduplication facts so historical imports cannot
  recreate previously represented listens.

## Concrete example: album credits

Album writes stage credit facts through
[`CreditRepository`](../backend/app/database/repositories/credit_repository.py).
It flushes pending album changes before loading credit sources and flushes the
replacement facts in the same transaction. The calling workflow commits the
album and credit changes together. The [credit projection](../backend/app/credit_projection.py) takes
loaded metadata and a timestamp and returns the calculated facts.

The [standalone maintenance workflow](../backend/app/services/credit_fact_service.py)
uses the same repository and calculation for rebuilds. Its preview reads sources
and calculates facts without writing.

## Explicit exceptions and practical tests

- Schema initialization, future migrations, and intentional one-off audit/repair
  scripts may use database-specific SQL directly. Tests may seed and inspect data.
- Purpose-built bulk/read queries are appropriate where they express a real
  access rule or avoid excessive database calls. Do not replace them with many
  tiny generic operations purely for consistency.
- Database records or sessions currently cross some service boundaries. Evaluate
  each case by whether a simpler contract improves clarity and testability; do
  not claim SQLite independence or force a wholesale conversion.
- Connections currently uses scalar SQLAlchemy rows as input to feature
  calculations. Import routes still coordinate background worker startup, and
  Spotify OAuth includes provider-specific calls. Treat these as current
  boundaries to review when those workflows change, not patterns that every
  feature must copy.
- Audit by workflow: trace entry point → service → repository, identify direct
  SQL, ownership of sessions/commits, reverse dependencies and provider calls;
  classify an intentional exception or a concrete simplification. Preserve
  same-transaction behavior and add focused tests before moving boundaries.

Spotify ZIP replay probing owns an idle worker session for a short read and closes it before catalog requests. Probe matches and conflicts are hints only; the acquisition writer rechecks under its write lock.
