# USB Utility for macOS

This folder contains the native macOS support files for **USB Utility**, built with SwiftUI, AppKit, and full **VoiceOver** support.

## What works on macOS

- **Safe external USB drive detection** (`diskutil list -plist external physical`): internal Mac SSDs, Apple APFS system volumes, and disk images are never listed and cannot be erased.
- **Write ISO, IMG, and Apple DMG images**:
  - Automatically converts compressed `.dmg` images with `hdiutil convert`.
  - Writes directly to `/dev/rdiskN` for fast USB flashing, with live VoiceOver progress announcements every 10% and SHA-256 verification.
  - Supports bootable Windows ISOs (install `wimlib` via `brew install wimlib` if your Windows ISO has an `install.wim` over 4 GB).
- **Restore USB to factory settings**:
  - Wipes old ISO, MBR, and GPT headers before formatting fresh.
  - Built-in macOS formats: **FAT32**, **exFAT**, **Mac OS Extended (HFS+)**, and **APFS**.
  - Optional **NTFS** formatting when `ntfs-3g` (`mkfs.ntfs` / `mkntfs`) is installed via Homebrew.
- **Safely Eject**: Unmounts and ejects cleanly via `diskutil eject`.

## Download pre-built macOS app from GitHub

Every push builds `USB Utility.app` automatically on GitHub Actions (`Build and Test`).
Download **USB-Utility-macOS** from the **Actions** tab on GitHub, unzip it, and move `USB Utility.app` into Applications.

Because the app is unsigned, the first time you open it on macOS:
1. Control-click (or VO+Shift+M) `USB Utility.app` and choose **Open**, then confirm **Open**.

## Build locally on a Mac

Requires Xcode Command Line Tools (`xcode-select --install`):

```bash
./macos/install-macos.sh
```

## Keyboard shortcuts on macOS

- `Command+O`: Choose ISO, IMG, or DMG image
- `Command+R`: Refresh USB drives
- `Command+E`: Safely eject selected USB drive
