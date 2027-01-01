#!/usr/bin/env bash
# BetterConnect 2.2 (CPM-CAST 2.2 | Nuclide Research |||) one-command Linux desktop & CLI installer
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${BETTERCONNECT_BIN_DIR:-$HOME/bin}"
if [[ ! -d "$BIN_DIR" ]]; then
  BIN_DIR="$HOME/.local/bin"
fi
APP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"

echo "[BetterConnect 2.2 / CPM-CAST 2.2] Building C99 Z80 CP/M 2.2 kernel and 14 Drive A: .COM binaries..."
make -C "$REPO_DIR" all

mkdir -p "$BIN_DIR" "$APP_DIR" "$ICON_DIR"
chmod +x "$REPO_DIR/bin/cpm-cast"
ln -sf "$REPO_DIR/bin/cpm-cast" "$REPO_DIR/bin/betterconnect"
ln -sf "$REPO_DIR/bin/betterconnect" "$BIN_DIR/betterconnect"
ln -sf "$REPO_DIR/bin/cpm-cast" "$BIN_DIR/cpm-cast"

install -m 0644 "$REPO_DIR/assets/com.nuclide.betterconnect.svg" "$ICON_DIR/com.nuclide.betterconnect.svg"
sed "s|@BIN_DIR@|$BIN_DIR|g" "$REPO_DIR/assets/com.nuclide.betterconnect.desktop.in" > "$APP_DIR/com.nuclide.betterconnect.desktop"
chmod 0644 "$APP_DIR/com.nuclide.betterconnect.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APP_DIR" 2>/dev/null || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
fi

echo "[BetterConnect 2.2] Installed (CPM-CAST 2.2 | Nuclide Research |||):"
echo "  CLI:     $BIN_DIR/betterconnect (alias: $BIN_DIR/cpm-cast)"
echo "  Desktop: $APP_DIR/com.nuclide.betterconnect.desktop"
echo "  Icon:    $ICON_DIR/com.nuclide.betterconnect.svg"
echo "Run 'betterconnect' or open BetterConnect from your Ubuntu App Launcher."
