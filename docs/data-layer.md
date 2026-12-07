# Data Layer

SQLite is the runtime source of truth. The database is
`$DATA_DIR/spotify_tracker.sqlite`; development defaults to a repo-local `data/`
directory. Production should set `DATA_DIR` outside the checkout and back it up.

## Runtime model

API requests, imports, scheduled jobs and maintenance use one schema and ORM
registry at revision `0005`. Account/profile infrastructure and the listening
models share `models/base.py::Base`. Models under `models/listening/` define the
active listening tables; the folder is not an opt-in or alternative runtime.

| Tables | Responsibility |
| --- | --- |
| `albums`, `album_lookup_cache` | Shared MusicBrainz identity, current reference/display metadata and typed public lookup results; unresolved manual albums are private to their owner. |
| `ingestion_sources`, `submitted_metadata`, `song_events` | Owned receipts/connections and checkpoints, shared submitted descriptions, and individual retained plays with original evidence and current resolution. |
| `recording_auto_mapping`, `recording_manual_mapping` | Shared automatic recording matches and profile-scoped corrections. |
| `album_attempts`, `attempt_events` | Pinned reference/bounds and credited event-to-position evidence. Progress is derived rather than stored as a counter. |
| `user_albums`, `album_listens` | Profile membership/feedback and completed manual, automatic or migrated history. |

Protected Spotify credentials, Google/account sessions, import logs, activity
and credit facts remain separate infrastructure. Original reports and first
origins are immutable; resolution and exclusion can change. Historical listens
without song evidence retain a legacy source/context with the original date and
precision. This data uses the current library/history operations; no old
completion engine, tracking-cursor reads/writes or partial-counter implementation
is retained.

