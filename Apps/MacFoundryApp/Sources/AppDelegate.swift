import AppKit
import Foundation
import SwiftUI

extension UIOnlySnapshot {
    @MainActor func render() -> Int32 {
        // No application delegate, window, status item or runtime-backed store.
        let renderer = ImageRenderer(content: MainWorkbenchView.uncheckedView(tab: tab))
        var bytes = 0, width = 0, height = 0
        var failure: String?
        do {
            guard let bitmap = renderer.cgImage,
                  let png = NSBitmapImageRep(cgImage: bitmap).representation(using: .png, properties: [:]),
                  !png.isEmpty else { throw CocoaError(.fileWriteUnknown) }
            try save(png, to: image)
            bytes = png.count
            width = bitmap.width
            height = bitmap.height
        } catch {
            failure = error.localizedDescription
        }
        do {
            let data = try result(bytes: bytes, width: width, height: height, error: failure)
            if let report { try save(data, to: report) }
            FileHandle.standardOutput.write(data)
            FileHandle.standardOutput.write(Data([0x0a]))
            return failure == nil ? 0 : 1
        } catch {
            fputs("Cannot write UI-only report: \(error.localizedDescription)\n", stderr)
            return 1
        }
    }
}

struct SmokeOptions: Sendable {
    var backgroundOnly: Bool = false
    var smokeSnapshotPath: String? = nil
    var smokeReportPath: String? = nil
    var smokeTab: WorkbenchTab = .environment
    var smokeHoldSeconds: Double = 0.0
    var ensureApprovedObserver = false
    var observerReport: URL?
    var captureDesktop: URL?
    var captureDirectory: URL?
}

extension SmokeOptions {
    init?(operatorArguments: [String]) {
        self.init()
        var seen = Set<String>()
        var args = operatorArguments.makeIterator()
        while let flag = args.next() {
            guard seen.insert(flag).inserted else { return nil }
            switch flag {
            case "--background": backgroundOnly = true
            case "--ensure-approved-observer":
                ensureApprovedObserver = true
                backgroundOnly = true
            case "--observer-report", "--capture-desktop", "--capture-directory":
                guard let path = args.next(), !path.isEmpty, !path.hasPrefix("-") else { return nil }
                let url = URL(fileURLWithPath: path)
                if flag == "--observer-report" { observerReport = url }
                else if flag == "--capture-directory" { captureDirectory = url }
                else { captureDesktop = url }
            default: return nil
            }
        }
        guard observerReport == nil || ensureApprovedObserver,
              captureDesktop == nil || seen.count == 1 else { return nil }
    }
}

