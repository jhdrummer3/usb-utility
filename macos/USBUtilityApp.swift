import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

struct DriveItem: Identifiable, Hashable, Decodable {
    var id: String { path }
    let path: String
    let name: String
    let display_name: String
    let size: Int64
    let size_text: String
    let read_only: Bool
    let contents: String
    let summary: String
    let auto_fs: String
    let auto_fs_label: String
}

struct DriveListResponse: Decodable {
    let drives: [DriveItem]?
    let error: String?
}

struct ImageInfoItem: Decodable {
    let path: String
    let name: String
    let size: Int64
    let size_text: String
    let is_iso9660: Bool
    let is_hybrid_bootable: Bool
    let is_dmg: Bool
    let is_udif_dmg: Bool
    let is_windows_iso: Bool
    let windows_wim_size: Int64
    let volume_id: String
    let note: String
    let auto_write_mode: String
}

struct RestorePlan: Decodable {
    let filesystem: String
    let filesystem_label: String
    let label: String
    let scheme: String
}

struct MessageResponse: Decodable {
    let message: String?
    let error: String?
}

struct ProgressEvent: Decodable {
    let phase: String
    let percent: Double?
    let message: String?
    let eta: String?
}

private func shellQuote(_ value: String) -> String {
    return "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
}

private func appleScriptEscape(_ value: String) -> String {
    return value
        .replacingOccurrences(of: "\\", with: "\\\\")
        .replacingOccurrences(of: "\"", with: "\\\"")
}

@MainActor
final class USBUtilityModel: ObservableObject {
    @Published var drives: [DriveItem] = []
    @Published var selectedDrivePath: String?
    @Published var selectedImage: ImageInfoItem?
    @Published var writeMode: String = "auto"
    @Published var verifyAfterWrite: Bool = true
    @Published var isBusy: Bool = false
    @Published var progressValue: Double = 0.0
    @Published var progressText: String = "Ready"
    @Published var statusText: String = "Checking USB drives..."

    @Published var showRestoreSheet: Bool = false
    @Published var restoreFS: String = "auto"
    @Published var restoreLabel: String = "USB_DRIVE"
    @Published var restoreFullErase: Bool = false

    @Published var alertTitle: String = ""
    @Published var alertMessage: String = ""
    @Published var showAlert: Bool = false

    private var cancelFilePath: String?
    private var lastAnnouncedPhase: String = ""
    private var lastAnnouncedBucket: Int = -1
    private var observers: [NSObjectProtocol] = []

    var selectedDrive: DriveItem? {
        guard let p = selectedDrivePath else { return nil }
        return drives.first { $0.path == p }
    }

    var canWrite: Bool {
        guard let d = selectedDrive else { return false }
        return !isBusy && !d.read_only && selectedImage != nil
    }

    var canRestore: Bool {
        guard let d = selectedDrive else { return false }
        return !isBusy && !d.read_only
    }

    var canEject: Bool {
        return !isBusy && selectedDrive != nil
    }

    private var resourceDir: String {
        if let res = Bundle.main.resourcePath,
           FileManager.default.fileExists(atPath: (res as NSString).appendingPathComponent("usb_cli.py")) {
            return res
        }
        return FileManager.default.currentDirectoryPath
    }

    private var pythonPath: String {
        for candidate in ["/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"] {
            if FileManager.default.isExecutableFile(atPath: candidate) {
                return candidate
            }
        }
        return "/usr/bin/python3"
    }

    init() {
        setupVolumeNotifications()
        refreshDrives(announceChange: false)
    }

    deinit {
        let nc = NSWorkspace.shared.notificationCenter
        for obs in observers {
            nc.removeObserver(obs)
        }
    }

