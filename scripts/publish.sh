#!/usr/bin/env bash
# Build and compare AppImage, Flatpak, and wipe script with recorded sizes and SHA-256 digests.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
( cd generator/apps/desktop && uv sync --extra dev )
exec python3 scripts/publish.py
