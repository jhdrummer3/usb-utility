#!/usr/bin/env python3
"""Unit and file-backed integration tests for USB Utility (Linux & macOS)."""

import hashlib
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from usb_core import (
    CancelledError,
    ImageInfo,
    UsbError,
    check_image_fits,
    compute_windows_boot_mib,
    detect_windows_iso_entries,
    first_partition_path,
    format_size,
    inspect_image,
    is_safe_usb_disk,
    list_usb_drives,
    mkfs_command,
    parse_7z_slt_entries,
    partition_path,
    partition_scheme_for_size,
    resolve_filesystem,
    resolve_write_mode,
    sanitize_label,
    sfdisk_script,
    validate_usb_target,
    windows_usb_sfdisk_script,
    write_image_to_target,
    zero_regions,
)
from usb_demo import DemoBackend
from usb_macos import parse_diskutil_plists, raw_disk_path


SAMPLE_LSBLK = {
    "blockdevices": [
        {
            "name": "zram0",
            "path": "/dev/zram0",
            "size": 8000000000,
            "type": "disk",
            "rm": False,
            "hotplug": False,
            "tran": None,
            "vendor": None,
            "model": None,
            "serial": None,
            "mountpoints": ["[SWAP]"],
            "fstype": "swap",
            "label": "zram0",
            "ro": False,
            "subsystems": "block",
        },
        {
            "name": "nvme0n1",
            "path": "/dev/nvme0n1",
            "size": 1000000000000,
            "type": "disk",
            "rm": False,
            "hotplug": False,
            "tran": "nvme",
            "vendor": None,
            "model": "SAMSUNG NVMe",
            "serial": "SYS1",
            "mountpoints": [],
            "fstype": None,
            "label": None,
            "ro": False,
            "subsystems": "block:nvme:pci",
            "children": [
                {
                    "name": "nvme0n1p1",
                    "path": "/dev/nvme0n1p1",
                    "type": "part",
                    "mountpoints": ["/boot"],
                    "fstype": "vfat",
                },
                {
                    "name": "nvme0n1p2",
                    "path": "/dev/nvme0n1p2",
                    "type": "part",
                    "mountpoints": ["/", "/nix/store"],
                    "fstype": "ext4",
                },
            ],
        },
        {
            "name": "sda",
            "path": "/dev/sda",
            "size": 500000000000,
            "type": "disk",
            "rm": False,
            "hotplug": False,
            "tran": "sata",
            "vendor": "ATA",
            "model": "Internal SSD",
            "serial": "SATA1",
            "mountpoints": [],
            "fstype": None,
            "label": None,
            "ro": False,
            "subsystems": "block:scsi:pci",
        },
        {
            "name": "sdb",
            "path": "/dev/sdb",
            "size": 31000000000,
            "type": "disk",
            "rm": True,
            "hotplug": True,
            "tran": "usb",
            "vendor": "SanDisk ",
            "model": "SanDisk Ultra",
            "serial": "USB123",
            "mountpoints": [],
            "fstype": "iso9660",
            "label": "SONA_LIVE",
            "ro": False,
            "subsystems": "block:scsi:usb:pci",
            "children": [
                {
                    "name": "sdb1",
                    "path": "/dev/sdb1",
                    "type": "part",
                    "mountpoints": ["/run/media/josh/SONA_LIVE"],
                    "fstype": "iso9660",
                    "label": "SONA_LIVE",
                },
                {
                    "name": "sdb2",
                    "path": "/dev/sdb2",
                    "type": "part",
                    "mountpoints": [],
                    "fstype": "vfat",
                    "label": "EFI",
                },
            ],
        },
        {
            "name": "sdc",
            "path": "/dev/sdc",
            "size": 0,
            "type": "disk",
            "rm": True,
            "hotplug": True,
            "tran": "usb",
            "vendor": "Generic",
            "model": "Empty Card Reader",
            "serial": "EMPTY",
            "mountpoints": [],
            "fstype": None,
            "label": None,
            "ro": False,
            "subsystems": "block:scsi:usb:pci",
        },
        {
            "name": "sdd",
            "path": "/dev/sdd",
            "size": 64000000000,
            "type": "disk",
            "rm": True,
            "hotplug": True,
            "tran": "usb",
            "vendor": "Kingston",
            "model": "DataTraveler",
            "serial": "RO1",
            "mountpoints": [],
            "fstype": None,
            "label": None,
            "ro": True,
            "subsystems": "block:scsi:usb:pci",
        },
        {
            "name": "sde",
            "path": "/dev/sde",
            "size": 32000000000,
            "type": "disk",
            "rm": True,
            "hotplug": True,
            "tran": "usb",
            "vendor": "Live",
            "model": "System USB",
            "serial": "LIVE1",
            "mountpoints": [],
            "fstype": None,
            "label": None,
            "ro": False,
            "subsystems": "block:scsi:usb:pci",
            "children": [
                {
                    "name": "sde1",
                    "path": "/dev/sde1",
                    "type": "part",
                    "mountpoints": [],
                    "children": [
                        {
                            "name": "cryptroot",
                            "path": "/dev/mapper/cryptroot",
                            "type": "crypt",
                            "mountpoints": ["/"],
                        }
                    ],
                }
            ],
        },
    ]
}


