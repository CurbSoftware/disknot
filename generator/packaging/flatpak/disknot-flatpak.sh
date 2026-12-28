#!/usr/bin/env bash
set -euo pipefail
export QTWEBENGINE_DISABLE_SANDBOX=1
export QTWEBENGINE_CHROMIUM_FLAGS="${QTWEBENGINE_CHROMIUM_FLAGS:+$QTWEBENGINE_CHROMIUM_FLAGS }--no-sandbox --disable-dev-shm-usage"
exec /app/lib/disknot/chafftafarian "$@"
