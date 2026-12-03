#!/usr/bin/env bash
set -euo pipefail

if [[ $# -eq 0 ]]; then
    now=$(TZ=Asia/Shanghai date '+%u %H%M')
    read -r weekday hhmm <<< "$now"
    if (( weekday <= 5 && 10#$hhmm >= 900 && 10#$hhmm <= 1520 )); then
        echo "Refusing to compact during weekday trading hours (09:00–15:20 China time); use --force to override." >&2
        exit 1
    fi
elif [[ $# -ne 1 || $1 != --force ]]; then
    echo "Usage: $0 [--force]" >&2
    exit 2
fi

restore_services() {
    local status=$?
    local recovery=0
    trap '' INT TERM
    systemctl start astock-live.service || recovery=1
    systemctl start astock-live-loop.service || recovery=1
    curl -fsS --retry 10 --retry-connrefused --retry-delay 1 --max-time 3 \
        -o /dev/null http://127.0.0.1:18765/v2/health || recovery=1
    if (( status != 0 )); then
        exit "$status"
    fi
    exit "$recovery"
}
trap restore_services EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

systemctl stop astock-live-loop.service
systemctl stop astock-live.service
# systemd runs this wrapper as root; SQLite must use the service user's ownership.
runuser -u astock -- /opt/astock-live/bin/astock-v2 live-compact --db /var/lib/astock-live/intraday.sqlite3
