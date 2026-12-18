import AppKit
import Darwin
import FinderSync
import os

/// Finder supplies the visible URLs. Never enumerate the tree, open a module,
/// or infer its trust, installation or activation state from a file name.
struct ModuleRoot: Equatable {
    let url: URL
    private let canonicalPath: String

    init?(_ directory: URL) {
        let normalized = Self.canonicalFileURL(directory)
        guard normalized.isFileURL, normalized.lastPathComponent.lowercased() == "modules" else { return nil }
        url = normalized
        canonicalPath = normalized.path
    }

    static func canonicalFileURL(_ url: URL) -> URL {
        let standardized = url.standardizedFileURL
        guard standardized.isFileURL else { return standardized }
        var path = standardized.path
        while path.count > 1 && path.hasSuffix("/") {
            path.removeLast()
        }
        if path == "/tmp" || path.hasPrefix("/tmp/") {
            path = "/private" + path
        } else if path == "/var" || path.hasPrefix("/var/") {
            path = "/private" + path
        }
        return URL(fileURLWithPath: path, isDirectory: true)
    }

    static func defaultModulesURL() -> URL {
        let homePath: String
        if let pw = getpwuid(getuid()), let dir = pw.pointee.pw_dir {
            homePath = String(cString: dir)
        } else {
            homePath = FileManager.default.homeDirectoryForCurrentUser.path
        }
        return canonicalFileURL(
            URL(fileURLWithPath: homePath, isDirectory: true)
                .appendingPathComponent(".local/share/MacFoundry/modules", isDirectory: true)
        )
    }

    func badge(for item: URL) -> String? {
        guard item.isFileURL, !item.hasDirectoryPath else { return nil }
        let name = item.lastPathComponent
        guard name == "module.json" || name == "config.json" else { return nil }
        let moduleParent = Self.canonicalFileURL(item.deletingLastPathComponent().deletingLastPathComponent())
        guard moduleParent.path == canonicalPath else { return nil }
        return name
    }
}

@objc(MacFoundryFinderSync)
final class MacFoundryFinderSync: FIFinderSync, NSOpenSavePanelDelegate {
    private static let rootPathKey = "modulesDirectoryPath"
    private static let legacyRootKey = "modulesDirectory"
    private static let disabledKey = "monitoringDisabled"
    private static let configNotificationName = Notification.Name("com.macfoundry.Manager.FinderSync.configChanged")

    private let logger = Logger(subsystem: "com.macfoundry.Manager.FinderSync", category: "FinderSync")
    private let controller = FIFinderSyncController.default()
    private var root: ModuleRoot?
    private var observedURLs: Set<URL> = []

    override init() {
        super.init()
        registerBadge("module.json", label: "Module manifest", symbol: "doc.text.fill", color: .systemOrange)
        registerBadge("config.json", label: "Module configuration", symbol: "gearshape.fill", color: .systemBlue)
        root = loadConfiguredRoot()
        controller.directoryURLs = root.map { [$0.url] } ?? []
        logger.notice("init monitoredRoot=\(self.root?.url.path ?? "none", privacy: .public)")
        DistributedNotificationCenter.default().addObserver(
            self,
            selector: #selector(handleConfigNotification(_:)),
            name: Self.configNotificationName,
            object: nil,
            suspensionBehavior: .deliverImmediately
        )
    }

    deinit {
        DistributedNotificationCenter.default().removeObserver(self)
    }

