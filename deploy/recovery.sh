# Sourced by deploy-commit before stopping services. All recovery checks run
# against the previously installed checkout, under the deployment lock.

check_release() {
    check_health &&
        curl --fail --silent --show-error --max-time 10 \
            'http://127.0.0.1:8000/api/public/recent-listens?limit=1' >/dev/null
}

deployment_preflight() {
    stage="checking the cutover checkpoint"
    run_with_api_environment -m deploy.listening_cutover routine
    stage="checking backup storage"
    run_with_api_environment -m deploy.deployment_backup preflight
    stage="checking the previous release"
    api_before=$(systemctl show --property=ActiveState --value "$API_SERVICE")
    timer_before=$(systemctl show --property=ActiveState --value "$WORKER_TIMER")
    case "$api_before/$timer_before" in
        active/active|active/inactive) check_release ;;
        inactive/inactive) ;;
        *) echo "Unexpected service state ($api_before/$timer_before). Inspect before deploying." >&2; return 1 ;;
    esac
}

recover_previous_release() {
    # Called as an 'if' condition, so explicitly propagate every failure.
    run_as_repo_owner "test \"\$(git branch --show-current)\" = main && git diff --quiet HEAD -- && test \"\$(git rev-parse HEAD)\" = '$previous_commit'" || return 1
    run_with_api_environment -m deploy.listening_cutover routine || return 1
    run_with_api_environment -m deploy.deployment_backup recovery-check || return 1
    if [[ "$api_before" == active ]]; then
        if $api_stop_attempted; then
            as_root systemctl start "$API_SERVICE" || return 1
        fi
        if ! check_release; then
            if $api_stop_attempted; then
                as_root systemctl stop "$API_SERVICE" || true
            fi
            return 1
        fi
    fi
    if [[ "$timer_before" == active ]]; then
        as_root systemctl start "$WORKER_TIMER" || return 1
    fi
}

backup_before_update() {
    # During an interrupted or failed backup, an unknown error may indicate an
    # unhealthy source. Only a confirmed destination failure permits recovery.
    recovery_allowed=false
    stage="backing up the database"
    local status
    if run_with_api_environment -m deploy.deployment_backup; then
        return 0
    else
        status=$?
        if [[ $status == 75 ]]; then recovery_allowed=true; fi
        return "$status"
    fi
}
