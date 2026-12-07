#!/usr/bin/env python3
"""macOS backend for USB Utility using diskutil, hdiutil, and /dev/rdiskN.
Uses only the Python standard library and built-in macOS tools (plus optional
Homebrew ntfs-3g / wimlib for NTFS formatting and >4 GB Windows ISOs)."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import tempfile
import threading
from typing import Callable, Optional

from usb_core import (
    FOUR_GIB,
    CancelledError,
    UsbDrive,
    UsbError,
    _check_cancel,
    _emit,
    _pretty_fs,
    _run_cmd,
    check_image_fits,
    inspect_image,
    partition_scheme_for_size,
    resolve_filesystem,
    resolve_write_mode,
    sanitize_label,
    write_image_to_target,
    zero_regions,
)

MACOS_SYSTEM_MOUNTS = frozenset({
    "/",
    "/System/Volumes/Data",
    "/System/Volumes/VM",
    "/System/Volumes/Preboot",
    "/System/Volumes/Update",
    "/System/Volumes/Hardware",
    "/private/var/vm",
    "/Volumes/Recovery",
})


def _is_macos_system_mount(mp: str) -> bool:
    if not mp:
        return False
    if mp in MACOS_SYSTEM_MOUNTS:
        return True
    return mp.startswith("/System/")


def raw_disk_path(device_path: str) -> str:
    """Convert /dev/diskN to /dev/rdiskN for fast unbuffered macOS raw I/O."""
    if device_path.startswith("/dev/disk"):
        return "/dev/r" + device_path[len("/dev/"):]
    return device_path


def _find_macos_tool(*names: str) -> Optional[str]:
    extra_dirs = ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/local/sbin"]
    for name in names:
        found = shutil.which(name)
        if found:
            return found
        for d in extra_dirs:
            cand = os.path.join(d, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


def parse_diskutil_plists(list_plist: dict, info_by_disk: dict[str, dict]) -> list[UsbDrive]:
    """Parse diskutil list/info plists into safe external physical UsbDrive objects."""
    drives: list[UsbDrive] = []
    all_disks = list_plist.get("AllDisksAndPartitions") or []
    whole_ids = list_plist.get("WholeDisks") or [d.get("DeviceIdentifier") for d in all_disks]

    part_map = {d.get("DeviceIdentifier"): d for d in all_disks if d.get("DeviceIdentifier")}

    for disk_id in whole_ids:
        if not disk_id or not isinstance(disk_id, str):
            continue
        info = info_by_disk.get(disk_id) or {}
        if info.get("Internal", True):
            continue
        if (info.get("VirtualOrPhysical") or "").lower() == "virtual":
            continue
        if (info.get("BusProtocol") or "").lower() == "disk image":
            continue

        size = int(info.get("TotalSize") or info.get("Size") or 0)
        if size <= 0:
            continue

        entry = part_map.get(disk_id) or {}
        parts = entry.get("Partitions") or []
        mountpoints: list[str] = []
        children_paths: list[str] = []
        content_bits: list[str] = []

        if info.get("MountPoint"):
            mountpoints.append(str(info["MountPoint"]))

        unsafe = False
        for p in parts:
            pid = p.get("DeviceIdentifier")
            if pid:
                children_paths.append(f"/dev/{pid}")
            mp = p.get("MountPoint")
            if mp:
                mp_str = str(mp)
                if _is_macos_system_mount(mp_str):
                    unsafe = True
                    break
                mountpoints.append(mp_str)
            vol_name = (p.get("VolumeName") or "").strip()
            content = (p.get("Content") or "").strip()
            if vol_name and content:
                content_bits.append(f"{vol_name} ({_pretty_fs(content)})")
            elif vol_name:
                content_bits.append(vol_name)
            elif content and content.lower() not in ("efi", "apple_partition_map"):
                content_bits.append(_pretty_fs(content))

        if unsafe or any(_is_macos_system_mount(mp) for mp in mountpoints):
            continue

        model = (
            info.get("MediaName")
            or info.get("IORegistryEntryName")
            or info.get("DeviceTreePath")
            or "USB Drive"
        )
        # Strip trailing " Media" that macOS appends to MediaName
        model = str(model).strip()
        if model.endswith(" Media"):
            model = model[:-6].strip()

        contents = ", ".join(content_bits[:3]) if content_bits else "Empty / Unformatted"
        read_only = not bool(info.get("WritableMedia", True))

        drives.append(UsbDrive(
            path=f"/dev/{disk_id}",
            name=disk_id,
            vendor="",
            model=model or "USB Drive",
            serial="",
            size=size,
            read_only=read_only,
            mountpoints=mountpoints,
            contents=contents,
            children_paths=children_paths,
        ))

    drives.sort(key=lambda d: d.path)
    return drives


def list_usb_drives_macos() -> list[UsbDrive]:
    """Query macOS diskutil for external physical USB drives."""
    try:
        r = subprocess.run(
            ["diskutil", "list", "-plist", "external", "physical"],
            capture_output=True, timeout=15,
        )
    except OSError as e:
        raise UsbError(f"Could not run diskutil: {e}") from e
    if r.returncode != 0:
        raise UsbError(r.stderr.decode("utf-8", errors="ignore").strip() or "diskutil list failed.")

    list_plist = plistlib.loads(r.stdout)
    info_by_disk: dict[str, dict] = {}
    for disk_id in list_plist.get("WholeDisks") or []:
        ri = subprocess.run(
            ["diskutil", "info", "-plist", f"/dev/{disk_id}"],
            capture_output=True, timeout=15,
        )
        if ri.returncode == 0 and ri.stdout:
            try:
                info_by_disk[disk_id] = plistlib.loads(ri.stdout)
            except Exception:
                pass
    return parse_diskutil_plists(list_plist, info_by_disk)


def validate_usb_target_macos(device_path: str, allow_readonly: bool = False) -> UsbDrive:
    if not device_path or not device_path.startswith("/dev/disk"):
        raise UsbError("Invalid macOS device path. Only external USB drives (/dev/diskN) are allowed.")
    drives = list_usb_drives_macos()
    match = next((d for d in drives if d.path == device_path), None)
    if match is None:
        raise UsbError(
            f"{device_path} is not an available external USB drive. "
            "Internal Mac drives cannot be written to or erased."
        )
    if match.read_only and not allow_readonly:
        raise UsbError(f"{match.display_name} ({match.path}) is read-only.")
    return match


def _unmount_disk_macos(device_path: str, cancel_event: Optional[threading.Event] = None) -> None:
    _run_cmd(["diskutil", "unmountDisk", "force", device_path],
             cancel_event=cancel_event, check=True)


def write_windows_iso_to_usb_macos(
    device_path: str,
    image_path: str,
    verify: bool = True,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Create a bootable Windows USB on macOS (FAT32 + wimsplit for >4 GB install.wim)."""
    drive = validate_usb_target_macos(device_path)
    image = inspect_image(image_path, probe_contents=True)
    check_image_fits(image, drive, write_mode="raw")

    wimlib = _find_macos_tool("wimlib-imagex", "wimsplit")
    vol_label = sanitize_label(image.volume_id or "WIN_INSTALL", "fat32")

    _emit(emit, phase="unmount", percent=5, message=f"Unmounting {drive.display_name}...")
    _unmount_disk_macos(drive.path, cancel_event)

    _emit(emit, phase="format", percent=15,
          message=f"Formatting {drive.display_name} as FAT32 ({vol_label}) for UEFI boot...")
    _run_cmd(["diskutil", "eraseDisk", "FAT32", vol_label, "MBRFormat", drive.path],
             cancel_event=cancel_event, check=True)

    # Locate mounted USB volume path
    usb_info_r = subprocess.run(["diskutil", "info", "-plist", f"{drive.path}s1"],
                                capture_output=True, timeout=15)
    usb_mount = ""
    if usb_info_r.returncode == 0 and usb_info_r.stdout:
        usb_mount = str(plistlib.loads(usb_info_r.stdout).get("MountPoint") or "")
    if not usb_mount or not os.path.isdir(usb_mount):
        raise UsbError("Could not locate the newly formatted USB volume on macOS.")

    # Attach the Windows ISO via hdiutil
    _emit(emit, phase="mount", percent=20, message="Mounting Windows ISO...")
    att = subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-readonly", "-plist", image.path],
        capture_output=True, timeout=30,
    )
    if att.returncode != 0:
        raise UsbError(att.stderr.decode("utf-8", errors="ignore").strip() or "Could not mount Windows ISO.")
    att_plist = plistlib.loads(att.stdout)
    iso_mount = ""
    iso_dev = ""
    for ent in att_plist.get("system-entities") or []:
        if ent.get("mount-point"):
            iso_mount = str(ent["mount-point"])
            iso_dev = str(ent.get("dev-entry") or "")
            break
    if not iso_mount:
        raise UsbError("Mounted Windows ISO had no readable volume.")

    try:
        # Collect files to copy and check for >4 GiB install.wim
        all_files: list[tuple[str, str, int]] = []
        large_wim_src = ""
        large_wim_dst = ""
        total_bytes = 0
        for root, dirs, files in os.walk(iso_mount):
            rel_root = os.path.relpath(root, iso_mount)
            for fn in files:
                src_file = os.path.join(root, fn)
                rel_file = fn if rel_root == "." else os.path.join(rel_root, fn)
                dst_file = os.path.join(usb_mount, rel_file)
                fsize = os.path.getsize(src_file)
                if rel_file.replace("\\", "/").lower() == "sources/install.wim" and fsize >= FOUR_GIB:
                    large_wim_src = src_file
                    large_wim_dst = os.path.join(usb_mount, os.path.dirname(rel_file), "install.swm")
                else:
                    all_files.append((src_file, dst_file, fsize))
                total_bytes += fsize

        if large_wim_src and not wimlib:
            raise UsbError(
                "This Windows ISO contains an install.wim larger than 4 GB. "
                "Install wimlib with Homebrew (brew install wimlib) so USB Utility can "
                "split it cleanly for UEFI boot on macOS."
            )

        copied = 0
        _emit(emit, phase="write", percent=25, message="Copying Windows installer files to USB...")
        for src_file, dst_file, fsize in all_files:
            _check_cancel(cancel_event)
            os.makedirs(os.path.dirname(dst_file), exist_ok=True)
            with open(src_file, "rb") as sf, open(dst_file, "wb") as df:
                while True:
                    _check_cancel(cancel_event)
                    chunk = sf.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    df.write(chunk)
                    copied += len(chunk)
                    if total_bytes > 0:
                        pct = min(90, 25 + int((copied * 65) / total_bytes))
                        _emit(emit, phase="write", percent=pct,
                              message=f"Copying Windows files: {pct}%")

        if large_wim_src:
            _emit(emit, phase="write", percent=88,
                  message="Splitting large install.wim for UEFI compatibility...")
            os.makedirs(os.path.dirname(large_wim_dst), exist_ok=True)
            if os.path.basename(wimlib) == "wimsplit":
                cmd = [wimlib, large_wim_src, large_wim_dst, "3800"]
            else:
                cmd = [wimlib, "split", large_wim_src, large_wim_dst, "3800"]
            _run_cmd(cmd, cancel_event=cancel_event, check=True)

        _emit(emit, phase="sync", percent=98, message="Syncing data to USB drive...")
        subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        if iso_dev:
            subprocess.run(["hdiutil", "detach", iso_dev, "-force"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif iso_mount:
            subprocess.run(["hdiutil", "detach", iso_mount, "-force"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "device": drive.path,
        "drive_name": drive.display_name,
        "image_name": image.name,
        "bytes_written": image.size,
        "verified": verify,
        "mode": "windows",
    }


def write_iso_to_usb_macos(
    device_path: str,
    image_path: str,
    verify: bool = True,
    write_mode: str = "auto",
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Write an ISO, IMG, or DMG image to an external USB drive on macOS."""
    drive = validate_usb_target_macos(device_path)
    image = inspect_image(image_path, probe_contents=True)
    effective = resolve_write_mode(write_mode, image)

    if effective == "windows":
        return write_windows_iso_to_usb_macos(
            device_path, image_path, verify=verify, emit=emit, cancel_event=cancel_event
        )

    raw_target = raw_disk_path(drive.path)

    if image.is_udif_dmg:
        with tempfile.TemporaryDirectory(prefix="usb-utility-dmg-") as tmp:
            out_base = os.path.join(tmp, "converted")
            _emit(emit, phase="convert", percent=0,
                  message=f"Converting Apple disk image {image.name} with hdiutil...")
            _run_cmd(["hdiutil", "convert", image.path, "-format", "UDTO", "-o", out_base],
                     cancel_event=cancel_event, check=True)
            cdr_path = out_base + ".cdr"
            if not os.path.exists(cdr_path):
                raise UsbError("hdiutil conversion did not produce a raw .cdr image.")
            cdr_info = inspect_image(cdr_path, probe_contents=False)
            check_image_fits(cdr_info, drive, write_mode="raw")
            _emit(emit, phase="unmount", percent=0, message=f"Unmounting {drive.display_name}...")
            _unmount_disk_macos(drive.path, cancel_event)
            result = write_image_to_target(
                cdr_path, raw_target, cdr_info.size,
                verify=verify, emit=emit, cancel_event=cancel_event, is_block_device=True,
            )
            result["device"] = drive.path
            result["drive_name"] = drive.display_name
            result["image_name"] = image.name
            result["mode"] = "raw"
            return result

    check_image_fits(image, drive, write_mode="raw")
    _emit(emit, phase="unmount", percent=0, message=f"Unmounting {drive.display_name}...")
    _unmount_disk_macos(drive.path, cancel_event)

    result = write_image_to_target(
        image.path, raw_target, image.size,
        verify=verify, emit=emit, cancel_event=cancel_event, is_block_device=True,
    )
    result["device"] = drive.path
    result["drive_name"] = drive.display_name
    result["image_name"] = image.name
    result["mode"] = "raw"
    return result


def restore_usb_factory_macos(
    device_path: str,
    fs_choice: str = "auto",
    label: str = "USB_DRIVE",
    full_erase: bool = False,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Restore an external USB drive to factory settings on macOS."""
    drive = validate_usb_target_macos(device_path)
    fs = resolve_filesystem(fs_choice, drive.size)
    if fs == "ext4":
        raise UsbError(
            "ext4 formatting is not built into macOS. Choose FAT32, exFAT, NTFS, "
            "Mac OS Extended (HFS+), or APFS."
        )
    clean_label = sanitize_label(label, fs)
    scheme = partition_scheme_for_size(drive.size, fs)
    mac_scheme = "GPTFormat" if scheme == "gpt" else "MBRFormat"
    raw_target = raw_disk_path(drive.path)

    _emit(emit, phase="unmount", percent=10, message=f"Unmounting {drive.display_name}...")
    _unmount_disk_macos(drive.path, cancel_event)

    if full_erase:
        zero_regions(raw_target, drive.size, full_erase=True, emit=emit, cancel_event=cancel_event)
    else:
        _emit(emit, phase="erase", percent=35, message="Wiping boot sectors and old ISO headers...")
        zero_regions(raw_target, drive.size, full_erase=False, emit=emit, cancel_event=cancel_event)

    _check_cancel(cancel_event)

    if fs == "ntfs":
        mkntfs = _find_macos_tool("mkfs.ntfs", "mkntfs")
        if not mkntfs:
            raise UsbError(
                "NTFS formatting on macOS needs ntfs-3g installed via Homebrew "
                "(brew install gromgit/fuse/ntfs-3g-mac). Or choose exFAT or FAT32 instead."
            )
        _emit(emit, phase="partition", percent=60, message="Creating clean partition table for NTFS...")
        _run_cmd(["diskutil", "eraseDisk", "FAT32", "TMPNTFS", mac_scheme, drive.path],
                 cancel_event=cancel_event, check=True)
        _unmount_disk_macos(drive.path, cancel_event)
        part_slice = f"{drive.path}s2" if scheme == "gpt" else f"{drive.path}s1"
        _emit(emit, phase="format", percent=80, message=f"Formatting {part_slice} as NTFS ({clean_label})...")
        _run_cmd([mkntfs, "--quick", "--cluster-size", "4096", "--label", clean_label, part_slice],
                 cancel_event=cancel_event, check=True)
        part_out = part_slice
    else:
        fs_map = {
            "fat32": "FAT32",
            "exfat": "ExFAT",
            "hfsplus": "JHFS+",
            "apfs": "APFS",
        }
        _emit(emit, phase="format", percent=70,
              message=f"Formatting {drive.display_name} as {_pretty_fs(fs)} named {clean_label}...")
        _run_cmd(["diskutil", "eraseDisk", fs_map[fs], clean_label, mac_scheme, drive.path],
                 cancel_event=cancel_event, check=True)
        part_out = f"{drive.path}s2" if scheme == "gpt" else f"{drive.path}s1"

    _emit(emit, phase="sync", percent=95, message="Syncing data to USB drive...")
    subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "device": drive.path,
        "drive_name": drive.display_name,
        "partition": part_out,
        "filesystem": fs,
        "filesystem_label": _pretty_fs(fs),
        "label": clean_label,
        "scheme": "GPT" if scheme == "gpt" else "MBR",
    }


def eject_usb_drive_macos(device_path: str) -> str:
    drive = validate_usb_target_macos(device_path, allow_readonly=True)
    r = subprocess.run(["diskutil", "eject", drive.path],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        raise UsbError(r.stderr.strip() or f"Could not eject {drive.display_name}.")
    return f"{drive.display_name} safely ejected. You can unplug it now."
