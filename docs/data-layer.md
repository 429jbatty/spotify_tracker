# Data Layer

SQLite is the runtime source of truth. The default database path is derived from
`DATA_DIR`:

```text
$DATA_DIR/spotify_tracker.sqlite
```

If `DATA_DIR` is unset, development uses a repo-local `data/` directory. For
deployment, set `DATA_DIR` outside the repo and back it up.

## Legacy application tables at revision 0004

- `albums`: shared album metadata, MusicBrainz identifiers, release dates,
  source, metadata JSON, and artwork fields.
- `users`: listening profiles with a permanent UUID, optional Google account
  ownership, and a Spotify sync eligibility flag.
- `user_albums`: per-user album membership, tags, rating, and notes.
- `album_listens`: per-user completed album listen timestamps.
- `albums_in_progress`: per-user partial Spotify listening sessions.
- `user_app_state`: per-user state, including the `last_checked` tracking cursor,
  the opaque `spotify_tracking_generation`, and the `spotify_tracking_account`
  that owns the cursor and partials. A NULL account value identifies a connection
  with an unknown provider ID. A missing account row means older progress has
  no recorded attribution.
- `user_spotify_credentials`: per-user Spotify refresh tokens and sync status.

## Ownership

- SQLAlchemy models live in `backend/app/database/models/`.
- Engine creation, session factory configuration, and SQLite pragmas live in
  `backend/app/database/engine.py`.
- Schema initialization lives in `backend/app/database/schema.py` and applies
  Alembic revisions without creating profiles. Revisions live in
  `backend/app/database/migrations/versions/`.
- `AlbumCatalog(session)` owns shared album identity, metadata, artwork and
  physical cleanup of eligible catalog entries.
- `AlbumLibrary(session, user)` owns a profile's collection, listens and
  annotations. Library commands that change shared metadata rebuild credit
  facts in the same transaction.
- `AlbumStateRepository(session, user)` reads a profile's album state for the
  API and export, including its tracking cursor and in-progress albums. The
  library projection reads memberships and ordered listens in two queries.
  Import matching reads its own catalog projection without loading listens or
  feedback.
- `spotify_tracking_state.py` holds legacy cursor and partial-state reads for
  the old album-state projection. Current acquisition uses `ingestion_sources`.
- `SpotifyCredentialsRepository(session)` owns credentials, OAuth states, and
  staging sync status on the credential row.
- User lookup and creation belong in `backend/app/database/repositories/user_repository.py`.

## Listening-model repository map

These repositories implement the new listening model. Imports and Spotify poll
acquisition use Source and Event. Matching, completion and library API integration
follow in phases 4 and 5.

| Repository | Owns | Main entry points | Important rules |
| --- | --- | --- | --- |
| [IngestionSourceRepository](../backend/app/database/repositories/ingestion_source_repository.py) | Import receipts, connections and acquisition checkpoints | `create`, `require_snapshot`, `checkpoint_snapshot`, `polling_connections`, `connect_spotify`, `disconnect_spotify` | Sources belong to a profile; acquisition eligibility is checked by the source repository. Checkpoint updates verify incarnation, generation and the expected checkpoint; public origins expose only approved fields. |
| [SongEventRepository](../backend/app/database/repositories/song_event_repository.py) | Shared submitted identities, individual plays and their resolution state | `submitted`, `replayed`, `stage_batch`, `resolve`, `due` | Events are profile-scoped. Duplicates retain the first report/origin. Pending work stays discoverable after acquisition finishes or a connection disconnects. A ZIP replay recheck compares native evidence under the write lock. If the prior original disappeared, the batch rolls back and prepares again before writing. |
| [ListeningCatalogRepository](../backend/app/database/repositories/listening_catalog_repository.py) | Album identities, current MusicBrainz references and typed lookup caches | `get`, `create`, `set_reference`, `cache`, `cached` | Identified albums are shared; unresolved albums are private. Access checks protect private rows, which cannot enter shared caches. Reference changes do not rewrite pinned attempts. |
| [RecordingMappingRepository](../backend/app/database/repositories/recording_mapping_repository.py) | Automatic recording matches, personal corrections and recording selection | `record_auto`, `record_manual`, `recording_for` | Selection prefers supplied IDs, personal corrections, automatic matches, then community agreement. Genuine misses back off; transport failures are not negative matches. |
| [AlbumAttemptRepository](../backend/app/database/repositories/album_attempt_repository.py) | Pinned album attempts, credited plays and derived progress | `create`, `replace_matches`, `progress`, `delete_working` | Bound to one profile. Progress comes from events, not counters; published evidence is immutable. |
| [ListeningLibraryRepository](../backend/app/database/repositories/listening_library_repository.py) | Library membership, completed history and the ID-keyed library projection | `ensure`, `publish_automatic`, `manual_listen`, `remove_listen`, `remove_membership`, `records` | Bound to one profile. Publication checks coverage, repeat boundaries and legacy overlap and is idempotent. Initial membership origin is immutable. Removing an automatic listen excludes its credited events so ordinary processing cannot recreate it. |

