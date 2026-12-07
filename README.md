# USB Utility

An accessible graphical program for **Linux (Sona / NixOS)** and **macOS** that writes ISO, IMG, and Apple DMG images to USB drives (including bootable Windows 10/11 ISOs using NTFS + UEFI FAT32) and restores USB drives back to factory settings.
Designed for keyboard navigation, **Orca** on Linux, and **VoiceOver** on macOS.

## What it does

- **Write ISO, IMG, and Apple DMG images to USB**:
  - **Linux / Sona / Mac hybrid images**: Raw write with live progress, speed, ETA, and SHA-256 verification. Compressed Apple `.dmg` files are converted automatically (`dmg2img` on Linux, `hdiutil` on macOS).
  - **Windows 10/11 ISOs (NTFS + UEFI FAT32)**: Automatically detects Windows installer ISOs (including `install.wim` files over 4 GB) and writes them to an **NTFS data partition** (with optimal 4 KiB clusters, Windows BIOS MBR + NTFS boot sector via `ms-sys`, and `ntfsfix` verification) paired with a **FAT32 EFI System Partition** for Microsoft-signed UEFI Secure Boot.
- **Restore USB to factory settings**:
  - Clears old hybrid ISO, MBR, primary GPT, and backup GPT headers at both ends of the drive before partitioning fresh.
  - Supports **Factory default** (FAT32 up to 32 GB, exFAT over 32 GB), **FAT32**, **exFAT**, **NTFS**, **Mac OS Extended (HFS+, GPT)**, **APFS** (on macOS), and **ext4** (on Linux).
  - Optional **Full erase** overwrites the whole drive with zeros.
- **Safely eject**: Unmounts and powers off cleanly (`udisksctl` on Linux, `diskutil eject` on macOS).
- **Safety first**: Internal system disks (NVMe, SATA, APFS system volumes, root, `/boot`, `/nix/store`, `/home`, swap) are never shown and are independently blocked by the administrator helper.

## Install on Sona or NixOS (Linux)

```bash
./install-local.sh
```

Then open **USB Utility** from the menu (under System / Utilities), or run `usb-utility`.

## macOS support

See [macos/README-macOS.md](macos/README-macOS.md).
You can build locally on a Mac with `./macos/install-macos.sh`, or download the pre-built **USB-Utility-macOS** app from the GitHub **Actions** tab.

## Command-line options (Linux)

- `usb-utility` — open the window
- `usb-utility path/to/file.iso` — open with an ISO, IMG, or DMG pre-selected
- `usb-utility --demo` — practice mode with simulated USB drives (touches no real drives)
- `usb-utility --list` — print connected USB drives
- `usb-utility --help` — show help

## Keyboard shortcuts (Linux)

- `Alt+I` or `Ctrl+O`: Choose ISO, IMG, or DMG image
- `Alt+M`: Choose Write mode
- `Alt+V`: Toggle verify after writing
- `Alt+W`: Write image to USB
- `Alt+R`: Restore USB to factory settings
- `Alt+E`: Safely eject
- `Alt+F` or `F5`: Refresh USB drives
- `Alt+C`: Cancel active operation
- `Alt+H` or `F1`: Help
- `Ctrl+Q`: Quit

## Tests

```bash
python3 tests/test_usb_core.py
```
