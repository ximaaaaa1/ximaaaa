#!/usr/bin/env bash
set -euo pipefail

PLIST="${HOME}/Library/LaunchAgents/com.ximayser.revivaldetector.plist"

launchctl unload "${PLIST}" 2>/dev/null || true
rm -f "${PLIST}"

echo "Revival Detector launchd service removed."
