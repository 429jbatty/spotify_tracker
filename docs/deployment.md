# Deployment

The repo includes native Debian/Ubuntu LXC deployment templates under
`deploy/`. The deployment runs FastAPI with systemd, runs tracking through a
systemd timer, serves the built frontend, and uses Caddy as the web server.

## CI

`.github/workflows/ci.yml` configures GitHub Actions for pull requests to `main`
and pushes to any branch. Separate jobs use Python 3.11 and Node 22 to run:

- Backend: `make test`.
- Frontend: `npm ci`, `npm run test`, `npm run lint`, and `npm run build`.
- Migrations: the backend suite validates a fresh SQLite database and
  representative supported upgrades to head, including data preservation,
  integrity, and foreign-key checks. Maintain coverage for the current
  production revision as it changes.

Tests will use isolated data and mocked external APIs, without production
credentials. GitHub branch protection requires both jobs before merging into
`main`. Backend linting and type checking, and frontend type checking, are
follow-up work after establishing a baseline.

## CD

**Proposed; not enabled or production-tested.** Deployments remain manually triggered:

- A GitHub Actions workflow accepts a commit on `main` and verifies that the
  exact commit passed the required CI checks. Only one deployment may run at
  a time.
- A temporary Tailscale connection and restricted SSH access reach the LXC.
  Production credentials belong in a GitHub production environment.
- Extend `deploy/deploy.sh` to deploy the verified commit. Preserve its worker
  drain, migration gates, health check, and failure handling. Back up and verify
  SQLite before migrations; record the deployed commit and outcome.
- Keep a documented manual recovery path for code, database, and frontend.
  Rehearse schema changes on an isolated backup before production deployment.

Automatic deployment on merge and automatic rollback are out of scope. Validate
the workflow, privilege boundary and recovery procedure in a non-production
environment first. The deployment entry point runs app-owned code as `jacob`;
root-owned helpers outside the checkout allow only fixed service operations.

The proposed workflow requires a `production` GitHub environment restricted to
`main`, a Tailscale federated identity limited to `tag:albumary-deploy`, and a
deployment SSH account restricted to the deployment command. Configure
`DEPLOY_HOST` and `DEPLOY_USER` as environment variables and
`TS_OAUTH_CLIENT_ID`, `TS_AUDIENCE`, `DEPLOY_SSH_PRIVATE_KEY`, and
`DEPLOY_SSH_KNOWN_HOSTS` as environment secrets. Verify the SSH host key out of
band, restrict the federated identity to this repository and production
environment, and grant the Tailscale tag access only to the target host.
When using a subnet router, set `DEPLOY_HOST` to the container's LAN address;
approve the advertised route and allow the deployment tag to reach its SSH port.

