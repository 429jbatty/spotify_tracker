#!/usr/bin/env bash

set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
API_SERVICE="spotify-tracker-api.service"
WORKER_SERVICE="spotify-tracker-worker.service"
WORKER_TIMER="spotify-tracker-worker.timer"
MATCHER_SERVICE="spotify-tracker-matcher.service"
MATCHER_TIMER="spotify-tracker-matcher.timer"
WORKER_DRAIN_SECONDS=300
stage="stopping services"
starting_services=false
recovery_allowed=false
api_stop_attempted=false
HEALTH_URL="http://127.0.0.1:8000/api/health"

cd "$REPO_DIR"

run_as_repo_owner() {
    local cmd="$1"
    if [[ $EUID -eq 0 ]]; then
        local owner
        owner="$(stat -c '%U' "$REPO_DIR")"
        runuser -u "$owner" -- bash -lc 'cd "$1" && eval "$2"' _ "$REPO_DIR" "$cmd"
    else
        bash -lc 'cd "$1" && eval "$2"' _ "$REPO_DIR" "$cmd"
    fi
}

as_root() {
    local operation
    if [[ "${deployment_mode:-}" == deploy-commit ]]; then
        case "$*" in
            'systemctl stop spotify-tracker-worker.timer') operation=stop-timer ;;
            'systemctl stop spotify-tracker-api.service') operation=stop-api ;;
            'systemctl stop spotify-tracker-worker.timer spotify-tracker-api.service spotify-tracker-worker.service') operation=stop-all ;;
            'systemctl start spotify-tracker-api.service') operation=start-api ;;
            'systemctl start spotify-tracker-worker.timer') operation=start-timer ;;
            *) echo 'Unsupported privileged operation.' >&2; return 2 ;;
        esac
        sudo -n /usr/local/sbin/albumary-service-control "$operation"
        return
    fi
    if [[ $EUID -eq 0 ]]; then
        "$@"
    else
        sudo -n "$@"
    fi
}

run_with_api_environment() {
    local operation
    if [[ "${deployment_mode:-}" == deploy-commit ]]; then
        case "$*" in
            '-m deploy.listening_cutover routine') operation=routine ;;
            '-m deploy.deployment_backup') operation=backup ;;
            '-m deploy.deployment_backup preflight') operation=preflight ;;
            '-m deploy.deployment_backup recovery-check') operation=recovery-check ;;
            '-m deploy.deployment_backup rotate') operation=rotate ;;
            '-m alembic upgrade head') operation=migrate ;;
            '-m one_time_scripts._cache_artwork --existing-only') operation=artwork ;;
            *) echo 'Unsupported application operation.' >&2; return 2 ;;
        esac
        sudo -n /usr/local/sbin/albumary-service-control "$operation"
        return
    fi
    local service_user
    if ! service_user="$(systemctl show --property=User --value "$API_SERVICE")"; then
        return 1
    fi
    if [[ -z "$service_user" ]]; then
        echo "The API service is missing its configured user." >&2
        return 1
    fi
    as_root systemd-run --pipe --collect --quiet \
        --uid="$service_user" --working-directory="$REPO_DIR" \
        --property="EnvironmentFile=$REPO_DIR/.env" -- "$REPO_DIR/.venv/bin/python" "$@"
}

check_matcher_timer_stopped() {
    local load state jobs
    load="$(systemctl show --property=LoadState --value "$MATCHER_TIMER")" || {
        [[ "$load" == not-found ]] || return 1
    }
    jobs="$(systemctl list-jobs --no-pager --no-legend "$MATCHER_TIMER")" || return 1
    [[ -z "$jobs" ]] || return 1
    [[ "$load" == not-found ]] && return 0
    [[ "$load" == loaded ]] || return 1
    state="$(systemctl show --property=ActiveState --value "$MATCHER_TIMER")" || return 1
    [[ "$state" == inactive || "$state" == failed ]]
}

