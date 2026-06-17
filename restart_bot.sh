#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/ximayser/TelegramBots/RevivalDetector"

echo "Stopping old Revival Detector processes..."
pkill -f "${PROJECT_DIR}/main.py" 2>/dev/null || true
pkill -f "python main.py" 2>/dev/null || true
sleep 2

cd "$PROJECT_DIR"
mkdir -p logs data
source venv/bin/activate

echo "Starting current Revival Detector..."
echo "Logs: ${PROJECT_DIR}/logs/revival_detector.log"
exec python main.py
