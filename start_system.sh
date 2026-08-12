#!/bin/bash
set -euo pipefail

echo "Starting Virtuoso local coordination system..."

# Dependency failures are intentionally fatal and visible.
python3 -m pip install --disable-pip-version-check -r requirements.txt

declare -a child_pids=()
declare -A child_names=()
shutting_down=0
final_status=0

start_child() {
    local name="$1"
    shift
    "$@" &
    local pid=$!
    child_pids+=("$pid")
    child_names["$pid"]="$name"
    echo "Started $name (PID $pid)"
}

forward_shutdown() {
    if (( shutting_down == 1 )); then
        return
    fi
    shutting_down=1
    echo "Stopping Virtuoso children..."
    local pid
    for pid in "${child_pids[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
}

remove_child() {
    local completed_pid="$1"
    local -a remaining=()
    local pid
    for pid in "${child_pids[@]}"; do
        if [[ "$pid" != "$completed_pid" ]]; then
            remaining+=("$pid")
        fi
    done
    child_pids=("${remaining[@]}")
    unset 'child_names[$completed_pid]'
}

trap forward_shutdown SIGINT SIGTERM

start_child supervisor python3 -m virtuoso.supervisor
start_child web python3 server.py

if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${ALLOWED_USER_ID:-}" ]]; then
    start_child telegram python3 telegram_bot.py
else
    echo "Telegram gateway skipped: TELEGRAM_BOT_TOKEN/ALLOWED_USER_ID not configured"
fi

echo "Web gateway configured at http://localhost:8000"

while (( ${#child_pids[@]} > 0 )); do
    exited_pid=""
    set +e
    wait -n -p exited_pid "${child_pids[@]}"
    child_status=$?
    set -e
    if [[ -z "$exited_pid" ]]; then
        continue
    fi
    child_name="${child_names[$exited_pid]:-unknown}"
    echo "$child_name exited with status $child_status (PID $exited_pid)"
    remove_child "$exited_pid"

    if [[ "$child_name" == "supervisor" && "$shutting_down" -eq 0 ]]; then
        echo "Supervisor unavailable; queued tasks remain durable but will not execute"
        if (( child_status == 0 )); then
            final_status=1
        else
            final_status=$child_status
        fi
        forward_shutdown
    elif (( child_status != 0 && shutting_down == 0 )); then
        final_status=$child_status
    fi
done

exit "$final_status"
