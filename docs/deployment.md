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

The regular deploy command is available after the listening cutover has
completed and its checkpoint is retained. It refuses a missing or incomplete
checkpoint and databases other than revision `0005`. It stops the worker timer
and API, drains queued or active workers, pulls, builds, migrates and runs artwork
maintenance, then health-checks the API before starting the timer. A fresh
installation should use the install procedure above.

For the first deployment across `0005`, use the separate
[listening-model cutover](#listening-model-cutover-to-0005); ordinary deploy
cannot perform that cutover.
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
./.venv/bin/python -m alembic current
```

If the intended release crosses `0005`, keep the services stopped for the
[listening-model cutover](#listening-model-cutover-to-0005).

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

<a id="one-time-spotify-tracking-cutover"></a>

### Listening-model cutover to 0005

Phase 6 owns the production rehearsal, scheduling and release. The API and
jobs initialize the `0005` schema on startup. Therefore, keep them stopped
until the migration and reconciliation pass using the current release's
Alembic environment.

1. Rehearse against an isolated copy of a verified backup with providers
   blocked. Run the migration preflight and review its data exceptions. Run
   the explicit upgrade against the isolated file.

   ```bash
   DATABASE_URL="sqlite:///$rehearsal_db" ./.venv/bin/python -m alembic upgrade head
   ```

2. Reconcile album identities, completed listens and original precision,
   user feedback, source receipts, actionable reviews and retained event
   origins. Check that SQLite integrity returns `ok` and there are no
   foreign-key violations. Verify repeated initialization, representative
   profile reads, historical replay, fresh publication and restoration from
   the matching database and code backup. Record the runtime and disk needs.
3. Select a quiet production window and notify users that incomplete album
   progress will restart. Gate API ingress, including direct writes, OAuth
   callbacks and imports. Drain the API and worker, then stop the API, timer,
   active worker and all standalone writers. Verify a fresh backup of the
   database, matching code and recoverable artifacts before migration.
4. Bootstrap the **new** reviewed release before invoking its deploy script.
   The old script does not understand `prepare`: it can ignore the argument,
   migrate and restart services. Do not run the old `make deploy` or old
   `deploy.sh`, even with `prepare`. With ingress gated, stop the old API and
   timer, let the worker drain, and stop every standalone writer:

   ```bash
   cd /opt/spotify_tracker
   sudo systemctl stop spotify-tracker-worker.timer
   sudo systemctl stop spotify-tracker-api.service
   systemctl show --property=ActiveState --value spotify-tracker-worker.service
   systemctl list-jobs --no-pager --no-legend spotify-tracker-worker.service
   ```

   Wait until the worker is `inactive` or `failed`, with no queued jobs, and
   verify all standalone writers have stopped. While services remain stopped,
   fetch and fast-forward the checkout to the reviewed release. Set
   `REVIEWED_COMMIT` to its full commit ID and verify it is both the checkout
   and the upstream tip; keep that branch frozen during this operation because
   the new `prepare` also runs `git pull --ff-only`:

   ```bash
   git fetch
   git merge --ff-only "${REVIEWED_COMMIT:?set the reviewed full commit ID}"
   test "$(git rev-parse HEAD)" = "$REVIEWED_COMMIT"
   test "$(git rev-parse '@{upstream}')" = "$REVIEWED_COMMIT"
   ```

   Stop if either check fails. Only after confirming the new checkout contains
   this checkpoint procedure, run its script with ingress still gated:


   ```bash
   sudo ./deploy/deploy.sh prepare
   sudo ./deploy/deploy.sh verify
   ```

   `prepare` drains services, updates and builds the checkout, makes a fresh
   SQLite backup at `data/listening-cutover/before.sqlite`, upgrades the actual
   database to `0004`, captures a second snapshot, runs preflight, then upgrades
   to head. The second snapshot is needed because `0002` creates profile UUIDs.
   `verify` compares preserved fields and fingerprints, expected event counts,
   integrity and foreign keys against that second snapshot. Both commands leave
   services stopped. Keep the private checkpoint directory and reports secure;
   they contain database records. Ensure sufficient disk for both snapshots and
   the migration. A failed or interrupted prepare requires investigation and
   restoration of the matching `0001` backup and code; do not delete evidence or
   restart services. The checkpoint refuses existing state and unversioned
   databases; use the reviewed offline adoption route on a copy, not a blind
   stamp or an in-place conversion of an unversioned original.

5. Review the private preflight and reconciliation results, and rehearse reads
   on an isolated private copy with providers blocked and
   `IMPORT_RECOVERY_ENABLED=false`. The setting defaults to `true`; false only
   suppresses startup recovery, not imports, OAuth, or other writes. With ingress
   still gated, explicitly resume the verified, unchanged database and checkout:

   ```bash
   sudo ./deploy/deploy.sh resume
   ```

   Resume checks the backup, baseline, database, code and environment binding,
   starts the API, checks health, then starts the timer. A failed start or health
   check stops both services. Release ingress only after confirming health. The
   checkpoint is consumed; another resume requires a new verified cutover.
   Retain `data/listening-cutover` for subsequent regular deploys; missing state
   fails closed. Include this private directory in the deployment recovery bundle
   alongside the matching database, code and media, and restore it to the same
   checkout path. Never reuse a verified, unconsumed checkpoint for changed data. Verify queued-import recovery on the isolated rehearsal before
   scheduling production. Take a new backup or reconcile subsequent writes
   before restoring once new records have been admitted.

See the [implementation plan](listening-data-model-implementation-plan.md#6-rehearse-the-complete-feature-and-prepare-deployment). No production cutover has been performed.

## Checks

```bash
curl http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service
systemctl list-timers spotify-tracker-worker.timer
journalctl -u spotify-tracker-api.service -n 100
```

See `deploy/README.md` for the template-focused deployment notes.
