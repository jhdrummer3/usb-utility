#!/usr/bin/env bash
# Build native USB Utility.app for macOS (VoiceOver-accessible SwiftUI + Python backend).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
MACOS_DIR="$ROOT_DIR/macos"
BUILD_DIR="$MACOS_DIR/build"
APP_DIR="$BUILD_DIR/USB Utility.app"

rm -rf "$BUILD_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

echo "Compiling native macOS app with swiftc..."
swiftc \
  -O \
  -parse-as-library \
  -framework SwiftUI \
  -framework AppKit \
  -framework UniformTypeIdentifiers \
  "$MACOS_DIR/USBUtilityApp.swift" \
  -o "$APP_DIR/Contents/MacOS/USBUtility"

cp "$MACOS_DIR/Info.plist" "$APP_DIR/Contents/Info.plist"

for f in usb_core.py usb_macos.py usb_demo.py usb_cli.py usb_utility_helper.py; do
  cp "$ROOT_DIR/$f" "$APP_DIR/Contents/Resources/$f"
done
chmod 755 "$APP_DIR/Contents/Resources/usb_cli.py" "$APP_DIR/Contents/Resources/usb_utility_helper.py"

# Ad-hoc codesign so macOS Gatekeeper / local launch runs cleanly
if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "$APP_DIR"
fi

(cd "$BUILD_DIR" && ditto -c -k --sequesterRsrc --keepParent "USB Utility.app" "USB-Utility-macOS.zip")
echo "Built: $APP_DIR"
echo "Archive: $BUILD_DIR/USB-Utility-macOS.zip"
