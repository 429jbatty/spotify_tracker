# Phase 1.5 deployment reliability

The automated path protects the currently running release before downtime.
It never resets Git or restores production data automatically. Start with
[deployment instructions](deployment.md) for CI and host access.

## Failure handling

| Stage | Expected outcome |
|---|---|
| Busy lock, invalid checkpoint, low space, unstable service state or failed live probe | Reject before stopping services. Fix the cause and retry. |
| Stopping the timer, draining the worker or stopping the API | Attempt guarded recovery. A drain timeout normally leaves the API up. |
| Backup destination capacity failure (exit 75) | Attempt guarded recovery. A full source volume with too little operating space still blocks restart. |
| Invalid post-stop checkpoint, interrupted backup, unknown I/O or failed integrity check | Keep writers stopped for investigation. |
| Checkout update, installation, build, migration or artwork failure | Leave writers stopped. Treat the checkout and database as potentially changed. |
| Failed startup probe or failed new timer start | Attempt to stop the new services. Inspect actual service state. |
| Rotation failure after startup | Report deployment failure and keep the healthy release online. Preserve remaining evidence. |

Recovery rechecks the original commit, tracked changes, cutover state, disk
reserve, SQLite integrity and foreign keys. It only restores previously active
services. The API must pass liveness and a database-backed recent-listens request
before the timer can resume. A timer restart failure can leave a healthy API
online. Both recovery outcomes keep a nonzero deploy exit. GitHub Actions
reports `ALBUMARY_DEPLOY_RECOVERED` or `ALBUMARY_DEPLOY_RECOVERY_FAILED`
via the failure summary. Without a marker, inspect the stage and actual services.
Traps cannot guarantee recovery on host loss, SIGKILL or a terminated runner.
Manual cutover modes retain their existing stop and resume boundaries.

## Backup policy

Allow one snapshot (SQLite page count times page size, including committed
WAL changes) plus 3 GiB of free operating space. Check both before downtime
and after draining. Include extra space for schema changes in migration planning.
At 2 GiB per snapshot, budget 4 GiB for two retained copies and at least 5 GiB
free for the next deployment.

Under `DATA_DIR/deployment-backups`, a private, verified SQLite file and manifest
are published together as `pending`. The manifest records UTC capture time, the
previous commit, schema and SHA-256. After successful startup, rotation verifies
checksums, promotes the snapshot to `verified-<timestamp>` and keeps the two
newest successful deployment snapshots. These contain the state **before**
each deployment. A prior pending bundle becomes `protected-<id>` during the
next backup. Modified bundles halt rotation. Old flat files, interrupted staging
directories, protected bundles, manual archives and cutover evidence need
separate review. They are excluded from the two-copy limit.

## Nightly backup

The Proxmox job waits up to 30 minutes for the same CT 105 deployment lock.
While holding it, the app user backs up SQLite to a private temporary directory
and streams the validated copy to USB. A deployment encountering that lock
exits before downtime. On USB, the job restores the gzip archive to a private
temporary file, checks SQLite integrity, foreign keys, users and schema history,
then publishes it and expires generated daily archives older than the retention
window. A failed check blocks publication and pruning. This tests the database
restore path only. Keep rehearsing full application recovery before migrations.

Retain the existing daily 02:05 host timer with its 30-day policy and the
separate Proxmox 02:30 schedule (7 daily, 4 weekly, 3 monthly). Both archives
share a USB drive. Neither provides protection against losing the entire site.

## First rollout

1. Confirm the USB mount and a recent recoverable copy. The original
   deployment script runs from the installed revision and creates one more
   flat snapshot before it updates itself. Manually check space before that
   run. With four original 2 GiB files and 4.5 GiB free, archive at least
   the oldest two first. Use a private directory on the mounted drive, compare
   SHA-256 for each copy, then remove only verified originals. After the first
   release, archive remaining old flat files the same way, including the
   bootstrap snapshot. Keep the newest known-good backup accessible throughout.
2. In CT 105 stage the reviewed helper and sudoers snippet in a root-owned
   directory outside the app checkout. Preserve existing allowlists and make
   private rollback copies. Install as root from that staging directory.

   ```sh
   visudo -cf albumary-reliability.sudoers
   install -o root -g root -m 0755 privileged-service-control.sh /usr/local/sbin/albumary-service-control
   install -o root -g root -m 0440 albumary-reliability.sudoers /etc/sudoers.d/albumary-reliability
   visudo -c
   ```

   The new operations accept only fixed commands. No general sudo access is
   required. After the bootstrap deployment run
   `sudo -n /usr/local/sbin/albumary-service-control preflight` as the app user.
   Subsequent automated releases use the new preflight and recovery logic.
3. On Proxmox preserve the old nightly executable and stage reviewed files
   from `deploy/host` as root. Use the existing nightly service and timer.

   ```sh
   install -m 0755 albumary-sqlite-backup /usr/local/sbin/albumary-sqlite-backup
   install -m 0755 reliability_metrics.py /usr/local/sbin/albumary-reliability
   install -m 0644 albumary-reliability.{service,timer} /etc/systemd/system/
   systemctl daemon-reload
   systemctl enable --now albumary-reliability.timer
   systemctl start albumary-reliability.service
   systemctl start albumary-sqlite-backup.service
   journalctl -u albumary-sqlite-backup.service -n 10
   ```

   Confirm a fresh verified archive, no active deployment, and a recent
   `/var/lib/prometheus/node-exporter/albumary.prom`. Avoid scheduling overlapping
   manual jobs. If reverting, restore the previous executable and keep the new
   helper available while the new deploy script is installed.
4. After Prometheus sees the metrics, run
   `./deploy/observability/update-dashboard.sh nuc 108 reliability` from
   the checkout. Reload Grafana alert provisioning or restart Grafana during
   a planned window. Verify all six rules in **Albumary → Deployment reliability**.
   For rollback remove those rule UIDs with Grafana file provisioning before
   disabling the probe and removing its textfile.

## Independent monitoring

The Proxmox timer runs every minute, separately from the application. It checks
the public API JSON response, available data volume bytes, the latest SQLite
archive, and the latest container archive with a matching successful backup log.
Node exporter publishes these gauges through the existing Prometheus datasource.
A missing mount yields zero timestamps. A failed disk probe yields -1.

| Condition | Alert |
|---|---|
| Public API fails continuously | Critical after 2 minutes |
| Host collector timestamp older than 3 minutes | Critical |
| Free disk below 8 GiB | Warning after 5 minutes |
| Free disk below 5 GiB or unavailable | Critical |
| SQLite archive or container archive older than 36 hours | Separate warnings |

No-data evaluations alert and query errors are visible in Grafana. If the
entire Proxmox host goes down, this local monitoring stack also goes down.
GitHub Actions annotations and Grafana states are available without a new
receiver. External notification delivery is intentionally unconfigured.