class DriveSafetyTests(unittest.TestCase):
    def test_filters_internal_empty_and_system_usb_drives(self):
        drives = list_usb_drives(SAMPLE_LSBLK)
        paths = [d.path for d in drives]
        self.assertEqual(paths, ["/dev/sdb", "/dev/sdd"])

        sdb = drives[0]
        self.assertEqual(sdb.display_name, "SanDisk Ultra")
        self.assertEqual(sdb.size_text, "31.0 GB")
        self.assertIn("SONA_LIVE (ISO image)", sdb.contents)
        self.assertFalse(sdb.read_only)

        sdd = drives[1]
        self.assertEqual(sdd.display_name, "Kingston DataTraveler")
        self.assertTrue(sdd.read_only)

    def test_validate_usb_target_rejects_system_and_readonly(self):
        with self.assertRaises(UsbError):
            validate_usb_target("/dev/nvme0n1", SAMPLE_LSBLK)
        with self.assertRaises(UsbError):
            validate_usb_target("/dev/sda", SAMPLE_LSBLK)
        with self.assertRaises(UsbError):
            validate_usb_target("/dev/sde", SAMPLE_LSBLK)
        with self.assertRaises(UsbError):
            validate_usb_target("/dev/sdd", SAMPLE_LSBLK)

        ok_ro = validate_usb_target("/dev/sdd", SAMPLE_LSBLK, allow_readonly=True)
        self.assertEqual(ok_ro.path, "/dev/sdd")

        ok_rw = validate_usb_target("/dev/sdb", SAMPLE_LSBLK)
        self.assertEqual(ok_rw.path, "/dev/sdb")

    def test_rejects_live_iso_mount(self):
        dev = {
            "name": "sdf",
            "path": "/dev/sdf",
            "size": 16000000000,
            "type": "disk",
            "rm": True,
            "hotplug": True,
            "tran": "usb",
            "mountpoints": ["/iso"],
            "subsystems": "block:scsi:usb",
        }
        ok, reason = is_safe_usb_disk(dev)
        self.assertFalse(ok)
        self.assertIn("/iso", reason)


