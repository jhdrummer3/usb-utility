#!/usr/bin/env python3
"""Privileged helper for USB Utility. The only part that runs as administrator.
Performs one USB write or factory restore job, streams JSON progress lines,
and exits. Supports cancellation via stdin ('cancel' or EOF) or a cancel file."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time

from usb_core import (
    CancelledError,
    UsbError,
    restore_usb_factory,
    write_iso_to_usb,
)

PROGRESS_FILE = os.environ.get("USB_UTILITY_PROGRESS_FILE", "")
CANCEL_FILE = os.environ.get("USB_UTILITY_CANCEL_FILE", "")


def emit_json(payload: dict) -> None:
    line = json.dumps(payload) + "\n"
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except BrokenPipeError:
        pass
    if PROGRESS_FILE:
        try:
            with open(PROGRESS_FILE, "a", encoding="utf-8") as pf:
                pf.write(line)
                pf.flush()
        except OSError:
            pass


def start_cancel_watcher(cancel_event: threading.Event) -> None:
    """Set cancel_event if parent sends 'cancel', closes stdin, or creates CANCEL_FILE."""
    if not sys.stdin.isatty() and not CANCEL_FILE:
        def watch_stdin() -> None:
            try:
                for line in sys.stdin:
                    if line.strip().lower() == "cancel":
                        cancel_event.set()
                        return
                cancel_event.set()
            except OSError:
                cancel_event.set()

        threading.Thread(target=watch_stdin, daemon=True).start()

    if CANCEL_FILE:
        def watch_file() -> None:
            while not cancel_event.is_set():
                if os.path.exists(CANCEL_FILE):
                    cancel_event.set()
                    return
                time.sleep(0.15)

        threading.Thread(target=watch_file, daemon=True).start()


def main() -> int:
    if os.geteuid() != 0:
        emit_json({"phase": "error", "message": "This helper must run as administrator."})
        return 1

    args = sys.argv[1:]
    if not args:
        emit_json({
            "phase": "error",
            "message": (
                "Usage: usb-utility-helper write DEVICE IMAGE VERIFY [MODE] | "
                "restore DEVICE FS LABEL FULL_ERASE"
            ),
        })
        return 1

    cancel_event = threading.Event()

    def on_signal(_sig, _frame) -> None:
        cancel_event.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    start_cancel_watcher(cancel_event)

    action = args[0]
    try:
        if action == "write":
            if len(args) not in (4, 5):
                raise UsbError("Invalid arguments for write.")
            device_path, image_path, verify_arg = args[1], args[2], args[3]
            write_mode = args[4] if len(args) == 5 else "auto"
            verify = verify_arg == "1"
            result = write_iso_to_usb(
                device_path,
                image_path,
                verify=verify,
                write_mode=write_mode,
                emit=emit_json,
                cancel_event=cancel_event,
            )
            verified_text = " and verified" if result["verified"] else ""
            mode_note = (
                " (NTFS + UEFI FAT32 bootable layout)"
                if result.get("mode") == "windows"
                else ""
            )
            emit_json({
                "phase": "done",
                "percent": 100,
                "result": result,
                "message": (
                    f"Finished! {result['image_name']} was written{verified_text} to "
                    f"{result['drive_name']} ({result['device']}){mode_note}. "
                    "You can safely eject or unplug the USB drive."
                ),
            })
            return 0

        if action == "restore":
            if len(args) != 5:
                raise UsbError("Invalid arguments for restore.")
            device_path, fs_choice, label, full_arg = args[1], args[2], args[3], args[4]
            full_erase = full_arg == "1"
            result = restore_usb_factory(
                device_path,
                fs_choice=fs_choice,
                label=label,
                full_erase=full_erase,
                emit=emit_json,
                cancel_event=cancel_event,
            )
            emit_json({
                "phase": "done",
                "percent": 100,
                "result": result,
                "message": (
                    f"Finished! {result['drive_name']} ({result['device']}) was restored to "
                    f"factory settings as {result['filesystem_label']} ({result['scheme']}) "
                    f"named {result['label']}."
                ),
            })
            return 0

        raise UsbError(f"Unknown action: {action}")

    except CancelledError:
        emit_json({
            "phase": "cancelled",
            "message": (
                "Cancelled. The USB drive was stopped partway through and may need "
                "Restore USB to factory settings before regular use."
            ),
        })
        return 2
    except (UsbError, OSError) as e:
        emit_json({"phase": "error", "message": str(e)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
