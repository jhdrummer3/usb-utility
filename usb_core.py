#!/usr/bin/env python3
"""Core logic for USB Utility: safe USB drive discovery, ISO/IMG/DMG inspection,
raw & Windows NTFS+UEFI ISO writing, factory restore (FAT32, exFAT, NTFS,
Mac OS Extended HFS+, APFS, ext4), and safe ejection.

Supports Linux natively and dispatches to usb_macos on macOS.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

CHUNK_SIZE = 4 * 1024 * 1024             # 4 MiB write/verify chunks
SYNC_INTERVAL_BYTES = 16 * 1024 * 1024   # fdatasync every 16 MiB for honest progress
FAST_WIPE_HEAD_BYTES = 16 * 1024 * 1024  # wipe MBR, primary GPT, ISO9660, bootloaders
FAST_WIPE_TAIL_BYTES = 4 * 1024 * 1024   # wipe secondary/backup GPT at end of drive
FAT32_AUTO_LIMIT = 32 * 1000 * 1000 * 1000    # 32 GB decimal -> FAT32; larger -> exFAT
MBR_MAX_BYTES = 2 * (1024 ** 4)               # 2 TiB -> GPT above this
FOUR_GIB = 4 * (1024 ** 3)

VALID_FILESYSTEMS = ("auto", "fat32", "exfat", "ntfs", "hfsplus", "apfs", "ext4")
VALID_WRITE_MODES = ("auto", "raw", "windows")

SYSTEM_MOUNTS = frozenset({
    "/", "/boot", "/boot/efi", "/efi", "/nix", "/nix/store",
    "/home", "/var", "/etc", "/usr", "/run", "/tmp",
    "/iso", "/cdrom", "/mnt-root", "[SWAP]",
})
SYSTEM_MOUNT_PREFIXES = ("/boot/", "/nix/", "/etc/", "/usr/", "/sys", "/proc", "/dev")
BLOCKED_NAME_PREFIXES = ("zram", "loop", "ram", "sr", "dm-", "md", "nbd")


class UsbError(Exception):
    """Plain-English error suitable for dialogs and screen readers."""


class CancelledError(UsbError):
    """Raised when the user cancels an active operation."""


@dataclasses.dataclass
class UsbDrive:
    path: str
    name: str
    vendor: str
    model: str
    serial: str
    size: int
    read_only: bool
    mountpoints: list[str]
    contents: str
    children_paths: list[str]

    @property
    def display_name(self) -> str:
        vendor = self.vendor.strip()
        model = self.model.strip()
        if vendor and model:
            if model.lower().startswith(vendor.lower()):
                return model
            return f"{vendor} {model}"
        return model or vendor or "USB Drive"

    @property
    def size_text(self) -> str:
        return format_size(self.size)

    @property
    def summary(self) -> str:
        ro = ", Read-only" if self.read_only else ""
        return f"{self.display_name}, {self.size_text} ({self.path}{ro})"


@dataclasses.dataclass
class ImageInfo:
    path: str
    name: str
    size: int
    is_iso9660: bool
    is_hybrid_bootable: bool
    volume_id: str
    is_udf: bool = False
    is_dmg: bool = False
    is_udif_dmg: bool = False
    is_windows_iso: bool = False
    windows_wim_size: int = 0
    windows_boot_bytes: int = 0
    windows_boot_paths: list[str] = dataclasses.field(default_factory=list)
    windows_wim_path: str = ""

    @property
    def size_text(self) -> str:
        return format_size(self.size)

    @property
    def note(self) -> str:
        vol = f" ({self.volume_id})" if self.volume_id else ""
        if self.is_windows_iso:
            if self.windows_wim_size >= FOUR_GIB:
                return (
                    f"Windows installer ISO{vol} (install image is {format_size(self.windows_wim_size)}). "
                    "Automatic mode uses NTFS + UEFI FAT32 boot so it installs cleanly."
                )
            return (
                f"Windows installer ISO{vol}. "
                "Automatic mode uses NTFS + UEFI FAT32 boot so it boots on UEFI and BIOS PCs."
            )
        if self.is_dmg:
            if self.is_udif_dmg:
                return "Compressed Apple disk image (.dmg). Will be converted automatically before writing."
            return "Apple disk image (.dmg)"
        if self.is_iso9660 and self.is_hybrid_bootable:
            return f"Bootable ISO image{vol}"
        if self.is_iso9660 or self.is_udf:
            return (
                f"ISO image{vol}. Note: this ISO does not have a hybrid USB boot "
                "header, so some computers may not boot from it in raw mode."
            )
        if self.is_hybrid_bootable:
            return "Bootable disk image"
        return "Raw disk image"


def format_size(num_bytes: int) -> str:
    """Format byte counts in decimal units matching USB drive labels."""
    if num_bytes < 0:
        return "0 B"
    for unit, step in (("TB", 1000 ** 4), ("GB", 1000 ** 3), ("MB", 1000 ** 2), ("KB", 1000)):
        if num_bytes >= step:
            return f"{num_bytes / step:.1f} {unit}"
    return f"{num_bytes} B"


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return ""
    if seconds < 10:
        return "less than 10 seconds left"
    if seconds < 60:
        rounded = int(round(seconds / 5.0) * 5)
        return f"about {max(10, rounded)} seconds left"
    minutes = int(round(seconds / 60.0))
    if minutes == 1:
        return "about 1 minute left"
    if minutes < 60:
        return f"about {minutes} minutes left"
    hours = minutes // 60
    rem = minutes % 60
    if rem == 0:
        return f"about {hours} hour{'s' if hours != 1 else ''} left"
    return f"about {hours}h {rem}m left"


def _is_system_mount(mp: str) -> bool:
    if not mp:
        return False
    if mp in SYSTEM_MOUNTS:
        return True
    return any(mp.startswith(prefix) for prefix in SYSTEM_MOUNT_PREFIXES)


def _node_mountpoints(node: dict) -> list[str]:
    mps: list[str] = []
    if isinstance(node.get("mountpoints"), list):
        for mp in node["mountpoints"]:
            if mp:
                mps.append(str(mp))
    elif node.get("mountpoint"):
        mps.append(str(node["mountpoint"]))
    return mps


def _collect_tree_info(node: dict) -> tuple[list[str], list[dict]]:
    """Return (all_mountpoints, all_descendant_nodes) for a block device."""
    mps = list(_node_mountpoints(node))
    descendants: list[dict] = []
    for child in node.get("children") or []:
        descendants.append(child)
        c_mps, c_desc = _collect_tree_info(child)
        mps.extend(c_mps)
        descendants.extend(c_desc)
    return mps, descendants


def _summarize_contents(dev: dict, descendants: list[dict]) -> str:
    entries: list[str] = []
    disk_fs = (dev.get("fstype") or "").strip()
    disk_label = (dev.get("label") or "").strip()
    if disk_fs:
        pretty_fs = _pretty_fs(disk_fs)
        entries.append(f"{disk_label} ({pretty_fs})" if disk_label else pretty_fs)

    parts = [c for c in descendants if (c.get("type") or "") == "part"]
    for p in parts:
        fs = (p.get("fstype") or "").strip()
        label = (p.get("label") or "").strip()
        if fs:
            pretty_fs = _pretty_fs(fs)
            item = f"{label} ({pretty_fs})" if label else pretty_fs
            if item not in entries:
                entries.append(item)

    if entries:
        return ", ".join(entries[:3]) + ("..." if len(entries) > 3 else "")
    if parts:
        count = len(parts)
        return f"{count} unformatted partition{'s' if count != 1 else ''}"
    return "Empty / Unformatted"


def _pretty_fs(fstype: str) -> str:
    low = fstype.lower()
    mapping = {
        "vfat": "FAT32",
        "fat32": "FAT32",
        "ms-dos fat32": "FAT32",
        "exfat": "exFAT",
        "ntfs": "NTFS",
        "hfsplus": "Mac OS Extended (HFS+)",
        "hfs+": "Mac OS Extended (HFS+)",
        "jhfs+": "Mac OS Extended (HFS+)",
        "apfs": "APFS",
        "ext4": "ext4",
        "iso9660": "ISO image",
        "udf": "UDF image",
        "btrfs": "Btrfs",
        "crypto_luks": "Encrypted",
    }
    return mapping.get(low, fstype)


def is_safe_usb_disk(dev: dict) -> tuple[bool, str]:
    """Strictly check whether an lsblk device dict is a safe removable/USB whole disk."""
    if (dev.get("type") or "").lower() != "disk":
        return False, "Not a whole disk"

    name = (dev.get("name") or "").strip()
    path = (dev.get("path") or (f"/dev/{name}" if name else "")).strip()
    if not name or not path.startswith("/dev/"):
        return False, "Missing device path"

    if any(name.startswith(prefix) for prefix in BLOCKED_NAME_PREFIXES):
        return False, "Virtual or optical device"

    tran = (dev.get("tran") or "").lower()
    subsystems = [s.strip().lower() for s in (dev.get("subsystems") or "").split(":") if s.strip()]
    is_usb = tran == "usb" or ("usb" in subsystems and (bool(dev.get("rm")) or bool(dev.get("hotplug"))))
    if not is_usb:
        return False, "Not a USB drive"

    try:
        size = int(dev.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return False, "Empty drive slot (0 bytes)"

    mps, _ = _collect_tree_info(dev)
    for mp in mps:
        if _is_system_mount(mp):
            return False, f"Holds system mountpoint {mp}"

    return True, ""


def run_lsblk() -> dict:
    """Query block devices via lsblk in JSON format."""
    cols = "NAME,PATH,SIZE,TYPE,RM,HOTPLUG,TRAN,VENDOR,MODEL,SERIAL,MOUNTPOINTS,FSTYPE,LABEL,RO,SUBSYSTEMS"
    cmd = ["lsblk", "-J", "-b", "-o", cols]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except OSError as e:
        raise UsbError(f"Could not run lsblk to list drives: {e}") from e
    if r.returncode != 0:
        cols_old = cols.replace("MOUNTPOINTS", "MOUNTPOINT")
        r = subprocess.run(["lsblk", "-J", "-b", "-o", cols_old], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            raise UsbError(r.stderr.strip() or "Could not list block devices.")
    try:
        return json.loads(r.stdout)
    except ValueError as e:
        raise UsbError(f"Unexpected output from lsblk: {e}") from e


def list_usb_drives(lsblk_data: Optional[dict] = None) -> list[UsbDrive]:
    """Return all safe USB whole-disk drives currently attached."""
    if lsblk_data is None and sys.platform == "darwin":
        from usb_macos import list_usb_drives_macos
        return list_usb_drives_macos()

    data = lsblk_data if lsblk_data is not None else run_lsblk()
    drives: list[UsbDrive] = []
    for dev in data.get("blockdevices") or []:
        ok, _reason = is_safe_usb_disk(dev)
        if not ok:
            continue
        name = (dev.get("name") or "").strip()
        path = (dev.get("path") or f"/dev/{name}").strip()
        mps, descendants = _collect_tree_info(dev)
        child_paths = []
        for c in descendants:
            cp = (c.get("path") or (f"/dev/{c['name']}" if c.get("name") else "")).strip()
            if cp and cp not in child_paths:
                child_paths.append(cp)
        drives.append(UsbDrive(
            path=path,
            name=name,
            vendor=(dev.get("vendor") or "").strip(),
            model=(dev.get("model") or "").strip(),
            serial=(dev.get("serial") or "").strip(),
            size=int(dev.get("size") or 0),
            read_only=bool(dev.get("ro")),
            mountpoints=mps,
            contents=_summarize_contents(dev, descendants),
            children_paths=child_paths,
        ))
    drives.sort(key=lambda d: d.path)
    return drives


def validate_usb_target(device_path: str, lsblk_data: Optional[dict] = None,
                        allow_readonly: bool = False) -> UsbDrive:
    """Independently verify that device_path is a live, safe USB whole disk."""
    if lsblk_data is None and sys.platform == "darwin":
        from usb_macos import validate_usb_target_macos
        return validate_usb_target_macos(device_path, allow_readonly=allow_readonly)

    if not device_path or not device_path.startswith("/dev/"):
        raise UsbError("Invalid device path. Only USB drives can be selected.")
    canonical = os.path.realpath(device_path) if lsblk_data is None else device_path
    drives = list_usb_drives(lsblk_data)
    match = next((d for d in drives if d.path == canonical or d.path == device_path), None)
    if match is None:
        raise UsbError(
            f"{device_path} is not an available USB drive. Internal system drives "
            "cannot be written to or erased."
        )
    if match.read_only and not allow_readonly:
        raise UsbError(
            f"{match.display_name} ({match.path}) is read-only. "
            "Check whether it has a physical write-protect switch."
        )
    return match


def _find_7z() -> Optional[str]:
    return shutil.which("7zz") or shutil.which("7z")


def parse_7z_slt_entries(output: str) -> list[tuple[str, int, bool]]:
    """Parse `7zz l -slt` output into (path, size_bytes, is_dir) tuples."""
    entries: list[tuple[str, int, bool]] = []
    cur_path = ""
    cur_size = 0
    cur_is_dir = False
    in_listing = False

    def flush() -> None:
        nonlocal cur_path, cur_size, cur_is_dir
        if cur_path:
            entries.append((cur_path, cur_size, cur_is_dir))
        cur_path = ""
        cur_size = 0
        cur_is_dir = False

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line == "----------":
            in_listing = True
            continue
        if not in_listing:
            continue
        if not line:
            flush()
            continue
        if line.startswith("Path = "):
            cur_path = line[7:].replace("\\", "/")
        elif line.startswith("Size = "):
            try:
                cur_size = int(line[7:].strip() or 0)
            except ValueError:
                cur_size = 0
        elif line.startswith("Folder = "):
            cur_is_dir = line[9:].strip() == "+"
        elif line.startswith("Attributes = ") and "D" in line[13:]:
            cur_is_dir = True
    flush()
    return entries


def detect_windows_iso_entries(entries: list[tuple[str, int, bool]]) -> tuple[bool, int, int, list[str], str]:
    """Inspect archive entries to detect Windows installer ISOs.

    Returns (is_windows, wim_size, boot_bytes, boot_paths, wim_path).
    """
    wim_path = ""
    wim_size = 0
    has_bootmgr = False
    has_efi = False
    boot_paths: list[str] = []
    boot_bytes = 0

    for rel_path, size, is_dir in entries:
        low = rel_path.lower().lstrip("/")
        if is_dir:
            continue
        if low in ("sources/install.wim", "sources/install.esd", "sources/install.swm"):
            if size >= wim_size:
                wim_size = size
                wim_path = rel_path
        if low in ("bootmgr", "bootmgr.efi"):
            has_bootmgr = True
            boot_paths.append(rel_path)
            boot_bytes += size
        elif low.startswith("efi/"):
            has_efi = True
            boot_paths.append(rel_path)
            boot_bytes += size
        elif low.startswith("boot/"):
            boot_paths.append(rel_path)
            boot_bytes += size
        elif low == "sources/boot.wim":
            boot_paths.append(rel_path)
            boot_bytes += size

    is_windows = bool(wim_path) and (has_bootmgr or has_efi)
    return is_windows, wim_size, boot_bytes, boot_paths, wim_path


def _probe_iso_with_7z(path: str) -> tuple[bool, int, int, list[str], str]:
    sevenz = _find_7z()
    if not sevenz:
        return False, 0, 0, [], ""
    try:
        r = subprocess.run(
            [sevenz, "l", "-slt", path],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, 0, 0, [], ""
    if r.returncode != 0:
        return False, 0, 0, [], ""
    entries = parse_7z_slt_entries(r.stdout)
    return detect_windows_iso_entries(entries)


def inspect_image(path: str, probe_contents: bool = True) -> ImageInfo:
    """Validate and inspect an ISO, IMG, or Apple DMG image file."""
    if not path:
        raise UsbError("No disk image selected.")
    if not os.path.exists(path):
        raise UsbError(f"The image file does not exist: {path}")
    if not os.path.isfile(path):
        raise UsbError(f"Not a regular file: {path}")
    try:
        size = os.path.getsize(path)
    except OSError as e:
        raise UsbError(f"Cannot read image file: {e}") from e
    if size <= 0:
        raise UsbError("The selected image file is empty (0 bytes).")

    try:
        with open(path, "rb") as f:
            head = f.read(65536)
            tail = b""
            if size >= 512:
                f.seek(size - 512)
                tail = f.read(512)
    except OSError as e:
        raise UsbError(f"Cannot open image file for reading: {e}") from e

    is_iso9660 = len(head) >= 32840 and head[32769:32774] == b"CD001"
    is_udf = (b"BEA01" in head[32768:65536]) and (b"NSR02" in head[32768:65536] or b"NSR03" in head[32768:65536])
    volume_id = ""
    if is_iso9660:
        raw_vol = head[32808:32840]
        volume_id = raw_vol.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()

    has_mbr = len(head) >= 512 and head[510:512] == b"\x55\xaa"
    has_gpt = len(head) >= 520 and head[512:520] == b"EFI PART"
    is_hybrid_bootable = has_mbr or has_gpt

    is_udif_dmg = len(tail) >= 4 and tail[:4] == b"koly"
    is_dmg = is_udif_dmg or path.lower().endswith(".dmg")

    is_windows = False
    wim_size = 0
    boot_bytes = 0
    boot_paths: list[str] = []
    wim_path = ""
    if probe_contents and (is_iso9660 or is_udf or path.lower().endswith(".iso")):
        is_windows, wim_size, boot_bytes, boot_paths, wim_path = _probe_iso_with_7z(path)

    return ImageInfo(
        path=os.path.abspath(path),
        name=os.path.basename(path),
        size=size,
        is_iso9660=is_iso9660,
        is_hybrid_bootable=is_hybrid_bootable,
        volume_id=volume_id,
        is_udf=is_udf,
        is_dmg=is_dmg,
        is_udif_dmg=is_udif_dmg,
        is_windows_iso=is_windows,
        windows_wim_size=wim_size,
        windows_boot_bytes=boot_bytes,
        windows_boot_paths=boot_paths,
        windows_wim_path=wim_path,
    )


def compute_windows_boot_mib(image: ImageInfo) -> int:
    """Calculate the FAT32 UEFI boot partition size in MiB for a Windows ISO."""
    if image.windows_boot_bytes > 0:
        needed = int((image.windows_boot_bytes * 1.4) / (1024 * 1024)) + 256
        return max(1024, min(2048, needed))
    return 1536


def resolve_write_mode(mode_choice: str, image: ImageInfo) -> str:
    mode = (mode_choice or "auto").strip().lower()
    if mode not in VALID_WRITE_MODES:
        raise UsbError(f"Unsupported write mode: {mode_choice}")
    if mode == "auto":
        return "windows" if image.is_windows_iso else "raw"
    return mode


def check_image_fits(image: ImageInfo, drive: UsbDrive, write_mode: str = "raw") -> None:
    if write_mode == "windows":
        boot_mib = compute_windows_boot_mib(image)
        needed = image.size + (boot_mib + 64) * 1024 * 1024
        if needed > drive.size:
            raise UsbError(
                f"The Windows ISO {image.name} ({image.size_text}) plus its UEFI boot partition "
                f"needs about {format_size(needed)}, which is larger than "
                f"{drive.display_name} ({drive.size_text}). Use a larger USB drive."
            )
        return
    if image.size > drive.size:
        raise UsbError(
            f"The image {image.name} ({image.size_text}) is larger than "
            f"{drive.display_name} ({drive.size_text}). Use a larger USB drive."
        )


def resolve_filesystem(fs_choice: str, drive_size: int) -> str:
    choice = (fs_choice or "auto").strip().lower()
    if choice not in VALID_FILESYSTEMS:
        raise UsbError(f"Unsupported filesystem: {fs_choice}")
    if choice == "auto":
        return "fat32" if drive_size <= FAT32_AUTO_LIMIT else "exfat"
    return choice


def sanitize_label(label: str, fs: str) -> str:
    """Clean a drive label to match filesystem rules and prevent CLI flag issues."""
    fs = fs.lower()
    cleaned = "".join(ch for ch in (label or "") if ch.isprintable()).strip()
    if fs == "fat32":
        cleaned = re.sub(r"[^A-Za-z0-9 _-]", "", cleaned).upper()
        cleaned = cleaned.lstrip("-").strip()[:11].strip()
        return cleaned or "USB_DRIVE"
    if fs == "exfat":
        cleaned = re.sub(r'[<>:"/\\|?*]', "", cleaned)
        cleaned = cleaned.lstrip("-").strip()[:11].strip()
        return cleaned or "USB_DRIVE"
    if fs == "ntfs":
        cleaned = cleaned.lstrip("-").strip()[:32].strip()
        return cleaned or "USB Drive"
    if fs in ("hfsplus", "apfs"):
        cleaned = re.sub(r"[:/]", "", cleaned)
        cleaned = cleaned.lstrip("-").strip()[:27].strip()
        return cleaned or "USB Drive"
    if fs == "ext4":
        cleaned = cleaned.lstrip("-").strip()[:16].strip()
        return cleaned or "USB_DRIVE"
    raise UsbError(f"Unsupported filesystem: {fs}")


def partition_scheme_for_size(drive_size: int, fs: str = "") -> str:
    """Use GPT for Mac filesystems (HFS+/APFS) and drives over 2 TiB; MBR otherwise."""
    if fs.lower() in ("hfsplus", "apfs"):
        return "gpt"
    return "gpt" if drive_size > MBR_MAX_BYTES else "dos"


def sfdisk_script(scheme: str, fs: str) -> str:
    """Build a single full-disk 1 MiB-aligned partition script for sfdisk."""
    fs = fs.lower()
    if scheme == "dos":
        type_map = {
            "fat32": "c",   # W95 FAT32 (LBA)
            "exfat": "7",   # HPFS/NTFS/exFAT
            "ntfs": "7",    # HPFS/NTFS/exFAT
            "ext4": "83",   # Linux
        }
        if fs not in type_map:
            raise UsbError(f"{_pretty_fs(fs)} requires a GPT partition table.")
        return f"label: dos\n2048,,{type_map[fs]}\n"
    if scheme == "gpt":
        type_map = {
            "fat32": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "exfat": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "ntfs": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "hfsplus": "48465300-0000-11AA-AA11-00306543ECAC",
            "apfs": "7C3457EF-0000-11AA-AA11-00306543ECAC",
            "ext4": "0FC63DAF-8483-4772-8E79-3D69D8477DE4",
        }
        if fs not in type_map:
            raise UsbError(f"Unsupported filesystem: {fs}")
        return f"label: gpt\n2048,,{type_map[fs]}\n"
    raise UsbError(f"Unsupported partition scheme: {scheme}")


def windows_usb_sfdisk_script(drive_size_bytes: int, boot_part_mib: int = 1536) -> str:
    """Create a 2-partition Windows installer layout:
      Partition 1: NTFS (holds all Windows files including >4 GB install.wim, active for BIOS)
      Partition 2: FAT32 EFI System Partition (holds Microsoft-signed UEFI bootloader & boot.wim)
    """
    total_sectors = drive_size_bytes // 512
    boot_sectors = boot_part_mib * 2048  # 1 MiB = 2048 x 512B sectors
    margin_sectors = 4096                # 2 MiB end safety margin (covers backup GPT too)
    ntfs_sectors = total_sectors - 2048 - boot_sectors - margin_sectors
    if ntfs_sectors <= 2048:
        raise UsbError("The USB drive is too small for a Windows installer layout.")

    if drive_size_bytes > MBR_MAX_BYTES:
        return (
            "label: gpt\n"
            f"2048,{ntfs_sectors},EBD0A0A2-B9E5-4433-87C0-68B6B72699C7\n"
            f",{boot_sectors},C12A7328-F81F-11D2-BA4B-00A0C93EC93B\n"
        )
    return (
        "label: dos\n"
        f"2048,{ntfs_sectors},7,*\n"
        f",{boot_sectors},ef\n"
    )


def mkfs_command(fs: str, part_path: str, label: str) -> list[str]:
    fs = fs.lower()
    clean = sanitize_label(label, fs)
    if fs == "fat32":
        return ["mkfs.vfat", "-F", "32", "-n", clean, part_path]
    if fs == "exfat":
        return ["mkfs.exfat", "-L", clean, part_path]
    if fs == "ntfs":
        return ["mkfs.ntfs", "--quick", "--cluster-size", "4096", "--label", clean, part_path]
    if fs == "hfsplus":
        return ["mkfs.hfsplus", "-v", clean, part_path]
    if fs == "apfs":
        raise UsbError(
            "APFS formatting is only supported on macOS. "
            "On Linux, choose Mac OS Extended (HFS+) or exFAT for Mac drives."
        )
    if fs == "ext4":
        return ["mkfs.ext4", "-F", "-L", clean, part_path]
    raise UsbError(f"Unsupported filesystem: {fs}")


def partition_path(disk_path: str, number: int = 1) -> str:
    if disk_path and disk_path[-1].isdigit():
        return f"{disk_path}p{number}"
    return f"{disk_path}{number}"


def first_partition_path(disk_path: str) -> str:
    return partition_path(disk_path, 1)


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError("Operation cancelled.")


def _emit(emit: Optional[Callable[[dict], None]], **fields) -> None:
    if emit is not None:
        emit(fields)


def _run_cmd(cmd: list[str], stdin_text: Optional[str] = None,
             cancel_event: Optional[threading.Event] = None,
             check: bool = True) -> subprocess.CompletedProcess:
    """Run an external command without a shell, supporting cancellation."""
    _check_cancel(cancel_event)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as e:
        raise UsbError(f"Required system tool is missing: {cmd[0]}") from e
    except OSError as e:
        raise UsbError(f"Could not start {cmd[0]}: {e}") from e

    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except OSError:
            pass

    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise CancelledError("Operation cancelled.")
        time.sleep(0.1)

    stdout = proc.stdout.read() if proc.stdout else ""
    stderr = proc.stderr.read() if proc.stderr else ""
    res = subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    if check and res.returncode != 0:
        msg = (stderr.strip() or stdout.strip() or f"{cmd[0]} exited with code {res.returncode}")
        raise UsbError(msg)
    return res


def _udev_settle() -> None:
    if shutil.which("udevadm"):
        subprocess.run(["udevadm", "settle", "--timeout=10"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _flush_block_buffers(device_path: str) -> None:
    if shutil.which("blockdev"):
        subprocess.run(["blockdev", "--flushbufs", device_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _reread_partition_table(device_path: str) -> None:
    if shutil.which("blockdev"):
        subprocess.run(["blockdev", "--rereadpt", device_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _udev_settle()


def unmount_drive_partitions(drive: UsbDrive) -> None:
    """Unmount every mounted partition (and the disk itself if directly mounted)."""
    live = validate_usb_target(drive.path, allow_readonly=True)
    targets = list(reversed(live.children_paths)) + [live.path]
    mounted = sorted(set(live.mountpoints), key=len, reverse=True)
    for mp in mounted:
        if _is_system_mount(mp):
            raise UsbError(f"Refusing to unmount system path: {mp}")
        r = subprocess.run(["umount", mp], capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            err = r.stderr.strip()
            if "not mounted" not in err.lower():
                raise UsbError(
                    f"Could not unmount {mp}. Close any files or folders open on the USB drive "
                    f"and try again. ({err})"
                )
    for node in targets:
        r = subprocess.run(["findmnt", "-rn", "-S", node, "-o", "TARGET"],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            mp = line.strip()
            if not mp:
                continue
            if _is_system_mount(mp):
                raise UsbError(f"Refusing to unmount system path: {mp}")
            u = subprocess.run(["umount", mp], capture_output=True, text=True, timeout=15)
            if u.returncode != 0 and "not mounted" not in u.stderr.lower():
                raise UsbError(
                    f"Could not unmount {mp}. Close any files open on the USB drive and try again."
                )
    _udev_settle()


def write_image_to_target(
    image_path: str,
    target_path: str,
    image_size: int,
    verify: bool = True,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    is_block_device: bool = True,
) -> dict:
    """Write image_path raw bytes to target_path with accurate progress and optional SHA-256 verification."""
    src_hash = hashlib.sha256()
    written = 0
    since_sync = 0
    start_time = time.monotonic()
    last_emit = 0.0

    _emit(emit, phase="write", percent=0, written=0, total=image_size,
          speed_mb=0.0, eta="", message="Writing image to USB drive...")

    out_fd = os.open(target_path, os.O_WRONLY)
    try:
        with open(image_path, "rb") as src:
            while True:
                _check_cancel(cancel_event)
                chunk = src.read(CHUNK_SIZE)
                if not chunk:
                    break
                src_hash.update(chunk)
                view = memoryview(chunk)
                offset = 0
                while offset < len(view):
                    _check_cancel(cancel_event)
                    n = os.write(out_fd, view[offset:])
                    if n <= 0:
                        raise UsbError("Write to USB drive stopped unexpectedly.")
                    offset += n
                written += len(chunk)
                since_sync += len(chunk)

                if since_sync >= SYNC_INTERVAL_BYTES:
                    if hasattr(os, "fdatasync"):
                        os.fdatasync(out_fd)
                    else:
                        os.fsync(out_fd)
                    since_sync = 0

                now = time.monotonic()
                if now - last_emit >= 0.25 or written >= image_size:
                    elapsed = max(0.001, now - start_time)
                    speed = written / elapsed
                    speed_mb = speed / (1000 * 1000)
                    eta = format_duration((image_size - written) / speed) if speed > 0 else ""
                    pct = min(100, int((written * 100) / image_size)) if image_size else 100
                    _emit(
                        emit, phase="write", percent=pct, written=written, total=image_size,
                        speed_mb=round(speed_mb, 1), eta=eta,
                        message=f"Writing: {pct}% ({speed_mb:.1f} MB/s{', ' + eta if eta else ''})",
                    )
                    last_emit = now

        _check_cancel(cancel_event)
        _emit(emit, phase="sync", percent=100, written=written, total=image_size,
              speed_mb=0.0, eta="", message="Finishing write and syncing data. Do not unplug yet...")
        os.fsync(out_fd)
    finally:
        os.close(out_fd)

    if is_block_device:
        subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _flush_block_buffers(target_path)

    verified = False
    if verify:
        _check_cancel(cancel_event)
        dst_hash = hashlib.sha256()
        read_bytes = 0
        v_start = time.monotonic()
        last_emit = 0.0
        _emit(emit, phase="verify", percent=0, written=0, total=written,
              speed_mb=0.0, eta="", message="Verifying written data on USB drive...")

        in_fd = os.open(target_path, os.O_RDONLY)
        try:
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(in_fd, 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
            remaining = written
            while remaining > 0:
                _check_cancel(cancel_event)
                to_read = min(CHUNK_SIZE, remaining)
                data = os.read(in_fd, to_read)
                if not data:
                    raise UsbError("USB drive ended before verification finished.")
                dst_hash.update(data)
                read_bytes += len(data)
                remaining -= len(data)

                now = time.monotonic()
                if now - last_emit >= 0.25 or remaining == 0:
                    elapsed = max(0.001, now - v_start)
                    speed = read_bytes / elapsed
                    speed_mb = speed / (1000 * 1000)
                    eta = format_duration(remaining / speed) if speed > 0 else ""
                    pct = min(100, int((read_bytes * 100) / written)) if written else 100
                    _emit(
                        emit, phase="verify", percent=pct, written=read_bytes, total=written,
                        speed_mb=round(speed_mb, 1), eta=eta,
                        message=f"Verifying: {pct}% ({speed_mb:.1f} MB/s{', ' + eta if eta else ''})",
                    )
                    last_emit = now
        finally:
            os.close(in_fd)

        if dst_hash.hexdigest() != src_hash.hexdigest():
            raise UsbError(
                "Verification failed: the data on the USB drive does not match the image file. "
                "The USB drive may be failing or loose."
            )
        verified = True

    if is_block_device and sys.platform != "darwin":
        _reread_partition_table(target_path)

    return {
        "bytes_written": written,
        "sha256": src_hash.hexdigest(),
        "verified": verified,
    }


def _extract_with_7z_progress(
    sevenz: str,
    image_path: str,
    dest_dir: str,
    emit: Optional[Callable[[dict], None]],
    cancel_event: Optional[threading.Event],
    phase: str,
    label: str,
    extra_args: Optional[list[str]] = None,
) -> None:
    """Run 7zz extraction streaming live progress percentages and supporting cancel."""
    cmd = [sevenz, "x", "-y", "-bsp1", f"-o{dest_dir}", image_path]
    if extra_args:
        cmd.extend(extra_args)

    _check_cancel(cancel_event)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    stderr_buf: list[bytes] = []

    def drain_stderr() -> None:
        if proc.stderr:
            stderr_buf.append(proc.stderr.read())

    t_err = threading.Thread(target=drain_stderr, daemon=True)
    t_err.start()

    buf = b""
    last_pct = -1
    last_emit = 0.0
    pct_re = re.compile(r"(\d{1,3})%")

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                raise CancelledError("Operation cancelled.")

            chunk = proc.stdout.read(256) if proc.stdout else b""
            if not chunk:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            buf += chunk
            matches = pct_re.findall(buf.decode("utf-8", errors="ignore"))
            if matches:
                pct = min(100, int(matches[-1]))
                now = time.monotonic()
                if pct != last_pct and (now - last_emit >= 0.3 or pct == 100):
                    last_pct = pct
                    last_emit = now
                    _emit(emit, phase=phase, percent=pct, message=f"{label}: {pct}%")
            if len(buf) > 1024:
                buf = buf[-256:]
    finally:
        t_err.join(timeout=2)

    rc = proc.wait()
    if rc != 0:
        err_text = b"".join(stderr_buf).decode("utf-8", errors="ignore").strip()
        raise UsbError(err_text or f"Failed extracting ISO files (7zz exit code {rc}).")


def _mount_ntfs(part_path: str, mount_dir: str, cancel_event: Optional[threading.Event]) -> None:
    """Mount an NTFS partition read-write using kernel ntfs3 or ntfs-3g fallback."""
    r = _run_cmd(["mount", "-t", "ntfs3", "-o", "rw", part_path, mount_dir],
                 cancel_event=cancel_event, check=False)
    if r.returncode == 0:
        return
    if shutil.which("ntfs-3g"):
        _run_cmd(["ntfs-3g", "-o", "rw", part_path, mount_dir],
                 cancel_event=cancel_event, check=True)
        return
    _run_cmd(["mount", "-t", "ntfs", "-o", "rw", part_path, mount_dir],
             cancel_event=cancel_event, check=True)


def write_windows_iso_to_usb(
    device_path: str,
    image_path: str,
    verify: bool = True,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Write a Windows 10/11 ISO to USB using NTFS (full install.wim >4 GB + BIOS boot)
    plus a FAT32 EFI System Partition (Microsoft-signed UEFI Secure Boot)."""
    if sys.platform == "darwin":
        from usb_macos import write_windows_iso_to_usb_macos
        return write_windows_iso_to_usb_macos(
            device_path, image_path, verify=verify, emit=emit, cancel_event=cancel_event
        )

    sevenz = _find_7z()
    if not sevenz:
        raise UsbError("7zz is required to extract Windows ISO files onto NTFS.")

    drive = validate_usb_target(device_path)
    image = inspect_image(image_path, probe_contents=True)
    check_image_fits(image, drive, write_mode="windows")

    boot_mib = compute_windows_boot_mib(image)
    vol_label = sanitize_label(image.volume_id or "WIN_INSTALL", "ntfs")

    _emit(emit, phase="unmount", percent=0, message=f"Unmounting {drive.display_name}...")
    unmount_drive_partitions(drive)

    _emit(emit, phase="wipe", percent=5, message="Clearing old partition tables and signatures...")
    for child in reversed(drive.children_paths):
        if os.path.exists(child):
            _run_cmd(["wipefs", "--all", "--force", child], cancel_event=cancel_event, check=False)
    _run_cmd(["wipefs", "--all", "--force", drive.path], cancel_event=cancel_event, check=False)
    zero_regions(drive.path, drive.size, full_erase=False, emit=None, cancel_event=cancel_event)
    _udev_settle()

    _emit(emit, phase="partition", percent=10,
          message="Creating NTFS data partition and FAT32 UEFI boot partition...")
    script = windows_usb_sfdisk_script(drive.size, boot_mib)
    _run_cmd(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", drive.path],
             stdin_text=script, cancel_event=cancel_event, check=True)
    _reread_partition_table(drive.path)

    ntfs_part = partition_path(drive.path, 1)
    efi_part = partition_path(drive.path, 2)
    _wait_for_partition(ntfs_part)
    _wait_for_partition(efi_part)

    _run_cmd(["wipefs", "--all", "--force", ntfs_part], cancel_event=cancel_event, check=False)
    _run_cmd(["wipefs", "--all", "--force", efi_part], cancel_event=cancel_event, check=False)

    _emit(emit, phase="format", percent=15, message=f"Formatting NTFS partition ({vol_label})...")
    _run_cmd(mkfs_command("ntfs", ntfs_part, vol_label), cancel_event=cancel_event, check=True)
    _emit(emit, phase="format", percent=20, message="Formatting FAT32 UEFI boot partition...")
    _run_cmd(mkfs_command("fat32", efi_part, "UEFI_BOOT"), cancel_event=cancel_event, check=True)

    # Write Windows Legacy BIOS MBR + NTFS partition boot record when using MBR
    if drive.size <= MBR_MAX_BYTES and shutil.which("ms-sys"):
        _run_cmd(["ms-sys", "-7", drive.path], cancel_event=cancel_event, check=False)
        _run_cmd(["ms-sys", "-n", ntfs_part], cancel_event=cancel_event, check=False)

    _udev_settle()

    with tempfile.TemporaryDirectory(prefix="usb-utility-win-") as tmp:
        ntfs_mnt = os.path.join(tmp, "ntfs")
        efi_mnt = os.path.join(tmp, "efi")
        os.makedirs(ntfs_mnt)
        os.makedirs(efi_mnt)
        mounted_ntfs = False
        mounted_efi = False
        try:
            _mount_ntfs(ntfs_part, ntfs_mnt, cancel_event)
            mounted_ntfs = True
            _run_cmd(["mount", "-t", "vfat", "-o", "rw,utf8", efi_part, efi_mnt],
                     cancel_event=cancel_event, check=True)
            mounted_efi = True

            _emit(emit, phase="write", percent=0,
                  message="Copying Windows installer files to NTFS partition...")
            _extract_with_7z_progress(
                sevenz, image.path, ntfs_mnt, emit, cancel_event,
                phase="write", label="Writing Windows files (NTFS)",
            )

            _emit(emit, phase="bootfiles", percent=90,
                  message="Copying UEFI boot files to FAT32 boot partition...")
            if image.windows_boot_paths:
                listfile = os.path.join(tmp, "bootfiles.txt")
                with open(listfile, "w", encoding="utf-8") as lf:
                    for bp in image.windows_boot_paths:
                        lf.write(bp + "\n")
                _extract_with_7z_progress(
                    sevenz, image.path, efi_mnt, emit, cancel_event,
                    phase="bootfiles", label="Writing UEFI boot files",
                    extra_args=[f"@{listfile}"],
                )
            else:
                # Fallback if image was forced into Windows mode without pre-parsed paths
                _extract_with_7z_progress(
                    sevenz, image.path, efi_mnt, emit, cancel_event,
                    phase="bootfiles", label="Writing UEFI boot files",
                    extra_args=["efi", "boot", "bootmgr", "bootmgr.efi", "sources/boot.wim"],
                )

            _emit(emit, phase="sync", percent=100,
                  message="Syncing NTFS and UEFI boot files to USB drive. Do not unplug yet...")
            subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            verified = False
            if verify:
                _emit(emit, phase="verify", percent=50,
                      message="Verifying Windows NTFS and UEFI boot files...")
                # Check that the large install image (if known) exists on NTFS with exact expected size
                if image.windows_wim_path:
                    written_wim = os.path.join(ntfs_mnt, image.windows_wim_path)
                    if not os.path.isfile(written_wim):
                        raise UsbError(f"Verification failed: {image.windows_wim_path} is missing on the USB drive.")
                    if image.windows_wim_size and os.path.getsize(written_wim) != image.windows_wim_size:
                        raise UsbError(
                            "Verification failed: the Windows install image size on the USB drive "
                            "does not match the ISO."
                        )
                # Confirm UEFI bootloader exists on FAT32 partition
                efi_found = False
                for root, _dirs, files in os.walk(efi_mnt):
                    if any(fn.lower().endswith(".efi") for fn in files):
                        efi_found = True
                        break
                if not efi_found:
                    raise UsbError(
                        "Verification warning: no UEFI .efi boot file was found on the boot partition."
                    )
                verified = True
        finally:
            if mounted_efi:
                subprocess.run(["umount", efi_mnt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if mounted_ntfs:
                subprocess.run(["umount", ntfs_mnt], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    if verify and shutil.which("ntfsfix"):
        _emit(emit, phase="verify", percent=90, message="Checking NTFS filesystem integrity...")
        r = _run_cmd(["ntfsfix", "--no-action", ntfs_part], cancel_event=cancel_event, check=False)
        if r.returncode != 0:
            # Clear dirty flag if needed and re-check
            _run_cmd(["ntfsfix", "--clear-dirty", ntfs_part], cancel_event=cancel_event, check=False)
            _run_cmd(["ntfsfix", "--no-action", ntfs_part], cancel_event=cancel_event, check=True)

    _udev_settle()
    return {
        "device": drive.path,
        "drive_name": drive.display_name,
        "image_name": image.name,
        "bytes_written": image.size,
        "verified": verify,
        "mode": "windows",
        "ntfs_partition": ntfs_part,
        "efi_partition": efi_part,
    }


def write_iso_to_usb(
    device_path: str,
    image_path: str,
    verify: bool = True,
    write_mode: str = "auto",
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """End-to-end safe image writer for a real USB block device (runs as root)."""
    if sys.platform == "darwin":
        from usb_macos import write_iso_to_usb_macos
        return write_iso_to_usb_macos(
            device_path, image_path, verify=verify, write_mode=write_mode,
            emit=emit, cancel_event=cancel_event,
        )

    drive = validate_usb_target(device_path)
    image = inspect_image(image_path, probe_contents=True)
    effective_mode = resolve_write_mode(write_mode, image)

    if effective_mode == "windows":
        return write_windows_iso_to_usb(
            device_path, image_path, verify=verify, emit=emit, cancel_event=cancel_event
        )

    # Handle compressed Apple UDIF .dmg images via dmg2img before raw flashing
    if image.is_udif_dmg:
        dmg2img = shutil.which("dmg2img")
        if not dmg2img:
            raise UsbError(
                "This is a compressed Apple .dmg image, and dmg2img is not installed to convert it."
            )
        with tempfile.TemporaryDirectory(prefix="usb-utility-dmg-") as tmp:
            raw_path = os.path.join(tmp, "converted.img")
            _emit(emit, phase="convert", percent=0,
                  message=f"Converting Apple disk image {image.name} to raw format...")
            _run_cmd([dmg2img, "-i", image.path, "-o", raw_path],
                     cancel_event=cancel_event, check=True)
            raw_info = inspect_image(raw_path, probe_contents=False)
            check_image_fits(raw_info, drive, write_mode="raw")
            _emit(emit, phase="unmount", percent=0, message=f"Unmounting {drive.display_name}...")
            unmount_drive_partitions(drive)
            result = write_image_to_target(
                raw_path, drive.path, raw_info.size,
                verify=verify, emit=emit, cancel_event=cancel_event, is_block_device=True,
            )
            result["device"] = drive.path
            result["drive_name"] = drive.display_name
            result["image_name"] = image.name
            result["mode"] = "raw"
            return result

    check_image_fits(image, drive, write_mode="raw")

    _emit(emit, phase="unmount", percent=0, message=f"Unmounting {drive.display_name}...")
    unmount_drive_partitions(drive)

    result = write_image_to_target(
        image.path,
        drive.path,
        image.size,
        verify=verify,
        emit=emit,
        cancel_event=cancel_event,
        is_block_device=True,
    )
    result["device"] = drive.path
    result["drive_name"] = drive.display_name
    result["image_name"] = image.name
    result["mode"] = "raw"
    return result


def zero_regions(
    target_path: str,
    total_size: int,
    full_erase: bool = False,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Zero either header+trailer regions (fast factory reset) or the full drive."""
    zeros = b"\x00" * CHUNK_SIZE
    fd = os.open(target_path, os.O_WRONLY)
    try:
        if full_erase:
            written = 0
            since_sync = 0
            start = time.monotonic()
            last_emit = 0.0
            _emit(emit, phase="erase", percent=0, message="Erasing entire USB drive with zeros...")
            while written < total_size:
                _check_cancel(cancel_event)
                to_write = min(CHUNK_SIZE, total_size - written)
                buf = zeros if to_write == CHUNK_SIZE else memoryview(zeros)[:to_write]
                offset = 0
                while offset < to_write:
                    _check_cancel(cancel_event)
                    n = os.write(fd, buf[offset:])
                    if n <= 0:
                        raise UsbError("Failed while erasing USB drive.")
                    offset += n
                written += to_write
                since_sync += to_write
                if since_sync >= SYNC_INTERVAL_BYTES:
                    if hasattr(os, "fdatasync"):
                        os.fdatasync(fd)
                    else:
                        os.fsync(fd)
                    since_sync = 0
                now = time.monotonic()
                if now - last_emit >= 0.25 or written >= total_size:
                    elapsed = max(0.001, now - start)
                    speed = written / elapsed
                    speed_mb = speed / (1000 * 1000)
                    eta = format_duration((total_size - written) / speed) if speed > 0 else ""
                    pct = min(100, int((written * 100) / total_size)) if total_size else 100
                    _emit(
                        emit, phase="erase", percent=pct, written=written, total=total_size,
                        speed_mb=round(speed_mb, 1), eta=eta,
                        message=f"Erasing: {pct}% ({speed_mb:.1f} MB/s{', ' + eta if eta else ''})",
                    )
                    last_emit = now
        else:
            def write_zeros_exact(count: int) -> None:
                rem = count
                while rem > 0:
                    _check_cancel(cancel_event)
                    step = min(CHUNK_SIZE, rem)
                    view = memoryview(zeros)[:step]
                    offset = 0
                    while offset < step:
                        _check_cancel(cancel_event)
                        n = os.write(fd, view[offset:])
                        if n <= 0:
                            raise UsbError("Failed while wiping USB drive headers.")
                        offset += n
                    rem -= step

            head_len = min(FAST_WIPE_HEAD_BYTES, total_size)
            write_zeros_exact(head_len)
            if total_size > head_len:
                tail_len = min(FAST_WIPE_TAIL_BYTES, total_size - head_len)
                os.lseek(fd, total_size - tail_len, os.SEEK_SET)
                write_zeros_exact(tail_len)
        os.fsync(fd)
    finally:
        os.close(fd)


def _wait_for_partition(part_path: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(part_path):
            return
        _udev_settle()
        time.sleep(0.25)
    raise UsbError(f"Timed out waiting for new partition {part_path} to appear.")


def restore_usb_factory(
    device_path: str,
    fs_choice: str = "auto",
    label: str = "USB_DRIVE",
    full_erase: bool = False,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Restore a USB drive to a clean factory partition table and single empty volume."""
    if sys.platform == "darwin":
        from usb_macos import restore_usb_factory_macos
        return restore_usb_factory_macos(
            device_path, fs_choice=fs_choice, label=label, full_erase=full_erase,
            emit=emit, cancel_event=cancel_event,
        )

    drive = validate_usb_target(device_path)
    fs = resolve_filesystem(fs_choice, drive.size)
    if fs == "apfs":
        raise UsbError(
            "APFS formatting is only supported on macOS. "
            "On Linux, choose Mac OS Extended (HFS+) or exFAT for Mac drives."
        )
    clean_label = sanitize_label(label, fs)
    scheme = partition_scheme_for_size(drive.size, fs)

    _emit(emit, phase="unmount", percent=5, message=f"Unmounting {drive.display_name}...")
    unmount_drive_partitions(drive)

    _emit(emit, phase="wipe", percent=15, message="Clearing old partition tables and ISO signatures...")
    for child in reversed(drive.children_paths):
        if os.path.exists(child):
            _run_cmd(["wipefs", "--all", "--force", child], cancel_event=cancel_event, check=False)
    _run_cmd(["wipefs", "--all", "--force", drive.path], cancel_event=cancel_event, check=False)

    if full_erase:
        zero_regions(drive.path, drive.size, full_erase=True, emit=emit, cancel_event=cancel_event)
    else:
        _emit(emit, phase="erase", percent=35, message="Wiping boot sectors and backup partition headers...")
        zero_regions(drive.path, drive.size, full_erase=False, emit=emit, cancel_event=cancel_event)

    _udev_settle()
    _check_cancel(cancel_event)

    _emit(emit, phase="partition", percent=60, message="Creating a fresh factory partition table...")
    script = sfdisk_script(scheme, fs)
    _run_cmd(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", drive.path],
             stdin_text=script, cancel_event=cancel_event, check=True)
    _reread_partition_table(drive.path)

    part_path = first_partition_path(drive.path)
    _wait_for_partition(part_path)
    _run_cmd(["wipefs", "--all", "--force", part_path], cancel_event=cancel_event, check=False)

    _emit(emit, phase="format", percent=80,
          message=f"Formatting partition as {_pretty_fs(fs)} named {clean_label}...")
    _run_cmd(mkfs_command(fs, part_path, clean_label), cancel_event=cancel_event, check=True)

    _emit(emit, phase="sync", percent=95, message="Syncing and verifying filesystem...")
    subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if fs == "ntfs" and shutil.which("ntfsfix"):
        _run_cmd(["ntfsfix", "--no-action", part_path], cancel_event=cancel_event, check=False)
    _udev_settle()

    return {
        "device": drive.path,
        "drive_name": drive.display_name,
        "partition": part_path,
        "filesystem": fs,
        "filesystem_label": _pretty_fs(fs),
        "label": clean_label,
        "scheme": "GPT" if scheme == "gpt" else "MBR",
    }


def eject_usb_drive(device_path: str) -> str:
    """Safely unmount and power off a USB drive."""
    if sys.platform == "darwin":
        from usb_macos import eject_usb_drive_macos
        return eject_usb_drive_macos(device_path)

    drive = validate_usb_target(device_path, allow_readonly=True)
    if not shutil.which("udisksctl"):
        raise UsbError("udisksctl is not installed, so safe eject is unavailable.")

    nodes = list(reversed(drive.children_paths)) + [drive.path]
    for node in nodes:
        r = subprocess.run(["findmnt", "-rn", "-S", node, "-o", "TARGET"],
                           capture_output=True, text=True, timeout=10)
        if r.stdout.strip():
            u = subprocess.run(["udisksctl", "unmount", "-b", node],
                               capture_output=True, text=True, timeout=15)
            if u.returncode != 0 and "not mounted" not in u.stderr.lower():
                raise UsbError(
                    f"Could not unmount {drive.display_name}. Close any files open on it "
                    f"and try again. ({u.stderr.strip()})"
                )

    p = subprocess.run(["udisksctl", "power-off", "-b", drive.path],
                       capture_output=True, text=True, timeout=15)
    if p.returncode != 0:
        raise UsbError(p.stderr.strip() or f"Could not power off {drive.display_name}.")
    return f"{drive.display_name} safely ejected. You can unplug it now."
