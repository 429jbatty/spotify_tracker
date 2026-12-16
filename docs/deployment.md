# Production deployment

Albumary runs in an LXC on a Proxmox host. GitHub Actions runs CI and provides a
manually triggered deployment workflow. Merging to `main` does not deploy.
This guide describes the operating setup; verify live configuration before
making changes, since server paths and policies can change.

## Production layout

| Location or component | Purpose |
| --- | --- |
| `pve-nuc`, CT `105` | Proxmox host and production application container. Run application and systemd commands inside the container, not on the host. |
| `/opt/spotify_tracker` | Application checkout in the container; application account `jacob`. |
| `/opt/spotify_tracker/.env` | Private application configuration, including database, media, and provider settings. Never commit or publish it. |
| `DATA_DIR`, `DATABASE_URL`, `MEDIA_DIR` | Runtime data, SQLite database, and cached artwork. Check the actual `.env`; `deploy/env.example` shows typical paths. |
| `DATA_DIR/deployment-backups` | Private SQLite backups created by automated deployment. These are local, not an off-host backup strategy. |
| `data/listening-cutover` under the checkout | Retained private checkpoint required by routine deploys. Preserve it with the matching database and configuration. |
| `spotify-tracker-api.service` | FastAPI, normally on `127.0.0.1:8000`, running as `jacob`. |
| `spotify-tracker-worker.timer` / `spotify-tracker-worker.service` | Poll connections every 15 minutes. |
| `spotify-tracker-matcher.timer` / `spotify-tracker-matcher.service` | Match committed plays two minutes after the previous pass finishes. Follow the [paired rollout](../deploy/README.md#matcher-rollout-and-rollback) after the first code deploy. |
| Caddy | Serves the frontend build and proxies API and media requests; see `deploy/Caddyfile`. |
| `/mnt/proxmox-usb-backup/` on `pve-nuc` | Location used for private off-host recovery bundles. Confirm a suitable, current bundle before relying on it. |

The deployment templates are in `deploy/`; installed systemd and Caddy
configuration can differ from those templates. `deploy/observability/README.md`
covers monitoring. The production server's own private runbook and recovery
bundles may contain further operational details; do not put secrets in this repo.

## CI

`.github/workflows/ci.yml` runs on pull requests to `main` and pushes. The
Backend job uses Python 3.11 and runs `make test`; the Frontend job uses Node 22
and runs `npm ci`, tests, lint, and build. Backend tests include migration
coverage. CI uses isolated test data and should mock external services.

Production deployment requires a successful **push-to-main** CI run for the
exact full commit SHA, with both Backend and Frontend jobs successful. A passing
PR run alone does not meet that check. Check the run in GitHub Actions before
deploying. A release tag is optional; the workflow takes a SHA, not a tag.

## Deployment access and configuration

The GitHub `production` environment holds the following settings:

| Setting | Kind | Purpose |
| --- | --- | --- |
| `DEPLOY_HOST` | Variable | Container address reachable from the Tailscale runner. |
| `DEPLOY_USER` | Variable | Restricted SSH account, `albumary-deploy` in the current setup. |
| `TS_OAUTH_CLIENT_ID`, `TS_AUDIENCE` | Secrets | Tailscale federated identity settings. |
| `DEPLOY_SSH_PRIVATE_KEY` | Secret | Private SSH key used by the GitHub runner. Preserve all lines when updating it. |
| `DEPLOY_SSH_KNOWN_HOSTS` | Secret | Verified SSH host key used for strict host verification. |

The Tailscale action uses `tag:albumary-deploy`; the identity and network policy
must allow the runner to reach the target SSH service. If using a subnet router,
ensure its route is approved and the policy permits the route. The GitHub
production environment's branch restrictions, Tailscale policy, SSH account,
key restrictions, and sudo rules are part of the access boundary; inspect the
live settings when troubleshooting or changing access.

The deployment public key is authorized for `albumary-deploy` in CT `105` with
forwarding and terminal allocation disabled. The deployment key pair is stored
on `pve-nuc`: private key `/root/.ssh/albumary-deploy-prod` (root-only) and
public key `/usr/local/share/albumary-deploy-prod.pub`. The private key is also
stored as the GitHub secret above. Never print it into logs, chat, or the repo.
When rotating keys, install and test the new public key, update the GitHub
secret with its matching private key, and remove the old authorization after the
new key works. Verify host keys independently before changing known hosts.

| Repo source | Installed root-owned helper in CT `105` | Role |
| --- | --- | --- |
| `deploy/privileged-deploy-entrypoint.sh` | `/usr/local/sbin/albumary-deploy` | Validates the SHA and runs checkout deployment code as `jacob`. |
| `deploy/privileged-service-control.sh` | `/usr/local/sbin/albumary-service-control` | Allows fixed service operations and fixed application commands. |

These installed copies are outside the writable checkout. Review and install
updated copies deliberately as root-owned `0755` files; a Git update does not
update them. Scoped sudo rules allow the deployment and application accounts to
invoke their respective helpers. Inspect the actual sudo policy and installed
files when debugging; do not grant broad sudo access. The server checks main
ancestry and forward movement, while the workflow checks CI; direct access to
the server entry point can bypass the workflow's CI check.

## Updates

For Phase 1.5, follow the [one-time reliability rollout](deployment-reliability.md#first-rollout)
before the normal update. The installed checkout controls the first deployment.

1. Merge the reviewed change into `main` and wait for its exact push CI run to
   pass. Choose its full 40-character commit SHA. A same-SHA deployment can
   exercise the workflow, but still stops services and rebuilds the app.
2. Review migration and release notes. For schema changes, rehearse against an
   isolated copy of a verified production backup and verify recovery of the
   matching database and application. Stop standalone writers and avoid manual
   deployments during the automated run.
3. In GitHub Actions, select **Deploy**, then **Run workflow**. Select `main`,
   enter the full SHA, and start the run. Watch its logs. Deploy during a quiet
   window: the site is unavailable while the API is stopped.
4. Confirm the workflow succeeded, the public site and representative
   database-backed pages work, the API responds, and both installed timers are active.
   The API health endpoint alone is a basic liveness check.

The workflow serializes automated deployments, validates the SHA and CI,
connects through Tailscale, and invokes the SSH entry point. On the server,
`deploy/deploy.sh deploy-commit` checks a clean tracked checkout on `main`,
fetches `main`, checks ancestry and forward-only movement, and takes a lock.
It checks the cutover checkpoint, capacity, service state and running API
before downtime. It stops the paired timers, drains both jobs while the API remains
available, then stops the API and rechecks the checkpoint. It verifies a private
SQLite snapshot before updating the checkout, dependencies, frontend, schema
and artwork. After both API probes pass, it starts the timer and rotates verified
backups. The nightly job shares the lock once installed. Manual deployments and
other standalone writers still require coordination.

The manual fallback runs `sudo ./deploy/deploy.sh` from the checkout and pulls
the configured upstream; it is not pinned to the SHA supplied to GitHub and
does not make the automated workflow's SQLite backup. Before using it, inspect
upstream and changes, stop standalone writers, take and verify a backup, and
coordinate so no other deployment runs. See recovery below on failure.

## Checks and troubleshooting

Run these inside the application container, not on the Proxmox host:

```bash
cd /opt/spotify_tracker
git status --short --branch
git rev-parse HEAD
curl --fail http://127.0.0.1:8000/api/health
systemctl status spotify-tracker-api.service spotify-tracker-worker.timer spotify-tracker-worker.service
systemctl list-timers spotify-tracker-worker.timer spotify-tracker-matcher.timer
journalctl -u spotify-tracker-api.service -n 100 --no-pager
journalctl -u spotify-tracker-worker.service -n 100 --no-pager
```

Check the GitHub Actions step and logs first. A failure during CI verification
means no server deployment was attempted. A Tailscale connection failure suggests
identity, tag, route, or policy configuration. `Load key ... error in libcrypto`
indicates the runner could not read the SSH private key: check the complete key
and line breaks in the GitHub secret without printing it. `Permission denied`
requires checking the matching authorized public key and SSH account restrictions.
For host-key errors, verify the server fingerprint independently and update the
known-hosts secret if appropriate. SSH authentication failure occurs before the
remote deployment command runs.

For a failure after the remote command starts, inspect the reported stage,
service status, checkout, database revision, and logs before retrying. The
script attempts to stop services if startup or health checks fail, but check
actual state. Worker drain timeout, dirty tracked files, missing checkpoint,
backup failure, migration failure, and frontend build failures need their own
investigation. Do not assume a failed deployment rolled back.

## Backups and recovery

Automated deployment makes a private, integrity-checked SQLite backup before
changing the checkout or running migrations. Find it under
`DATA_DIR/deployment-backups` using the configured production environment.
Keep two managed snapshots from successful deployments. The
[nightly backup and restore check](deployment-reliability.md#nightly-backup)
provides separate historical coverage. Before a
schema change, verify a recoverable private bundle containing a consistent
SQLite backup, the matching code commit, frontend build and environment,
configuration, checkpoint, and media/artwork. Record locations and verify
integrity, foreign keys, and archive contents. SQLite's backup API or `.backup`
should be used for a consistent copy, not a bare copy of a live WAL database.

### Recover a failed deployment

First read the [failure and recovery table](deployment-reliability.md#failure-handling).
A preflight rejection leaves services alone. A recovered release or a rotation
failure can also leave a healthy app serving requests. For uncertain state
after changes or a manual restore, keep all writers stopped. Preserve the failed database and logs for diagnosis. Find the
previous commit and matching backup from the run logs and recovery bundle. For a
schema rollback, restoring old code alone or running an Alembic downgrade may
not restore data: restore the matching database and code/frontend/environment
together, plus checkpoint and media when needed. Use SQLite's restore facility,
then run integrity and foreign-key checks and inspect representative records
before restarting services. Restoring an earlier backup discards subsequent
writes; assess and preserve them first. Do not blindly rerun a failed migration
or modify checkpoint files to force a deployment through.

## Install and configuration

For a new server, use `deploy/README.md` and the templates in `deploy/` for the
Python environment, frontend build, systemd units, and Caddy configuration.
Use the actual protected `.env` and configured `DATABASE_URL`, `DATA_DIR`, and
`MEDIA_DIR` for operational commands. Bootstrap reviewed helpers and SSH access
before using the automated workflow. Never expose configuration or credentials.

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

Repeat the state and queued-job checks for `spotify-tracker-matcher.service` if installed.
Wait until both jobs are `inactive` or `failed` and have no queued jobs. Then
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