@MainActor
final class WorkbenchAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let store: WorkbenchStore
    let smokeOptions: SmokeOptions

    private var statusItem: NSStatusItem?
    private var mainWindow: NSWindow?
    private var termSource: DispatchSourceSignal?
    private var intSource: DispatchSourceSignal?
    private var captureSource: DispatchSourceSignal?
    private var captureNumber = 0

    init(smokeOptions: SmokeOptions, store: WorkbenchStore? = nil) {
        self.smokeOptions = smokeOptions
        self.store = store ?? WorkbenchStore()
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        if let image = smokeOptions.captureDesktop {
            Task { @MainActor in
                let ok = await self.capture(to: image)
                exit(ok ? 0 : 1)
            }
            return
        }
        setupSignalHandlers()
        setupStatusItem()
        setupMainWindow()

        store.onStateChanged = { [weak self] in
            self?.updateStatusItem()
        }
        updateStatusItem()

        if smokeOptions.smokeSnapshotPath != nil {
            store.selectedTab = smokeOptions.smokeTab
            if let win = mainWindow {
                win.center()
                win.orderBack(nil)
            }
            Task { @MainActor in
                await self.runSmokeSnapshot()
            }
        } else {
            if !smokeOptions.backgroundOnly { openMainWindow(activate: true) }
            Task { @MainActor in
                if self.smokeOptions.ensureApprovedObserver, !(await self.ensureObserver()) { exit(1) }
                self.store.startAutoRefresh()
                await self.store.refreshAll()
            }
        }
    }

    private func publish(_ result: [String: Any], to file: URL?) -> Bool {
        do {
            var data = try JSONSerialization.data(withJSONObject: result, options: .sortedKeys)
            data.append(10)
            if let file {
                try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
                try data.write(to: file, options: .withoutOverwriting)
            } else {
                try FileHandle.standardOutput.write(contentsOf: data)
            }
            return result["ok"] as? Bool == true
        } catch {
            fputs("Cannot publish Manager result: \(error.localizedDescription)\n", stderr)
            return false
        }
    }

    private func ensureObserver() async -> Bool {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let product = home.appendingPathComponent(".local/share/MacFoundry")
        let runtime = product.appendingPathComponent("runtime")
        let report = smokeOptions.observerReport
        guard geteuid() != 0,
              Bundle.main.executableURL?.path == "/Applications/MacFoundry.app/Contents/MacOS/MacFoundry",
              store.bridge.resolution.status == "matched", store.bridge.repoRoot?.path == runtime.path,
              runtime.resolvingSymlinksInPath().path == runtime.path else {
            return publish(["ok": false, "error": "Requires the installed Manager and matching ordinary-user runtime"], to: report)
        }
        let result = await Task.detached { () -> Data in
            let process = Process()
            process.executableURL = product.appendingPathComponent("venv/bin/python")
            process.currentDirectoryURL = runtime.appendingPathComponent("Runtime")
            process.environment = ["HOME": home.path, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONNOUSERSITE": "1"]
            process.arguments = ["-m", "ew_framework.app_observer_session", "--ensure-approved"]
            process.standardInput = FileHandle.nullDevice
            let pipe = Pipe()
            process.standardOutput = pipe
            let done = DispatchSemaphore(value: 0)
            process.terminationHandler = { _ in done.signal() }
            try process.run()
            guard done.wait(timeout: .now() + 25) == .success else {
                process.terminate()
                throw URLError(.timedOut)
            }
            let data = try pipe.fileHandleForReading.read(upToCount: 8193) ?? Data()
            guard data.count <= 8192 else { throw CocoaError(.fileReadTooLarge) }
            if process.terminationStatus != 0 {
                let message = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
                throw NSError(domain: "MacFoundry.Observer", code: Int(process.terminationStatus),
                              userInfo: [NSLocalizedDescriptionKey: message ?? "Observer process failed (\(process.terminationStatus))"])
            }
            return data
        }.result
        do {
            guard let value = try JSONSerialization.jsonObject(with: result.get()) as? [String: Any],
                  value["ok"] as? Bool == true, value["ownerPid"] as? Int == Int(getpid()) else {
                throw CocoaError(.fileReadCorruptFile)
            }
            return publish(value, to: report)
        } catch {
            return publish(["ok": false, "error": String(error.localizedDescription.prefix(512))], to: report)
        }
    }

    private func capture(to image: URL) async -> Bool {
        let report = image.deletingPathExtension().appendingPathExtension("json")
        guard image.pathExtension.lowercased() != "json", !FileManager.default.fileExists(atPath: report.path) else {
            fputs("Capture requires a separate, unused JSON report path: \(report.path)\n", stderr)
            return false
        }
        do {
            try FileManager.default.createDirectory(at: image.deletingLastPathComponent(), withIntermediateDirectories: true)
            var result = try await NativeSurfaceCapture.capture(display: true, window: nil, to: image)
            result["ok"] = true
            result["path"] = image.path
            return publish(result, to: report)
        } catch {
            return publish(["ok": false, "error": error.localizedDescription, "path": image.path], to: report)
        }
    }

    private func captureDesktop(in directory: URL) {
        var image: URL
        repeat {
            captureNumber += 1
            image = directory.appendingPathComponent(String(format: "capture-%04d.png", captureNumber))
        } while FileManager.default.fileExists(atPath: image.path) ||
                FileManager.default.fileExists(atPath: image.deletingPathExtension().appendingPathExtension("json").path)
        Task { @MainActor [image] in
            _ = await self.capture(to: image)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        store.stopAutoRefresh()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    private func setupSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        term.setEventHandler { NSApp.terminate(nil) }
        term.resume()
        termSource = term

        let intr = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intr.setEventHandler { NSApp.terminate(nil) }
        intr.resume()
        intSource = intr

        if let directory = smokeOptions.captureDirectory {
            signal(SIGUSR1, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: .main)
            source.setEventHandler { [weak self] in self?.captureDesktop(in: directory) }
            source.resume()
            captureSource = source
        }
    }

    private func setupStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.isVisible = true
        statusItem = item
    }

    private func setupMainWindow() {
        let rootView = MainWorkbenchView(store: store)
        let hosting = NSHostingView(rootView: rootView)
        hosting.frame = NSRect(x: 0, y: 0, width: 980, height: 680)

        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 980, height: 680),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "MacFoundry Manager"
        window.minSize = NSSize(width: 820, height: 560)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.contentView = hosting
        window.setAccessibilityIdentifier("mf.manager.window")
        mainWindow = window
    }

    private func updateStatusItem() {
        guard let item = statusItem else { return }
        if let button = item.button {
            let img = NSImage(systemSymbolName: store.badgeState.symbolName, accessibilityDescription: "MacFoundry \(store.badgeState.shortLabel)")
            img?.isTemplate = true
            button.image = img
            button.toolTip = "MacFoundry — \(store.badgeState.shortLabel) (\(store.badgeState.zhLabel))"
        }

        item.menu = makeStatusMenu()
    }

    func makeStatusMenu() -> NSMenu {
        let menu = NSMenu()
        let header = NSMenuItem(title: "MacFoundry — \(store.badgeState.shortLabel) (\(store.badgeState.zhLabel))", action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)

        let gate1 = (store.status?.admission.envOptIn == true) ? "ON" : "OFF"
        let hiddenCount = store.status?.daemon.hiddenBundles.count ?? 0
        let sub = NSMenuItem(title: "Gate 1: \(gate1) · Hidden Slots: \(hiddenCount) · Modules: \(store.modules.count)", action: nil, keyEquivalent: "")
        sub.isEnabled = false
        menu.addItem(sub)

        menu.addItem(.separator())

        let openItem = NSMenuItem(title: "Open MacFoundry Manager", action: #selector(menuOpenWindow), keyEquivalent: "o")
        openItem.target = self
        menu.addItem(openItem)

        let rollbackItem = NSMenuItem(title: "Safe Mode & Emergency Rollback...", action: #selector(menuSafeModeRollback), keyEquivalent: "r")
        rollbackItem.target = self
        menu.addItem(rollbackItem)

        let refreshItem = NSMenuItem(title: "Refresh Status", action: #selector(menuRefresh), keyEquivalent: "")
        refreshItem.target = self
        menu.addItem(refreshItem)

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "Quit MacFoundry", action: #selector(menuQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        return menu
    }

    private func openMainWindow(activate: Bool) {
        guard let win = mainWindow else { return }
        if activate {
            win.makeKeyAndOrderFront(nil)
            NSApp.activate()
        } else {
            win.orderBack(nil)
        }
    }

    @objc private func menuOpenWindow() {
        openMainWindow(activate: true)
    }

    @objc private func menuSafeModeRollback() {
        openMainWindow(activate: true)
        store.showRollbackConfirm = true
    }

    @objc private func menuRefresh() {
        Task { @MainActor in
            await store.refreshStatus()
        }
    }

    @objc private func menuQuit() {
        NSApp.terminate(nil)
    }

    // MARK: - Non-activating Self-Contained UI Render & Smoke Snapshot

    private func runSmokeSnapshot() async {
        await store.refreshAll()
        updateStatusItem()
        try? await Task.sleep(nanoseconds: 600_000_000)

        var screenshotBytes = 0
        var screenshotWidth = 0
        var screenshotHeight = 0
        var captureError: String? = nil

        if let win = mainWindow, let view = win.contentView, let outPath = smokeOptions.smokeSnapshotPath {
            view.layoutSubtreeIfNeeded()
            win.displayIfNeeded()
            let bounds = view.bounds
            if let rep = view.bitmapImageRepForCachingDisplay(in: bounds) {
                view.cacheDisplay(in: bounds, to: rep)
                if let png = rep.representation(using: .png, properties: [:]) {
                    let outURL = URL(fileURLWithPath: outPath)
                    do {
                        try FileManager.default.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                        try png.write(to: outURL, options: .atomic)
                        screenshotBytes = png.count
                        screenshotWidth = rep.pixelsWide
                        screenshotHeight = rep.pixelsHigh
                    } catch {
                        captureError = error.localizedDescription
                    }
                } else {
                    captureError = "png_encode_failed"
                }
            } else {
                captureError = "bitmap_rep_unavailable"
            }
        } else {
            captureError = "window_unavailable"
        }

        let winFrame = mainWindow?.frame ?? .zero
        var report: [String: Any] = [
            "ok": (captureError == nil && screenshotBytes > 0 && statusItem != nil),
            "pid": Int(getpid()),
            "bundleId": Bundle.main.bundleIdentifier ?? "",
            "statusItemCreated": statusItem != nil,
            "statusMenuItemCount": statusItem?.menu?.items.count ?? 0,
            "windowTitle": mainWindow?.title ?? "",
            "windowNumber": mainWindow?.windowNumber ?? 0,
            "windowFrame": [
                "x": Double(winFrame.origin.x),
                "y": Double(winFrame.origin.y),
                "width": Double(winFrame.size.width),
                "height": Double(winFrame.size.height),
            ],
            "badgeState": store.badgeState.rawValue,
            "selectedTab": store.selectedTab.rawValue,
            "doctorLoaded": store.doctor != nil,
            "doctorEnvironmentReady": store.doctor?.environmentReady ?? false,
            "doctorCheckCount": store.doctor?.checks.count ?? 0,
            "statusLoaded": store.status != nil,
            "policyLoaded": store.policy != nil,
            "moduleCount": store.modules.count,
            "supportsModuleSubcommands": store.supportsModuleSubcommands,
            "screenshotPath": smokeOptions.smokeSnapshotPath ?? "",
            "screenshotBytes": screenshotBytes,
            "screenshotWidth": screenshotWidth,
            "screenshotHeight": screenshotHeight,
            "error": captureError as Any,
        ]

        if store.selectedTab == .modules {
            report["moduleSnapshot"] = store.moduleSnapshotReport()
        }

        if let jsonData = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]) {
            if let reportPath = smokeOptions.smokeReportPath {
                let reportURL = URL(fileURLWithPath: reportPath)
                try? FileManager.default.createDirectory(at: reportURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? jsonData.write(to: reportURL, options: .atomic)
            }
            FileHandle.standardOutput.write(jsonData)
            FileHandle.standardOutput.write(Data([0x0a]))
            fflush(stdout)
        }

        if smokeOptions.smokeHoldSeconds > 0 {
            let ns = UInt64(smokeOptions.smokeHoldSeconds * 1_000_000_000.0)
            try? await Task.sleep(nanoseconds: ns)
        }
        NSApp.terminate(nil)
    }
}