class FormatAndPlanTests(unittest.TestCase):
    def test_resolve_filesystem_auto_and_mac_ntfs(self):
        self.assertEqual(resolve_filesystem("auto", 16 * 1000**3), "fat32")
        self.assertEqual(resolve_filesystem("auto", 32 * 1000**3), "fat32")
        self.assertEqual(resolve_filesystem("auto", 64 * 1000**3), "exfat")
        self.assertEqual(resolve_filesystem("ntfs", 16 * 1000**3), "ntfs")
        self.assertEqual(resolve_filesystem("hfsplus", 16 * 1000**3), "hfsplus")
        self.assertEqual(resolve_filesystem("apfs", 16 * 1000**3), "apfs")
        with self.assertRaises(UsbError):
            resolve_filesystem("btrfs", 16 * 1000**3)

    def test_sanitize_label_safety(self):
        self.assertEqual(sanitize_label("my usb!@#", "fat32"), "MY USB")
        self.assertEqual(sanitize_label("this_is_too_long_label", "fat32"), "THIS_IS_TOO")
        self.assertEqual(sanitize_label("--evil-flag", "fat32"), "EVIL-FLAG")
        self.assertEqual(sanitize_label("---", "fat32"), "USB_DRIVE")
        self.assertEqual(sanitize_label("My:Bad/Name?", "exfat"), "MyBadName")
        self.assertEqual(sanitize_label("", "ntfs"), "USB Drive")
        self.assertEqual(sanitize_label("Mac:Drive/1", "hfsplus"), "MacDrive1")
        self.assertEqual(sanitize_label("-bad", "ext4"), "bad")

    def test_partition_scheme_and_sfdisk(self):
        self.assertEqual(partition_scheme_for_size(32 * 1000**3, "fat32"), "dos")
        self.assertEqual(partition_scheme_for_size(32 * 1000**3, "ntfs"), "dos")
        self.assertEqual(partition_scheme_for_size(32 * 1000**3, "hfsplus"), "gpt")
        self.assertEqual(partition_scheme_for_size(32 * 1000**3, "apfs"), "gpt")
        self.assertEqual(partition_scheme_for_size(3 * 1024**4, "exfat"), "gpt")
        self.assertEqual(sfdisk_script("dos", "fat32"), "label: dos\n2048,,c\n")
        self.assertEqual(sfdisk_script("dos", "exfat"), "label: dos\n2048,,7\n")
        self.assertEqual(sfdisk_script("dos", "ntfs"), "label: dos\n2048,,7\n")
        self.assertEqual(sfdisk_script("dos", "ext4"), "label: dos\n2048,,83\n")
        self.assertIn("48465300-0000-11AA-AA11-00306543ECAC", sfdisk_script("gpt", "hfsplus"))
        self.assertIn("EBD0A0A2-B9E5-4433-87C0-68B6B72699C7", sfdisk_script("gpt", "ntfs"))

    def test_windows_dual_partition_sfdisk(self):
        mbr_script = windows_usb_sfdisk_script(32 * 1000**3, boot_part_mib=1536)
        self.assertIn("label: dos", mbr_script)
        self.assertIn(",7,*", mbr_script)
        self.assertIn(",ef", mbr_script)

        gpt_script = windows_usb_sfdisk_script(3 * 1024**4, boot_part_mib=1536)
        self.assertIn("label: gpt", gpt_script)
        self.assertIn("EBD0A0A2-B9E5-4433-87C0-68B6B72699C7", gpt_script)
        self.assertIn("C12A7328-F81F-11D2-BA4B-00A0C93EC93B", gpt_script)

    def test_mkfs_and_partition_paths(self):
        self.assertEqual(mkfs_command("fat32", "/dev/sdb1", "my usb"),
                         ["mkfs.vfat", "-F", "32", "-n", "MY USB", "/dev/sdb1"])
        self.assertEqual(mkfs_command("exfat", "/dev/sdb1", "DATA"),
                         ["mkfs.exfat", "-L", "DATA", "/dev/sdb1"])
        self.assertEqual(mkfs_command("ntfs", "/dev/sdb1", "WinUSB"),
                         ["mkfs.ntfs", "--quick", "--cluster-size", "4096", "--label", "WinUSB", "/dev/sdb1"])
        self.assertEqual(mkfs_command("hfsplus", "/dev/sdb1", "MacUSB"),
                         ["mkfs.hfsplus", "-v", "MacUSB", "/dev/sdb1"])
        self.assertEqual(mkfs_command("ext4", "/dev/sdb1", "Linux"),
                         ["mkfs.ext4", "-F", "-L", "Linux", "/dev/sdb1"])
        with self.assertRaises(UsbError):
            mkfs_command("apfs", "/dev/sdb1", "MacAPFS")
        self.assertEqual(first_partition_path("/dev/sda"), "/dev/sda1")
        self.assertEqual(partition_path("/dev/sda", 2), "/dev/sda2")
        self.assertEqual(partition_path("/dev/mmcblk0", 2), "/dev/mmcblk0p2")

    def test_format_size(self):
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(2_500_000_000), "2.5 GB")