**Transaction rule:** reads use the caller's session. All mutations require a fresh
session inside [listening_write](../backend/app/database/repositories/listening/transaction.py),
which takes the SQLite write lock and owns commit/rollback. Keep related event and
checkpoint writes in the same transaction; finish network calls beforehand.
Repositories flush changes but do not independently commit them.

Matching reads remain repository-owned: `SongEventRepository.resolution_inputs`
returns the event's submitted identity and active profile;
`RecordingMappingRepository.state` snapshots personal, automatic and community
inputs; `ListeningCatalogRepository.shared_group/shared_title/cached` expose
public candidates; `AlbumAttemptRepository.working_references` reads the current
profile and time window's pinned standard reference. `ListeningLibraryRepository` supplies
owned membership/history selection for explicit refresh. Services detach and
revalidate those facts; repositories perform no provider lookup.

The supporting [progress query](../backend/app/database/repositories/listening/progress.py)
derives coverage and expiration with an explicit `as_of_us`;
[legacy overlap checks](../backend/app/database/repositories/listening/legacy_guard.py)
compare retained historical evidence before automatic publication. Neither performs
remote metadata lookup or decides how source reports match a MusicBrainz album.

## Schema migrations

During the listening-model implementation, API/jobs target their supported revision
`0004`, not the repository's opt-in `0005` head. A database already at the supported
revision skips the migration transaction and
the database-wide foreign-key check. When an upgrade is needed, Alembic
validates foreign keys before committing. A migration failure stops startup.
The legacy application rejects a `0005` database before starting workers.

### Listening-model persistence and ingestion

The [design](listening-data-model-design.md) and
[implementation plan](listening-data-model-implementation-plan.md) describe the target.
`0005` implements its 11 core tables and preserves unrelated infrastructure; log
foreign keys now reference `ingestion_sources`. Frozen DDL, data conversion and
invariants live in `migrations/listening_v1/`, without imports from future services
or ORM models. The separate target registry is `models/listening/`; its initial
metadata is a copy of the frozen contract plus preserved infrastructure. The
acquisition paths use `0005` through target-schema integration fixtures. The
app initializer and remaining legacy library readers await the completed cutover.
The intermediate branch does not run as a complete app.
Do not edit the frozen contract
after release; evolve runtime models and add new revisions together.

Target mutations require `repositories/listening/transaction.listening_write(session)`:
a fresh unit of work takes `BEGIN IMMEDIATE`, then commits or rolls back all staged
operations. No network calls belong inside it. Source checkpoints, first-origin
events, catalog/mappings, library actions and automatic publication have focused
repositories. `listening/progress.py` derives coverage with an explicit `as_of_us`.
Published-reference updates are guarded by SQL triggers; repository operations
reject replacing/deleting published match sets. Profile erasure remains an explicit
child-first operation for later integration, not an ordinary match mutation.

Only an offline copy may opt into the staged schema:

```sh
DATABASE_URL=sqlite:////path/to/disposable.sqlite python -m alembic -x listening_schema=1 upgrade head
```

