#!/usr/bin/env bash
set -euo pipefail

HOST="${DASHBOARD_HOST:-0.0.0.0}"
PORT="${PORT:-8080}"

mkdir -p logs data data/charts data/exports

python render_web.py --host "$HOST" --port "$PORT"
