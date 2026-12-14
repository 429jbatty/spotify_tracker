# Albumary product analytics

Run `make product-demo` from the repository root on an Apple Silicon Mac.
Open [the local dashboard](http://127.0.0.1:3317/d/albumary-product/albumary-product-analytics).
The first run downloads checksum-pinned Grafana and SQLite plugin archives.
The loopback-only viewer and synthetic journeys live under `.cache/product/`.
Stop with Ctrl+C. Restart to refresh the example or load dashboard changes.
The demo never opens the app database. Do not use this anonymous server for live data.

## Collecting events

Migration 0007 adds `product_events` and an optional visitor ID on Google OAuth
state. A random first-party UUID in browser storage links landing views to
organic account creation. Clearing storage or changing browsers splits identity.
The first landing determines attribution, preferring UTM source over external
referrer hostname and falling back to **Direct / Unknown**. These labels are untrusted.
Landing counts can include bots and exclude blocked telemetry. No fingerprinting,
full URLs, OAuth tokens, emails, or track metadata are needed.

Only landing views and authenticated owner section visits come from browsers.
The app records account and profile creation, import start and terminal outcome,
manual and automatic listen creation, verified ListenBrainz connections and
the first accepted Spotify play through ListenBrainz. These writes share their
business transaction. The optional event insert tolerates statement failures
while the business transaction remains intact. Product
events persist until explicitly removed. Treat the database as private and
include this collection in the site's privacy disclosure before rollout.

## Publishing a report

On the app host, use Python 3 with SQLite JSON support. Substitute the actual
database path, a separate output path and the operator's numeric account ID
(from `users.owner_account_id` for their profile, distinct from the profile ID).

```sh
python3 scripts/product/export.py "$APP_DB" "$REPORT_DIR/product.sqlite" --exclude-account "$OWNER_ACCOUNT_ID"
```

Choose `--include-all` instead to include the operator. Exclusion also removes
visits from browsers linked to that signup. Unlinked anonymous visits cannot
be assigned to an account. The source opens read-only. The export runs
[report.sql](../scripts/product/report.sql) and atomically replaces the snapshot.
It contains timestamps, report-local browser numbers, attribution labels,
cohort outcomes and counts. It omits application IDs and raw property JSON.

1. Install `frser-sqlite-datasource` on the private Grafana host. Configure
   a SQLite datasource with UID `albumary-product`, the local report path,
   `pathOptions: mode=ro` and `attachLimit: 0`. Grant Grafana read access only.
2. Schedule the export and transfer every 15 minutes using the deployment
   host's scheduler. Transfer only the report over SSH to a temporary path on
   the Grafana filesystem and rename after success. Keep the last good report
   if a run fails. Restrict dashboard and datasource access to trusted viewers.
3. Import [the dashboard](../deploy/observability/grafana/dashboards/albumary-product.json)
   or provision it alongside the operations dashboard. Verify the UTC update
   timestamp advances and the example label is absent. The Loki pipeline is unchanged.

## Reading the dashboard

Choose **Last 7 days** for a rolling weekly report. Visitors and new accounts
count events in the range. Rates use cohorts whose observation windows **end**
in the range, capped by snapshot time. This avoids treating incomplete periods
as failures. A dash means no eligible users. All durations are elapsed UTC time.

- Conversion counts first-time browsers creating an account within seven days.
  Repeat visitors and signups without attribution explain differences from
  dividing the two headline totals.
- The first-touch breakdown attributes an account to its browser’s first source
  only if signup occurred within seven days of that landing. Missing referrer
  and UTM labels appear as **Direct / Unknown**. Accounts without a matching
  landing still count in overall metrics. A shared browser converts once,
  while each attributed account can activate and return independently.
  Each column uses its own window ending in the selected period, so the
  activation and day-30 rates can describe earlier signups in the same channel.
- Activation requires an album listen added within 24 hours of signup, even
  if its listening date was years earlier. A successful import alone is insufficient.
  Import results count credited listens as of export, including later resolution.
  A mixed-source listen can be credited to multiple receipts.
- Connected and receiving plays use the first seven days after signup.
  The comparison groups activated users by connection in that period. Differences
  are descriptive and do not establish causation.
- Feature adoption counts at least one owner visit per section within seven days
  after activation. Discovery can be the default destination.
- Retention requires an owner section visit in elapsed days [6,9) or [28,33)
  after activation. Background polls never qualify. Weekly rows group by Monday
  of signup for 24-hour windows closing in range. Only mature returns contribute
  within each row. Select 90 days to see mature day-30 weekly cohorts.

History starts at rollout. Existing accounts still produce events, but signup
cohorts exclude prebound and pre-instrumentation accounts. No historical
activation or retention is inferred from listening dates.
