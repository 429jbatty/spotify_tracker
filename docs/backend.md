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
  import history, logs, diagnostics, review resolution, cleanup, and interrupted
  import resume.
- `backend/app/routers/public.py`: public recent-listen and splash-page data.
- `backend/app/routers/health.py`: health check.
- `backend/app/services/`: app services for Spotify tracking/OAuth, artwork
  cache, imports, public activity, and user administration.
- `backend/app/jobs/`: scheduled or manual tracking entrypoints.

## Request Flow

Routers should validate request models, resolve the target user/repository,
call a service or repository method, and return a schema model. Expected errors
should become clear HTTP responses; unexpected errors should not be hidden with
silent fallbacks.

Pydantic API contracts live in `backend/app/schemas.py`. Keep frontend API
usage in `frontend/src/services/albumApi.js` aligned with these contracts.

Import routes use `backend/app/services/import_service.py` for public entry
points and worker dispatch. The Last.fm and Spotify workflows in
`backend/app/services/imports/` own their transaction checkpoints. See
[Imports](imports.md#backend-module-map) for matching, review and recovery.
Keep router changes limited to HTTP validation, response shaping, and expected
error translation.

See [Profile authorization](authorization.md) for the shared account and owner
dependencies, session patterns, route inventory, and explicit manual and
scheduled tracking entry points.
Authentication and profile access use `backend/app/services/auth/entrypoints.py`.
The Google client runs after state consumption has committed and before a new
transaction issues the application session.

## Spotify live tracking

Manual sync, `make track`, and `make track-all` use the same workflow in
`backend/app/services/spotify_tracking/`. `entrypoints.py` handles dispatch and
outcomes. `workflow.py` reads a consistent tracking snapshot, calls
`preparation.py` outside SQLite, then appends listens in the transaction that
saves progress and sync status. Preparation fetches Spotify plays and album
facts through `backend/app/clients/spotify_user.py`, runs the supplied-data
rules in `completion.py`, and enriches completion candidates using shared
MusicBrainz metadata matching. The profile UUID
guards against profile replacement. The generation check guards against newer
checkpoints and connection changes. Scheduled runs continue to the
next profile after a failure.

The workflow uses shared SQLite transaction helpers and owns its commits.
The tracking repository reads guards and snapshots and stages listens.
The shared tracking-state module stages progress, account, and generation,
and the credential repository stages sync status in the same session. See
[Transaction boundaries](data-layer.md#transaction-boundaries) for the
commit owners for tracking and credentials.

`POST /api/users/{user_slug}/spotify/sync` waits for the owner-authorized sync and
returns HTTP 200 with `tracks_fetched`, `completed_albums`,
`net_album_count_change`, and `deferred_completions`. `completed_albums` counts
resolved candidates, including existing listen timestamps, and
`net_album_count_change` counts newly added memberships. `deferred_completions`
counts completed listens still waiting for an unambiguous catalog match. The
next sync retries them even if Spotify returns no new plays. A stale tracking
snapshot or membership returns HTTP 409.

## Jobs and Scripts

- `make track USER_SLUG=<profile>`: runs `backend.app.jobs.track_user --user-slug <profile>`.
  The root `main.py` accepts the same required `--user-slug` option.
- `make track-all`: runs `backend.app.jobs.track_all_users` for active, sync-enabled
  profiles with Spotify credentials.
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
- Use `services/metadata/entrypoints.py` for shared metadata lookup and persisted
  refresh. `clients/musicbrainz.py` owns MusicBrainz and Cover Art Archive requests.
- Add tests for route behavior, service behavior, repository persistence, and
  schema changes when changing those surfaces.