wait_for_worker() {
    local deadline=$((SECONDS + WORKER_DRAIN_SECONDS))
    local service state jobs load busy
    while true; do
        busy=false
        for service in "$WORKER_SERVICE" "$MATCHER_SERVICE"; do
            load="$(systemctl show --property=LoadState --value "$service")" || {
                [[ "$service" == "$MATCHER_SERVICE" && "$load" == not-found ]] || {
                    recovery_allowed=false
                    return 1
                }
            }
            if ! jobs="$(systemctl list-jobs --no-pager --no-legend "$service")"; then
                recovery_allowed=false
                return 1
            fi
            # Existing installations need not have the matcher unit yet. A queued
            # job is still drained even when the unit is not currently loaded.
            if [[ "$load" == not-found && "$service" == "$MATCHER_SERVICE" ]]; then
                [[ -z "$jobs" ]] || busy=true
                continue
            fi
            if [[ "$load" != loaded ]] ||
                ! state="$(systemctl show --property=ActiveState --value "$service")"; then
                echo "Cannot inspect $service (load state: $load)." >&2
                recovery_allowed=false
                return 1
            fi
            if [[ -n "$jobs" || ( "$state" != inactive && "$state" != failed ) ]]; then
                busy=true
            fi
        done
        if ! $busy; then return 0; fi
        if (( SECONDS >= deadline )); then
            echo "The workers did not finish within $WORKER_DRAIN_SECONDS seconds." >&2
            return 1
        fi
        sleep 1
    done
}

deploy_failed() {
    local result="$1"
    trap - ERR HUP INT TERM
    echo "Deployment failed while $stage." >&2
    if $recovery_allowed; then
        if recover_previous_release; then
            echo "ALBUMARY_DEPLOY_RECOVERED" >&2
            exit "$result"
        fi
        echo "ALBUMARY_DEPLOY_RECOVERY_FAILED" >&2
    elif $starting_services; then
        as_root systemctl stop "$WORKER_TIMER" "$API_SERVICE" "$WORKER_SERVICE" || true
        wait_for_worker || true
    fi
    systemctl --no-pager status "$API_SERVICE" "$WORKER_TIMER" "$WORKER_SERVICE" >&2 || true
    echo "See docs/deployment.md for recovery. Inspect service state before retrying." >&2
    exit "$result"
}

check_health() {
    local attempts=0
    until curl --fail --silent --show-error --max-time 3 "$HEALTH_URL" >/dev/null; do
        attempts=$((attempts + 1))
        if [[ $attempts -ge 15 ]]; then
            return 1
        fi
        sleep 1
    done
}