    private static func configFileURL() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/MacFoundry/finder-sync-config.json")
    }

    private func readConfigFile() -> (disabled: Bool, path: String?)? {
        let url = Self.configFileURL()
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        let disabled = (obj[Self.disabledKey] as? Bool) ?? false
        let path = obj[Self.rootPathKey] as? String
        return (disabled, (path?.isEmpty == false) ? path : nil)
    }

    private func writeConfigFile(disableMonitoring: Bool, path: String?) {
        let url = Self.configFileURL()
        let dir = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        var obj: [String: Any] = [Self.disabledKey: disableMonitoring]
        if let path, !path.isEmpty {
            obj[Self.rootPathKey] = path
        }
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) {
            try? data.write(to: url, options: .atomic)
        }
    }

    private func loadConfiguredRoot() -> ModuleRoot? {
        if let fileCfg = readConfigFile() {
            if fileCfg.disabled {
                return nil
            }
            if let path = fileCfg.path {
                return ModuleRoot(URL(fileURLWithPath: path))
            }
            return ModuleRoot(ModuleRoot.defaultModulesURL())
        }
        let defaults = UserDefaults.standard
        if defaults.bool(forKey: Self.disabledKey) {
            return nil
        }
        if let path = defaults.string(forKey: Self.rootPathKey), !path.isEmpty {
            return ModuleRoot(URL(fileURLWithPath: path))
        }
        if let legacyURL = defaults.url(forKey: Self.legacyRootKey) {
            return ModuleRoot(legacyURL)
        }
        return ModuleRoot(ModuleRoot.defaultModulesURL())
    }

    private func registerBadge(_ identifier: String, label: String, symbol: String, color: NSColor) {
        let size = NSSize(width: 320, height: 320)
        let image: NSImage
        if let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: 320,
            pixelsHigh: 320,
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ), let ctx = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = ctx
            let bounds = NSRect(origin: .zero, size: size)
            NSColor.white.setFill()
            NSBezierPath(ovalIn: bounds.insetBy(dx: 8, dy: 8)).fill()
            color.setFill()
            NSBezierPath(ovalIn: bounds.insetBy(dx: 24, dy: 24)).fill()
            let config = NSImage.SymbolConfiguration(pointSize: 150, weight: .bold)
                .applying(.init(paletteColors: [.white]))
            if let glyph = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
                .withSymbolConfiguration(config) {
                let target = bounds.insetBy(dx: 76, dy: 76)
                let glyphSize = glyph.size
                let scale = min(target.width / max(glyphSize.width, 1), target.height / max(glyphSize.height, 1))
                let drawSize = NSSize(width: glyphSize.width * scale, height: glyphSize.height * scale)
                let drawRect = NSRect(
                    x: target.midX - drawSize.width / 2,
                    y: target.midY - drawSize.height / 2,
                    width: drawSize.width,
                    height: drawSize.height
                )
                glyph.draw(in: drawRect)
            }
            NSGraphicsContext.restoreGraphicsState()
            image = NSImage(size: size)
            image.addRepresentation(rep)
        } else {
            image = NSImage(size: size, flipped: false) { bounds in
                color.setFill()
                NSBezierPath(ovalIn: bounds).fill()
                let glyph = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
                    .withSymbolConfiguration(.init(paletteColors: [.white]))
                glyph?.draw(in: bounds.insetBy(dx: 60, dy: 60))
                return true
            }
        }
        image.isTemplate = false
        controller.setBadgeImage(image, label: label, forBadgeIdentifier: identifier)
    }

    override func beginObservingDirectory(at url: URL) {
        logger.notice("beginObservingDirectory url=\(url.path, privacy: .public)")
    }

    override func endObservingDirectory(at url: URL) {
        let prefix = ModuleRoot.canonicalFileURL(url).path
        let boundary = prefix == "/" ? "/" : prefix + "/"
        observedURLs = observedURLs.filter {
            let p = ModuleRoot.canonicalFileURL($0).path
            return !(p == prefix || p.hasPrefix(boundary))
        }
        logger.notice("endObservingDirectory url=\(url.path, privacy: .public)")
    }

    override func requestBadgeIdentifier(for url: URL) {
        if let badge = root?.badge(for: url) {
            observedURLs.insert(url)
            controller.setBadgeIdentifier(badge, for: url)
            logger.notice("requestBadgeIdentifier badge=\(badge, privacy: .public) url=\(url.path, privacy: .public)")
        } else {
            observedURLs.remove(url)
            controller.setBadgeIdentifier("", for: url)
        }
    }

    override var toolbarItemName: String { "MacFoundry Modules" }
    override var toolbarItemToolTip: String { "Choose or refresh the MacFoundry Modules folder in Finder" }
    override var toolbarItemImage: NSImage {
        NSImage(systemSymbolName: "square.stack.3d.up", accessibilityDescription: toolbarItemName)!
    }

    override func menu(for menuKind: FIMenuKind) -> NSMenu? {
        switch menuKind {
        case .toolbarItemMenu:
            let menu = NSMenu()
            let statusTitle = root.map { "Monitoring: \($0.url.path)" } ?? "Monitoring: Stopped"
            let statusItem = NSMenuItem(title: statusTitle, action: nil, keyEquivalent: "")
            statusItem.isEnabled = false
            menu.addItem(statusItem)
            menu.addItem(.separator())
            menu.addItem(withTitle: "Choose Modules Folder…", action: #selector(chooseFolder), keyEquivalent: "")
            let defaultURL = ModuleRoot.defaultModulesURL()
            if root?.url.path != defaultURL.path {
                menu.addItem(withTitle: "Use Default Modules Folder", action: #selector(useDefaultFolder), keyEquivalent: "")
            }
            if let root {
                menu.addItem(withTitle: "Refresh Module Badges", action: #selector(refreshBadges), keyEquivalent: "")
                menu.addItem(withTitle: "Stop Marking \(root.url.path)", action: #selector(stopMarking), keyEquivalent: "")
            }
            return menu

        case .contextualMenuForContainer:
            let menu = NSMenu()
            if root != nil {
                menu.addItem(withTitle: "MacFoundry: Refresh Module Badges", action: #selector(refreshBadges), keyEquivalent: "")
            }
            menu.addItem(withTitle: "MacFoundry: Choose Modules Folder…", action: #selector(chooseFolder), keyEquivalent: "")
            if root != nil {
                menu.addItem(withTitle: "MacFoundry: Stop Marking", action: #selector(stopMarking), keyEquivalent: "")
            }
            return menu

        case .contextualMenuForItems:
            guard let root else { return nil }
            let selected = controller.selectedItemURLs() ?? []
            guard !selected.isEmpty else { return nil }
            let menu = NSMenu()
            let badges = selected.compactMap { root.badge(for: $0) }
            if badges.contains("module.json") {
                let item = NSMenuItem(title: "MacFoundry: Module manifest (module.json)", action: nil, keyEquivalent: "")
                item.isEnabled = false
                menu.addItem(item)
            }
            if badges.contains("config.json") {
                let item = NSMenuItem(title: "MacFoundry: Module configuration (config.json)", action: nil, keyEquivalent: "")
                item.isEnabled = false
                menu.addItem(item)
            }
            menu.addItem(withTitle: "MacFoundry: Copy Path", action: #selector(copySelectedPaths), keyEquivalent: "")
            menu.addItem(withTitle: "MacFoundry: Refresh Module Badges", action: #selector(refreshBadges), keyEquivalent: "")
            return menu

        case .contextualMenuForSidebar:
            return nil

        @unknown default:
            return nil
        }
    }

    func panel(_ sender: Any, validate url: URL) throws {
        guard ModuleRoot(url.resolvingSymlinksInPath()) != nil else {
            throw NSError(domain: NSCocoaErrorDomain, code: NSUserCancelledError, userInfo: [
                NSLocalizedDescriptionKey: "Choose the Modules folder, not an individual module or a system folder."
            ])
        }
    }

    @objc private func chooseFolder() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = false
        panel.showsHiddenFiles = true
        panel.message = "Choose a MacFoundry Modules folder. Drag it to Favorites yourself for a sidebar icon."
        panel.delegate = self
        panel.begin { [weak self] result in
            guard result == .OK, let url = panel.url, let root = ModuleRoot(url.resolvingSymlinksInPath()) else { return }
            self?.setRoot(root, disableMonitoring: false, persistExplicitPath: true)
        }
    }

    @objc private func useDefaultFolder() {
        setRoot(ModuleRoot(ModuleRoot.defaultModulesURL()), disableMonitoring: false, persistExplicitPath: false)
    }

    @objc private func stopMarking() {
        setRoot(nil, disableMonitoring: true, persistExplicitPath: false)
    }

    @objc private func refreshBadges() {
        guard let root else { return }
        let known = observedURLs
        controller.directoryURLs = []
        controller.directoryURLs = [root.url]
        for url in known {
            controller.setBadgeIdentifier(root.badge(for: url) ?? "", for: url)
        }
        logger.notice("refreshBadges root=\(root.url.path, privacy: .public) knownCount=\(known.count, privacy: .public)")
    }

    @objc private func copySelectedPaths() {
        let paths = (controller.selectedItemURLs() ?? []).map(\.path)
        guard !paths.isEmpty else { return }
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        pasteboard.setString(paths.joined(separator: "\n"), forType: .string)
    }

    @objc private func handleConfigNotification(_ notification: Notification) {
        let command = (notification.object as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "refresh"
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.logger.notice("handleConfigNotification command=\(command, privacy: .public)")
            if command == "stop" {
                self.setRoot(nil, disableMonitoring: true, persistExplicitPath: false)
            } else if command == "default" {
                self.setRoot(ModuleRoot(ModuleRoot.defaultModulesURL()), disableMonitoring: false, persistExplicitPath: false)
            } else if command.hasPrefix("set:") {
                let rawPath = String(command.dropFirst(4))
                guard let newRoot = ModuleRoot(URL(fileURLWithPath: rawPath)) else {
                    self.logger.error("handleConfigNotification rejected invalid root=\(rawPath, privacy: .public)")
                    return
                }
                self.setRoot(newRoot, disableMonitoring: false, persistExplicitPath: true)
            } else {
                UserDefaults.standard.synchronize()
                let reloaded = self.loadConfiguredRoot()
                let disabled: Bool
                let explicit: Bool
                if let fileCfg = self.readConfigFile() {
                    disabled = fileCfg.disabled
                    explicit = fileCfg.path != nil
                } else {
                    disabled = UserDefaults.standard.bool(forKey: Self.disabledKey)
                    explicit = UserDefaults.standard.string(forKey: Self.rootPathKey) != nil
                }
                self.setRoot(reloaded, disableMonitoring: disabled, persistExplicitPath: explicit)
            }
        }
    }

    private func setRoot(_ newRoot: ModuleRoot?, disableMonitoring: Bool, persistExplicitPath: Bool) {
        for url in observedURLs {
            controller.setBadgeIdentifier("", for: url)
        }
        observedURLs.removeAll()

        let effectiveRoot = disableMonitoring ? nil : newRoot
        root = effectiveRoot
        // Only the URL path is needed for registration and name matching. No
        // security-scoped bookmark or persistent file-read grant is retained.
        let defaults = UserDefaults.standard
        defaults.set(disableMonitoring, forKey: Self.disabledKey)
        let persistedPath: String?
        if let effectiveRoot, persistExplicitPath {
            persistedPath = effectiveRoot.url.path
            defaults.set(effectiveRoot.url.path, forKey: Self.rootPathKey)
            defaults.set(effectiveRoot.url, forKey: Self.legacyRootKey)
        } else {
            persistedPath = nil
            defaults.removeObject(forKey: Self.rootPathKey)
            defaults.removeObject(forKey: Self.legacyRootKey)
        }
        defaults.synchronize()
        writeConfigFile(disableMonitoring: disableMonitoring, path: persistedPath)

        controller.directoryURLs = []
        if let effectiveRoot {
            controller.directoryURLs = [effectiveRoot.url]
        }
        logger.notice("setRoot disabled=\(disableMonitoring, privacy: .public) root=\(effectiveRoot?.url.path ?? "none", privacy: .public)")
    }
}
