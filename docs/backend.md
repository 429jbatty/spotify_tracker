# Backend

The backend is a FastAPI app backed by SQLite. It also includes command-line
jobs for Spotify tracking and operational scripts for metadata/artwork
maintenance.

## App Structure

- `backend/app/main.py`: app factory, schema creation, router registration, and
  static artwork mount.
- `backend/app/config.py`: environment-backed settings.
- `backend/app/routers/auth.py`: Google sign-in and application sessions.
- `backend/app/routers/users.py`: user list/create and user-scoped album state
  and album mutations.
- `backend/app/routers/spotify.py`: Spotify connect, callback, status, and sync.
- `backend/app/routers/imports.py`: Last.fm preview/commit, Spotify ZIP upload,
  receipt history, logs, and interrupted import recovery.
- `backend/app/routers/public.py`: public recent-listen and splash-page data.
- `backend/app/routers/health.py`: health check.
- `backend/app/services/`: app services for Spotify tracking/OAuth, artwork
  cache, imports, profile library actions, public activity, and user administration.
- `backend/app/jobs/`: scheduled or manual tracking entrypoints.

## Services

`backend/app/services/` contains application workflows and their feature-owned
logic. Routers, jobs, and commands call the operations listed below. Shared
database access belongs in repositories; provider transport belongs in clients.
See [Application boundaries](architecture-boundaries.md) for the rules and
transaction conventions behind this layout.

