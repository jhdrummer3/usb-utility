#!/usr/bin/env python3
"""Standard-library-only JSON CLI bridge for USB Utility (used by the native
macOS app and shell scripts without requiring GTK)."""

from __future__ import annotations

import json
import sys

from usb_core import (
    UsbError,
    eject_usb_drive,
    inspect_image,
    list_usb_drives,
    partition_scheme_for_size,
    resolve_filesystem,
    resolve_write_mode,
    sanitize_label,
    _pretty_fs,
)


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(json.dumps({"error": "Usage: usb_cli.py list | inspect FILE | eject DEVICE"}))
        return 1

    cmd = args[0]
    try:
        if cmd == "list":
            drives = list_usb_drives()
            out = []
            for d in drives:
                auto_fs = resolve_filesystem("auto", d.size)
                out.append({
                    "path": d.path,
                    "name": d.name,
                    "display_name": d.display_name,
                    "size": d.size,
                    "size_text": d.size_text,
                    "read_only": d.read_only,
                    "contents": d.contents,
                    "summary": d.summary,
                    "auto_fs": auto_fs,
                    "auto_fs_label": _pretty_fs(auto_fs),
                })
            print(json.dumps({"drives": out}))
            return 0

        if cmd == "inspect":
            if len(args) < 2:
                raise UsbError("Missing image path.")
            info = inspect_image(args[1], probe_contents=True)
            print(json.dumps({
                "path": info.path,
                "name": info.name,
                "size": info.size,
                "size_text": info.size_text,
                "is_iso9660": info.is_iso9660,
                "is_hybrid_bootable": info.is_hybrid_bootable,
                "is_dmg": info.is_dmg,
                "is_udif_dmg": info.is_udif_dmg,
                "is_windows_iso": info.is_windows_iso,
                "windows_wim_size": info.windows_wim_size,
                "volume_id": info.volume_id,
                "note": info.note,
                "auto_write_mode": resolve_write_mode("auto", info),
            }))
            return 0

        if cmd == "plan-restore":
            if len(args) < 4:
                raise UsbError("Usage: plan-restore SIZE_BYTES FS_CHOICE LABEL")
            size = int(args[1])
            fs = resolve_filesystem(args[2], size)
            label = sanitize_label(args[3], fs)
            scheme = "GPT" if partition_scheme_for_size(size, fs) == "gpt" else "MBR"
            print(json.dumps({
                "filesystem": fs,
                "filesystem_label": _pretty_fs(fs),
                "label": label,
                "scheme": scheme,
            }))
            return 0

        if cmd == "eject":
            if len(args) < 2:
                raise UsbError("Missing device path.")
            msg = eject_usb_drive(args[1])
            print(json.dumps({"message": msg}))
            return 0

        raise UsbError(f"Unknown command: {cmd}")
    except (UsbError, OSError, ValueError) as e:
        print(json.dumps({"error": str(e)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