    private func setupVolumeNotifications() {
        let nc = NSWorkspace.shared.notificationCenter
        for name in [NSWorkspace.didMountNotification, NSWorkspace.didUnmountNotification] {
            let obs = nc.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor in
                    guard let self = self, !self.isBusy else { return }
                    try? await Task.sleep(nanoseconds: 600_000_000)
                    self.refreshDrives(announceChange: true)
                }
            }
            observers.append(obs)
        }
    }

    func announce(_ text: String) {
        statusText = text
        NSAccessibility.post(
            element: NSApp as Any,
            notification: .announcementRequested,
            userInfo: [
                .announcement: text,
                .priority: NSAccessibilityPriorityLevel.high.rawValue,
            ]
        )
    }

    private nonisolated func runCLI(_ args: [String], resourceDir: String, pythonPath: String) -> (Int32, Data, String) {
        let cli = (resourceDir as NSString).appendingPathComponent("usb_cli.py")
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.arguments = [cli] + args
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = resourceDir
        proc.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
            let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            proc.waitUntilExit()
            return (proc.terminationStatus, outData, String(data: errData, encoding: .utf8) ?? "")
        } catch {
            return (1, Data(), error.localizedDescription)
        }
    }

    func refreshDrives(announceChange: Bool) {
        let resDir = resourceDir
        let py = pythonPath
        let oldPaths = Set(drives.map { $0.path })
        let prevSelected = selectedDrivePath

        DispatchQueue.global(qos: .userInitiated).async {
            let (_, data, errStr) = self.runCLI(["list"], resourceDir: resDir, pythonPath: py)
            DispatchQueue.main.async {
                guard let decoded = try? JSONDecoder().decode(DriveListResponse.self, from: data) else {
                    self.announce("Could not list USB drives. \(errStr)")
                    return
                }
                if let err = decoded.error {
                    self.announce(err)
                    return
                }
                let list = decoded.drives ?? []
                self.drives = list
                if let prev = prevSelected, list.contains(where: { $0.path == prev }) {
                    self.selectedDrivePath = prev
                } else {
                    self.selectedDrivePath = list.first?.path
                }

                let newPaths = Set(list.map { $0.path })
                let added = list.filter { !oldPaths.contains($0.path) }
                if announceChange && !added.isEmpty {
                    let names = added.map { $0.summary }.joined(separator: "; ")
                    self.announce("USB drive connected: \(names)")
                } else if list.isEmpty {
                    let msg = "No external USB drives found. Plug in a USB drive or press Command+R to refresh."
                    if announceChange { self.announce(msg) } else { self.statusText = msg }
                } else if list.count == 1 {
                    let msg = "1 USB drive found: \(list[0].summary)."
                    if announceChange { self.announce(msg) } else { self.statusText = msg }
                } else {
                    let msg = "\(list.count) USB drives found."
                    if announceChange { self.announce(msg) } else { self.statusText = msg }
                }
                _ = newPaths
            }
        }
    }

    func chooseImage() {
        let panel = NSOpenPanel()
        panel.title = "Choose ISO, IMG, or DMG image"
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        let exts = ["iso", "img", "dmg"]
        let types = exts.compactMap { UTType(filenameExtension: $0) }
        if !types.isEmpty {
            panel.allowedContentTypes = types
        }
        let downloads = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads")
        if FileManager.default.fileExists(atPath: downloads.path) {
            panel.directoryURL = downloads
        }
        if panel.runModal() == .OK, let url = panel.url {
            inspectImage(path: url.path)
        }
    }

    func inspectImage(path: String) {
        let resDir = resourceDir
        let py = pythonPath
        DispatchQueue.global(qos: .userInitiated).async {
            let (rc, data, errStr) = self.runCLI(["inspect", path], resourceDir: resDir, pythonPath: py)
            DispatchQueue.main.async {
                if rc == 0, let info = try? JSONDecoder().decode(ImageInfoItem.self, from: data) {
                    self.selectedImage = info
                    self.announce("Selected \(info.name), \(info.size_text). \(info.note)")
                } else if let msg = try? JSONDecoder().decode(MessageResponse.self, from: data), let err = msg.error {
                    self.showDialog(title: "Invalid Image", message: err)
                } else {
                    self.showDialog(title: "Invalid Image", message: errStr.isEmpty ? "Could not inspect image." : errStr)
                }
            }
        }
    }

    func confirmAndWrite() {
        guard let drive = selectedDrive, let image = selectedImage else { return }
        let effectiveMode = writeMode == "auto" ? image.auto_write_mode : writeMode
        let modeDesc = effectiveMode == "windows"
            ? "Windows bootable USB mode"
            : (image.is_udif_dmg ? "Convert Apple DMG and write raw" : "Raw image write")

        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Write \(image.name) to \(drive.display_name)?"
        alert.informativeText = """
        Image: \(image.name) (\(image.size_text))
        Target: \(drive.summary)
        Current contents: \(drive.contents)
        Mode: \(modeDesc)
        Verify after writing: \(verifyAfterWrite ? "Yes" : "No")

        WARNING: Everything currently on this USB drive will be permanently erased.
        """
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Write to USB")
        if alert.runModal() != .alertSecondButtonReturn {
            announce("Write cancelled. Nothing changed.")
            return
        }

        runPrivilegedHelper(
            args: ["write", drive.path, image.path, verifyAfterWrite ? "1" : "0", effectiveMode],
            actionLabel: "Writing disk image"
        )
    }

    func confirmAndRestore() {
        guard let drive = selectedDrive else { return }
        let resDir = resourceDir
        let py = pythonPath
        let (rc, data, _) = runCLI(["plan-restore", String(drive.size), restoreFS, restoreLabel],
                                   resourceDir: resDir, pythonPath: py)
        guard rc == 0, let plan = try? JSONDecoder().decode(RestorePlan.self, from: data) else {
            showDialog(title: "Restore Error", message: "Could not plan factory restore options.")
            return
        }

        showRestoreSheet = false
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "Restore \(drive.display_name) to factory settings?"
        alert.informativeText = """
        Target: \(drive.summary)
        Current contents: \(drive.contents)
        New format: \(plan.filesystem_label) (\(plan.scheme)), named \(plan.label)
        Erase mode: \(restoreFullErase ? "Full erase (zeros entire drive, slower)" : "Quick factory restore")

        WARNING: Everything currently on this USB drive will be permanently erased.
        """
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Restore USB")
        if alert.runModal() != .alertSecondButtonReturn {
            announce("Factory restore cancelled. Nothing changed.")
            return
        }

        runPrivilegedHelper(
            args: ["restore", drive.path, plan.filesystem, plan.label, restoreFullErase ? "1" : "0"],
            actionLabel: "Restoring USB drive"
        )
    }

    func ejectSelected() {
        guard let drive = selectedDrive else { return }
        isBusy = true
        progressText = "Ejecting..."
        announce("Safely ejecting \(drive.display_name)...")
        let resDir = resourceDir
        let py = pythonPath
        let devPath = drive.path

        DispatchQueue.global(qos: .userInitiated).async {
            let (rc, data, errStr) = self.runCLI(["eject", devPath], resourceDir: resDir, pythonPath: py)
            DispatchQueue.main.async {
                self.isBusy = false
                self.progressValue = 0
                self.progressText = "Ready"
                self.refreshDrives(announceChange: false)
                if rc == 0, let resp = try? JSONDecoder().decode(MessageResponse.self, from: data),
                   let msg = resp.message {
                    self.announce(msg)
                    self.showDialog(title: "Safe to Unplug", message: msg)
                } else if let resp = try? JSONDecoder().decode(MessageResponse.self, from: data),
                          let err = resp.error {
                    self.announce(err)
                    self.showDialog(title: "Eject Failed", message: err)
                } else {
                    let msg = errStr.isEmpty ? "Could not eject USB drive." : errStr
                    self.announce(msg)
                    self.showDialog(title: "Eject Failed", message: msg)
                }
            }
        }
    }

    func cancelActive() {
        guard isBusy, let cPath = cancelFilePath else { return }
        announce("Cancelling...")
        FileManager.default.createFile(atPath: cPath, contents: Data("cancel\n".utf8))
    }

    private func runPrivilegedHelper(args: [String], actionLabel: String) {
        isBusy = true
        progressValue = 0
        progressText = "\(actionLabel)..."
        lastAnnouncedPhase = ""
        lastAnnouncedBucket = -1
        announce("\(actionLabel). Enter your macOS administrator password when prompted.")

        let resDir = resourceDir
        let py = pythonPath
        let helper = (resDir as NSString).appendingPathComponent("usb_utility_helper.py")
        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("usb-utility-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        let progressFile = tmpDir.appendingPathComponent("progress.jsonl").path
        let cancelFile = tmpDir.appendingPathComponent("cancel").path
        FileManager.default.createFile(atPath: progressFile, contents: nil)
        self.cancelFilePath = cancelFile

        let envPrefix = [
            "PYTHONPATH=\(shellQuote(resDir))",
            "USB_UTILITY_PROGRESS_FILE=\(shellQuote(progressFile))",
            "USB_UTILITY_CANCEL_FILE=\(shellQuote(cancelFile))",
        ].joined(separator: " ")
        let cmdParts = ([py, helper] + args).map(shellQuote).joined(separator: " ")
        let shellCmd = "\(envPrefix) \(cmdParts)"
        let script = "do shell script \"\(appleScriptEscape(shellCmd))\" with administrator privileges"

        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            proc.arguments = ["-e", script]
            let errPipe = Pipe()
            proc.standardOutput = Pipe()
            proc.standardError = errPipe

            var stopTail = false
            var finalKind = "done"
            var finalMsg = ""
            var gotTerminal = false

            let tailQueue = DispatchQueue(label: "usb-utility.tail")
            tailQueue.async {
                var offset: UInt64 = 0
                while !stopTail {
                    if let fh = FileHandle(forReadingAtPath: progressFile) {
                        fh.seek(toFileOffset: offset)
                        let newData = fh.readDataToEndOfFile()
                        offset += UInt64(newData.count)
                        fh.closeFile()
                        if !newData.isEmpty, let chunk = String(data: newData, encoding: .utf8) {
                            for line in chunk.split(separator: "\n") {
                                guard let lineData = line.data(using: .utf8),
                                      let ev = try? JSONDecoder().decode(ProgressEvent.self, from: lineData)
                                else { continue }
                                if ev.phase == "done" || ev.phase == "cancelled" || ev.phase == "error" {
                                    finalKind = ev.phase
                                    finalMsg = ev.message ?? ""
                                    gotTerminal = true
                                } else {
                                    DispatchQueue.main.async {
                                        self.handleProgress(ev)
                                    }
                                }
                            }
                        }
                    }
                    Thread.sleep(forTimeInterval: 0.2)
                }
            }

            var rc: Int32 = 1
            var errText = ""
            do {
                try proc.run()
                let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                proc.waitUntilExit()
                rc = proc.terminationStatus
                errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            } catch {
                errText = error.localizedDescription
            }

            Thread.sleep(forTimeInterval: 0.25)
            stopTail = true
            try? FileManager.default.removeItem(at: tmpDir)

            if !gotTerminal {
                if errText.localizedCaseInsensitiveContains("User canceled") || errText.contains("-128") {
                    finalKind = "cancelled"
                    finalMsg = "Administrator permission was not given. Nothing changed."
                } else if rc != 0 {
                    finalKind = "error"
                    finalMsg = errText.isEmpty ? "The operation failed (exit code \(rc))." : errText
                } else {
                    finalKind = "done"
                    finalMsg = "Finished."
                }
            }

            DispatchQueue.main.async {
                self.isBusy = false
                self.cancelFilePath = nil
                self.progressValue = finalKind == "done" ? 1.0 : 0.0
                self.progressText = finalKind == "done" ? "Done" : (finalKind == "cancelled" ? "Cancelled" : "Failed")
                self.refreshDrives(announceChange: false)
                self.announce(finalMsg)
                let title = finalKind == "done" ? "Finished" : (finalKind == "cancelled" ? "Cancelled" : "Error")
                self.showDialog(title: title, message: finalMsg)
            }
        }
    }

    private func handleProgress(_ ev: ProgressEvent) {
        if let pct = ev.percent {
            progressValue = max(0.0, min(1.0, pct / 100.0))
        }
        if let msg = ev.message, !msg.isEmpty {
            progressText = msg
            statusText = msg
        }
        if ev.phase != lastAnnouncedPhase {
            lastAnnouncedPhase = ev.phase
            lastAnnouncedBucket = 0
            if let msg = ev.message, !msg.isEmpty {
                announce(msg)
            }
        } else if let pct = ev.percent, ["write", "verify", "erase"].contains(ev.phase) {
            let bucket = Int(pct) / 10
            if bucket > lastAnnouncedBucket && bucket < 10 {
                lastAnnouncedBucket = bucket
                let verb = ev.phase == "verify" ? "Verifying" : (ev.phase == "erase" ? "Erasing" : "Writing")
                announce("\(verb) \(bucket * 10) percent")
            }
        }
    }

    private func showDialog(title: String, message: String) {
        alertTitle = title
        alertMessage = message
        showAlert = true
    }
}

