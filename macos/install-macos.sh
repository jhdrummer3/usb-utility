#!/usr/bin/env bash
# Build and install USB Utility.app on macOS into ~/Applications (or /Applications if writable).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
"$SCRIPT_DIR/build-macos.sh"

DEST_DIR="$HOME/Applications"
if [ -w "/Applications" ]; then
  DEST_DIR="/Applications"
fi
mkdir -p "$DEST_DIR"
rm -rf "$DEST_DIR/USB Utility.app"
cp -R "$SCRIPT_DIR/build/USB Utility.app" "$DEST_DIR/USB Utility.app"

echo "Installed to: $DEST_DIR/USB Utility.app"
echo ""
echo "Optional Homebrew tools on macOS:"
echo "  - For Windows ISOs with install.wim over 4 GB: brew install wimlib"
echo "  - For NTFS formatting on macOS:                brew install gromgit/fuse/ntfs-3g-mac"
