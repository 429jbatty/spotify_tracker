# Backend

The backend is a FastAPI app backed by SQLite. It also includes command-line
jobs for connected listening sources and operational scripts for metadata/artwork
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
- `backend/app/services/`: app services for listening-source polling, Spotify OAuth, artwork
  cache, imports, profile library actions, public activity, and user administration.
- `backend/app/jobs/`: scheduled or manual tracking entrypoints.
- `backend/app/observability/`: generic attempt context, bounded timing/counter
  summaries and committed-effect observation. See [Logging](logging.md#operation-measurements).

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
| `listening/` | `listening/plays.py`, `listening/ingestion.py`, `listening/resolution.py`, `listening/completion.py` | Validate and retain plays, prepare/apply fenced matches, rebuild unpublished windows and publish qualifying album listens atomically. Source adapters parse native evidence; `metadata/` owns matching policy. |
| `library/` | `library/entrypoints.py` | Coordinate manual album creation and owner-driven listen, tag, feedback and removal actions; emit activity after committed changes. See [Profile library actions](#profile-library-actions). |
| `metadata/` | `metadata/entrypoints.py`; composed `listening_lookup.py`, `recording_lookup.py`, `reference.py` | MusicBrainz identity, standard reference and track-position policy; full manual-entry lookup and explicit guarded refresh. Listening workflows own due-work dispatch and transaction checkpoints. See [MusicBrainz](musicbrainz.md#listening-matching-phase-4). |
| `tracking/` | `tracking/entrypoints.py`, `tracking/spotify.py`, `tracking/listenbrainz.py` | Dispatch manual and scheduled polls for connected sources. `tracking/listenbrainz_checkpoint.py` owns ListenBrainz coverage and retry transitions. See [Spotify live tracking](#spotify-live-tracking) and [guided ListenBrainz sync](listenbrainz.md). |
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

`routers/users.py` validates requests and establishes profile ownership before
calling `services/library/entrypoints.py`. The browser uses
`frontend/src/services/albumApi.js` and `albumNormalizer.jsx`.
Album-state dictionaries are keyed by album ID, not artist/title. Each listen
has its own ID; same-name albums and same-time listens remain distinct.

Routes below are relative to `/api/users/{user_slug}/albums`.

| Action and route | Behavior |
| --- | --- |
| Create, `POST` on the collection | Prepare MusicBrainz metadata outside the write transaction, then save membership and an optional manual listen together. A failed or unavailable lookup can retain private owner-entered metadata. Return HTTP 201. |
| Add listen, `POST /{album_id}/listens` | Require an owned membership and add an independent manual listen. |
| Edit listen, `PATCH /{album_id}/listens/{listen_id}` | Edit an owned manual or migrated listen. Automatic timestamps are derived crossing times and cannot be edited. |
| Remove listen, `DELETE /{album_id}/listens/{listen_id}` | Remove only that owned listen. Automatic removal marks its attempt removed and excludes credited events so replay cannot recreate it. Membership remains. |
| Replace tags, `PUT /{album_id}/your-tags` | Validate and replace the profile's tags. |
| Replace feedback, `PUT /{album_id}/your-feedback` | Replace the profile's rating and notes with the existing null/trim semantics. |
| Edit metadata, `PATCH /{album_id}` | Update permitted metadata through the guarded catalog repository. Identity collisions do not merge albums. |
| Remove album, `DELETE /{album_id}` | Remove the profile's membership and listens; preserve other profiles and shared catalog evidence. Return HTTP 204. |

All mutations recheck profile authority and membership under `listening_write`.
Manual creation captures relevant targets before off-lock provider work and
rechecks them at commit. Lookup workers use their own sessions and bounded
concurrency/timeouts; they cannot write after a foreground timeout. Identity
conflicts fail without silently choosing another album. There is no album-merge
UI; merge requests are rejected by the repository and HTTP boundary.

| Library module | Responsibility |
| --- | --- |
| `entrypoints.py` | Authorized read/lookup/write coordination, owner actions and activity after commit. |
| `manual.py` | Bounded off-lock preparation with submitted-input fallback when lookup is unavailable. |
| `activity.py` | Structured activity from scalar profile identity and committed change facts; no private notes, tokens or provider payloads. |

`ListeningCatalogRepository` owns shared/private catalog identities, metadata,
artwork and credit projection. `ListeningLibraryRepository` owns membership,
annotations and listen commands. `AlbumStateRepository` supplies the ID-keyed
library, structured chronological listens, recent album IDs and owner-only
current progress. Albums and profile memberships have no source attribution.
Each listen retains its internal `source` classification (`manual`, `automatic`,
`legacy`) and exposes `origins: string[]`: `manual`, `spotify_sync`,
`spotify_import`, `lastfm_import`, `csv_upload`, or `unknown`. Automatic origins
come from the listen's credited events, loaded in one profile-scoped query;
mixed-source listens expose distinct, sorted codes. Legacy aliases are normalized
from that listen's original source, with unknown and metadata-only labels shown
as `unknown`. No album metadata is used to infer listen origins. Original legacy
dates, precision and labels remain preserved. Account names, receipt IDs and raw
playback payloads are not part of the origins projection.

Album create/update schemas and album responses no longer declare `source` or
`entry_source`. Library reads and mutation responses use the same listen
projection. Date-editing restrictions are unchanged.

## Completion and current progress

All supported acquisition paths dispatch `resolve_due_events`. It prepares
metadata off-lock, then applies revalidated results and rebuilds affected
profile/album windows in one write transaction. At each eligible play, count distinct positions
in the preceding 48 hours, including both endpoints. A repeat refreshes the
position. The first play reaching the integer 90% threshold completes the listen.
Publication installs attempt links, listen and initial membership atomically.
Later plays follow the [repeat and removal rules](listening-data-model-design.md#completion-repeat-windows-and-owner-removal).

`listening/completion.py` owns grouping and orchestration. Both the worker and
Spotify shadow use `listening/qualification.py` for rolling coverage and
`backend/app/listening_rules.py` for thresholds and repeat rules.
Repository methods own database reads, working-link replacement and final
publication invariant checks against persisted evidence. Standard attempts pin a MusicBrainz release and tracklist. Optional
[Spotify publication](spotify-native-publication.md) pins a provider edition
and its own denominator. Metadata refresh preserves sealed evidence. Progress is derived by the bound `as_of_us` query, not a stored
counter. Normal progress reads omit expired historical partials while keeping
their events available for late-evidence rebuilds.

Manual and migrated listens need no fabricated song events. Combined/split
track correspondence remains deferred; such plays are retained pending and do
not earn partial coverage or become known bonuses solely because titles differ.

## Spotify live tracking

The manual sync route calls `sync_owned_spotify` in
`services/tracking/spotify.py` with an authorized profile. Scheduled jobs call
`services/tracking/entrypoints.py`, which selects supported connected poll
sources and creates one handler per source. A scheduled target carries the
profile ID, source ID, provider, transport, incarnation and generation. An
intervening checkpoint or reconnect makes a queued target stale. The next
scheduler run selects the current generation. After each all-profile pass,
`tracking/backlog.py` reads [backlog gauges](logging.md#listening-backlog)
in a separate read session. Telemetry failures leave poll results intact.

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
older backlog; matching and completion run after the acquisition checkpoint.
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
- Preserve unresolved events and actionable conflicts without turning partial
  listening into completed album history.
- Keep schema initialization idempotent because app startup calls it.
- Use `services/metadata/entrypoints.py` for manual album metadata lookup and persisted
  refresh. `clients/musicbrainz.py` owns MusicBrainz and Cover Art Archive requests.
- Add tests for route behavior, service behavior, repository persistence, and
  schema changes when changing those surfaces.
