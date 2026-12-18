# Albumary log infrastructure

A standalone Debian LXC runs Loki as a native systemd service. Nginx restricts
its LAN-facing port while the service listens only on loopback behind it. The
central homelab Grafana instance queries Loki through that proxy. Alloy on the
application host reads only the two Albumary systemd journals. This setup is
independent of the API and worker and does not change their units.

Runtime IP addresses, credentials, log files, and state are not stored in Git.
The example proxy allowlist must be adapted to the actual LAN and clients,
including the central Grafana host. IP
allowlists are not authentication or encryption: use a trusted LAN, protect
routing, and do not port-forward these services to the internet. Loki has no
login and must remain restricted to trusted clients, including the central
Grafana host.

## Observability host

Create an unprivileged Debian 12 LXC with systemd, nesting, persistent local
storage, LAN IP, boot enabled, and initial resources of 1.5 GiB RAM and 20 GiB
disk. Follow the local Proxmox inventory and IP allocation policies. Run these
commands as root from a checkout, with `OBSERVABILITY_IP`, `ALBUMARY_IP`, and
`DEVELOPMENT_IP` replaced with actual addresses:

```sh
apt-get update && apt-get install -y curl ca-certificates nginx
install -d -m 755 /etc/apt/keyrings
curl -fsSL https://apt.grafana.com/gpg-full.key -o /etc/apt/keyrings/grafana.asc
chmod 644 /etc/apt/keyrings/grafana.asc
echo 'deb [signed-by=/etc/apt/keyrings/grafana.asc] https://apt.grafana.com stable main' > /etc/apt/sources.list.d/grafana.list
apt-get update && apt-get install -y loki
# The Loki package may start its default public listener during installation.
# Install on an isolated network or firewall port 3100 before this step.
systemctl stop loki nginx
groupadd -f loki && usermod -g loki loki
install -d -o loki -g loki /var/lib/loki
install -d /etc/loki
install -m 644 deploy/observability/loki.yaml /etc/loki/loki.yaml
install -m 644 deploy/observability/systemd/loki.service /etc/systemd/system/loki.service
install -d /etc/systemd/system/nginx.service.d
install -m 644 deploy/observability/systemd/nginx-restart.conf /etc/systemd/system/nginx.service.d/albumary.conf
# Copy nginx.conf.example to /etc/nginx/sites-available/albumary-observability,
# replace its IP placeholders and LAN CIDR, then enable it:
ln -s /etc/nginx/sites-available/albumary-observability /etc/nginx/sites-enabled/
rm -f /etc/nginx/sites-enabled/default
nginx -t
loki -config.file=/etc/loki/loki.yaml -verify-config
systemctl daemon-reload
systemctl enable --now loki nginx
```

The central Grafana datasource uses the nginx Loki endpoint; its configuration
belongs to the homelab monitoring repository, not this application repository.
The 30-day default and 3-day development rule are enforced asynchronously by
Loki's Compactor with 24-hour TSDB index periods. Disk-full protection and
off-host backups are not provided.

## Production collector

Install Alloy from the Grafana APT repository as above (`apt-get install alloy`).
Before enabling it, set the production endpoint in a local systemd drop-in and
install the config (replace the address):

```sh
install -m 644 deploy/observability/alloy-production.alloy /etc/alloy/config.alloy
install -d /etc/systemd/system/alloy.service.d /etc/systemd/journald.conf.d
cat > /etc/systemd/system/alloy.service.d/albumary.conf <<'UNIT'
[Service]
Environment=LOKI_URL=http://OBSERVABILITY_IP:3100/loki/api/v1/push
UNIT
install -m 644 deploy/observability/systemd/journald.conf /etc/systemd/journald.conf.d/albumary-observability.conf
install -d -m 2755 -o root -g systemd-journal /var/log/journal
usermod -aG adm,systemd-journal alloy
alloy validate /etc/alloy/config.alloy
systemctl daemon-reload
systemctl restart systemd-journald
journalctl --flush
systemctl enable --now alloy
```

The package stores Alloy state under `/var/lib/alloy`. The journal limit is
512 MiB with 1 GiB of free-space reservation; tune it for host capacity. The
collector reads at most 72 hours of old journal on startup and delivery after
an outage is best effort, not guaranteed. Protect the collector and Loki from
untrusted clients and don't place secrets in log messages.

## Optional local development

Install a standalone Alloy binary from Grafana's official release page or use
`brew install grafana/grafana/alloy`. The collector is optional and runs only
when explicitly started. Configure the Loki proxy to allow the machine's current
IP; update its allowlist if the address changes.

```sh
export ALBUMARY_LOG_DIR="$HOME/.local/state/albumary-logs"
export LOKI_URL="http://OBSERVABILITY_IP:3100/loki/api/v1/push"
mkdir -p "$ALBUMARY_LOG_DIR" "$HOME/.local/state/albumary-alloy"
touch "$ALBUMARY_LOG_DIR/api.log" "$ALBUMARY_LOG_DIR/worker.log"
alloy run --storage.path="$HOME/.local/state/albumary-alloy" deploy/observability/alloy-development.alloy
```

