#!/usr/bin/env bash
set -euo pipefail

HOST="${DASHBOARD_HOST:-0.0.0.0}"
PORT="${PORT:-8080}"

if [[ -z "${DASHBOARD_TOKEN:-}" ]]; then
  DASHBOARD_TOKEN="$(python - <<'PY'
import secrets
print(secrets.token_urlsafe(24))
PY
)"
  export DASHBOARD_TOKEN
fi

if [[ -n "${RENDER_EXTERNAL_URL:-}" ]]; then
  export DASHBOARD_URL="${RENDER_EXTERNAL_URL%/}/?token=${DASHBOARD_TOKEN}"
elif [[ -z "${DASHBOARD_URL:-}" ]]; then
  export DASHBOARD_URL="http://127.0.0.1:${PORT}/?token=${DASHBOARD_TOKEN}"
fi

mkdir -p logs data data/charts data/exports

python main.py &
BOT_PID=$!

cleanup() {
  kill "$BOT_PID" >/dev/null 2>&1 || true
}
trap cleanup EXIT

python dashboard.py --host "$HOST" --port "$PORT"
