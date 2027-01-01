#!/usr/bin/env bash
# The docker-compose.ci.yml stack without Docker, for Claude cloud sessions:
# image builds there cannot reach apt or PyPI through the session's proxy.
# Needs .venv and frontend/dist. /data and /app are the paths the backend
# hardcodes, so run this only in a throwaway container, never on a real machine.
#
#   scripts/cloud-e2e.sh start [scenario]   # default ci-normal-day
#   scripts/cloud-e2e.sh stop
# Overrides, as in docker-compose.ci.yml: BESS_OPTIONS, BESS_SETTINGS,
# BESS_PORT, MOCK_HA_PORT. Logs: /tmp/bess-e2e/{bess,mock-ha}.log
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
run=/tmp/bess-e2e
bess_port="${BESS_PORT:-8080}"
mock_port="${MOCK_HA_PORT:-8123}"

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
    echo "cloud-e2e.sh: only for Claude cloud sessions; use docker-compose.ci.yml here" >&2
    exit 1
fi

stop() {
    for f in "$run"/*.pid; do
        [ -f "$f" ] || continue
        pid=$(cat "$f")
        kill "$pid" 2>/dev/null && timeout 15 tail --pid="$pid" -f /dev/null || true
        rm -f "$f"
    done
}

case "${1:-}" in
    stop) stop; exit 0 ;;
    start) ;;
    *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac

scenario="${2:-ci-normal-day}"
# Endpoints as in ci.yml: /api/system-health answers only once startup is done,
# and never on an unconfigured (wizard) system.
case "$scenario" in
    ci-wizard*) ready=/api/setup/status ;;
    *)          ready=/api/system-health ;;
esac

stop
mkdir -p "$run" /data /app
ln -sfn "$root/frontend/dist" /app/frontend
cp "${BESS_OPTIONS:-$root/e2e/ci-options.json}" /data/options.json
cp "${BESS_SETTINGS:-$root/e2e/ci-bess-settings.json}" /data/bess_settings.json
rm -rf /data/bess_prediction_snapshots.json /data/daily_views

(cd "$root/scripts/mock_ha" && SCENARIO="$scenario" \
    exec "$root/.venv/bin/uvicorn" server:app --port "$mock_port") > "$run/mock-ha.log" 2>&1 &
echo $! > "$run/mock-ha.pid"
timeout 30 bash -c "until curl -sf http://localhost:$mock_port/mock/sensors >/dev/null; do sleep 1; done"

(cd "$root/backend" && HA_URL="http://localhost:$mock_port" HA_TOKEN=mock_token \
    HA_TEST_MODE=false TZ=Europe/Stockholm PYTHONPATH="$root/backend:$root" \
    BESS_HEALTH_BANNER_MIN_FAILURE_AGE_SECONDS=5 \
    exec "$root/.venv/bin/uvicorn" app:app --port "$bess_port") > "$run/bess.log" 2>&1 &
echo $! > "$run/bess.pid"
timeout 180 bash -c "until curl -sf http://localhost:$bess_port$ready >/dev/null; do sleep 2; done"
echo "BESS on http://localhost:$bess_port, mock HA on http://localhost:$mock_port"