Before enabling CD, install the reviewed entry-point and service-control helpers
as root-owned files outside the checkout and configure narrowly scoped sudo rules.
The deployed checkout must already contain the new `deploy-commit` entry point;
older scripts reject it. Bootstrap through the existing reviewed manual procedure,
including required schema rehearsal and backup. Backups are retained in
`DATA_DIR/deployment-backups`; configure
retention and off-host copies separately. Stop standalone database writers and
do not run a manual deployment concurrently. If deployment fails, follow
[recovery](#recover-a-failed-deployment) before retrying.

## Schema 0006: listen-source cleanup

Deploy the backend and frontend together. Revision `0006` removes album `source`
and `entry_source`, and membership `initial_origin_json`. Listen history,
original legacy sources, credited plays, IDs and user annotations are preserved.
Automatic listen origins are derived on reads; no provider backfill is needed.
The frozen `0001`–`0005` migrations remain unchanged.

Stop application/tracking writers and take a verified SQLite backup before the
normal migration/deploy sequence. Rehearse the upgrade on an isolated backup
copy with provider access disabled, check SQLite integrity/foreign keys, and
compare listen IDs, dates, evidence and annotations before resuming writers.
Fresh startup also runs through `0006`; existing cutover checkpoints accept both
`0005` and `0006` for routine deploys after the original cutover has resumed.

This schema cannot reconstruct the removed attribution. Roll back by restoring
the matching database backup, application code and frontend together; a code
checkout or Alembic downgrade alone is insufficient. The historical `0005`
cutover instructions below remain for installations predating the listening model.

## Start here: the listening-model production upgrade

This section is the handoff for a human or a new AI session. Read the detailed
[cutover commands](#listening-model-cutover-to-0005) in this same file before
running them. The implementation history is not needed to perform the upgrade.

**Current state: cutover completed December 7, 2026.** Production runs reviewed
commit `8dccdbe` at Alembic `0005`, with checkpoint `resumed`. Do not rerun the
one-time prepare/verify/resume sequence. Future updates use [Updates](#updates).
There is no automatic deployment on merge.

The live database was unversioned, not `0001`. Its schema matched the rehearsed
snapshot: a fresh frozen copy was reconciled into exact `0001` and independently
row-checked before installation. The subsequent migration preserved 8,750
historical listens and 2,990 memberships. The full artwork restore matched all
7,724 files (4,092,912,153 bytes). API, timer, public assets and browser history
checks passed. The outage was approximately 27 minutes. Recovery artifacts and
independent gate reports are private on the NUC:
`/mnt/proxmox-usb-backup/albumary-cutover-20261207/`.

CT105 was expanded from 16 to 32 GiB with approval. Old code-directory ownership
blocked the initial checkout; that partial state was archived before repair.
The reviewed script lacked its executable bit and was run through Bash during
cutover. A restrictive build umask also produced unreadable static files; their
public permissions were repaired. The follow-up makes the script executable and
limits `umask 022` plus permission repair to public frontend output. Configuration,
databases and recovery artifacts must retain their private permissions.

**Scope:** a planned outage is acceptable, along with restarting incomplete album
progress and a small listening-data gap if recovery is needed. Existing completed
history must survive. Aim for a quiet window; allow extra time beyond 20 minutes
for backups, builds and disk I/O. Do not run parallel old/new applications.

| Order | Action | Check before continuing |
| --- | --- | --- |
| 1 | Identify the application server, configured database/media paths, old code commit, and reviewed new full commit ID. | The app was last located in NUC container `105`, at `/opt/spotify_tracker`. Verify this; do not run app service commands on the Proxmox host. Freeze `main` during cutover because `prepare` pulls its upstream. |
| 2 | Stop the API and tracking timer, wait for the worker to drain, and stop standalone writers. Keep public/direct write ingress closed until completion. | Worker is inactive/failed with no queued job. The site is offline. |
| 3 | Create the complete private recovery bundle below, before changing code or schema. | Backup opens, integrity/FK checks pass, archives can be read, and there is enough disk for artwork plus multiple database copies. |
| 4 | Check out the reviewed new release using the bootstrap commands below. | Exact commit and upstream match; working tree is clean. **Never invoke the old deployment script**, even with `prepare`. |
| 5 | Run `sudo ./deploy/deploy.sh prepare`. | It finishes at `0005`, records `prepared`, and leaves services stopped. |
| 6 | Run `sudo ./deploy/deploy.sh verify`. | Preservation/integrity checks pass and checkpoint records `verified`. Review the private results. Do not change code, configuration or database afterward. |
| 7 | Run `sudo ./deploy/deploy.sh resume`. | API health passes, timer starts, checkpoint records `resumed`. Then reopen ingress and inspect representative profile history and import state. |

### What to save in the recovery bundle

Use a new private directory outside the checkout on a volume with enough space.
Record its absolute path. Create the bundle while **all writers are stopped**:

- A consistent SQLite backup made through SQLite's backup API or `.backup`, not
  a bare copy of a potentially WAL-backed file. Record the source path/revision;
  open the backup and check integrity and foreign keys.
- The old full Git commit ID and a code archive; preserve the old frontend build
  and Python environment as well, so rollback does not depend on rebuilding them.
- A complete copy/archive of configured `MEDIA_DIR`, including artwork. Check
  extracted file counts/checksums. The full production media restore was verified during cutover; verify each
  fresh recovery copy rather than relying on that historical result.
- Protected configuration, including `.env`, and any pre-existing checkpoint
  directory. Keep permissions private; never paste credentials into chat/Git.
- A short manifest: paths, code revision, archive checksums and validation results.
  Add the new `data/listening-cutover` evidence after prepare/verify, labeled as
  evidence for the new attempt rather than state belonging to the old database.

### If interrupted, or continuing in a new AI session

First inspect service status, database revision and the private checkpoint's
`stage`; do not blindly repeat commands or edit `state.json`.

| Observed state | Next action |
| --- | --- |
| No checkpoint; original database still `0001` | Confirm writers stopped and recovery bundle complete; follow bootstrap/prepare. |
| `backed_up`, or any interrupted/failed prepare | Keep services stopped. Preserve evidence, inspect the failure and restore the matching old database/code before attempting a fresh prepare. Do not rerun prepare over partial state. |
| `prepared`, database `0005` | Run `verify`; proceed only if it passes. |
| `verified` | Run `resume`; it rechecks bindings and refuses changed inputs. |
| `resumed` | Do not run cutover again. Check health/history/timer; subsequent routine deployments use the ordinary deployment command. |
| State, revision or service status disagree | Keep writers stopped and investigate or restore. Do not manufacture a success marker. |

For rollback: stop API/timer/worker and standalone writers again, retain the
failed database/checkpoint for diagnosis, restore the old SQLite backup **through
SQLite**, and restore its matching code, environment, frontend and media. The
[recovery commands](#recover-a-failed-deployment) below show database restoration.
Keep failed-attempt evidence separate; never pair its verified marker with the
restored old database. Check integrity, foreign keys and representative reads
before restarting the old services. Before retrying cutover, preserve and move
the failed checkpoint directory aside so a fresh prepare can create its own state.
Restoring the old backup discards later writes; the owner accepts a small gap. Do not attempt an Alembic downgrade as a
replacement for restoring the bundle.

The rehearsals covered the full backup migration, real Spotify ingestion/replay,
cached-data completion, queued-import recovery, API/browser history checks,
representative restoration, and the actual script with simulated services.
Private evidence is on the NUC under
`/mnt/proxmox-usb-backup/albumary-phase6-rehearsal-20261206/`.
No full-history MusicBrainz run is required to deploy.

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

See the [implementation plan](listening-data-model-implementation-plan.md#6-rehearse-the-complete-feature-and-prepare-deployment). The production cutover completed December 7, 2026; retain this sequence as historical recovery guidance, not a routine deployment command.

## Checks

```bash
curl http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service
systemctl list-timers spotify-tracker-worker.timer
journalctl -u spotify-tracker-api.service -n 100
```

See `deploy/README.md` for the template-focused deployment notes.
