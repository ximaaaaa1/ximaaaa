#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/ximayser/TelegramBots/RevivalDetector"
PLIST_NAME="com.ximayser.revivaldetector.plist"
DEST="${HOME}/Library/LaunchAgents/${PLIST_NAME}"

mkdir -p "${HOME}/Library/LaunchAgents" "${PROJECT_DIR}/logs" "${PROJECT_DIR}/data"
cp "${PROJECT_DIR}/${PLIST_NAME}" "${DEST}"

launchctl unload "${DEST}" 2>/dev/null || true
launchctl load "${DEST}"

echo "Revival Detector launchd service installed."
echo "Logs:"
echo "  ${PROJECT_DIR}/logs/launchd.out.log"
echo "  ${PROJECT_DIR}/logs/launchd.err.log"
