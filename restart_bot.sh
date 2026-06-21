#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/ximayser/TelegramBots/RevivalDetector"

echo "Stopping old Revival Detector processes..."
cd "$PROJECT_DIR"

if [[ -f data/bot.lock ]]; then
  LOCK_PID="$(tr -cd '0-9' < data/bot.lock || true)"
  if [[ -n "$LOCK_PID" ]]; then
    echo "Stopping locked bot process: ${LOCK_PID}"
    kill "$LOCK_PID" 2>/dev/null || true
    sleep 2
    if kill -0 "$LOCK_PID" 2>/dev/null; then
      echo "Force stopping locked bot process: ${LOCK_PID}"
      kill -9 "$LOCK_PID" 2>/dev/null || true
      sleep 1
    fi
  fi
fi

pkill -f "${PROJECT_DIR}/main.py" 2>/dev/null || true
pkill -f "python main.py" 2>/dev/null || true
sleep 2
rm -f data/bot.lock

mkdir -p logs data
source venv/bin/activate

echo "Starting current Revival Detector..."
echo "Logs: ${PROJECT_DIR}/logs/revival_detector.log"
exec python main.py
