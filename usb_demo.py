#!/usr/bin/env python3
"""Simulated USB backend for practice mode (usb-utility --demo).
Touches no real disks."""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from usb_core import (
    CancelledError,
    UsbDrive,
    UsbError,
    _pretty_fs,
    check_image_fits,
    inspect_image,
    partition_scheme_for_size,
    resolve_filesystem,
    resolve_write_mode,
    sanitize_label,
)


class DemoBackend:
    def __init__(self) -> None:
        self._drives: list[UsbDrive] = [
            UsbDrive(
                path="/dev/simusb1",
                name="simusb1",
                vendor="SanDisk",
                model="Ultra",
                serial="DEMO-0001",
                size=32 * 1000 * 1000 * 1000,
                read_only=False,
                mountpoints=[],
                contents="Sona ISO (ISO image)",
                children_paths=["/dev/simusb1p1", "/dev/simusb1p2"],
            ),
            UsbDrive(
                path="/dev/simusb2",
                name="simusb2",
                vendor="Kingston",
                model="DataTraveler",
                serial="DEMO-0002",
                size=64 * 1000 * 1000 * 1000,
                read_only=False,
                mountpoints=[],
                contents="BACKUP (exFAT)",
                children_paths=["/dev/simusb2p1"],
            ),
        ]

    def list_drives(self) -> list[UsbDrive]:
        return list(self._drives)

    def _find(self, device_path: str) -> UsbDrive:
        for d in self._drives:
            if d.path == device_path:
                return d
        raise UsbError("Simulated USB drive was not found.")

    def _sleep_cancel(self, seconds: float, cancel_event: Optional[threading.Event]) -> None:
        steps = max(1, int(seconds / 0.05))
        for _ in range(steps):
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("Operation cancelled.")
            time.sleep(seconds / steps)

    def write_iso(
        self,
        device_path: str,
        image_path: str,
        verify: bool,
        emit: Callable[[dict], None],
        cancel_event: Optional[threading.Event] = None,
        write_mode: str = "auto",
    ) -> dict:
        drive = self._find(device_path)
        image = inspect_image(image_path)
        effective = resolve_write_mode(write_mode, image)
        check_image_fits(image, drive, write_mode=effective)

        emit({"phase": "unmount", "percent": 0, "message": f"Unmounting {drive.display_name}..."})
        self._sleep_cancel(0.25, cancel_event)

        if effective == "windows":
            emit({"phase": "format", "percent": 15,
                  "message": "Practice: Formatting NTFS partition and FAT32 UEFI boot partition..."})
            self._sleep_cancel(0.3, cancel_event)

        for pct in range(0, 101, 10):
            label = "Practice writing Windows files (NTFS)" if effective == "windows" else "Practice writing"
            emit({
                "phase": "write",
                "percent": pct,
                "message": f"{label}: {pct}% (45.0 MB/s)",
            })
            self._sleep_cancel(0.16, cancel_event)

        emit({"phase": "sync", "percent": 100, "message": "Finishing write and syncing data..."})
        self._sleep_cancel(0.25, cancel_event)

        if verify:
            for pct in range(0, 101, 20):
                emit({
                    "phase": "verify",
                    "percent": pct,
                    "message": f"Practice verifying: {pct}% (80.0 MB/s)",
                })
                self._sleep_cancel(0.14, cancel_event)

        if effective == "windows":
            drive.contents = f"{image.volume_id or 'WIN_INSTALL'} (NTFS), UEFI_BOOT (FAT32)"
        else:
            drive.contents = f"{image.volume_id or image.name} (ISO image)"
        return {
            "device": drive.path,
            "drive_name": drive.display_name,
            "image_name": image.name,
            "bytes_written": image.size,
            "verified": verify,
            "mode": effective,
        }

    def restore_factory(
        self,
        device_path: str,
        fs_choice: str,
        label: str,
        full_erase: bool,
        emit: Callable[[dict], None],
        cancel_event: Optional[threading.Event] = None,
    ) -> dict:
        drive = self._find(device_path)
        fs = resolve_filesystem(fs_choice, drive.size)
        clean_label = sanitize_label(label, fs)
        scheme = "GPT" if partition_scheme_for_size(drive.size, fs) == "gpt" else "MBR"

        steps = [
            ("unmount", 10, f"Unmounting {drive.display_name}..."),
            ("wipe", 25, "Clearing old partition tables and ISO signatures..."),
            ("erase", 45, "Erasing drive..." if full_erase else "Wiping boot sectors and backup headers..."),
            ("partition", 65, f"Creating a fresh {scheme} partition table..."),
            ("format", 85, f"Formatting as {_pretty_fs(fs)} named {clean_label}..."),
            ("sync", 98, "Syncing data to USB drive..."),
        ]
        for phase, pct, msg in steps:
            emit({"phase": phase, "percent": pct, "message": f"Practice: {msg}"})
            self._sleep_cancel(0.22, cancel_event)

        drive.contents = f"{clean_label} ({_pretty_fs(fs)})"
        return {
            "device": drive.path,
            "drive_name": drive.display_name,
            "partition": f"{drive.path}p1",
            "filesystem": fs,
            "filesystem_label": _pretty_fs(fs),
            "label": clean_label,
            "scheme": scheme,
        }

    def eject(self, device_path: str) -> str:
        drive = self._find(device_path)
        self._drives = [d for d in self._drives if d.path != device_path]
        return f"Practice: {drive.display_name} safely ejected. You can unplug it now."
