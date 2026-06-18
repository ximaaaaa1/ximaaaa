#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/ximayser/TelegramBots/RevivalDetector"

cd "$PROJECT_DIR"
source venv/bin/activate
exec python dashboard.py --host 127.0.0.1 --port 8080
