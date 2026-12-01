# Data Layer

SQLite is the runtime source of truth. The default database path is derived from
`DATA_DIR`:

```text
$DATA_DIR/spotify_tracker.sqlite
```

If `DATA_DIR` is unset, development uses a repo-local `data/` directory. For
deployment, set `DATA_DIR` outside the repo and back it up.

## Main Tables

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
- `SpotifyTrackingRepository(session)` reads the composite tracking snapshot
  and guard. It resolves album identity and stages listens, new catalog rows,
  and memberships in the workflow's transaction.
- `spotify_tracking_state.py` shares cursor, partials, deferred completions,
  checkpoint account, and generation persistence across tracking and credential
  commands.
- `SpotifyCredentialsRepository(session)` owns credentials, OAuth states, and
  staging sync status on the credential row.
- User lookup and creation belong in `backend/app/database/repositories/user_repository.py`.

## Schema migrations

The API and standalone jobs check the SQLite revision against Alembic head
on startup. A database already at head skips the migration transaction and
the database-wide foreign-key check. When an upgrade is needed, Alembic
validates foreign keys before committing. A migration failure stops startup.

A file-backed database uses a shared `<database>.migration.lock` during the
revision check and any upgrade. It waits up to 60 seconds for another
initializer. Keep the lock file in place for concurrent initialization on
one host. Stop older running application processes before migrating their
database.

The first revision, `0001`, freezes the schema. An existing database with no
Alembic revision must follow the
[adoption procedure](deployment.md#adopt-an-existing-sqlite-database).
A fresh database needs no adoption step.

For a schema change, start with a development database already at head, then
edit the SQLAlchemy models and generate a draft revision from the repo root.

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
| Tracking read | The workflow reads one consistent snapshot and closes the read transaction before provider calls. An absent generation is a valid initial version. |
| Tracking checkpoint | The workflow checks guards under the write lock and commits listens, catalog, membership, credits, progress, checkpoint account, success status, and generation once. |
| Tracking failure status | The workflow opens a fresh locked transaction and commits the error only if the captured guard and checkpoint account still match. |
| Credential and OAuth state commands | `create_oauth_state`, `discard_oauth_state`, `connect_profile`, and `delete_for_user` commit their own changes. The caller holds the write lock before installing or deleting credentials. |
| Album library | Commands keep their own commits. `stage_*` methods leave commit to the caller. |
| Authorization and OAuth provider exchange | `begin_profile_write` rolls back the authorization read before taking the write lock and rechecking the profile ID, UUID, and owner. Spotify disconnect uses this helper. The Spotify callback rolls back before the provider exchange and validates the pending state again under the write lock. |

A credential replacement retains progress only when the incoming known Spotify
ID matches the recorded origin. Disconnect keeps progress and origin and removes
credential status. Disconnect and credential replacement invalidate outstanding
OAuth states in the same transaction. For an already-connected profile with no
origin row, the first successful upgraded sync keeps a valid legacy cursor and
drops unattributed partials. With no usable cursor, it records the latest play
from the first fetch (or the fetch start if empty) without deriving listens.
The generation and origin use the existing app-state table. Only successful
checkpoints and connection changes write a generation.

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
