#!/usr/bin/env python3
"""USB Utility: accessible graphical tool to write ISO/IMG/DMG images to USB
drives (including Windows ISOs with NTFS + UEFI boot) and restore USB drives
to factory settings (FAT32, exFAT, NTFS, Mac OS Extended HFS+, ext4).

Designed for Sona, NixOS, GTK3, and the Orca screen reader.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
import wave
from typing import Optional

from usb_core import (
    CancelledError,
    ImageInfo,
    UsbDrive,
    UsbError,
    check_image_fits,
    eject_usb_drive,
    inspect_image,
    list_usb_drives,
    partition_scheme_for_size,
    resolve_filesystem,
    resolve_write_mode,
    sanitize_label,
    _pretty_fs,
)

HELPER = os.environ.get("USB_UTILITY_HELPER", "")

HELP_CLI = """USB Utility

  usb-utility               open the window
  usb-utility FILE.iso      open the window with an ISO, IMG, or DMG image pre-selected
  usb-utility --demo        practice mode with simulated USB drives (touches no real drives)
  usb-utility --list        print connected USB drives and exit
  usb-utility --help        show this help
"""

HELP_DIALOG = """USB Utility — Keyboard Shortcuts and Guide

Writing an ISO, IMG, or Mac DMG image:
  1. Plug in your USB drive. It appears automatically in the USB drives list.
  2. Choose an ISO, IMG, or DMG file with Choose disk image (Alt+I or Ctrl+O).
  3. Select your USB drive with the Up and Down arrow keys.
  4. Leave Write mode on Automatic:
       - Linux, Sona, and Mac images are written as raw bootable images (DMG files
         are converted automatically).
       - Windows 10/11 ISOs automatically use an NTFS data partition (supporting
         install.wim files over 4 GB) plus a FAT32 UEFI Secure Boot partition and
         Legacy BIOS bootcode.
  5. Press Write image to USB (Alt+W), confirm the warning, and enter your password.

Restoring a USB drive to factory settings:
  1. Select the USB drive in the list.
  2. Press Restore USB to factory settings (Alt+R).
  3. Choose a filesystem:
       - Factory default: FAT32 up to 32 GB, exFAT over 32 GB
       - FAT32: works everywhere (files up to 4 GB)
       - exFAT: works on Windows, Mac, and Linux (files over 4 GB)
       - NTFS: Windows filesystem (files over 4 GB, properly aligned and verified)
       - Mac OS Extended (HFS+): native Mac format with GPT partition table
       - ext4: native Linux format
  4. Enter a drive name and confirm.

Keyboard shortcuts:
  Alt+I or Ctrl+O   Choose ISO, IMG, or DMG image
  Alt+M             Choose Write mode
  Alt+V             Toggle Verify after writing
  Alt+W             Write image to USB
  Alt+R             Restore USB to factory settings
  Alt+E             Safely eject selected USB drive
  Alt+F or F5       Refresh USB drives list
  Alt+C             Cancel the current operation
  Alt+H or F1       Show this help
  Ctrl+Q            Quit

Safety:
  Internal system disks (like your main SSD or NVMe drive) are never shown and
  cannot be selected or erased.