class WindowsAndMacImageTests(unittest.TestCase):
    def test_windows_iso_7z_detection(self):
        slt = """
7-Zip (z) 26.04
----------
Path = bootmgr
Size = 408124
Folder = -

Path = bootmgr.efi
Size = 1582144
Folder = -

Path = efi/boot/bootx64.efi
Size = 1582144
Folder = -

Path = sources/boot.wim
Size = 550000000
Folder = -

Path = sources/install.wim
Size = 5200000000
Folder = -
"""
        entries = parse_7z_slt_entries(slt)
        is_win, wim_size, boot_bytes, boot_paths, wim_path = detect_windows_iso_entries(entries)
        self.assertTrue(is_win)
        self.assertEqual(wim_size, 5200000000)
        self.assertEqual(wim_path, "sources/install.wim")
        self.assertGreater(boot_bytes, 550000000)
        self.assertIn("efi/boot/bootx64.efi", boot_paths)
        self.assertIn("sources/boot.wim", boot_paths)

        info = ImageInfo(
            path="/tmp/Win11.iso", name="Win11.iso", size=6_200_000_000,
            is_iso9660=False, is_hybrid_bootable=False, volume_id="CCCOMA_X64",
            is_udf=True, is_windows_iso=True, windows_wim_size=wim_size,
            windows_boot_bytes=boot_bytes, windows_boot_paths=boot_paths,
            windows_wim_path=wim_path,
        )
        self.assertEqual(resolve_write_mode("auto", info), "windows")
        self.assertEqual(resolve_write_mode("raw", info), "raw")
        self.assertIn("NTFS + UEFI FAT32", info.note)
        self.assertGreaterEqual(compute_windows_boot_mib(info), 1024)

        drive = list_usb_drives(SAMPLE_LSBLK)[0]
        check_image_fits(info, drive, write_mode="windows")

    def test_inspect_hybrid_nonhybrid_and_udif_dmg(self):
        with tempfile.TemporaryDirectory() as tmp:
            hybrid_path = os.path.join(tmp, "hybrid.iso")
            buf = bytearray(65536)
            buf[510:512] = b"\x55\xaa"
            buf[32768] = 1
            buf[32769:32774] = b"CD001"
            buf[32808:32818] = b"SONA_26_11"
            with open(hybrid_path, "wb") as f:
                f.write(buf)

            info = inspect_image(hybrid_path, probe_contents=False)
            self.assertTrue(info.is_iso9660)
            self.assertTrue(info.is_hybrid_bootable)
            self.assertEqual(info.volume_id, "SONA_26_11")
            self.assertIn("Bootable ISO image", info.note)

            nonhybrid_path = os.path.join(tmp, "plain.iso")
            buf[510:512] = b"\x00\x00"
            with open(nonhybrid_path, "wb") as f:
                f.write(buf)
            info2 = inspect_image(nonhybrid_path, probe_contents=False)
            self.assertTrue(info2.is_iso9660)
            self.assertFalse(info2.is_hybrid_bootable)
            self.assertIn("does not have a hybrid USB boot header", info2.note)

            dmg_path = os.path.join(tmp, "macos-installer.dmg")
            dmg_buf = bytearray(4096)
            dmg_buf[-512:-508] = b"koly"
            with open(dmg_path, "wb") as f:
                f.write(dmg_buf)
            info3 = inspect_image(dmg_path, probe_contents=False)
            self.assertTrue(info3.is_dmg)
            self.assertTrue(info3.is_udif_dmg)
            self.assertIn("Compressed Apple disk image", info3.note)

            drive = list_usb_drives(SAMPLE_LSBLK)[0]
            check_image_fits(info, drive)
            drive.size = 1024
            with self.assertRaises(UsbError):
                check_image_fits(info, drive)