| Service | Entry point | Responsibility |
| --- | --- | --- |
| `auth/` | `auth/entrypoints.py` | Google sign-in, bearer sessions, profile ownership and operator binding. See [Profile authorization](authorization.md). |
| `artwork/` | `artwork/entrypoints.py` | Discover missing cover URLs and cache or optimize local artwork, with guarded catalog updates. See [Artwork workflow](musicbrainz.md#artwork-workflow-design). |
| `connections/` | `connections/entrypoints.py` | Read a profile's credit evidence, discover contributors, build graphs and find album-to-album paths. See [Connections](credit-intelligence-implementation-plan.md). |
| `imports/` | `imports/entrypoints.py` | Preview, queue and acquire finite Last.fm and Spotify ZIP histories. Source workflows own their checkpoints and receipt recovery. See [Imports](imports.md#backend-module-map). |
| `listening/` | `listening/plays.py`, `listening/ingestion.py`, `listening/resolution.py` | Validate and retain counted plays, then prepare/apply fenced due-event matches. Source adapters parse native evidence; `metadata/` owns matching policy. Phase 5 adds completion. |
| `library/` | `library/entrypoints.py` | Coordinate manual album creation and owner-driven listen, tag, feedback and removal actions; emit activity after committed changes. See [Profile library actions](#profile-library-actions). |
| `metadata/` | `metadata/entrypoints.py`; composed `listening_lookup.py`, `recording_lookup.py`, `reference.py` | MusicBrainz identity, standard reference and track-position policy; full manual-entry lookup and explicit guarded refresh. Listening workflows own due-work dispatch and transaction checkpoints. See [MusicBrainz](musicbrainz.md#listening-matching-phase-4). |
| `tracking/` | `tracking/entrypoints.py`, `tracking/spotify.py` | Dispatch scheduled polls for connected sources and run manual Spotify sync through the concrete Spotify workflow. See [Spotify live tracking](#spotify-live-tracking). |
| `spotify_oauth_service.py` | Module functions | Connect and disconnect a profile's Spotify account, including state validation and guarded credential updates. |
| `spotify_access_service.py` | Module functions | Share the Spotify sync eligibility policy between the router, OAuth and tracking. |
| `public_activity_service.py` | Module functions | Build public recent-listen and splash-page data. |
| `credit_fact_service.py` | Module functions | Preview or rebuild projected album-credit facts for maintenance. |

`backend/app/clients/` contains provider adapters, including MusicBrainz,
Google and the Spotify user and application-credential catalog clients. The
Last.fm HTTP and pagination client lives in `clients/lastfm.py`; it
reads paged native responses for preview and acquisition.

## Request Flow

Routers should validate request models, resolve the target user/repository,
call a service or repository method, and return a schema model. Expected errors
should become clear HTTP responses; unexpected errors should not be hidden with
silent fallbacks.

Pydantic API contracts live in `backend/app/schemas.py`. Keep frontend API
usage in `frontend/src/services/albumApi.js` aligned with these contracts.

Import routes use `backend/app/services/imports/entrypoints.py` for public entry
points and worker dispatch. The Last.fm and Spotify workflows in
`backend/app/services/imports/` own their transaction checkpoints. See
[Imports](imports.md#backend-module-map) for acquisition and recovery.
Keep router changes limited to HTTP validation, response shaping, and expected
error translation.

See [Profile authorization](authorization.md) for the shared account and owner
dependencies, session patterns, route inventory, and explicit manual and
scheduled tracking entry points.
Authentication and profile access use `backend/app/services/auth/entrypoints.py`.
The Google client runs after state consumption has committed and before a new
transaction issues the application session.

## Profile library actions

The browser starts these operations through
`frontend/src/services/albumApi.js`. `backend/app/routers/users.py` validates
the request and establishes profile ownership before calling the operation.

All paths below are relative to `/api/users/{user_slug}/albums`.

| Action and route | Browser caller | Behavior to preserve |
| --- | --- | --- |
| Add an album, `POST` on the collection | `AlbumCreateDialog` | Save the album and optional initial listen together. Try metadata in the foreground with a wait limit. The browser offers metadata refresh after a fallback. Return the committed album with HTTP 201. |
| Add a listen, `POST /{album_id}/listens` | `AlbumCreateDialog` and `AlbumListenEditor` | Accept an existing catalog album, add membership for this profile if needed, and insert only a new timestamp. |
| Remove a listen, `DELETE /{album_id}/listens` | `AlbumListenEditor` | Remove the exact timestamp for this profile. An absent listen returns 404. Keep the album in the library even when its last listen is removed. |
| Replace tags, `PUT /{album_id}/your-tags` | `AlbumUserTags` | Require membership and use the existing tag normalization and validation. Return 422 for an unsupported tag on a member album. |
| Replace feedback, `PUT /{album_id}/your-feedback` | `AlbumUserFeedback` | Require membership. Replace both rating and notes using the existing null and trimming semantics. |
| Remove an album, `DELETE /{album_id}` | `AlbumDeleteDialog` | Remove this profile's membership and listens. Keep other profiles' data and remove an unreferenced catalog row through the existing cleanup. Return HTTP 204. |

The listen, tags and feedback routes return the same `CompletedAlbum` shape as
creation. Preserve the existing ownership and HTTP error mappings, including a
409 when the target or profile changes during lookup. The album editor's
manual metadata patch and explicit merge remain direct guarded repository
operations with their existing duplicate resolution response. Provider refresh
remains in the [metadata workflow](musicbrainz.md#persisted-metadata-refresh-design).

### Service and repository responsibilities

| Module under `backend/app/services/library/` | Responsibility |
| --- | --- |
| `entrypoints.py` | Expose the six browser actions. Coordinate the read, lookup and write phases of creation. For the shorter actions, call the guarded repository and translate committed change facts into the corresponding activity events. |
| `manual.py` | Prepare the fallback record and attempt canonical metadata within the manual wait and concurrency limits. Accept plain input fields from the entry point. |
| `activity.py` | Emit the existing structured events from scalar profile identity and `AlbumChange` facts. Give creation and listen addition one shared event builder. |

The guarded `OwnedAlbumLibrary` dependency already provides a single session
for the shorter actions. It rechecks authority under the write lock before
the operation uses the repository. Keep that wiring and have `AlbumLibrary`
return the committed response plus change facts. `AlbumLibrary` and `AlbumCatalog`
remain responsible for shared identity, membership, exact timestamp deduplication,
user-scoped changes, cleanup and credit projection. Import review and candidate
application historically use the shared repository. Live Spotify acquisition
uses the listening-model repositories described below.

Use the existing `ManualAlbumCreate` model at the HTTP boundary. Pass its
non-null album fields and separate optional `listen_date` to creation. Set the
manual input key once from the original artist and album name and use it for
both records. It is private metadata used to reuse a prior entry after a
canonical rename. Override caller-supplied `source` and `entry_source` on the
fallback with manual markers, while retaining the provider `source` on accepted
metadata so the UI can distinguish a fallback. The activity helper uses the
repository's change facts and the profile ID and slug captured before commit.

### Manual creation and activity

1. Use detached owner authorization. In a short read session, recheck profile
   identity and capture the entered album's initial target and the profile's
   scalar member targets. A provider result can reveal a different normalized
   title or release-group ID. Keep the full scalar snapshot so a member selected
   only by that result can still be checked. Close the session before scheduling
   the metadata lookup.
2. Call the shared canonical lookup with the supplied artist, name and optional
   Spotify URL. Preserve the two concurrent lookup slots and eight-second wait.
   Carry the request logging context into the worker. Release an acquired slot
   on every synchronous submission exception, and register exactly one release
   callback once a future exists, even if the request times out. A running lookup
   may finish later and has no access to the database or save path. Fall back
   to the submitted record when slots are busy, the lookup times out or fails,
   the provider returns no result, or confidence is below the shared threshold
   of 70. Treat a `RuntimeError` rejecting executor submission as a lookup
   failure too, restoring the slot and saving the manual record. Keep provider
   retry and pacing in the client.
3. Reopen a write session and use the auth guard to validate the profile ID,
   UUID and owner under the lock. Recheck the original target and any relevant
   previously loaded membership against the entered and prepared identities.
   A stale target returns a conflict and writes nothing. Add the prepared album
   through the existing repository, keeping its shared record, membership,
   optional listen and credit facts in one transaction. Preserve current
   identity and enrichment rules, including manual-key reuse and timestamps.
4. Emit activity only after the repository returns successfully. Keep event
   names and fields used by the Grafana activity dashboard, including
   `action_source=manual`, album and profile fields, timestamps for listen
   actions and tag deltas. Identical writes emit no new change events. Adding a
   listen to a shared album can emit both the membership and listen events.
   A rating change can include its rating and change type, while a note event
   carries its change type only. Keep raw notes, provider payloads and credentials
   out of logs. Activity logging failures cannot undo or fail a committed action.
   The `manual_metadata_fallback` and `manual_metadata_accepted` diagnostics
   report the fallback reason or accepted confidence.

### Validation

- Migrate the existing route and activity tests. Cover fallback on no match,
  low confidence, busy slots, timeout, lookup exception and rejected scheduling.
  Mock the shared metadata entry point and preserve request context in the worker.
- File-backed SQLite tests check that lookup runs after the read session closes,
  that writes detect profile replacement and membership removal, and that short
  actions use one session. In the enriched alias case, only the provider's
  result identifies the former member. The conflict leaves the membership and
  listen removed.
- Verify activity after a durable commit, no activity on rejection or rollback,
  and successful writes when activity logging fails. Preserve duplicate and
  concurrent no-op behavior, shared album scoping and absence of manual activity
  during imports. Keep the owner route inventory and run `make test`.

The focused album action, manual activity, authorization write boundary, route
inventory, and diagnostic logging suites passed all 70 tests. A transport guard
recorded zero unmocked MusicBrainz or Cover Art Archive calls. The full backend
suite ran 465 tests with the opt-in live test skipped.

## Spotify live tracking

The manual sync route calls `sync_owned_spotify` in
`services/tracking/spotify.py` with an authorized profile. Scheduled jobs call
`services/tracking/entrypoints.py`, which selects supported connected poll
sources and creates one handler per source. A scheduled target carries the
profile ID, source ID, provider, transport, incarnation and generation. An
intervening checkpoint or reconnect makes a queued target stale. The next
scheduler run selects the current generation.

`SpotifyPoll` reads the eligible profile, protected credentials and exact
connection, then closes the read unit. It verifies the Spotify account and
fetches one native recent-play page. Pure parsing and validation finish before
the write lock. Filtering includes records at the saved playback timestamp,
and the common event writer handles duplicates.

The checkpoint rechecks profile authority, sync eligibility, credentials and
source fencing before committing first-origin song events, per-poll diagnostics,
cursor and credential success status. A failed or stale provider run cannot
advance the cursor. If the connection changes accounts, the new account gets
its own source. A reconnect to a known account retains that source and fences
old workers with a new generation. A disconnect retains events and clears
protected credentials. Pending resolution remains discoverable without a token.

The Spotify client preserves native recent-play objects. It does not request
Spotify album track counts. Acquisition selects current due events ahead of
older backlog; matching and completion are subsequent phases.
[Listening data model](listening-data-model-design.md#process)

## Jobs and Scripts

- `make track USER_SLUG=<profile>`: runs `backend.app.jobs.track_user --user-slug <profile>`.
  The root `main.py` accepts the same required `--user-slug` option.
- `make track-all`: runs `backend.app.jobs.track_all_users` across supported
  connected poll sources. The job reports distinct profiles, sources and failed
  sources. Each failed source has a sanitized outcome, and remaining sources
  still run.
- `make refresh-metadata USER_SLUG=<profile>`: runs the targeted refresh script in
  `one_time_scripts/_refresh_metadata.py`.
- `make cache-artwork`: downloads and stores artwork through the artwork cache
  service.
- `one_time_scripts/_delete_user.py`: deletes a user and dependent data.
- `one_time_scripts/_dedupe_albums.py`: reports and optionally merges safe
  duplicate album records.

For Connections maintenance, inspect stored credit coverage for a profile with
`./.venv/bin/python -m one_time_scripts._audit_credit_facts --user-slug "$PROFILE_SLUG"`.
Preview a rebuild from stored metadata with
`./.venv/bin/python -m one_time_scripts._rebuild_credit_facts`.
Use `--album-id ID` to limit the preview and add `--apply` to write the same selection.
The rebuild reads both tuple credits and enriched credit objects.

## Standards

- Keep route handlers thin and deterministic.
- Put business behavior in services and persistence behavior in repositories.
- Do not call Spotify or MusicBrainz directly from routers.
- Do not bypass import review behavior when a source session is plausible but
  below confidence thresholds.
- Keep schema initialization idempotent because app startup calls it.
- Use `services/metadata/entrypoints.py` for manual album metadata lookup and persisted
  refresh. `clients/musicbrainz.py` owns MusicBrainz and Cover Art Archive requests.
- Add tests for route behavior, service behavior, repository persistence, and
  schema changes when changing those surfaces.
