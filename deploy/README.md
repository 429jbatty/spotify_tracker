# Native LXC Deployment

This directory contains templates for running Spotify Tracker directly on a
Debian/Ubuntu LXC with systemd and Caddy.

## Layout

Recommended server path:

```text
/opt/spotify_tracker
```

Runtime data should stay in:

```text
/opt/spotify_tracker/data
```

That directory stores the SQLite database and cached artwork, so back it up.

## Install

From the repo root on the server:

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
cd frontend
npm ci
npm run build
cd ..
```

Copy and edit the environment file:

```bash
cp deploy/env.example .env
```

Install the systemd units:

```bash
sudo cp deploy/spotify-tracker-api.service /etc/systemd/system/
sudo cp deploy/spotify-tracker-worker.service /etc/systemd/system/
sudo cp deploy/spotify-tracker-worker.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now spotify-tracker-api.service
sudo systemctl enable --now spotify-tracker-worker.timer
```

Install the Caddy config:

```bash
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

## Deploy Updates

The production workflow and its recovery guidance are documented in
[Deployment](../docs/deployment.md). For a manual fallback from a real server
clone, first follow that guide’s backup and coordination steps, then run:

```bash
cd /opt/spotify_tracker
sudo ./deploy/deploy.sh
```

Or through `make`:

```bash
cd /opt/spotify_tracker
sudo make deploy
```

The deploy script pauses the timer and API, drains the running worker, pulls
the release, installs dependencies, builds the frontend, applies Alembic
migrations, and optimizes local artwork. It starts the API, checks its health,
and starts the timer. See the deployment guide for
[one-time database adoption](../docs/deployment.md#adopt-an-existing-sqlite-database)
and [failure recovery](../docs/deployment.md#recover-a-failed-deployment).

The worker timer invokes `backend.app.jobs.track_all_users` through
`spotify-tracker-worker.service`. From the configured checkout, `make track-all`
runs the same batch manually. Each invocation initializes the schema once
and processes eligible profiles in separate sessions.

## Checks

```bash
curl http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service
systemctl list-timers spotify-tracker-worker.timer
journalctl -u spotify-tracker-api.service -n 100
```
