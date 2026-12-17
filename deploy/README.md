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
sudo cp deploy/spotify-tracker-matcher.service /etc/systemd/system/
sudo cp deploy/spotify-tracker-matcher.timer /etc/systemd/system/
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

The deploy script pauses the timers and API, drains both running jobs, pulls
the release, installs dependencies, builds the frontend, applies Alembic
migrations, and optimizes local artwork. It starts the API, checks its health,
and starts the timer. See the deployment guide for
[one-time database adoption](../docs/deployment.md#adopt-an-existing-sqlite-database)
and [failure recovery](../docs/deployment.md#recover-a-failed-deployment).

The worker timer invokes `backend.app.jobs.track_all_users --poll-only` every
15 minutes. The matcher timer invokes `backend.app.jobs.match_plays` one minute
after each completion, and reports backlog snapshots. The matcher timer follows
the worker timer: starting or stopping the worker timer also starts or stops
the matcher timer. From the configured checkout, `make track-all` runs the
combined batch manually.

The one-minute timer controls the gap between passes. MusicBrainz requests
still share a lock and wait 1.1 seconds after each response, or longer
when required by provider backoff. [MusicBrainz limits](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting)
apply to the public IP, including other clients using that IP.

For an interval-only update after deploying the code, install the new
`deploy/spotify-tracker-matcher.timer` in `/etc/systemd/system/`, then run
`sudo systemctl daemon-reload` and `sudo systemctl restart spotify-tracker-matcher.timer`.
This leaves a running match job alone. Verify the next run and compare
provider failures with successful matches. Restore the previous timer and
repeat the reload and restart to roll back the interval.

### Matcher rollout and rollback

First deploy the release containing the upgraded `deploy.sh` while the matcher
timer is absent. Older deployment scripts cannot drain the matcher and must not
be used once it is active. After that deployment succeeds, stop the worker
timer and wait until `spotify-tracker-worker.service` is inactive and has no
queued systemd jobs (`systemctl list-jobs`). Install both matcher units and the
updated worker service and timer from this release, run `systemctl daemon-reload`,
then start the worker timer. Do not independently enable the matcher timer; the
worker timer pulls it in. Install the updated Alloy configuration using the
[observability guide](observability/README.md) so matcher logs retain the
`service=worker` label. Reload the backlog rules and dashboard, then confirm both
timers, matcher journal output and independent poll and matcher alerts.

For rollback, stop the worker timer and wait until both worker and matcher
services are inactive with no queued jobs. Restore the previous worker service
and timer, remove the matcher unit files, and run `systemctl daemon-reload`.
Restore compatible application code and database following the deployment
recovery guide before starting the worker timer. The previous worker unit runs
polling and matching together. Do not restore an older deployment script while
the matcher timer is installed and active.

## Checks

```bash
curl http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service
systemctl list-timers spotify-tracker-worker.timer spotify-tracker-matcher.timer
journalctl -u spotify-tracker-matcher.service -n 100
journalctl -u spotify-tracker-api.service -n 100
```