The full column and invariant contract is in the
[listening design](listening-data-model-design.md#physical-schema-conventions).

## Repository responsibilities

| Repository | Owns | Main operations |
| --- | --- | --- |
| [IngestionSourceRepository](../backend/app/database/repositories/ingestion_source_repository.py) | Owned import receipts, connections, eligibility and acquisition checkpoints | `create`, `require_snapshot`, `checkpoint_snapshot`, `polling_connections`, connect/disconnect |
| [SongEventRepository](../backend/app/database/repositories/song_event_repository.py) | Submitted identities, first-origin plays, deduplication, resolution and due work | `stage_batch`, `replayed`, `resolve`, `due`, completion/event review reads |
| [ListeningCatalogRepository](../backend/app/database/repositories/listening_catalog_repository.py) | Shared/private album identity, metadata/reference changes, artwork, credit projection and typed caches | `get`, `create`, `create_private`, `edit_description`, `set_reference`, `cache`, `cached` |
| [RecordingMappingRepository](../backend/app/database/repositories/recording_mapping_repository.py) | Automatic results, profile corrections and recording precedence | `record_auto`, `record_manual`, `state`, `recording_for` |
| [AlbumAttemptRepository](../backend/app/database/repositories/album_attempt_repository.py) | Pinned attempts, working match sets, bounds and derived progress | `create`, `replace_matches`, `progress`, `delete_working`, completion-scope reads |
| [ListeningLibraryRepository](../backend/app/database/repositories/listening_library_repository.py) | Membership/provenance, annotations and completed history | `ensure`, `publish_automatic`, `manual_listen`, `edit_listen`, `remove_listen`, `remove_membership`, `record` |
| [AlbumStateRepository](../backend/app/database/repositories/album_state.py) | Profile API/export projections | `load(as_of_us=..., include_private=...)`; album dictionaries and recent references use album IDs, listens retain their own IDs |

User/account lookup and profile erasure belong to `UserRepository` and auth
workflows. `SpotifyCredentialsRepository` owns protected credentials and sync
status; acquisition cursors belong to `ingestion_sources`, not a second tracking
state. Repositories query and stage data without making provider calls.

Matching reads are also repository-owned. Submitted identity and profile,
recording state, catalog facts and applicable pinned references are detached by
`listening/resolution_inputs.py`. The workflow rechecks them before committing
provider-backed decisions. Shared cache writes accept typed `CacheResult` and
`CacheCandidate` values; the catalog repository validates and serializes the
public allowlist. Migrated cache hints require current verification.

## Transactions and progress

HTTP dependencies supply application sessions; standalone jobs open their
engine at the job boundary. Workers open their own sessions and never share
one across threads. Engine/session configuration and SQLite pragmas live in
`database/engine.py`.

Listening mutations use a fresh
[`listening_write`](../backend/app/database/repositories/listening/transaction.py)
unit. It takes `BEGIN IMMEDIATE` and owns commit/rollback. Repositories stage
and flush related changes without independently committing them. Provider calls
finish outside that write lock.

- Acquisition commits accepted first-origin reports, skip counts and source
  checkpoints together after checking ownership, incarnation, generation and
  the expected checkpoint.
- `resolve_due_events` prepares metadata off-lock, then applies revalidated
  matches and calls `completion.rebuild_affected` in the same write. Publication
  installs links, attempt publication time, listen and initial membership
  atomically. Failure rolls back the whole derived update so work remains due.
- Unpublished windows can be rebuilt by late evidence. Each attempt pins its
  reference JSON; published/removed match sets stay immutable. No sync updates
  a progress counter.
- The [progress query](../backend/app/database/repositories/listening/progress.py)
  derives coverage and expiration using `as_of_us`. Normal owner progress reads
  exclude expired historical partials without discarding their evidence.
- Removing an automatic listen marks its attempt removed and excludes credited
  events, preventing replay from recreating it. Manual/migrated history has no
  fabricated attempt. Profile erasure deletes owned rows in dependency order.
- [Historical overlap checks](../backend/app/database/repositories/listening/legacy_guard.py)
  compare frozen migration facts before automatic publication. They protect
  migrated history without invoking any retired runtime behavior.

## Schema migrations

`initialize_database()` upgrades to application revision `0005` without creating
profiles. There is no `listening_schema` opt-in switch or supported `0004`
application mode. A database already at the expected revision skips migration
work; an upgrade validates foreign keys before commit and stops startup on
failure. Production upgrade timing and writer shutdown follow the
[deployment guide](deployment.md).

A file-backed database uses `<database>.migration.lock` while checking/upgrading.
Initialization waits up to 60 seconds for another initializer; retain the sidecar
file so cooperating processes use the same lock inode. Stop older writers before
upgrading their database.

Revisions `0001` through `0005` and `migrations/listening_v1/` are frozen upgrade
history. `0005` converts old records to the current model, preserves completed
history and unrelated infrastructure, and archives/resets aggregate partial
progress that has no underlying plays. It also installs invariants protecting
original reports, user scoping and published evidence. Future schema changes
update runtime metadata and add a revision; never rewrite those old migrations.

An unversioned populated database needs the documented
[adoption procedure](deployment.md#adopt-an-existing-sqlite-database); do not stamp
a mismatched schema. Fresh databases need no adoption step. For the reviewed
unversioned backup, the existing migration rehearsal script reconstructs its
baseline and runs the upgrade chain on a disposable copy.

Commands use the application's database settings and the single runtime metadata:

```bash
./.venv/bin/python -m alembic current
./.venv/bin/python -m alembic revision --autogenerate -m "describe schema change"
./.venv/bin/python -m alembic upgrade head
./.venv/bin/python -m alembic check
make test
```

Review generated revisions and write data transformations explicitly. For SQLite
batch rebuilds, change foreign-key enforcement at the migration connection
boundary, run `PRAGMA foreign_key_check` before commit, and restore enforcement
on success or failure. Future profile rebuilds must preserve UUIDs, their unique
non-null constraint and the `users_profile_uuid_immutable` trigger.

Rehearse changes against populated disposable databases before deployment.
`0005` has no lossless downgrade: recovery restores matching database, code and
artifacts from backup, not an old runtime mode. See
[deployment recovery](deployment.md#recover-a-failed-deployment).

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
