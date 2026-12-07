# USB Utility

An accessible graphical program for Linux that writes ISO and IMG images to USB drives and restores USB drives back to factory settings.
Made for Sona, NixOS, and screen readers (Orca).

## What it does

- **Write ISO to USB**: Pick an `.iso` or `.img` file, pick your USB drive, and write it with live progress, speed, time left, and automatic SHA-256 verification.
- **Restore USB to factory settings**: Removes hybrid ISO, GPT, MBR, and old filesystem headers from the start and end of the USB drive, creates a fresh clean partition table (MBR up to 2 TB, GPT above 2 TB), and formats a single empty partition as **FAT32**, **exFAT**, **NTFS**, or **ext4** (Factory default automatically picks FAT32 for drives up to 32 GB and exFAT over 32 GB). Optional full zero-fill erase is also available.
- **Safely eject**: Unmounts and powers off the USB drive cleanly via UDisks2.
- **Automatic USB detection**: Plugging in or removing a USB drive updates the list automatically and announces it to your screen reader.
- **Safety first**: Internal system disks (NVMe, SATA, root, `/boot`, `/nix/store`, `/home`, swap) are never shown and are independently blocked by the administrator helper.

## Install on Sona or NixOS

```bash
./install-local.sh
```

Then open **USB Utility** from the menu (under System / Utilities), or run `usb-utility`.

## Command-line options

- `usb-utility` — open the window
- `usb-utility path/to/file.iso` — open with an ISO pre-selected
- `usb-utility --demo` — practice mode with simulated USB drives (touches no real drives)
- `usb-utility --list` — print connected USB drives
- `usb-utility --help` — show help

## Keyboard shortcuts

- `Alt+I` or `Ctrl+O`: Choose ISO image
- `Alt+V`: Toggle verify after writing
- `Alt+W`: Write ISO to USB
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
