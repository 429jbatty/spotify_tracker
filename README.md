# Spotify Tracker

Spotify Tracker is a personal album-listening tracker. It pulls recent Spotify
plays, marks albums complete when enough tracks were heard, enriches albums
with MusicBrainz metadata and cover art, stores the runtime state in SQLite,
and provides a FastAPI backend for a React/Vite frontend.

## Quick Start

Install backend dependencies:

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
```

Install frontend dependencies:

```bash
npm --prefix frontend ci
```

Run the local development environment:

```bash
make dev
```

This starts FastAPI on `http://127.0.0.1:8000` and Vite on
`http://127.0.0.1:5173`. Both servers bind to localhost only.

The frontend uses Vite 7 and needs Node `20.19+` or `22.12+`.

## Common Commands

```bash
make test              # run backend unittest suite
make eval-matching     # replay offline matching scenarios against the stored baseline
make api               # start FastAPI on http://127.0.0.1:8000
make dev               # start backend and frontend on localhost only
make dev-home          # start frontend for same-Wi-Fi home network access
make track USER_SLUG=<profile>  # poll connected listening sources for one profile
make track-all         # poll connected listening sources across profiles
make refresh-metadata USER_SLUG=<profile>  # refresh one library
make cache-artwork     # cache remote artwork under DATA_DIR media storage
make backfill-artwork  # find missing artwork from stored MusicBrainz IDs
make deploy            # run the deploy script
```

During local frontend development, `frontend/vite.config.js` proxies `/api` to
FastAPI.

## Home Network Development

Use `make dev-home` when you want to open Albumary from another device on the
same Wi-Fi network:

```bash
make dev-home
```

This keeps FastAPI bound to `127.0.0.1:8000`, starts Vite on
`0.0.0.0:5173`, and routes browser API and media requests through Vite's
development proxy. The command prints a local URL and a home-network URL, for
example:

```text
Albumary is available locally:
http://127.0.0.1:5173/

Albumary is available on your home network:
http://192.168.1.67:5173/
```

Open the printed home-network URL from the other device and choose a profile. The other device must
be on the same Wi-Fi network, and the Mac running the dev servers must remain
awake. macOS may also ask you to allow incoming connections for Node or Python;
allow them for this LAN workflow if prompted.

`make dev-home` does not expose Albumary to the public internet, configure
router port forwarding, or start a tunneling service.

## Runtime Data

SQLite is the runtime source of truth. By default, runtime files live under the
repo-local `data/` directory. For deployment, set `DATA_DIR` outside the repo:

```bash
DATA_DIR=/srv/spotify_tracker/data
```

Important environment variables:

- `DATA_DIR`: runtime data directory.
- `DATABASE_URL`: optional SQLite URL override.
- `MEDIA_DIR`: optional media directory override.
- `LASTFM_API_KEY`: required for Last.fm username imports.
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`: Google OpenID Connect settings. Create a Web application OAuth client in Google Cloud and register the redirect URI exactly.
- `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `SPOTIFY_REDIRECT_URI`:
  Spotify OAuth settings.

Spotify refresh tokens are stored per user in SQLite through the in-app Spotify
connect flow, not in `.env`.

Owner APIs also support [guided ListenBrainz sync](docs/listenbrainz.md) for
Spotify listens collected by ListenBrainz after connection.

## Import Formats

The UI supports Last.fm imports for users with public scrobbles and Spotify
Extended Streaming History ZIP uploads. Imported tracks/plays are grouped into
album-listen candidates, and entries that cannot be matched confidently stay in
the review queue instead of being silently dropped.

## Documentation

- [Listening data model design](docs/listening-data-model-design.md): the single
  working reference for agreed behavior, schema, relationships and examples.
- [Listening data model implementation plan](docs/listening-data-model-implementation-plan.md):
  six build phases, migration gates, code layout and validation.
- [Architecture](docs/architecture.md): application flow and source layout.
- [Data Layer](docs/data-layer.md): SQLite tables, repositories, schema initialization,
  and media storage.
- [Backend](docs/backend.md): FastAPI, services, jobs, config, and backend
  standards.
- [Frontend](docs/frontend.md): React/Vite structure, UI conventions, and
  frontend standards.
- [MusicBrainz](docs/musicbrainz.md): metadata lookup, matching, refresh, and
  artwork behavior.
- [Imports](docs/imports.md): current import status and how historical/import
  data should enter the system.
- [Spotify ZIP Import](docs/spotify-zip-import.md): direct Spotify export ZIP
  upload, raw event storage, album-session derivation, and safety limits.
- [Testing](docs/testing.md): test commands, coverage map, and expectations.
- [Deployment](docs/deployment.md): native LXC/systemd/Caddy deployment notes.
- [Logging and observability](docs/logging.md): log collection and application logging practices.
- [Agent Guide](AGENTS.md): AI-agent and maintainer implementation guidance.

## Deployment

Deployment templates live in `deploy/`. See [docs/deployment.md](docs/deployment.md)
and [deploy/README.md](deploy/README.md) for the native LXC workflow.
