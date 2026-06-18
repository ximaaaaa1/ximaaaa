#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/ximayser/TelegramBots/RevivalDetector"
PORT="${PORT:-8080}"

cd "$PROJECT_DIR"
source venv/bin/activate
PORT="$(python - "$PORT" <<'PY'
import socket
import sys

start = int(sys.argv[1])
for port in range(start, start + 20):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            continue
        print(port)
        break
else:
    raise SystemExit(f"No free dashboard port found near {start}")
PY
)"

echo "Revival Detector dashboard: http://127.0.0.1:${PORT}"
exec python dashboard.py --host 127.0.0.1 --port "$PORT"
