#!/usr/bin/env python3
"""Privileged helper for USB Utility. The only part that runs as administrator.
Performs one USB write or factory restore job, streams JSON progress lines,
and exits. Listens on stdin for 'cancel' (or EOF) to stop cleanly."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading

from usb_core import (
    CancelledError,
    UsbError,
    restore_usb_factory,
    write_iso_to_usb,
)


def emit_json(payload: dict) -> None:
    try:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        pass


def start_cancel_watcher(cancel_event: threading.Event) -> None:
    """Set cancel_event if parent sends 'cancel' or closes stdin."""
    if sys.stdin.isatty():
        return

    def watch() -> None:
        try:
            for line in sys.stdin:
                if line.strip().lower() == "cancel":
                    cancel_event.set()
                    return
            # EOF means parent closed stdin or exited
            cancel_event.set()
        except OSError:
            cancel_event.set()

    threading.Thread(target=watch, daemon=True).start()


def main() -> int:
    if os.geteuid() != 0:
        emit_json({"phase": "error", "message": "This helper must run as administrator."})
        return 1

    args = sys.argv[1:]
    if not args:
        emit_json({
            "phase": "error",
            "message": "Usage: usb-utility-helper write DEVICE IMAGE VERIFY | restore DEVICE FS LABEL FULL_ERASE",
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
            if len(args) != 4:
                raise UsbError("Invalid arguments for write.")
            device_path, image_path, verify_arg = args[1], args[2], args[3]
            verify = verify_arg == "1"
            result = write_iso_to_usb(
                device_path,
                image_path,
                verify=verify,
                emit=emit_json,
                cancel_event=cancel_event,
            )
            verified_text = " and verified" if result["verified"] else ""
            emit_json({
                "phase": "done",
                "percent": 100,
                "result": result,
                "message": (
                    f"Finished! {result['image_name']} was written{verified_text} to "
                    f"{result['drive_name']} ({result['device']}). "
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
