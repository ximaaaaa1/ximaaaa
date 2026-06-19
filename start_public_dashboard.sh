#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

PORT="${DASHBOARD_PORT:-8086}"
HOST="${DASHBOARD_HOST:-127.0.0.1}"
ENV_FILE=".env"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

if [[ -z "${DASHBOARD_TOKEN:-}" ]]; then
  DASHBOARD_TOKEN="$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(24))
PY
)"
  printf "\nDASHBOARD_TOKEN=%s\n" "$DASHBOARD_TOKEN" >> "$ENV_FILE"
fi

if ! command -v npm >/dev/null 2>&1; then
  echo "npm is required for localtunnel."
  exit 1
fi

export npm_config_cache="${PROJECT_NPM_CACHE:-$PWD/.npm-cache}"
mkdir -p "$npm_config_cache"

source venv/bin/activate

python dashboard.py --host "$HOST" --port "$PORT" &
DASH_PID=$!

cleanup() {
  kill "$DASH_PID" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "Dashboard local: http://$HOST:$PORT/?token=$DASHBOARD_TOKEN"
echo "Starting public HTTPS tunnel..."

npx --yes --cache "$npm_config_cache" localtunnel --port "$PORT" --local-host "$HOST" 2>&1 | while IFS= read -r line; do
  echo "$line"
  if [[ "$line" == *"your url is:"* ]]; then
    PUBLIC_URL="${line##*your url is: }"
    python3 - <<PY
from pathlib import Path
path = Path("$ENV_FILE")
url = "$PUBLIC_URL".rstrip("/") + "/?token=$DASHBOARD_TOKEN"
lines = path.read_text().splitlines() if path.exists() else []
out = []
seen = False
for item in lines:
    if item.startswith("DASHBOARD_URL="):
        out.append(f"DASHBOARD_URL={url}")
        seen = True
    else:
        out.append(item)
if not seen:
    out.append(f"DASHBOARD_URL={url}")
path.write_text("\\n".join(out) + "\\n")
print(f"Telegram dashboard URL saved: {url}")
PY
  fi
done
