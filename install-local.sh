#!/usr/bin/env bash
# Build USB Utility and add it to this user's application menu. No administrator needed.
set -e
cd "$(dirname "$0")"
app="$HOME/.local/share/usb-utility/app"
mkdir -p "$(dirname "$app")" "$HOME/.local/share/applications" "$HOME/.local/bin"
nix-build -o "$app"
sed "s|^Exec=.*|Exec=$app/bin/usb-utility %f|" usb-utility.desktop > "$HOME/.local/share/applications/usb-utility.desktop"
ln -sfn "$app/bin/usb-utility" "$HOME/.local/bin/usb-utility"
echo "Installed. Look for USB Utility in the menu, or run usb-utility."