class MacOSDiskutilTests(unittest.TestCase):
    def test_parse_diskutil_filters_internal_virtual_and_system(self):
        list_plist = {
            "WholeDisks": ["disk0", "disk4", "disk5", "disk6"],
            "AllDisksAndPartitions": [
                {
                    "DeviceIdentifier": "disk0",
                    "Partitions": [{"DeviceIdentifier": "disk0s1", "MountPoint": "/"}],
                },
                {
                    "DeviceIdentifier": "disk4",
                    "Partitions": [
                        {"DeviceIdentifier": "disk4s1", "Content": "Windows_FAT_32",
                         "VolumeName": "MYUSB", "MountPoint": "/Volumes/MYUSB"},
                    ],
                },
                {
                    "DeviceIdentifier": "disk5",
                    "Partitions": [
                        {"DeviceIdentifier": "disk5s1", "Content": "Apple_HFS",
                         "VolumeName": "DMGVol", "MountPoint": "/Volumes/DMGVol"},
                    ],
                },
                {
                    "DeviceIdentifier": "disk6",
                    "Partitions": [
                        {"DeviceIdentifier": "disk6s1", "Content": "Apple_APFS",
                         "VolumeName": "Data", "MountPoint": "/System/Volumes/Data"},
                    ],
                },
            ],
        }
        info_by_disk = {
            "disk0": {"Internal": True, "TotalSize": 500_000_000_000, "MediaName": "APPLE SSD"},
            "disk4": {"Internal": False, "VirtualOrPhysical": "Physical", "BusProtocol": "USB",
                      "TotalSize": 32_000_000_000, "MediaName": "SanDisk Ultra Media",
                      "WritableMedia": True},
            "disk5": {"Internal": False, "VirtualOrPhysical": "Virtual", "BusProtocol": "Disk Image",
                      "TotalSize": 4_000_000_000, "MediaName": "Apple Disk Image"},
            "disk6": {"Internal": False, "VirtualOrPhysical": "Physical", "BusProtocol": "USB",
                      "TotalSize": 128_000_000_000, "MediaName": "External Boot Drive"},
        }
        drives = parse_diskutil_plists(list_plist, info_by_disk)
        self.assertEqual([d.path for d in drives], ["/dev/disk4"])
        self.assertEqual(drives[0].display_name, "SanDisk Ultra")
        self.assertEqual(drives[0].size_text, "32.0 GB")
        self.assertIn("MYUSB", drives[0].contents)
        self.assertEqual(raw_disk_path("/dev/disk4"), "/dev/rdisk4")