struct ContentView: View {
    @ObservedObject var model: USBUtilityModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("USB Drives")
                .font(.headline)

            List(model.drives, selection: $model.selectedDrivePath) { drive in
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(drive.display_name + (drive.read_only ? " (Read-only)" : ""))
                            .fontWeight(.medium)
                        Text("\(drive.size_text) • \(drive.path) • \(drive.contents)")
                            .font(.caption)
                            .foregroundColor(.secondary)
                    }
                    Spacer()
                }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("\(drive.summary), \(drive.contents)")
                .tag(drive.path)
            }
            .frame(minHeight: 130)
            .disabled(model.isBusy)
            .accessibilityLabel("USB drives list")

            Divider()

            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    TextField("No ISO, IMG, or DMG image chosen yet",
                              text: .constant(model.selectedImage?.path ?? ""))
                        .disabled(true)
                        .accessibilityLabel("Selected disk image")
                    Button("Choose Image...") {
                        model.chooseImage()
                    }
                    .keyboardShortcut("o", modifiers: .command)
                    .disabled(model.isBusy)
                }

                if let info = model.selectedImage {
                    Text("\(info.name) — \(info.size_text) — \(info.note)")
                        .font(.callout)
                        .foregroundColor(.secondary)
                        .textSelection(.enabled)
                }

                Picker("Write mode:", selection: $model.writeMode) {
                    Text("Automatic (recommended)").tag("auto")
                    Text("Raw image write (Linux / Mac DMG / hybrid ISO)").tag("raw")
                    Text("Windows bootable USB (UEFI / NTFS)").tag("windows")
                }
                .disabled(model.isBusy)

                Toggle("Verify after writing (recommended)", isOn: $model.verifyAfterWrite)
                    .disabled(model.isBusy)
            }

            HStack(spacing: 10) {
                Button("Write Image to USB") {
                    model.confirmAndWrite()
                }
                .disabled(!model.canWrite)

                Button("Restore to Factory Settings...") {
                    model.showRestoreSheet = true
                }
                .disabled(!model.canRestore)

                Button("Safely Eject") {
                    model.ejectSelected()
                }
                .keyboardShortcut("e", modifiers: .command)
                .disabled(!model.canEject)

                Button("Refresh") {
                    model.refreshDrives(announceChange: true)
                }
                .keyboardShortcut("r", modifiers: .command)
                .disabled(model.isBusy)

                Spacer()

                Button("Cancel") {
                    model.cancelActive()
                }
                .disabled(!model.isBusy)
            }

            VStack(alignment: .leading, spacing: 4) {
                ProgressView(value: model.progressValue)
                    .accessibilityLabel("Operation progress")
                Text(model.statusText)
                    .font(.callout)
                    .textSelection(.enabled)
            }
        }
        .padding(16)
        .frame(minWidth: 700, minHeight: 480)
        .sheet(isPresented: $model.showRestoreSheet) {
            RestoreSheet(model: model)
        }
        .alert(model.alertTitle, isPresented: $model.showAlert) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(model.alertMessage)
        }
    }
}

