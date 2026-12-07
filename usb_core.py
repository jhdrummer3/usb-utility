#!/usr/bin/env python3
"""Core logic for USB Utility: safe USB drive discovery, ISO inspection,
verified ISO writing, factory restore, and safe ejection."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Optional

CHUNK_SIZE = 4 * 1024 * 1024            # 4 MiB write/verify chunks
SYNC_INTERVAL_BYTES = 16 * 1024 * 1024  # fdatasync every 16 MiB for honest progress
FAST_WIPE_HEAD_BYTES = 16 * 1024 * 1024 # wipe MBR, primary GPT, ISO9660, bootloaders
FAST_WIPE_TAIL_BYTES = 4 * 1024 * 1024  # wipe secondary/backup GPT at end of drive
FAT32_AUTO_LIMIT = 32 * 1000 * 1000 * 1000   # 32 GB decimal -> FAT32; larger -> exFAT
MBR_MAX_BYTES = 2 * (1024 ** 4)              # 2 TiB -> GPT above this

VALID_FILESYSTEMS = ("auto", "fat32", "exfat", "ntfs", "ext4")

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

    @property
    def size_text(self) -> str:
        return format_size(self.size)

    @property
    def note(self) -> str:
        vol = f" ({self.volume_id})" if self.volume_id else ""
        if self.is_iso9660 and self.is_hybrid_bootable:
            return f"Bootable ISO image{vol}"
        if self.is_iso9660:
            return (
                f"ISO image{vol}. Note: this ISO does not have a hybrid USB boot "
                "header, so some computers may not boot from it."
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
    # Check whole-disk filesystem first (e.g., hybrid ISO9660 or superfloppy FAT)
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
        "exfat": "exFAT",
        "ntfs": "NTFS",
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
        # Fallback for older util-linux without MOUNTPOINTS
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


def inspect_image(path: str) -> ImageInfo:
    """Validate and inspect an ISO or raw disk image file."""
    if not path:
        raise UsbError("No ISO image selected.")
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
    except OSError as e:
        raise UsbError(f"Cannot open image file for reading: {e}") from e

    # ISO-9660 Primary Volume Descriptor at sector 16 (offset 32768): byte 0 == 0x01, bytes 1..6 == b"CD001"
    is_iso9660 = len(head) >= 32840 and head[32769:32774] == b"CD001"
    volume_id = ""
    if is_iso9660:
        raw_vol = head[32808:32840]
        volume_id = raw_vol.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()

    has_mbr = len(head) >= 512 and head[510:512] == b"\x55\xaa"
    has_gpt = len(head) >= 520 and head[512:520] == b"EFI PART"
    is_hybrid_bootable = has_mbr or has_gpt

    return ImageInfo(
        path=os.path.abspath(path),
        name=os.path.basename(path),
        size=size,
        is_iso9660=is_iso9660,
        is_hybrid_bootable=is_hybrid_bootable,
        volume_id=volume_id,
    )


def check_image_fits(image: ImageInfo, drive: UsbDrive) -> None:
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
    if fs == "ext4":
        cleaned = cleaned.lstrip("-").strip()[:16].strip()
        return cleaned or "USB_DRIVE"
    raise UsbError(f"Unsupported filesystem: {fs}")


def partition_scheme_for_size(drive_size: int) -> str:
    """Use MBR (dos) up to 2 TiB for maximum factory compatibility; GPT above 2 TiB."""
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
        ptype = type_map[fs]
        return f"label: dos\n2048,,{ptype}\n"
    if scheme == "gpt":
        type_map = {
            "fat32": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "exfat": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "ntfs": "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7",
            "ext4": "0FC63DAF-8483-4772-8E79-3D69D8477DE4",
        }
        ptype = type_map[fs]
        return f"label: gpt\n2048,,{ptype}\n"
    raise UsbError(f"Unsupported partition scheme: {scheme}")


def mkfs_command(fs: str, part_path: str, label: str) -> list[str]:
    fs = fs.lower()
    clean = sanitize_label(label, fs)
    if fs == "fat32":
        return ["mkfs.vfat", "-F", "32", "-n", clean, part_path]
    if fs == "exfat":
        return ["mkfs.exfat", "-L", clean, part_path]
    if fs == "ntfs":
        return ["mkfs.ntfs", "-Q", "-L", clean, part_path]
    if fs == "ext4":
        return ["mkfs.ext4", "-F", "-L", clean, part_path]
    raise UsbError(f"Unsupported filesystem: {fs}")


def first_partition_path(disk_path: str) -> str:
    if disk_path and disk_path[-1].isdigit():
        return f"{disk_path}p1"
    return f"{disk_path}1"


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
    # Refresh live info to ensure we catch anything auto-mounted right before the operation
    live = validate_usb_target(drive.path, allow_readonly=True)
    targets = list(reversed(live.children_paths)) + [live.path]
    # Also check mountpoints directly in reverse depth order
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
    # Catch any remaining mounted device nodes by path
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
                    os.fdatasync(out_fd)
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
                "Verification failed: the data on the USB drive does not match the ISO file. "
                "The USB drive may be failing or loose."
            )
        verified = True

    if is_block_device:
        _reread_partition_table(target_path)

    return {
        "bytes_written": written,
        "sha256": src_hash.hexdigest(),
        "verified": verified,
    }


def write_iso_to_usb(
    device_path: str,
    image_path: str,
    verify: bool = True,
    emit: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """End-to-end safe ISO writer for a real USB block device (runs as root)."""
    drive = validate_usb_target(device_path)
    image = inspect_image(image_path)
    check_image_fits(image, drive)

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
                    os.fdatasync(fd)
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

            # Wipe first 16 MiB (MBR, primary GPT, ISO9660, bootloaders, superblocks)
            head_len = min(FAST_WIPE_HEAD_BYTES, total_size)
            write_zeros_exact(head_len)
            # Wipe last 4 MiB (secondary/backup GPT at end of disk)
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
    drive = validate_usb_target(device_path)
    fs = resolve_filesystem(fs_choice, drive.size)
    clean_label = sanitize_label(label, fs)
    scheme = partition_scheme_for_size(drive.size)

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

    _emit(emit, phase="sync", percent=95, message="Syncing data to USB drive...")
    subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
    """Safely unmount and power off a USB drive using UDisks2 (no root password needed)."""
    drive = validate_usb_target(device_path, allow_readonly=True)
    if not shutil.which("udisksctl"):
        raise UsbError("udisksctl is not installed, so safe eject is unavailable.")

    # Unmount any mounted children (and disk itself) via udisksctl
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
