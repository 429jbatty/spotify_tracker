#!/bin/bash -p
# Install as root:root 0755 outside the application checkout.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

[[ $# == 1 ]] || { echo 'Expected one service operation.' >&2; exit 2; }
case "$1" in
    stop-timer) exec /usr/bin/systemctl stop spotify-tracker-worker.timer ;;
    stop-api) exec /usr/bin/systemctl stop spotify-tracker-api.service ;;
    stop-all) exec /usr/bin/systemctl stop spotify-tracker-worker.timer spotify-tracker-api.service spotify-tracker-worker.service ;;
    start-api) exec /usr/bin/systemctl start spotify-tracker-api.service ;;
    start-timer) exec /usr/bin/systemctl start spotify-tracker-worker.timer ;;
    routine) args=(-m deploy.listening_cutover routine) ;;
    preflight|recovery-check|rotate) args=(-m deploy.deployment_backup "$1") ;;
    backup) args=(-m deploy.deployment_backup) ;;
    migrate) args=(-m alembic upgrade head) ;;
    artwork) args=(-m one_time_scripts._cache_artwork --existing-only) ;;
    *) echo 'Unknown service operation.' >&2; exit 2 ;;
esac

# Only fixed commands run under the unprivileged API account. The root helper
# never executes application code itself or accepts a caller-provided command.
exec /usr/bin/systemd-run --pipe --collect --quiet \
    --uid=jacob --working-directory=/opt/spotify_tracker \
    --property=EnvironmentFile=/opt/spotify_tracker/.env -- \
    /opt/spotify_tracker/.venv/bin/python "${args[@]}"
