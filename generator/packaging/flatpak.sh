#!/usr/bin/env bash
# Build the Disknot Flatpak bundle (com.curbsoftware.Disknot).
#
# Produces disknot-<version>-x86_64.flatpak in $DISKNOT_OUTPUT_DIR (default:
# generator/packaging/). Set DISKNOT_REUSE_DIST=1 to reuse an existing
# PyInstaller dist/chafftafarian bundle (for example right after package.sh).
set -Eeuo pipefail

PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FLATPAK_SRC="$PKG_DIR/flatpak"
OUTPUT_DIR="${DISKNOT_OUTPUT_DIR:-$PKG_DIR}"
REPO="$(cd "$PKG_DIR/.." && pwd)"
DESKTOP_APP="$REPO/apps/desktop"
VENV_PY="$DESKTOP_APP/.venv/bin/python"
APP_NAME="chafftafarian"
APP_ID="com.curbsoftware.Disknot"
APP_VERSION="$(sed -n 's/^version = "\([^"]*\)"/\1/p' "$DESKTOP_APP/pyproject.toml" | head -n1)"
FLATPAK_FILE="disknot-${APP_VERSION}-x86_64.flatpak"
DIST="$DESKTOP_APP/dist/$APP_NAME"
SHARE="share/$APP_NAME"

log() { printf '\n==> %s\n' "$*"; }
die() { printf 'FATAL: %s\n' "$*" >&2; exit 1; }

[[ -n "$APP_VERSION" ]] || die "no version in $DESKTOP_APP/pyproject.toml"
command -v flatpak >/dev/null || die "flatpak is not installed"
command -v flatpak-builder >/dev/null || die "flatpak-builder is not installed"

render_icon() {
  local svg="$DESKTOP_APP/frontend/assets/icon.svg" out="$PKG_DIR/icon-512.png"
  [[ -f "$svg" ]] || die "icon source missing: $svg"
  if [[ -s "$out" && ! "$svg" -nt "$out" ]]; then return 0; fi
  [[ -x "$VENV_PY" ]] || die "no venv python at $VENV_PY: run: cd apps/desktop && uv sync --extra dev"
  log "rendering $out from icon.svg"
  QT_QPA_PLATFORM=offscreen "$VENV_PY" - "$svg" "$out" <<'PY'
import sys
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

svg, out = sys.argv[1], sys.argv[2]
renderer = QSvgRenderer(svg)
image = QImage(512, 512, QImage.Format_ARGB32)
image.fill(Qt.transparent)
painter = QPainter(image)
renderer.render(painter)
painter.end()
if not image.save(out, "PNG"):
    sys.exit("could not write " + out)
PY
}

build_bundle() {
  if [[ "${DISKNOT_REUSE_DIST:-0}" == "1" && -x "$DIST/$APP_NAME" && -f "$DIST/$SHARE/frontend/index.html" ]]; then
    log "reusing PyInstaller bundle at $DIST"
    return 0
  fi
  [[ -x "$VENV_PY" ]] || die "no venv python at $VENV_PY: run: cd apps/desktop && uv sync --extra dev"
  log "pyinstaller build (this takes a few minutes)"
  (
    cd "$DESKTOP_APP"
    .venv/bin/pyinstaller --noconfirm --windowed --onedir \
      --name "$APP_NAME" \
      --paths src \
      --collect-data chaff_generator \
      --add-data "frontend:$SHARE/frontend" \
      "$PKG_DIR/entry.py"
  )
  local helper
  helper="$(find "$DIST" -type f -name QtWebEngineProcess -print -quit)"
  [[ -n "$helper" ]] || die "QtWebEngineProcess not found under $DIST"
  chmod +x "$helper"
  if [[ -d "$DIST/_internal/$SHARE" && ! -d "$DIST/$SHARE" ]]; then
    mkdir -p "$DIST/share"
    mv "$DIST/_internal/$SHARE" "$DIST/$SHARE"
  fi
  [[ -f "$DIST/$SHARE/frontend/index.html" ]] || die "frontend missing in bundle"
}

main() {
  mkdir -p "$OUTPUT_DIR"
  render_icon
  build_bundle

  WORK="$(mktemp -d "$OUTPUT_DIR/.disknot-flatpak-XXXXXXXX")"
  trap 'rm -rf -- "$WORK"' EXIT

  local stage="$WORK/stage"
  mkdir -p "$stage/bundle"
  cp -a "$DIST/." "$stage/bundle/"
  cp "$FLATPAK_SRC/com.curbsoftware.Disknot.yml" "$WORK/"
  cp "$FLATPAK_SRC/com.curbsoftware.Disknot.desktop" "$WORK/"
  cp "$FLATPAK_SRC/com.curbsoftware.Disknot.metainfo.xml" "$WORK/"
  cp "$FLATPAK_SRC/disknot-flatpak.sh" "$WORK/"
  cp "$PKG_DIR/icon-512.png" "$WORK/icon-512.png"
  cp "$DESKTOP_APP/frontend/assets/icon.svg" "$WORK/icon.svg"

  if command -v desktop-file-validate >/dev/null; then
    log "validating desktop entry"
    desktop-file-validate "$WORK/com.curbsoftware.Disknot.desktop"
  fi
  if command -v appstreamcli >/dev/null; then
    log "validating AppStream metainfo"
    appstreamcli validate --no-net "$WORK/com.curbsoftware.Disknot.metainfo.xml"
  fi

  log "running flatpak-builder"
  flatpak-builder --force-clean --user --state-dir="$WORK/state" --repo="$WORK/repo" \
    "$WORK/build-dir" "$WORK/com.curbsoftware.Disknot.yml"

  log "exporting single-file bundle $FLATPAK_FILE"
  flatpak build-bundle "$WORK/repo" "$WORK/$FLATPAK_FILE" "$APP_ID"
  [[ -f "$WORK/$FLATPAK_FILE" && -s "$WORK/$FLATPAK_FILE" && ! -L "$WORK/$FLATPAK_FILE" ]] \
    || die "flatpak build-bundle did not produce $FLATPAK_FILE"

  log "installing and smoke-testing $APP_ID"
  flatpak install --user -y --reinstall "$WORK/$FLATPAK_FILE"
  flatpak run "$APP_ID" --selftest-wipe-plan || die "Flatpak selftest failed"
  flatpak run "$APP_ID" --list-views >/dev/null || die "Flatpak --list-views failed"

  local smoke_dir="$PKG_DIR/smoke-flatpak"
  rm -rf "$smoke_dir"; mkdir -p "$smoke_dir"
  flatpak run "$APP_ID" --screenshot drives --out "$smoke_dir" \
    || die "Flatpak screenshot smoke failed"
  [[ -s "$smoke_dir/drives.png" ]] || die "Flatpak smoke PNG missing/empty"
  printf 'SMOKE: OK  %s  (%s bytes)\n' "$smoke_dir/drives.png" "$(stat -c%s "$smoke_dir/drives.png")"

  mv -T -- "$WORK/$FLATPAK_FILE" "$OUTPUT_DIR/$FLATPAK_FILE"
  log "Flatpak: $OUTPUT_DIR/$FLATPAK_FILE  ($(du -h "$OUTPUT_DIR/$FLATPAK_FILE" | cut -f1))"
}

main