In another terminal, start `make backend 2>&1 | tee -a "$ALBUMARY_LOG_DIR/api.log"`
or `make track-all 2>&1 | tee -a "$ALBUMARY_LOG_DIR/worker.log"` after exporting
the same `ALBUMARY_LOG_DIR`. Stop Alloy with Ctrl-C. Local log files have no
automatic rotation; delete or rotate them as needed. These files can contain
sensitive application output and should remain outside the repository.

## Grafana dashboard

[Albumary Operations](grafana/dashboards/albumary-operations.json) keeps the
`albumary-operations` UID and opens on **Overview**. **Environment**,
**Workflow**, **Outcome**, **Profile ID**, and the Grafana time picker control the summary views.

- **Overview** shows workflow outcomes, recent runs that need attention, new
  plays saved by source, and observed album-matching decisions. Hover over the
  outcome bars for counts. Use **Show all recent runs** to find successful or
  cancelled attempts. Expand **Matching details and reading guide** for reasons
  matching was deferred.
- **Profile ID** accepts an internal ID, **All**, or blank. It filters Overview
  and Performance to explicitly attributed work. Shared multi-profile matching
  runs have no single profile and are excluded when an ID is selected. Exact-ID
  details remain independent of summary filters.
- **Performance** shows individual finished-run durations and measured totals
  for steps, external services, and database work. Expand **Compare runs by
  source or trigger** to narrow the cohort to work such as scheduled Spotify sync
  or Spotify ZIP import. Source-specific cohorts omit runs without a single
  recorded source. Saved links can also set `var-workflow_source`,
  `var-workflow_kind`, `var-workflow_trigger`, and `var-workflow_transport`.
  Use similar work sizes and outcomes when comparing durations. Step, service, and database measurements can overlap. Expand **External calls,
  waits and lookup reuse** for provider counters, waits, and separate cache populations.
- **Run details** appears when an exact Run ID, import receipt, or profile ID is
  selected. Click a **Run ID** to inspect its terminal result, saved changes,
  steps, timeline, and related runs. A run is one attempt. A retry gets a new
  Run ID and keeps the same import receipt. **No finish observed in this window**
  describes the available logs. Widen the time window to look for more events.
  Use **Raw logs** or **Open raw run logs** for structured event details.
- **Application warnings** opens Explore with a time- and environment-scoped
  query covering HTTP errors, access, artwork and other application warnings.

The charts summarize observed events. New plays are successfully committed
source-event deltas, including batches saved before a later failure. Matching
decisions can repeat across attempts. Current queue size and application
health require separate runtime signals. Production logs are retained for 30
days and development logs for three days. Standalone maintenance command output
requires explicit collection.

### Provisioning

The dashboard uses Grafana's v2 resource format and requires Grafana 13 or
newer. The central file provider prevents UI saves and retains the database
copy if the file disappears. Its datasource UID is `albumary-loki`.

Update the file from a checkout with SSH access to the Proxmox host:

```sh
./deploy/observability/update-dashboard.sh PROXMOX_SSH_HOST GRAFANA_CT_ID
```

For this homelab, use `nuc 108`. The script validates the v2 resource and UID
and replaces the file atomically in CT `108`'s dedicated dashboard directory.
Grafana polls for updates every 30 seconds. The datasource and dashboard
provider must already exist. To roll back, restore an earlier dashboard file
in the checkout and rerun the script.

### Listening backlog