"""


def _handle_cli_only() -> Optional[int]:
    if "--help" in sys.argv or "-h" in sys.argv:
        print(HELP_CLI, end="")
        return 0
    if "--list" in sys.argv:
        try:
            drives = list_usb_drives()
        except UsbError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        if not drives:
            print("No USB drives found.")
        else:
            for d in drives:
                print(f"{d.summary} — {d.contents}")
        return 0
    return None


_cli_rc = _handle_cli_only()
if _cli_rc is not None:
    sys.exit(_cli_rc)

import gi  # noqa: E402
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402


# ---------- gentle synthesized audio chimes (optional, never required) ----------

_SOUNDS = {
    "done": [(523, 0.11), (659, 0.11), (784, 0.22)],
    "error": [(330, 0.14), (247, 0.24)],
}
_SOUND_DIR = os.path.join(GLib.get_user_cache_dir(), "usb-utility")
_PLAYER = shutil.which("paplay") or shutil.which("aplay")


def _ensure_sounds() -> None:
    if not _PLAYER:
        return
    try:
        os.makedirs(_SOUND_DIR, exist_ok=True)
        rate = 22050
        for name, notes in _SOUNDS.items():
            path = os.path.join(_SOUND_DIR, f"{name}.wav")
            if os.path.exists(path):
                continue
            frames = bytearray()
            for freq, dur in notes:
                n = int(rate * dur)
                for i in range(n):
                    env = min(1.0, i / 200.0, (n - i) / 400.0)
                    sample = int(32767 * 0.3 * env * math.sin(2.0 * math.pi * freq * i / rate))
                    frames += struct.pack("<h", sample)
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(bytes(frames))
    except OSError:
        pass


def _play_sound(name: str) -> None:
    if not _PLAYER:
        return
    path = os.path.join(_SOUND_DIR, f"{name}.wav")
    if os.path.exists(path):
        try:
            subprocess.Popen([_PLAYER, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


# ---------- GUI ----------

class UsbUtilityWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, demo_backend=None, initial_iso: Optional[str] = None):
        self.demo = demo_backend
        title = "USB Utility, practice" if self.demo else "USB Utility"
        super().__init__(application=app, title=title)
        self.set_default_size(800, 580)

        self.busy = False
        self.drives: list[UsbDrive] = []
        self.image: Optional[ImageInfo] = None
        self.active_proc: Optional[subprocess.Popen] = None
        self.active_cancel_event: Optional[threading.Event] = None
        self.speak_id = 0
        self.refresh_debounce_id = 0
        self.last_announced_phase = ""
        self.last_announced_bucket = -1

        _ensure_sounds()

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, border_width=12)
        self.add(root)

        # ----- Section 1: USB Drives -----
        self.store = Gtk.ListStore(str, str, str, str, object)
        self.view = Gtk.TreeView(model=self.store)
        self.view.get_accessible().set_name(
            "USB drives. Use arrow keys to choose a drive. Press F5 to refresh."
        )
        self.view.set_search_column(0)
        for idx, col_title in enumerate(("Drive", "Size", "Device", "Current contents")):
            renderer = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(col_title, renderer, text=idx)
            col.set_resizable(True)
            if idx in (0, 3):
                col.set_expand(True)
            self.view.append_column(col)
        self.view.get_selection().connect("changed", lambda *_: self.update_sensitivity())

        drives_label = Gtk.Label(label="_USB drives:", use_underline=True, xalign=0)
        drives_label.set_mnemonic_widget(self.view)
        root.pack_start(drives_label, False, False, 0)

        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.set_shadow_type(Gtk.ShadowType.IN)
        sw.set_min_content_height(140)
        sw.add(self.view)
        root.pack_start(sw, True, True, 0)

        # ----- Section 2: Disk Image (ISO / IMG / DMG) -----
        iso_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.iso_entry = Gtk.Entry(editable=False, can_focus=True)
        self.iso_entry.set_placeholder_text("No ISO, IMG, or DMG image chosen yet")
        self.iso_entry.get_accessible().set_name("Selected disk image")

        iso_label = Gtk.Label(label="Image _file:", use_underline=True, xalign=0)
        iso_label.set_mnemonic_widget(self.iso_entry)

        self.choose_btn = Gtk.Button(label="Choose _ISO / DMG image...", use_underline=True)
        self.choose_btn.connect("clicked", lambda *_: self.choose_iso())

        iso_box.pack_start(iso_label, False, False, 0)
        iso_box.pack_start(self.iso_entry, True, True, 0)
        iso_box.pack_start(self.choose_btn, False, False, 0)
        root.pack_start(iso_box, False, False, 0)

        self.iso_info_label = Gtk.Label(label="", xalign=0, wrap=True, selectable=True)
        root.pack_start(self.iso_info_label, False, False, 0)

        # Write mode selector + Verify checkbox
        opts_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.mode_combo = Gtk.ComboBoxText()
        for key, text in (
            ("auto", "Automatic (recommended — NTFS+UEFI for Windows, raw for Linux and Mac)"),
            ("raw", "Raw image write (Linux / Sona / hybrid ISO / Mac DMG)"),
            ("windows", "Windows bootable USB (NTFS + FAT32 UEFI boot)"),
        ):
            self.mode_combo.append(key, text)
        self.mode_combo.set_active_id("auto")
        self.mode_combo.get_accessible().set_name("Write mode")

        mode_label = Gtk.Label(label="Write _mode:", use_underline=True, xalign=0)
        mode_label.set_mnemonic_widget(self.mode_combo)
        opts_box.pack_start(mode_label, False, False, 0)
        opts_box.pack_start(self.mode_combo, True, True, 0)
        root.pack_start(opts_box, False, False, 0)

        self.verify_check = Gtk.CheckButton(
            label="_Verify after writing (recommended)", use_underline=True
        )
        self.verify_check.set_active(True)
        root.pack_start(self.verify_check, False, False, 0)

        # ----- Section 3: Action Buttons -----
        buttons = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            max_children_per_line=6,
            row_spacing=6,
            column_spacing=6,
        )
        self.buttons_box = buttons

        self.write_btn = Gtk.Button(label="_Write image to USB", use_underline=True)
        self.write_btn.connect("clicked", lambda *_: self.on_write_clicked())

        self.restore_btn = Gtk.Button(label="_Restore USB to factory settings", use_underline=True)
        self.restore_btn.connect("clicked", lambda *_: self.on_restore_clicked())

        self.eject_btn = Gtk.Button(label="_Safely eject", use_underline=True)
        self.eject_btn.connect("clicked", lambda *_: self.on_eject_clicked())

        self.refresh_btn = Gtk.Button(label="Re_fresh drives", use_underline=True)
        self.refresh_btn.connect("clicked", lambda *_: self.refresh_drives(announce=True))

        self.cancel_btn = Gtk.Button(label="_Cancel", use_underline=True)
        self.cancel_btn.connect("clicked", lambda *_: self.on_cancel_clicked())
        self.cancel_btn.set_sensitive(False)

        self.help_btn = Gtk.Button(label="_Help", use_underline=True)
        self.help_btn.connect("clicked", lambda *_: self.show_help())

        for btn in (
            self.write_btn,
            self.restore_btn,
            self.eject_btn,
            self.refresh_btn,
            self.cancel_btn,
            self.help_btn,
        ):
            child = Gtk.FlowBoxChild(can_focus=False)
            child.add(btn)
            buttons.add(child)

        root.pack_start(buttons, False, False, 0)

        # ----- Section 4: Progress & Status -----
        self.progress = Gtk.ProgressBar(show_text=True, text="Ready")
        self.progress.get_accessible().set_name("Operation progress")
        root.pack_start(self.progress, False, False, 0)

        self.status = Gtk.Label(label="", xalign=0, wrap=True, selectable=True)
        root.pack_start(self.status, False, False, 0)

        # Events & hotplug watcher
        self.connect("key-press-event", self.on_key_press)
        self.connect("delete-event", self.on_delete_event)

        self.vol_monitor = None
        if not self.demo:
            try:
                self.vol_monitor = Gio.VolumeMonitor.get()
                for sig in (
                    "drive-connected",
                    "drive-disconnected",
                    "volume-added",
                    "volume-removed",
                    "mount-added",
                    "mount-removed",
                ):
                    self.vol_monitor.connect(sig, self._on_hotplug_event)
            except Exception:
                self.vol_monitor = None

        self.refresh_drives(announce=False)
        if initial_iso:
            self.load_iso(initial_iso, announce=False)
        self.view.grab_focus()

    # ----- announcements & dialogs -----

    def say(self, text: str, speak: bool = True) -> None:
        self.status.set_text(text)
        if not speak:
            return
        if self.speak_id:
            GLib.source_remove(self.speak_id)
        self.speak_id = GLib.timeout_add(180, self._emit_announcement, text)

    def _emit_announcement(self, text: str) -> bool:
        self.speak_id = 0
        try:
            self.get_accessible().emit("announcement", text)
        except TypeError:
            pass
        return False

    def message(self, text: str, kind: Gtk.MessageType = Gtk.MessageType.INFO,
                ask: bool = False, title: Optional[str] = None) -> bool:
        d = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=kind,
            text=text,
            buttons=Gtk.ButtonsType.YES_NO if ask else Gtk.ButtonsType.OK,
        )
        if title:
            d.set_title(title)
        if ask:
            d.set_default_response(Gtk.ResponseType.NO)
        resp = d.run()
        d.destroy()
        return resp == Gtk.ResponseType.YES

    def show_help(self) -> None:
        self.message(HELP_DIALOG, Gtk.MessageType.INFO, ask=False, title="USB Utility Help")

    # ----- keyboard & window events -----

    def on_key_press(self, _widget, ev) -> bool:
        ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
        if ev.keyval == Gdk.KEY_F5:
            if not self.busy:
                self.refresh_drives(announce=True)
            return True
        if ev.keyval == Gdk.KEY_F1:
            self.show_help()
            return True
        if ctrl and ev.keyval in (Gdk.KEY_o, Gdk.KEY_O):
            if not self.busy:
                self.choose_iso()
            return True
        if ctrl and ev.keyval in (Gdk.KEY_q, Gdk.KEY_Q):
            self.close()
            return True
        return False

    def on_delete_event(self, _widget, _event) -> bool:
        if not self.busy:
            return False
        confirm = self.message(
            "An operation is still running on your USB drive.\n\n"
            "Stop it and close USB Utility? The USB drive may need a factory restore afterward.",
            kind=Gtk.MessageType.WARNING,
            ask=True,
            title="Operation in progress",
        )
        if confirm:
            self._send_cancel()
            return False
        return True

    # ----- drives & hotplug -----

    def _on_hotplug_event(self, *_args) -> None:
        if self.busy:
            return
        if self.refresh_debounce_id:
            GLib.source_remove(self.refresh_debounce_id)
        self.refresh_debounce_id = GLib.timeout_add(700, self._hotplug_refresh)

    def _hotplug_refresh(self) -> bool:
        self.refresh_debounce_id = 0
        if not self.busy:
            self.refresh_drives(announce=True, hotplug=True)
        return False

    def selected_drive(self) -> Optional[UsbDrive]:
        model, it = self.view.get_selection().get_selected()
        if it is None:
            return None
        return model[it][4]

    def refresh_drives(self, announce: bool = False, hotplug: bool = False) -> None:
        prev_selected = self.selected_drive()
        prev_path = prev_selected.path if prev_selected else None
        prev_map = {d.path: d for d in self.drives}

        try:
            new_drives = self.demo.list_drives() if self.demo else list_usb_drives()
        except UsbError as e:
            self.say(str(e))
            return

        self.drives = new_drives
        self.store.clear()
        restore_idx = -1
        for i, d in enumerate(new_drives):
            name = d.display_name + (" (Read-only)" if d.read_only else "")
            self.store.append([name, d.size_text, d.path, d.contents, d])
            if d.path == prev_path:
                restore_idx = i

        if restore_idx >= 0:
            self.view.set_cursor(Gtk.TreePath(restore_idx))
        elif len(self.store) > 0:
            self.view.set_cursor(Gtk.TreePath.new_first())

        self.update_sensitivity()

        if hotplug:
            new_map = {d.path: d for d in new_drives}
            added = [new_map[p] for p in new_map if p not in prev_map]
            removed = [prev_map[p] for p in prev_map if p not in new_map]
            if added:
                if len(added) == 1 and prev_path is None:
                    for idx, d in enumerate(new_drives):
                        if d.path == added[0].path:
                            self.view.set_cursor(Gtk.TreePath(idx))
                            break
                names = "; ".join(d.summary for d in added)
                self.say(f"USB drive connected: {names}")
                return
            if removed:
                names = "; ".join(d.display_name for d in removed)
                self.say(f"USB drive removed: {names}")
                return
            return

        if not new_drives:
            self.say(
                "No USB drives found. Plug in a USB drive and it will appear automatically, "
                "or press F5 to refresh.",
                speak=announce,
            )
        elif len(new_drives) == 1:
            self.say(f"1 USB drive found: {new_drives[0].summary}.", speak=announce)
        else:
            self.say(f"{len(new_drives)} USB drives found.", speak=announce)

    def update_sensitivity(self) -> None:
        drive = self.selected_drive()
        has_drive = drive is not None
        writable = has_drive and not drive.read_only

        self.view.set_sensitive(not self.busy)
        self.choose_btn.set_sensitive(not self.busy)
        self.mode_combo.set_sensitive(not self.busy)
        self.verify_check.set_sensitive(not self.busy)
        self.refresh_btn.set_sensitive(not self.busy)
        self.help_btn.set_sensitive(not self.busy)
        self.write_btn.set_sensitive(not self.busy and writable and self.image is not None)
        self.restore_btn.set_sensitive(not self.busy and writable)
        self.eject_btn.set_sensitive(not self.busy and has_drive)
        self.cancel_btn.set_sensitive(self.busy)

    # ----- ISO / IMG / DMG chooser -----

    def choose_iso(self) -> None:
        d = Gtk.FileChooserDialog(
            title="Choose disk image (ISO, IMG, or Mac DMG)",
            transient_for=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        d.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Open", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)

        downloads = os.path.expanduser("~/Downloads")
        if os.path.isdir(downloads):
            d.set_current_folder(downloads)

        iso_filter = Gtk.FileFilter()
        iso_filter.set_name("Disk images (*.iso, *.img, *.dmg)")
        for pat in ("*.iso", "*.ISO", "*.img", "*.IMG", "*.dmg", "*.DMG"):
            iso_filter.add_pattern(pat)
        d.add_filter(iso_filter)

        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")
        d.add_filter(all_filter)

        path = d.get_filename() if d.run() == Gtk.ResponseType.OK else None
        d.destroy()
        if path:
            self.load_iso(path, announce=True)

    def load_iso(self, path: str, announce: bool = True) -> None:
        try:
            info = inspect_image(path, probe_contents=True)
        except UsbError as e:
            self.message(str(e), Gtk.MessageType.ERROR, title="Invalid disk image")
            return
        self.image = info
        self.iso_entry.set_text(info.path)
        self.iso_info_label.set_text(f"{info.name} — {info.size_text} — {info.note}")
        self.update_sensitivity()
        if announce:
            self.say(f"Selected {info.name}, {info.size_text}. {info.note}")

    # ----- actions -----

    def on_write_clicked(self) -> None:
        if self.busy:
            return
        drive = self.selected_drive()
        if drive is None:
            self.message("Select a USB drive first.", Gtk.MessageType.INFO)
            return
        if self.image is None:
            self.message("Choose an ISO, IMG, or DMG image first.", Gtk.MessageType.INFO)
            return
        if drive.read_only:
            self.message(
                f"{drive.display_name} ({drive.path}) is read-only. "
                "Check if it has a physical write-protect switch.",
                Gtk.MessageType.ERROR,
            )
            return

        mode_choice = self.mode_combo.get_active_id() or "auto"
        effective_mode = resolve_write_mode(mode_choice, self.image)
        try:
            check_image_fits(self.image, drive, write_mode=effective_mode)
        except UsbError as e:
            self.message(str(e), Gtk.MessageType.ERROR, title="Image too large")
            return

        verify = self.verify_check.get_active()
        verify_line = "After writing, the drive will be verified." if verify else "Verification is turned off."
        if effective_mode == "windows":
            mode_line = (
                "Write mode: Windows bootable USB (NTFS data partition + FAT32 UEFI boot partition, "
                "supports install.wim over 4 GB and UEFI/BIOS boot)."
            )
        elif self.image.is_udif_dmg:
            mode_line = "Write mode: Convert Apple DMG image and write raw to USB."
        else:
            mode_line = "Write mode: Raw image write."

        extra_note = ""
        if effective_mode == "raw" and self.image.is_iso9660 and not self.image.is_hybrid_bootable:
            extra_note = (
                "\n\nNote: This ISO does not have a hybrid USB boot header. "
                "If it is a Windows installer ISO, choose Windows bootable USB mode."
            )

        prompt = (
            f"Write {self.image.name} ({self.image.size_text}) to:\n\n"
            f"  {drive.display_name}\n"
            f"  Size: {drive.size_text}\n"
            f"  Device: {drive.path}\n"
            f"  Current contents: {drive.contents}\n\n"
            f"{mode_line}\n"
            f"WARNING: Everything currently on this USB drive will be permanently erased. "
            f"{verify_line}{extra_note}\n\n"
            "Do you want to continue?"
        )
        if not self.message(prompt, Gtk.MessageType.WARNING, ask=True, title="Confirm Write Image"):
            self.say("Write cancelled. Nothing changed.")
            return

        self._start_privileged_job(
            job=["write", drive.path, self.image.path, "1" if verify else "0", effective_mode],
            demo_fn=lambda emit, cancel: self.demo.write_iso(
                drive.path, self.image.path, verify, emit, cancel, write_mode=effective_mode
            ),
            action_label="Writing Windows bootable USB" if effective_mode == "windows" else "Writing disk image",
        )

    def _ask_restore_options(self, drive: UsbDrive) -> Optional[tuple[str, str, bool]]:
        d = Gtk.Dialog(title="Restore USB to factory settings", transient_for=self, modal=True)
        d.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Continue", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)

        area = d.get_content_area()
        area.set_spacing(10)
        area.set_border_width(12)

        auto_fs = _pretty_fs(resolve_filesystem("auto", drive.size))
        intro = Gtk.Label(
            label=(
                f"Restore {drive.display_name} ({drive.size_text}, {drive.path}) "
                f"to a single clean partition.\n"
                f"For this drive size, Factory default uses {auto_fs}. "
                "Mac OS Extended (HFS+) uses GPT for full Mac compatibility."
            ),
            xalign=0,
            wrap=True,
        )
        area.add(intro)

        grid = Gtk.Grid(row_spacing=8, column_spacing=10)
        area.add(grid)

        fs_combo = Gtk.ComboBoxText()
        fs_options = [
            ("auto", f"Factory default ({auto_fs} for this drive)"),
            ("fat32", "FAT32 (works everywhere, files up to 4 GB)"),
            ("exfat", "exFAT (Windows, Mac, and Linux — files over 4 GB)"),
            ("ntfs", "NTFS (Windows — files over 4 GB, properly aligned & verified)"),
            ("hfsplus", "Mac OS Extended (HFS+, GPT — native Mac format)"),
        ]
        if sys.platform == "darwin":
            fs_options.append(("apfs", "APFS (GPT — modern macOS format)"))
        fs_options.append(("ext4", "ext4 (Linux)"))
        for key, label_text in fs_options:
            fs_combo.append(key, label_text)
        fs_combo.set_active_id("auto")
        fs_label = Gtk.Label(label="_Filesystem:", use_underline=True, xalign=0)
        fs_label.set_mnemonic_widget(fs_combo)
        grid.attach(fs_label, 0, 0, 1, 1)
        grid.attach(fs_combo, 1, 0, 1, 1)

        name_entry = Gtk.Entry(text="USB_DRIVE", activates_default=True)
        name_label = Gtk.Label(label="Drive _name:", use_underline=True, xalign=0)
        name_label.set_mnemonic_widget(name_entry)
        grid.attach(name_label, 0, 1, 1, 1)
        grid.attach(name_entry, 1, 1, 1, 1)

        full_check = Gtk.CheckButton(
            label="_Full erase (overwrite entire drive with zeros — slower, removes all old data)",
            use_underline=True,
        )
        full_check.set_active(False)
        area.add(full_check)

        area.show_all()
        fs_combo.grab_focus()
        ok = d.run() == Gtk.ResponseType.OK
        fs_choice = fs_combo.get_active_id() or "auto"
        label = name_entry.get_text()
        full_erase = full_check.get_active()
        d.destroy()
        if not ok:
            return None
        return fs_choice, label, full_erase

    def on_restore_clicked(self) -> None:
        if self.busy:
            return
        drive = self.selected_drive()
        if drive is None:
            self.message("Select a USB drive first.", Gtk.MessageType.INFO)
            return
        if drive.read_only:
            self.message(
                f"{drive.display_name} ({drive.path}) is read-only. "
                "Check if it has a physical write-protect switch.",
                Gtk.MessageType.ERROR,
            )
            return

        opts = self._ask_restore_options(drive)
        if opts is None:
            self.say("Factory restore cancelled. Nothing changed.")
            return
        fs_choice, raw_label, full_erase = opts
        resolved_fs = resolve_filesystem(fs_choice, drive.size)
        clean_label = sanitize_label(raw_label, resolved_fs)
        scheme = "GPT" if partition_scheme_for_size(drive.size, resolved_fs) == "gpt" else "MBR"
        erase_note = (
            "Full zero-fill erase is enabled (this overwrites the whole drive and takes longer)."
            if full_erase
            else "Quick factory restore (clears all ISO/partition headers and formats fresh)."
        )

        prompt = (
            f"Restore this USB drive to factory settings?\n\n"
            f"  {drive.display_name}\n"
            f"  Size: {drive.size_text}\n"
            f"  Device: {drive.path}\n"
            f"  Current contents: {drive.contents}\n\n"
            f"New format: {_pretty_fs(resolved_fs)} ({scheme}), named {clean_label}\n"
            f"{erase_note}\n\n"
            "WARNING: Everything currently on this USB drive will be permanently erased.\n\n"
            "Do you want to continue?"
        )
        if not self.message(prompt, Gtk.MessageType.WARNING, ask=True, title="Confirm Factory Restore"):
            self.say("Factory restore cancelled. Nothing changed.")
            return

        self._start_privileged_job(
            job=["restore", drive.path, resolved_fs, clean_label, "1" if full_erase else "0"],
            demo_fn=lambda emit, cancel: self.demo.restore_factory(
                drive.path, resolved_fs, clean_label, full_erase, emit, cancel
            ),
            action_label="Restoring USB drive",
        )

    def on_eject_clicked(self) -> None:
        if self.busy:
            return
        drive = self.selected_drive()
        if drive is None:
            return
        self.busy = True
        self.update_sensitivity()
        self.progress.set_text("Ejecting...")
        self.say(f"Safely ejecting {drive.display_name}...")

        def work() -> None:
            msg = err = ""
            try:
                if self.demo:
                    msg = self.demo.eject(drive.path)
                else:
                    msg = eject_usb_drive(drive.path)
            except (UsbError, OSError) as e:
                err = str(e)
            GLib.idle_add(finish, msg, err)

        def finish(msg: str, err: str) -> bool:
            self.busy = False
            self.progress.set_fraction(0.0)
            self.progress.set_text("Ready")
            self.refresh_drives(announce=False)
            if err:
                _play_sound("error")
                self.say(err)
                self.message(err, Gtk.MessageType.ERROR, title="Eject failed")
            else:
                _play_sound("done")
                self.say(msg)
                self.message(msg, Gtk.MessageType.INFO, title="Safe to unplug")
            self.view.grab_focus()
            return False

        threading.Thread(target=work, daemon=True).start()

    def on_cancel_clicked(self) -> None:
        if not self.busy:
            return
        confirm = self.message(
            "Stop the current operation?\n\n"
            "The USB drive will be left incomplete and may need Restore USB to factory settings afterward.",
            kind=Gtk.MessageType.WARNING,
            ask=True,
            title="Cancel operation",
        )
        if confirm:
            self._send_cancel()

    def _send_cancel(self) -> None:
        self.cancel_btn.set_sensitive(False)
        self.say("Cancelling...")
        if self.active_cancel_event is not None:
            self.active_cancel_event.set()
        proc = self.active_proc
        if proc is not None and proc.stdin is not None:
            try:
                proc.stdin.write("cancel\n")
                proc.stdin.flush()
                proc.stdin.close()
            except OSError:
                pass

    # ----- privileged background job runner -----

    def _start_privileged_job(self, job: list[str], demo_fn, action_label: str) -> None:
        if self.busy:
            return
        if not self.demo:
            if not (HELPER and os.path.exists(HELPER) and os.stat(HELPER).st_uid == 0):
                self.message(
                    "Writing and restoring only work from the installed program.\n\n"
                    "Run ./install-local.sh first, then open USB Utility from the menu.",
                    Gtk.MessageType.ERROR,
                    title="Not installed",
                )
                return

        self.busy = True
        self.last_announced_phase = ""
        self.last_announced_bucket = -1
        self.update_sensitivity()
        self.progress.set_fraction(0.0)
        self.progress.set_text(f"{action_label}...")
        if self.demo:
            self.say(f"{action_label} in practice mode.")
        else:
            self.say(f"{action_label}. You may be asked for your administrator password.")

        cancel_event = threading.Event()
        self.active_cancel_event = cancel_event

        def handle_event(ev: dict) -> None:
            GLib.idle_add(self._on_progress_event, ev)

        def work() -> None:
            final_msg = ""
            final_kind = "done"
            try:
                if self.demo:
                    res = demo_fn(handle_event, cancel_event)
                    if job[0] == "write":
                        vt = " and verified" if res.get("verified") else ""
                        mn = " (NTFS + UEFI FAT32 bootable layout)" if res.get("mode") == "windows" else ""
                        final_msg = (
                            f"Practice finished! {res['image_name']} was written{vt} to "
                            f"{res['drive_name']} ({res['device']}){mn}."
                        )
                    else:
                        final_msg = (
                            f"Practice finished! {res['drive_name']} ({res['device']}) was restored "
                            f"to factory settings as {res['filesystem_label']} ({res['scheme']}) "
                            f"named {res['label']}."
                        )
                else:
                    proc = subprocess.Popen(
                        ["pkexec", HELPER, *job],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        bufsize=1,
                    )
                    self.active_proc = proc
                    stderr_chunks: list[str] = []

                    def read_stderr() -> None:
                        if proc.stderr:
                            stderr_chunks.append(proc.stderr.read())

                    t_err = threading.Thread(target=read_stderr, daemon=True)
                    t_err.start()

                    got_terminal = False
                    if proc.stdout:
                        for line in proc.stdout:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                ev = json.loads(line)
                            except ValueError:
                                continue
                            phase = ev.get("phase", "")
                            if phase == "done":
                                final_kind = "done"
                                final_msg = ev.get("message", "Finished.")
                                got_terminal = True
                            elif phase == "cancelled":
                                final_kind = "cancelled"
                                final_msg = ev.get("message", "Operation cancelled.")
                                got_terminal = True
                            elif phase == "error":
                                final_kind = "error"
                                final_msg = ev.get("message", "Operation failed.")
                                got_terminal = True
                            else:
                                handle_event(ev)

                    rc = proc.wait()
                    if proc.stdin:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                    t_err.join(timeout=2)
                    stderr_text = "".join(stderr_chunks).strip()
                    self.active_proc = None

                    if not got_terminal:
                        if rc in (126, 127):
                            final_kind = "cancelled"
                            final_msg = "Administrator permission was not given. Nothing changed."
                        elif rc == 2:
                            final_kind = "cancelled"
                            final_msg = "Operation cancelled."
                        elif rc != 0:
                            final_kind = "error"
                            final_msg = stderr_text or f"The operation failed (exit code {rc})."
                        else:
                            final_kind = "done"
                            final_msg = "Finished."
            except CancelledError:
                final_kind = "cancelled"
                final_msg = (
                    "Cancelled. The USB drive was stopped partway through and may need "
                    "Restore USB to factory settings."
                )
            except (UsbError, OSError) as e:
                final_kind = "error"
                final_msg = str(e)

            GLib.idle_add(finish, final_kind, final_msg)

        def finish(kind: str, msg: str) -> bool:
            self.busy = False
            self.active_proc = None
            self.active_cancel_event = None
            if kind == "done":
                self.progress.set_fraction(1.0)
                self.progress.set_text("Done")
                _play_sound("done")
            else:
                self.progress.set_fraction(0.0)
                self.progress.set_text("Cancelled" if kind == "cancelled" else "Failed")
                _play_sound("error")

            self.refresh_drives(announce=False)
            self.say(msg, speak=True)

            if kind == "done":
                self.message(msg, Gtk.MessageType.INFO, title="Finished")
            elif kind == "cancelled":
                self.message(msg, Gtk.MessageType.WARNING, title="Cancelled")
            else:
                self.message(msg, Gtk.MessageType.ERROR, title="Error")

            self.view.grab_focus()
            return False

        threading.Thread(target=work, daemon=True).start()

    def _on_progress_event(self, ev: dict) -> bool:
        phase = ev.get("phase", "")
        pct = ev.get("percent")
        msg = ev.get("message", "")

        if isinstance(pct, (int, float)):
            frac = max(0.0, min(1.0, float(pct) / 100.0))
            self.progress.set_fraction(frac)
        if msg:
            self.progress.set_text(msg)
            self.status.set_text(msg)

        if phase != self.last_announced_phase:
            self.last_announced_phase = phase
            self.last_announced_bucket = 0
            if msg:
                self.say(msg, speak=True)
        elif phase in ("write", "verify", "erase") and isinstance(pct, (int, float)):
            bucket = int(pct) // 10
            if bucket > self.last_announced_bucket and bucket < 10:
                self.last_announced_bucket = bucket
                verb = {"write": "Writing", "verify": "Verifying", "erase": "Erasing"}[phase]
                eta = ev.get("eta") or ""
                spoken = f"{verb} {bucket * 10} percent" + (f", {eta}" if eta else "")
                self.say(spoken, speak=True)

        return False


def main() -> int:
    demo_mode = "--demo" in sys.argv
    initial_iso = None
    for arg in sys.argv[1:]:
        if not arg.startswith("-"):
            initial_iso = arg
            break

    demo_backend = None
    if demo_mode:
        from usb_demo import DemoBackend
        demo_backend = DemoBackend()

    app = Gtk.Application(application_id=None)

    def on_activate(a: Gtk.Application) -> None:
        win = UsbUtilityWindow(a, demo_backend=demo_backend, initial_iso=initial_iso)
        win.show_all()

    app.connect("activate", on_activate)
    return app.run([])


if __name__ == "__main__":
    sys.exit(main())
