# Deployment

The repo includes native Debian/Ubuntu LXC deployment templates under
`deploy/`. The deployment runs FastAPI with systemd, runs tracking through a
systemd timer, serves the built frontend, and uses Caddy as the web server.

## Layout

Recommended server checkout:

```text
/opt/spotify_tracker
```

Runtime data should live outside the code paths that are overwritten during
deploys:

```text
/opt/spotify_tracker/data
```

Back up this directory. It contains the SQLite database and cached artwork.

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

Copy and edit environment settings:

```bash
cp deploy/env.example .env
```

Set `LASTFM_API_KEY` in `.env` before starting the API when Last.fm imports
are enabled. Keep the key only in the server environment file, never in the
repository or frontend build.

Install systemd units:

```bash
sudo cp deploy/spotify-tracker-api.service /etc/systemd/system/
sudo cp deploy/spotify-tracker-worker.service /etc/systemd/system/
sudo cp deploy/spotify-tracker-worker.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now spotify-tracker-api.service
sudo systemctl enable --now spotify-tracker-worker.timer
```

Install Caddy config:

```bash
sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

## Existing profile ownership and Spotify sync

Run these commands from the checkout with the API service's database settings.
Set `PROFILE_SLUG` and `GOOGLE_EMAIL` to the confirmed profile and owner.
To reserve an existing profile before the owner's first verified Google sign-in, run

```bash
./.venv/bin/python -m one_time_scripts.prebind_profile_owner "$PROFILE_SLUG" "$GOOGLE_EMAIL"
```

For an account that has already signed in, run

```bash
./.venv/bin/python -m one_time_scripts.bind_profile_owner "$PROFILE_SLUG" "$GOOGLE_EMAIL"
```

Each Google account can own one profile. Sign-in requires `GOOGLE_CLIENT_ID`,
`GOOGLE_CLIENT_SECRET`, and the registered `GOOGLE_REDIRECT_URI` (normally
`/api/auth/google/callback` on the public origin). Set `FRONTEND_ORIGIN` to
the public frontend.

Spotify live sync requires a separate grant. For an approved Spotify user with
access to the Spotify app, enable the confirmed profile, then have the owner
connect Spotify from that profile.

```bash
./.venv/bin/python - "${PROFILE_SLUG:?set PROFILE_SLUG}" <<'PY'
import sys
from sqlalchemy import update
from backend.app.database.engine import get_engine
from backend.app.database.models import User

with get_engine().begin() as connection:
    granted = connection.execute(
        update(User).where(User.slug == sys.argv[1]).values(spotify_sync_enabled=True)
    )
    if granted.rowcount != 1:
        raise RuntimeError("Expected one existing profile")
PY
```

## Updates

Deploy updates from a real server clone:

```bash
cd /opt/spotify_tracker
sudo ./deploy/deploy.sh
```

or:

```bash
sudo make deploy
```

The deploy script stops the worker timer and API, then waits up to five minutes
for a running or queued worker to finish. It fast-forwards the checkout,
installs dependencies, builds the frontend, upgrades the database using the
API service user and the checkout's `.env`, and optimizes existing local
artwork. It starts the API and checks its health before starting the timer.

The listening-model worktree is not a deployable intermediate release. Its staged
`0005` revision rejects this script's ordinary `upgrade head`; application startup
still supports `0004`. These are temporary development guards; remove them as
integration needs, without maintaining a runnable legacy path between phases.
Keep unfinished development and database experiments off production until the
[implementation plan](listening-data-model-implementation-plan.md) completes API,
worker and UI integration and the planned write-gated cutover.

Take a SQLite backup before deploying a release with schema changes. Keep
manual jobs that write to the database stopped throughout the deployment.

### Adopt an existing SQLite database

A database created before Alembic needs a one-time baseline stamp. For this
first deploy, stop the old processes before pulling the updated checkout.
The previous release's deploy script cannot perform these steps.
Run repository and database commands from `/opt/spotify_tracker` as the
service user. Use the same `.env` as both services and resolve any conflicting
shell settings for `DATABASE_URL` and `DATA_DIR` before proceeding.

```bash
cd /opt/spotify_tracker
sudo systemctl stop spotify-tracker-worker.timer
sudo systemctl stop spotify-tracker-api.service
systemctl show --property=ActiveState --value spotify-tracker-worker.service
systemctl list-jobs --no-pager --no-legend spotify-tracker-worker.service
```

Wait until the worker is `inactive` or `failed` and has no queued jobs. Then
pull the migration-enabled release and install its dependencies.

```bash
git pull --ff-only
./.venv/bin/python -m pip install -r requirements.txt
```

Resolve the configured file and back it up with SQLite's backup command.

```bash
db="$(./.venv/bin/python - <<'PYDB'
from backend.app.database.engine import get_engine, sqlite_file_path

