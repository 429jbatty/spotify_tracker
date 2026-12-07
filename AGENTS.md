# AGENTS.md

This repo is a personal album-listening tracker. The backend tracks Spotify
plays, decides when an album listen is complete, enriches albums with
MusicBrainz metadata and cover art, persists everything in SQLite, and exposes
the data to a React/Vite frontend.

## Architecture Map

```text
Spotify sync route or tracking job
  -> backend/app/services/tracking/spotify.py
     -> clients/spotify_user.py fetches a native recent-play page
     -> listening/adapters/spotify.py and listening/plays.py parse and validate plays
     -> listening/ingestion.py stages original events and advances the source checkpoint
  -> SQLite
  -> FastAPI routers in backend/app/routers
  -> frontend/src/services/albumApi.js
  -> React pages and components
```

SQLite is the runtime source of truth. Album metadata is shared across users;
listen history, in-progress albums, Spotify credentials, tags, ratings, notes,
and app state are user-scoped.

## Where To Change Things

- API routes: add or modify endpoints in `backend/app/routers/`, keeping route
  handlers thin.
- Backend business logic: use `backend/app/services/` and the feature's public
  entry points. See `docs/backend.md#services` for service responsibilities.
- Persistence: change models, schema initialization, and repositories under
  `backend/app/database/` as needed. Do not bypass repository behavior for
  normal app writes.
- Scheduled polling: start in `backend/app/services/tracking/entrypoints.py`.
  The Spotify workflow and owner sync live in `tracking/spotify.py`. The user
  Spotify client lives in `backend/app/clients/spotify_user.py`.
- MusicBrainz metadata: use `backend/app/services/metadata/entrypoints.py`
  for lookup and persisted refresh. Use `backend/app/clients/musicbrainz.py`
  for provider calls, retries, and rate limiting.
- Profile library actions: use `backend/app/services/library/entrypoints.py`
  for manual album creation, listens, tags, feedback, and removal.
- Artwork caching: use `backend/app/services/artwork/entrypoints.py` and the
  `MEDIA_DIR`/`DATA_DIR` settings.
- Imports: use `backend/app/routers/imports.py` for HTTP boundaries and
  `backend/app/services/imports/entrypoints.py` for public entry points and worker
  dispatch. Source workflows, matching, review and diagnostics live in
  `backend/app/services/imports/`. See `docs/imports.md` for the module map.
- Public activity and splash data: use `backend/app/routers/public.py` and
  `backend/app/services/public_activity_service.py`.
- API contracts: update `backend/app/schemas.py` and the matching frontend API
  usage in `frontend/src/services/albumApi.js`.
- Frontend views: page-level components live in `frontend/src/components/`;
  shared UI primitives live in `frontend/src/components/ui/`.
- Frontend feature folders: use `components/discovery/`,
  `components/albumEditor/`, `components/importHistory/`, `components/search/`,
  `components/splash/`, and `components/timeline/` for feature-specific UI.

## Logging

- Read `docs/logging.md` before adding or changing application logs. It describes the logging infrastructure and application conventions.

## Architecture documentation

- Keep `docs/backend.md#services` current when adding, removing, moving, or
  changing the responsibilities or public entry points of a service. Update
  linked feature guides when their workflows change.
- Keep `docs/architecture-boundaries.md` current when changing layer boundaries,
  session or transaction ownership, or the feature-package convention. Describe
  meaningful exceptions without duplicating the service inventory.

## Backend Standards

- Keep FastAPI routers small: validate input, load dependencies, call services
  or repositories, and translate expected errors into HTTP responses.
- Keep queries, bulk writes, and SQLite-specific locking in repositories or
  database infrastructure. A service can update fields on records in its
  unit of work and commit related operations at a workflow checkpoint. Migration
  and admin scripts can query the database directly for their maintenance work.
- HTTP routes use the application session factory from
  `backend/app/dependencies.py`. Open a session for each unit of work. Pass the
  application factory to in-process workers so they open their own sessions.
- For standalone tracking and maintenance jobs, open the database at the job
  boundary using `backend/app/job_database.py`. Pass sessions to repositories.
  When processing multiple profiles, reuse the engine and open a session per
  profile so a failed transaction can be closed before continuing.
- Preserve user scoping. A change to album listens, in-progress state, tags,
  ratings, notes, or Spotify credentials must not affect another user.
- Preserve shared album identity. A MusicBrainz release group identifies a
  shared album; unresolved manual albums remain owner-private. Use album IDs
  for API keys, links and mutations, and listen IDs for individual history
  actions. `album_key` is display/search text and is not unique.
- Keep schema initialization idempotent; `initialize_database()` runs at startup and
  in tests. Plan an explicit upgrade when a future change affects deployed data.
- Do not make ad hoc MusicBrainz calls from route handlers or frontend code.
- Import flows should store raw source events first, derive album-listen
  candidates second, and send uncertain but plausible candidates to review
  instead of silently creating or dropping listens.
- Import workflows are high risk. Keep edits focused, preserve resumable
  statuses and transaction checkpoints, and cover Last.fm and Spotify ZIP
  changes with import tests.

## Frontend Standards

- Use `frontend/src/services/albumApi.js` for backend requests.
- Normalize backend album state through `frontend/src/services/albumNormalizer.jsx`
  before page components consume it.
- Prefer small, reusable components. Split large feature code into helpers under
  `components/utils/` or feature-specific component folders.
- Use existing shadcn/Radix-style UI primitives in `components/ui/` before
  adding new primitives.
- Keep data mutation flows explicit: call the API service, then refresh album
  state through the page-level callback.
- Avoid adding global state unless prop/state flow becomes genuinely
  unmanageable.
- Pass the route profile explicitly to profile-scoped requests through
  `albumApi.js`. Profile API routes use `/api/users/{user_slug}/...`.

## Testing Expectations

- As of December 1, 2026, all existing tests have been AI-generated, and the
  maintainer has low confidence in them. Treat them as unverified evidence,
  not authoritative specifications of intended behavior.
- Preserving existing tests or their assertions is not a requirement when
  developing or modifying code. Evaluate them against the user's requirements
  and documented domain rules. Rewrite or remove tests that encode incorrect
  behavior, duplicate coverage, or constrain implementation details without
  protecting a meaningful behavior. Do not preserve faulty application behavior
  merely to satisfy an existing test.
- Explain material test removals or rewrites and how the intended behavior was
  validated. Passing the existing suite alone does not establish correctness;
  a failing test should prompt investigation of both the test and the code.
- Run `make test` for backend behavior changes.
- Run `npm run build` and `npm run lint` from `frontend/` for meaningful
  frontend changes. Existing shadcn/Radix fast-refresh warnings may appear in
  lint.
- Add or update tests when changing completion logic, repository persistence,
  migrations, API contracts, MusicBrainz matching, artwork caching, or
  user-scoped behavior.
- Prefer mocking external APIs in tests. Do not make live MusicBrainz or Spotify
  requests from unit tests.

## Sharp Edges

- The root module `main.py` still serves active workflows.
- Metadata refresh must preserve listen history and user-specific fields.
- Artwork URLs can be remote or local. API output should prefer usable local
  media URLs when cached artwork exists.
- Last.fm username imports and Spotify Extended Streaming History ZIP imports
  are implemented. CSV, Google Sheets, or other import sources should be added
  as separate source-specific flows that reuse the existing import/review model.
