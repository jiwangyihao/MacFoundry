import AppKit
import Foundation
import SwiftUI

extension UIOnlySnapshot {
    @MainActor func render() -> Int32 {
        func save(_ data: Data, to url: URL) throws {
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: url, options: .atomic)
        }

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
}

@MainActor
final class WorkbenchAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let store: WorkbenchStore
    let smokeOptions: SmokeOptions

    private var statusItem: NSStatusItem?
    private var mainWindow: NSWindow?
    private var termSource: DispatchSourceSignal?
    private var intSource: DispatchSourceSignal?

    init(smokeOptions: SmokeOptions, store: WorkbenchStore? = nil) {
        self.smokeOptions = smokeOptions
        self.store = store ?? WorkbenchStore()
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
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
        } else if smokeOptions.backgroundOnly {
            store.startAutoRefresh()
            Task { @MainActor in
                await self.store.refreshAll()
            }
        } else {
            openMainWindow(activate: true)
            store.startAutoRefresh()
            Task { @MainActor in
                await self.store.refreshAll()
            }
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
        let report: [String: Any] = [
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