path = sqlite_file_path(get_engine().url)
if path is None or not path.is_file():
    raise SystemExit("Expected an existing file-backed SQLite database")
print(path)
PYDB
)" || exit 1
umask 077
backup="$db.pre-alembic-$(date +%Y%m%d-%H%M%S).bak"
sqlite3 "$db" ".backup '$backup'"
sqlite3 "$backup" 'PRAGMA integrity_check; PRAGMA foreign_key_check;'
```

The integrity check should return a single `ok` and no foreign-key violations.
Create a temporary reference database by upgrading a separate file to revision
`0001`. Compare its schema with the backup, including indexes and constraints.

```bash
comparison_dir="$(mktemp -d)"
reference="$comparison_dir/baseline.sqlite"
DATABASE_URL="sqlite:///$reference" ./.venv/bin/python -m alembic upgrade 0001
schema_query="SELECT sql FROM sqlite_schema
  WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*' AND tbl_name <> 'alembic_version'
  ORDER BY type, name;"
sqlite3 "$reference" "$schema_query" > "$comparison_dir/baseline.sql"
sqlite3 "$backup" "$schema_query" > "$comparison_dir/existing.sql"
diff -u "$comparison_dir/baseline.sql" "$comparison_dir/existing.sql"
```

Review table and column definitions, defaults, constraints, indexes and
partial-index predicates. The SQL diff can show equivalent constraints in a
different order. If the deployed schema differs from the baseline, stop here
and plan a targeted correction. Stamp only after you have verified the match.

```bash
./.venv/bin/python -m alembic stamp 0001
./.venv/bin/python -m alembic upgrade head
./.venv/bin/python -m alembic current
sudo ./deploy/deploy.sh
```

The deploy command completes the frontend build, starts the services, and
checks API health. Finish with the service checks below.

### Recover a failed deployment

The script reports the failed stage and service status. Failures before API
startup leave the API and timer stopped once quiescing has completed. If API
startup, its health check, or timer startup fails, the script attempts to
stop both services again. Check their actual status before recovery and let
any active worker finish.

For a migration failure, keep writers stopped and inspect the deploy error and
the current revision with `./.venv/bin/python -m alembic current`. Correct the
cause and rerun the deploy. For a rollback across an applied schema change,
restore the matching pre-deploy backup using SQLite and run the code that
matches that backup. A checkout alone cannot roll back SQLite schema changes.
Save a backup of the current failed-deploy database before restoring, then
verify the restored database before restarting the API and timer.

```bash
sqlite3 "$db" ".restore '$backup'"
sqlite3 "$db" 'PRAGMA integrity_check; PRAGMA foreign_key_check;'
```

### One-time Spotify tracking cutover

Quiesce the old tracking writer before deploying the append-only checkpoint
workflow. The deployment script changes the checkout and optimizes local
artwork before it restarts the API.

1. Schedule an idle maintenance window. Stop `spotify-tracker-worker.timer`
   and suspend standalone tracking, imports, maintenance, and direct SQLite writers.
   Gate all proxy traffic to the API, including OAuth callbacks and import
   submitters, and stop direct API requests. Keep localhost health checks available.
2. Check the API journal and `systemctl status spotify-tracker-worker.service`
   for active work. A legacy sync may finish only when it has exclusive access
   to writes. Verify admitted API writes and import workers have finished before
   letting a legacy sync drain. Check each import's terminal worker log
   (`import_finished` or `import_failed`), since the status row can become
   terminal before the worker's artwork writes finish. If a legacy sync is
   already overlapping other work, do not proceed with a normal drain. Stop
   the overlapping processes and verify the database and affected histories
   against the latest known-good backup before proceeding. Verify no writers
   remain, then stop `spotify-tracker-api.service` before changing the checkout.
3. Back up the configured SQLite file with SQLite's `.backup` command to a
   path outside the checkout. Substitute that path in the
   [SQLite backup procedure](data-layer.md#artwork-backfill) and verify the copy
   with `PRAGMA integrity_check`.
4. Run the normal deploy. The script starts the API, checks localhost health,
   and starts `spotify-tracker-worker.timer` after that check passes. Verify
   the checkout revision and service status before removing the proxy gate.

Repeat the quiescence steps and take a separate backup before a code rollback
or database restore. Restore the on-disk SQLite database while all writers are
stopped. If rolling back to code from before the cutover, keep the legacy
writer’s timer and manual sync disabled until the compatible upgrade, or run
it exclusively while all other writers are stopped. Before upgrading again after old binaries have written, delete the
affected profiles' `spotify_tracking_generation` and `spotify_tracking_account`
rows from `user_app_state` while all writers are stopped. The first successful
upgraded sync will then re-establish progress from the current connection.

## Checks

```bash
curl http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service
systemctl list-timers spotify-tracker-worker.timer
journalctl -u spotify-tracker-api.service -n 100
```

See `deploy/README.md` for the template-focused deployment notes.
