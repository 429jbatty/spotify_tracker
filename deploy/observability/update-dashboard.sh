#!/bin/sh
# Run from a checkout with SSH access to the Proxmox host as root.
set -eu

if [ "$#" -lt 2 ] || [ "$#" -gt 3 ]; then
    echo "Usage: $0 PROXMOX_SSH_HOST GRAFANA_CT_ID [operations|backlog|alerts|reliability]" >&2
    exit 2
fi
host=$1
grafana_ct_id=$2
case "$host" in ''|-*) echo "Invalid SSH host" >&2; exit 2 ;; esac
case "$grafana_ct_id" in ''|*[!0-9]*) echo "Container ID must be numeric" >&2; exit 2 ;; esac

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
target=/opt/monitoring/grafana/albumary-dashboards
resource=dashboards
case "${3-operations}" in
    operations) uid=albumary-operations ;;
    backlog) uid=albumary-backlog ;;
    alerts|reliability)
        uid=albumary-backlog
        if [ "$3" = reliability ]; then uid=albumary-reliability; fi
        resource=alerting
        target=/opt/monitoring/grafana/provisioning/alerting ;;
    *) echo "Unknown Grafana resource" >&2; exit 2 ;;
esac
file="$script_dir/grafana/$resource/$uid.json"
if [ "$uid" = albumary-reliability ]; then
    file=$(mktemp)
    trap 'rm -f "$file"' EXIT
    python3 "$script_dir/reliability_rules.py" > "$file"
fi
python3 - "$file" "$resource" "$uid" <<'PY'
import json, sys
path, resource, uid = sys.argv[1:]
with open(path) as stream:
    data = json.load(stream)
if resource == "alerting":
    name = "Deployment reliability" if uid == "albumary-reliability" else "Listening backlog"
    valid = (data.get("apiVersion") == 1 and set(data) == {"apiVersion", "groups"}
             and len(data["groups"]) == 1 and data["groups"][0]["name"] == name
             and data["groups"][0]["rules"])
else:
    valid = (data.get("apiVersion") == "dashboard.grafana.app/v2"
             and data.get("kind") == "Dashboard" and data["metadata"]["name"] == uid)
if not valid:
    sys.exit("Unexpected Grafana resource")
PY

# Rename on the same filesystem. Only allow the two fixed provisioning directories.
remote_command="pct exec $grafana_ct_id -- sh -c 'set -eu
    test -d /opt/monitoring/grafana/provisioning
    if [ $resource = alerting ]; then mkdir -p $target; fi
    test -d $target
    tmp=\$(mktemp $target/.$uid.XXXXXX)
    trap \"rm -f \\\"\$tmp\\\"\" EXIT HUP INT TERM
    cat > \"\$tmp\"
    chmod 644 \"\$tmp\"
    mv -f \"\$tmp\" $target/$uid.json'"
ssh "$host" "$remote_command" < "$file"
if [ "$resource" = alerting ]; then
    echo "Rules staged. Reload Grafana alert provisioning or restart Grafana to apply."
else
    echo "Dashboard copied. Grafana checks for updates within 30 seconds."
fi