The default deploy command deliberately refuses this revision. `0005` cannot be
downgraded without losing facts; restore matching backup/code instead. For the
reviewed unversioned snapshot, use `_rehearse_listening_migration.py` to reconstruct
the baseline and run the complete chain; do not stamp a mismatched source.

### Existing migration conventions

A file-backed database uses a shared `<database>.migration.lock` during the
revision check and any upgrade. It waits up to 60 seconds for another
initializer. Keep the lock file in place for concurrent initialization on
one host. Stop older running application processes before migrating their
database.

The first revision, `0001`, freezes the schema. An existing database with no
Alembic revision must follow the
[adoption procedure](deployment.md#adopt-an-existing-sqlite-database).
A fresh database needs no adoption step.

For a schema change, start with a development database at the intended revision,
then edit the SQLAlchemy models and generate a draft revision from the repo root.
For the staged listening schema, add `-x listening_schema=1` before `revision`
to select the target registry; the ordinary command uses legacy models.

```bash
./.venv/bin/python -m alembic current
./.venv/bin/python -m alembic revision --autogenerate -m "describe schema change"
```

Review the draft. Write any data transformations explicitly, including
backfills for new required columns. Use SQLite batch operations when a table
must be rebuilt. When another table references the table being rebuilt, plan
the foreign-key change at the migration connection boundary. SQLite requires
changing enforcement outside the transaction. Validate with
`PRAGMA foreign_key_check` before committing the rebuild, and restore
enforcement after the transaction ends, including on failure. Revision
`0002` rebuilds the referenced `users` table to backfill and constrain the
permanent [profile UUID](authorization.md#schema-upgrade). A future rebuild of
`users` must preserve each UUID, retain its unique and non-null constraints, and
recreate the `users_profile_uuid_immutable` trigger.

Revision `0003` discards tracking partials marked complete and removes their
`completion_logged` column. Unfinished partials, listen history, memberships,
the cursor, and checkpoint account attribution are preserved. Downgrade adds
back a nullable column and cannot recover the discarded rows.

Revision `0004` removes the unused account password column and redundant full
owner index. Google identities, prebound accounts without a subject, bearer
sessions, and ownership records remain in place. The partial unique owner
index still enforces one profile per account. Downgrading restores the old
column with a retired placeholder and recreates the old index.

Apply the reviewed migration to a populated, disposable database before
deploying it.

```bash
./.venv/bin/python -m alembic upgrade head
./.venv/bin/python -m alembic check
make test
```

Manual Alembic commands use the application's database settings. Startup
preserves existing profiles. See the [deployment recovery guide](deployment.md#recover-a-failed-deployment)
for restoring a matching database backup.

## Engine and session lifetime

The API creates one SQLite engine and session factory per application. Routes
get that factory through `backend/app/dependencies.py` and open a session
for each unit of work. Import workers use the same factory and start a new
session inside each worker thread. Startup resumes eligible imports using
that factory. Shutdown disposes the API engine. Jobs interrupted by process
exit resume from durable checkpoints when eligible. In-memory databases lend
their single connection to one session at a time so each transaction is isolated.

Standalone commands may run before the API starts. In
`backend/app/job_database.py`, `job_session_factory()` initializes the configured
database once and disposes its engine when the command ends. The Spotify batch
uses it for profile discovery and each phase of every profile sync.
Single-session commands can use `job_session()`.

## Transaction boundaries

`backend/app/database/transactions.py` starts explicit SQLite transactions on
the caller's session. `begin_read` starts a real SQLite `BEGIN` or reuses the
current transaction. `begin_write` starts `BEGIN IMMEDIATE` or reuses the write
lock already held by the current transaction. Commit and rollback end that
lock. For an open deferred transaction, write-lock acquisition uses a no-op
update against the existing `user_app_state` table. SQLite may reject promotion
if a concurrent writer changed the read snapshot.

The transaction helpers, shared state functions, and credential status staging
methods leave session and transaction completion to the caller.

| Unit | Who ends the transaction |
| --- | --- |
| Spotify poll snapshot | The workflow closes its read unit before verifying the refreshed account or fetching a page. |
| Listening acquisition | The worker owns the fresh `listening_write` unit. It stages first-origin plays, skip counts, receipt progress or poll cursor, and successful Spotify credential status together. |
| Spotify connection changes | The OAuth service rechecks the pending state under the write lock. The source transition, credentials and invalidation of pending OAuth states commit together. |
| Spotify failure status | A fresh write unit records an error only if the captured authority, credentials and source checkpoint still match. |
| Album library | The remaining legacy commands keep their own commits. `stage_*` methods leave commit to the caller. |

A Spotify account reconnect retains that account's source and cursor with a new
generation. Connecting another account fences the old source and uses the other
account's receipt-independent cursor. Disconnected sources keep their retained
plays. Pending event reads use the event resolution fields and retry timestamp;
credentials and receipt terminal states do not gate resolution.

## Repository Rules

- Preserve the distinction between shared album metadata and user-scoped state.
- Keep the album-state and export read contract compatible with `AlbumState` in
  `backend/app/schemas.py`.
- Preserve listen history when refreshing metadata.
- Preserve local artwork paths when refreshed metadata only changes remote data.
- Keep queries and bulk writes in repositories. Services own workflow decisions
  and can stage field changes on records loaded in their unit of work.
- Pass the `User` resolved in the current session to the library or album-state
  repository. Owner dependencies return scalar `AuthorizedProfile` values.
  Protected effects reload the profile identified by that context under the
  SQLite write lock. Catalog-only jobs require a session.
- Pass the same session when several operations share a transaction. Manual
  album changes take the SQLite write lock after enrichment and emit activity
  after commit. Import review stages collection, feedback, and event updates
  in one write transaction. Automatic import candidates keep their existing
  library and candidate checkpoints.
- Removing an album from a library or deleting a profile can remove catalog
  entries with no memberships. Import cleanup also requires that no global listens remain.
- Explicit maintenance scripts may query the database directly for scoped
  audits, migrations, and repairs.

## Media Storage

`MEDIA_DIR` defaults under `DATA_DIR`. Cached artwork is served from FastAPI at:

```text
/media/artwork
```

The API may expose both remote and local artwork fields. Frontend display code
should use the normalized image URL returned through album state rather than
building media paths itself.

## Artwork Backfill

See the [artwork workflow design](musicbrainz.md#artwork-workflow-design) for
capabilities, catalog transactions, and cache behavior.

Spotify and Last.fm imports use MusicBrainz metadata for album matching, but
skip Cover Art Archive lookups during import matching so large imports stay
fast. Albums created from those import matches can therefore have MusicBrainz
release IDs and tracklists while still missing artwork.

Use the artwork backfill command to repair those rows from stored MusicBrainz
IDs only. It does not rerun full metadata refresh and should not change
canonical artist/title, release dates, labels, tracklists, tags, ratings, notes,
or listen history.

Dry-run is the default:

```bash
DATA_DIR=/opt/spotify_tracker/data make backfill-artwork
```

Before applying changes in production, back up the SQLite database:

```bash
sqlite3 /opt/spotify_tracker/data/spotify_tracker.sqlite \
  ".backup /opt/spotify_tracker/data/spotify_tracker.sqlite.bak-artwork-$(date +%Y%m%d-%H%M%S)"
```

Apply in bounded batches:

```bash
DATA_DIR=/opt/spotify_tracker/data make backfill-artwork ARGS="--apply --limit 100"
```

Repeat the apply command until the dry-run reports few or no remaining albums.
By default, apply mode also downloads found artwork into `MEDIA_DIR/artwork` and
updates `local_image_path`; pass `ARGS="--apply --no-cache-local"` to store only
remote artwork URLs.

## Inspecting Data

```bash
sqlite3 "$DATA_DIR/spotify_tracker.sqlite"
```

Useful SQLite shell commands:

```sql
.tables
.schema albums
.headers on
.mode column
```

Shared lookup-cache writes accept only `CacheResult` and `CacheCandidate` value objects; candidate projections contain canonical MusicBrainz group/release IDs. The catalog repository serializes the public allowlist and validates kind/status combinations. Legacy migrated candidate JSON is read as stored and requires Phase 4 verification before use.
