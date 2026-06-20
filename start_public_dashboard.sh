#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

ENV_FILE=".env"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

PORT="${DASHBOARD_PORT:-8086}"
HOST="${DASHBOARD_HOST:-127.0.0.1}"

if [[ -z "${DASHBOARD_TOKEN:-}" ]]; then
  DASHBOARD_TOKEN="$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(24))
PY
)"
  printf "\nDASHBOARD_TOKEN=%s\n" "$DASHBOARD_TOKEN" >> "$ENV_FILE"
fi

if ! command -v ssh >/dev/null 2>&1; then
  echo "ssh is required for the public dashboard tunnel."
  exit 1
fi

source venv/bin/activate

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  DASH_PID=""
  echo "Using existing dashboard on http://$HOST:$PORT/?token=$DASHBOARD_TOKEN"
else
  python dashboard.py --host "$HOST" --port "$PORT" &
  DASH_PID=$!
  echo "Dashboard local: http://$HOST:$PORT/?token=$DASHBOARD_TOKEN"
fi

cleanup() {
  if [[ -n "${DASH_PID:-}" ]]; then
    kill "$DASH_PID" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "Starting public HTTPS tunnel via localhost.run..."

ssh \
  -o StrictHostKeyChecking=no \
  -o UserKnownHostsFile=/dev/null \
  -o ServerAliveInterval=30 \
  -R "80:$HOST:$PORT" \
  nokey@localhost.run 2>&1 | while IFS= read -r line; do
  echo "$line"
  if [[ "$line" == *"tunneled with tls termination"* ]]; then
    PUBLIC_URL="$(printf '%s\n' "$line" | python3 -c 'import re,sys; text=sys.stdin.read(); m=re.search(r"https://[A-Za-z0-9.-]+", text); print(m.group(0) if m else "")')"
    if [[ -z "$PUBLIC_URL" ]]; then
      continue
    fi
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