class WriteAndWipeTests(unittest.TestCase):
    def test_write_and_verify_on_file_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso_path = os.path.join(tmp, "test.iso")
            target_path = os.path.join(tmp, "usb.bin")
            payload = os.urandom(5 * 1024 * 1024 + 12345)
            expected_sha = hashlib.sha256(payload).hexdigest()

            with open(iso_path, "wb") as f:
                f.write(payload)
            with open(target_path, "wb") as f:
                f.write(b"\xff" * (6 * 1024 * 1024))

            events = []
            res = write_image_to_target(
                iso_path,
                target_path,
                len(payload),
                verify=True,
                emit=events.append,
                is_block_device=False,
            )
            self.assertEqual(res["bytes_written"], len(payload))
            self.assertEqual(res["sha256"], expected_sha)
            self.assertTrue(res["verified"])
            phases = {e["phase"] for e in events}
            self.assertEqual(phases, {"write", "sync", "verify"})

            with open(target_path, "rb") as f:
                actual = f.read(len(payload))
            self.assertEqual(actual, payload)

    def test_verify_detects_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso_path = os.path.join(tmp, "test.iso")
            target_path = os.path.join(tmp, "usb.bin")
            payload = os.urandom(256 * 1024)
            with open(iso_path, "wb") as f:
                f.write(payload)
            with open(target_path, "wb") as f:
                f.write(b"\x00" * len(payload))

            def corrupt_on_sync(ev):
                if ev.get("phase") == "sync":
                    with open(target_path, "r+b") as f:
                        f.seek(100)
                        b = f.read(1)
                        f.seek(100)
                        f.write(bytes([b[0] ^ 0xFF]))

            with self.assertRaises(UsbError) as ctx:
                write_image_to_target(
                    iso_path,
                    target_path,
                    len(payload),
                    verify=True,
                    emit=corrupt_on_sync,
                    is_block_device=False,
                )
            self.assertIn("Verification failed", str(ctx.exception))

    def test_cancel_during_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso_path = os.path.join(tmp, "test.iso")
            target_path = os.path.join(tmp, "usb.bin")
            with open(iso_path, "wb") as f:
                f.write(b"\xaa" * (5 * 1024 * 1024))
            with open(target_path, "wb") as f:
                f.write(b"\x00" * (5 * 1024 * 1024))

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(CancelledError):
                write_image_to_target(
                    iso_path, target_path, 5 * 1024 * 1024,
                    verify=True, cancel_event=cancel, is_block_device=False
                )

    def test_zero_regions_fast_and_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "usb.bin")
            size = 22 * 1024 * 1024
            with open(target, "wb") as f:
                f.write(b"\x5a" * size)

            zero_regions(target, size, full_erase=False)
            with open(target, "rb") as f:
                head = f.read(16 * 1024 * 1024)
                mid = f.read(2 * 1024 * 1024)
                tail = f.read(4 * 1024 * 1024)
            self.assertEqual(head, b"\x00" * (16 * 1024 * 1024))
            self.assertEqual(mid, b"\x5a" * (2 * 1024 * 1024))
            self.assertEqual(tail, b"\x00" * (4 * 1024 * 1024))

            zero_regions(target, size, full_erase=True)
            with open(target, "rb") as f:
                self.assertEqual(f.read(), b"\x00" * size)


class DemoBackendTests(unittest.TestCase):
    def test_demo_write_windows_hfsplus_restore_eject(self):
        backend = DemoBackend()
        drives = backend.list_drives()
        self.assertEqual(len(drives), 2)

        with tempfile.TemporaryDirectory() as tmp:
            iso = os.path.join(tmp, "demo.iso")
            with open(iso, "wb") as f:
                f.write(b"\x00" * 4096)
            events = []
            res = backend.write_iso(drives[0].path, iso, True, events.append, write_mode="windows")
            self.assertTrue(res["verified"])
            self.assertEqual(res["mode"], "windows")
            self.assertIn("NTFS", backend.list_drives()[0].contents)

            res2 = backend.restore_factory(drives[0].path, "hfsplus", "MacStick", False, events.append)
            self.assertEqual(res2["filesystem"], "hfsplus")
            self.assertEqual(res2["scheme"], "GPT")
            self.assertIn("HFS+", backend.list_drives()[0].contents)

            msg = backend.eject(drives[0].path)
            self.assertIn("safely ejected", msg)
            self.assertEqual(len(backend.list_drives()), 1)


if __name__ == "__main__":
    unittest.main()
