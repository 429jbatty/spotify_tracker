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