# Parse the deployment steps before git pull can replace this script.
main() {
    local mode="${1:-deploy}"
    deployment_mode="$mode"
    local target="${2:-}"
    case "$mode" in deploy|prepare|verify|resume|deploy-commit) ;; *) echo "Usage: $0 [deploy|prepare|verify|resume|deploy-commit SHA]" >&2; exit 2 ;; esac
    if [[ "$mode" == deploy-commit ]]; then
        [[ $# == 2 && "$target" =~ ^[0-9a-f]{40}$ ]] || { echo "Expected a full lowercase commit SHA." >&2; exit 2; }
        [[ $EUID -ne 0 ]] || { echo 'Automated deployment must run as the application user.' >&2; exit 1; }
        # Serialize deployments and reject non-main, dirty, or backwards checkouts
        # before stopping any services. The SHA is validated before interpolation.
        exec 9>"$REPO_DIR/.deployment.lock"
        flock -n 9 || { echo "Another deployment or backup is running." >&2; exit 1; }
        run_as_repo_owner "test \"\$(git branch --show-current)\" = main && git diff --quiet HEAD -- && git fetch origin main && git merge-base --is-ancestor '$target' origin/main && git merge-base --is-ancestor HEAD '$target'"
        previous_commit=$(run_as_repo_owner 'git rev-parse HEAD')
        [[ "$previous_commit" =~ ^[0-9a-f]{40}$ ]] || exit 1
        echo "==> Previously deployed commit: $previous_commit"
        echo "==> Deploying commit $target"
    elif [[ $# -gt 1 ]]; then
        echo "Unexpected arguments." >&2
        exit 2
    fi
    trap 'deploy_failed "$?"' ERR
    if [[ "$mode" == deploy-commit ]]; then
        source "$REPO_DIR/deploy/recovery.sh"
        deployment_preflight
        trap 'deploy_failed 129' HUP
        trap 'deploy_failed 130' INT
        trap 'deploy_failed 143' TERM
        recovery_allowed=true
    fi
    stage="stopping the worker timer"
    as_root systemctl stop "$WORKER_TIMER"
    stage="checking the matcher timer is stopped"
    if ! check_matcher_timer_stopped; then
        recovery_allowed=false
        echo "Matcher timer did not stop; inspect its systemd configuration." >&2
        return 1
    fi
    if [[ "$mode" != deploy-commit ]]; then
        stage="stopping the API"
        as_root systemctl stop "$API_SERVICE"
    fi

    stage="waiting for the worker"
    echo "==> Waiting for any active worker to finish"
    wait_for_worker
    if [[ "$mode" == deploy-commit ]]; then
        # Serve requests during worker drain. Stop writers before the final
        # checkpoint check and backup.
        stage="stopping the API"
        api_stop_attempted=true
        as_root systemctl stop "$API_SERVICE"
        recovery_allowed=false
    fi

    if [[ "$mode" == verify || "$mode" == resume ]]; then
        stage="checking the cutover checkpoint"
        if [[ "$mode" == verify ]]; then
            run_with_api_environment -m deploy.listening_cutover verify
            return
        fi
        run_with_api_environment -m deploy.listening_cutover check-resume
        starting_services=true
        stage="starting the API"
        as_root systemctl start "$API_SERVICE"
        stage="checking API health"
        check_health
        stage="starting the worker timer"
        as_root systemctl start "$WORKER_TIMER"
        stage="recording successful resume"
        run_with_api_environment -m deploy.listening_cutover resumed
        echo "Cutover resumed."
        return
    fi

    if [[ "$mode" == deploy || "$mode" == deploy-commit ]]; then
        stage="checking the cutover checkpoint"
        run_with_api_environment -m deploy.listening_cutover routine
    fi

    if [[ "$mode" == deploy-commit ]]; then
        backup_before_update
    fi

    stage="updating the repository"
    echo "==> Updating repository"
    if [[ "$mode" == deploy-commit ]]; then
        run_as_repo_owner "git merge --ff-only '$target' && test \"\$(git rev-parse HEAD)\" = '$target'"
    else
        run_as_repo_owner "git pull --ff-only"
    fi

    stage="installing backend dependencies"
    echo "==> Installing backend dependencies"
    run_as_repo_owner "./.venv/bin/python -m pip install -r requirements.txt"

    stage="installing frontend dependencies"
    echo "==> Installing frontend dependencies"
    run_as_repo_owner "cd frontend && npm ci"

    stage="building the frontend"
    echo "==> Building frontend"
    # Operators may use umask 077 for private backups. Only public build output
    # needs broader access; also repair dist directories left by an earlier build.
    run_as_repo_owner 'cd frontend &&
        umask 022 && npm run build &&
        find dist -type d -exec chmod 0755 {} + &&
        find dist -type f -exec chmod 0644 {} +'

    if [[ "$mode" == prepare ]]; then
        stage="capturing the cutover baseline"
        run_with_api_environment -m deploy.listening_cutover prepare
        stage="upgrading the target to 0004"
        run_with_api_environment -m alembic upgrade 0004
        stage="capturing the 0004 reconciliation baseline"
        run_with_api_environment -m deploy.listening_cutover capture-baseline
    else
        # Recheck after pulling: a new migration must never cross the 0005 gate.
        run_with_api_environment -m deploy.listening_cutover routine
    fi

    stage="applying database migrations"
    echo "==> Applying database migrations"
    run_with_api_environment -m alembic upgrade head

    if [[ "$mode" == prepare ]]; then
        echo "Migration finished. Services remain stopped; run verify, then resume."
        return
    fi

    stage="optimizing existing artwork"
    echo "==> Optimizing existing album artwork"
    run_with_api_environment -m one_time_scripts._cache_artwork --existing-only

    starting_services=true
    stage="starting the API"
    echo "==> Starting API"
    as_root systemctl start "$API_SERVICE"

    stage="checking API health"
    echo "==> Verifying health"
    if [[ "$mode" == deploy-commit ]]; then
        check_release
    else
        check_health
    fi

    stage="starting the worker timer"
    echo "==> Starting worker timer"
    as_root systemctl start "$WORKER_TIMER"

    if [[ "$mode" == deploy-commit ]]; then
        # Cleanup failure must not stop the healthy, newly deployed release.
        starting_services=false
        stage="rotating deployment backups"
        run_with_api_environment -m deploy.deployment_backup rotate
    fi
    echo "Deployment complete."
}

main "$@"
