#!/usr/bin/env bash
# Package Disknot as a Flatpak bundle locally and smoke-test it.
# Produces packaging/disknot-<version>-x86_64.flatpak from pyproject.toml.
set -Eeuo pipefail
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/packaging/flatpak.sh" "$@"