[Albumary Listening Backlog](grafana/dashboards/albumary-backlog.json) opens
from **Listening backlog** on Operations. Use the same environment and time
range to compare the inventory with matching activity. See the
[Phase 1 plan](../../docs/processing-reliability.md) and
[event definitions](../../docs/logging.md#listening-backlog).

1. Check **Last report**. The matcher normally samples every 2
   minutes. Current counts expire after 30 minutes. If they disappear, look
   for `listening_backlog_snapshot_failed` in the worker journal, check the
   timer, the operation logging switch and Alloy delivery. No sample means
   unknown. Only a recorded zero confirms the queue was empty.
2. Check that **Outstanding plays** equals **Ready now** plus future retries.
   The active import and live counts also sum to outstanding. Deferred migrated
   and parked counts are displayed separately. The source
   table uses internal profile and source IDs. A closed or deleted source may
   remain visible until its last sample expires. Loki limits metric series per
   query. Allow seven series per source when sizing the table.
3. Compare **Never checked** for an import with global throughput over several
   passes. Use the time picker end to inspect earlier snapshots. A growing
   retry count with a declining untouched count can indicate budget pressure.
   The oldest age includes time in backoff. **Oldest live retry overdue**
   measures time since the retry became due. A production warning fires if it
   exceeds 24 hours for one hour.
4. Compare **Matching throughput**, **MusicBrainz demand** and **Release
   tracklist cache** over the same rolling hour. All use scheduled worker
   matching across active profiles. Demand counts observed HTTP attempts,
   including failures. Cache hits count release tracklist requests avoided,
   and misses count releases that required a fetch. **Resolved plays per 100
   MusicBrainz attempts** divides committed resolved plays by observed attempts
   across all MusicBrainz endpoints used by matching. The ratio is blank when
   no attempts were observed. Read the absolute throughput alongside the ratio
   to distinguish fewer requests from more resolved plays.
5. The drain estimate divides current outstanding plays by the observed net
   decrease per second between samples about six hours apart. It is suppressed
   during growth, flat periods and missing history. It cannot predict when
   a specific import will finish.

#### Provisioning and verification

Deploy the application first, then confirm a worker report in Explore with
`{app="albumary",environment="production",service="worker"} | json | event="listening_backlog_snapshot"`.
Check the query duration in `snapshot_duration_ms`. Update the dashboard files
and stage the [alert rules](grafana/alerting/albumary-backlog.json) separately.

```sh
./deploy/observability/update-dashboard.sh nuc 108 backlog
./deploy/observability/update-dashboard.sh nuc 108 operations
./deploy/observability/update-dashboard.sh nuc 108 alerts
```

The last command only stages the file in the central Grafana provisioning
mount. Apply it through the authorized Grafana admin alerting provisioning
reload or a planned Grafana restart. See [Grafana file provisioning](https://grafana.com/docs/grafana/latest/alerting/set-up/provision-alerting-resources/file-provisioning/).
Verify the **Albumary** folder, **Listening backlog** evaluation group, latest
evaluation and notification routing. The rules inherit the existing policy.
They do not create a receiver. Check the dashboard figures against the same
worker snapshot, then verify the origin and activity trends after another run.

| Production alert | Condition at five-minute evaluations |
|---|---|
| No backlog snapshot | No successful matcher snapshot in 45 minutes. |
| No scheduled poll | No polling batch completed in 45 minutes. |
| Large ready backlog | Over 10,000 due plays for an hour. The matcher selects up to 100 per pass, with one minute between completed passes. |
| No matching progress | Ready work with no recorded resolutions in the trailing hour, sustained for 15 minutes. Inspect provider failures and retry reasons. |
| Live retry overdue | The oldest live retry is more than 24 hours overdue for a sustained hour. |
| Import awaiting first processing | A non-migrated import has positive, unchanged untouched counts across the trailing 35 minutes, sustained for an hour. Other sources can still be making progress. |

The thresholds are initial operating choices. Deferred migration history is
excluded from the volume rule. A Loki query failure produces a Grafana error
state. For rollback, restore earlier files and reload. On first installation,
remove the six provisioned rules using Grafana's `deleteRules` provisioning
with their UIDs and orgId 1, then reload before removing the worker telemetry.
Removing the provisioning file alone does not delete the rules.

### Development example

Start the optional development collector, then run:

```sh
python -m scripts.observability_demo 2>> "$ALBUMARY_LOG_DIR/worker.log"
```

The command prints the example run ID and individual operation IDs. It uses
mocked providers and an in-memory SQLite database. Select **development** in
Grafana and add `var-validation_run=PRINTED_RUN_ID` to isolate the example run.
The scenarios cover collection, partial failure and recovery, matching,
metadata refresh, and a demo-only housekeeping job. Timings are illustrative.
Operator command output requires the same explicit development file forwarding
or a separately configured journal collector.

## Verify and update

- `systemctl is-enabled loki nginx` and `systemctl is-active loki nginx` on the observability host; check `alloy` on the app host.
- `curl http://127.0.0.1:3101/ready` on the observability host; Loki may take a short time to become ready.
- Log into the central Grafana, choose Explore and `Albumary Loki`, and query `{app="albumary",environment="production",service="api"}` or `service="worker"`. Replace the environment with `development` for local output.
- Confirm unauthorized clients receive HTTP 403 from port 3100 and the central Grafana requires login. Check `ss -ltn` to ensure Loki binds only to loopback.
- Restart Alloy and Loki individually, check the app API and timer remain healthy, and verify fresh messages arrive. Reboot the observability guest during an appropriate window to verify autostart and persistence. Journal retention and finite retry buffers limit outage recovery.
- Inspect `journalctl -u alloy`, `journalctl -u loki`, `df -h`, and memory use. Review Loki Compactor logs and metrics; retention deletion is delayed and does not immediately reclaim disk.
- Update packages manually with APT, review release notes and config changes, validate the configs, and restart affected services. Reapply repository-managed config and local allowlist changes when updating. Back up or export Grafana settings separately if they become valuable; log history is not backed up by this setup.

See [product analytics](../../docs/product-analytics.md) for the separate SQLite reporting dashboard and local example.
