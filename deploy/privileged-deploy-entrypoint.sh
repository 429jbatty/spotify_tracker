#!/bin/bash -p
# Install as root:root 0755 outside the application checkout.
set -euo pipefail
[[ $# == 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || { echo 'Expected a full lowercase commit SHA.' >&2; exit 2; }
target=$1
cd /
# The mutable checkout and deployment script are executed only as the app user.
exec /usr/sbin/runuser -u jacob -- /usr/bin/env -i \
    HOME=/home/jacob USER=jacob LOGNAME=jacob PATH=/usr/local/bin:/usr/bin:/bin \
    /bin/bash /opt/spotify_tracker/deploy/deploy.sh deploy-commit "$target"