struct RestoreSheet: View {
    @ObservedObject var model: USBUtilityModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Restore USB to Factory Settings")
                .font(.headline)

            if let drive = model.selectedDrive {
                Text("Drive: \(drive.summary)\nFactory default for this size: \(drive.auto_fs_label)")
                    .font(.callout)
                    .foregroundColor(.secondary)
            }

            Picker("Filesystem:", selection: $model.restoreFS) {
                Text("Factory default (FAT32 up to 32 GB, exFAT over 32 GB)").tag("auto")
                Text("FAT32 (works everywhere, files up to 4 GB)").tag("fat32")
                Text("exFAT (Mac, Windows, Linux — files over 4 GB)").tag("exfat")
                Text("Mac OS Extended (HFS+, GPT)").tag("hfsplus")
                Text("APFS (modern macOS, GPT)").tag("apfs")
                Text("NTFS (Windows — requires Homebrew ntfs-3g)").tag("ntfs")
            }

            TextField("Drive name:", text: $model.restoreLabel)

            Toggle("Full erase (overwrite entire drive with zeros — slower)", isOn: $model.restoreFullErase)

            HStack {
                Spacer()
                Button("Cancel") {
                    model.showRestoreSheet = false
                }
                .keyboardShortcut(.cancelAction)
                Button("Continue") {
                    model.confirmAndRestore()
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 520)
    }
}

@main
struct USBUtilityApp: App {
    @StateObject private var model = USBUtilityModel()

    var body: some Scene {
        WindowGroup("USB Utility") {
            ContentView(model: model)
        }
    }
}
