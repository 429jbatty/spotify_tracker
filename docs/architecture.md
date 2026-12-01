# Architecture

Spotify Tracker is split into a FastAPI/SQLite backend and a React/Vite
frontend. The backend owns tracking, metadata enrichment, persistence, and API
contracts. The frontend owns user selection, navigation, filtering, display,
and manual album actions.

## Runtime Flow

```text
Spotify sync route or standalone tracking job
  -> services/spotify_tracking/entrypoints.py
  -> workflow.py
     -> SQLite snapshot
     -> preparation.py -> user Spotify client, completion rules, shared metadata service
     -> SQLite checkpoint

React components -> albumApi.js -> FastAPI -> SQLite
```

The scheduled job and the manual sync route call one tracking workflow. The
workflow closes its SQLite read transaction before contacting Spotify and
MusicBrainz, then commits the results in a fresh locked transaction.

## Source Layout

- `backend/app/main.py`: FastAPI app factory and router registration.
- `backend/app/routers/`: HTTP endpoints for health, album state, album
  actions, users, imports, authentication, credit intelligence, and Spotify OAuth/sync.
- `backend/app/services/`: backend services for user admin, Spotify tracking,
  Spotify OAuth, imports, credit intelligence, and artwork caching.
- `backend/app/clients/spotify_user.py`: user-token Spotify requests.
- `backend/app/database/`: engine and schema initialization.
- `backend/app/database/repositories/`: SQLite-backed persistence.
- `backend/app/database/models/`: SQLAlchemy table definitions.
- `backend/app/schemas.py`: Pydantic request and response contracts.
- `backend/app/jobs/`: command-line worker entrypoints.
- `backend/app/services/metadata/`: shared metadata lookup, scoring, album record
  construction, and guarded refresh for the editor and maintenance commands.
- `backend/app/clients/musicbrainz.py`: MusicBrainz and Cover Art Archive access.
- `frontend/src/`: React app, API client, hooks, components, and UI primitives.
- `one_time_scripts/`: operational scripts for targeted metadata refreshes,
  artwork caching, and user deletion.
- `deploy/`: systemd, Caddy, environment, and deploy-script templates.

## User Model

The app supports multiple profiles, with Google account ownership for protected
actions. Album metadata is shared, but each
user has independent completed listens, in-progress Spotify tracking state,
Spotify credentials, `last_checked` cursor, tags, ratings, and notes.

Keep this split central when changing backend code. Most album metadata edits
are shared; most listen and feedback edits are user-specific.
