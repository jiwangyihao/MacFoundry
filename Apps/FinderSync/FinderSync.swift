import AppKit
import FinderSync

/// Finder supplies the visible URLs. Never enumerate the tree, open a module,
/// or infer its trust, installation or activation state from a file name.
struct ModuleRoot {
    let url: URL

    init?(_ directory: URL) {
        let root = directory.standardizedFileURL
        guard root.isFileURL, root.lastPathComponent.lowercased() == "modules" else { return nil }
        url = root
    }

    func badge(for item: URL) -> String? {
        guard item.isFileURL, !item.hasDirectoryPath,
              item.lastPathComponent == "module.json" || item.lastPathComponent == "config.json",
              item.deletingLastPathComponent().deletingLastPathComponent().standardizedFileURL.path == url.path
        else { return nil }
        return item.lastPathComponent
    }
}

@objc(MacFoundryFinderSync)
final class MacFoundryFinderSync: FIFinderSync, NSOpenSavePanelDelegate {
    private static let rootKey = "modulesDirectory"
    private let controller = FIFinderSyncController.default()
    private var root = UserDefaults.standard.url(forKey: rootKey).flatMap(ModuleRoot.init)

    override init() {
        super.init()
        registerBadge("module.json", label: "Module manifest", symbol: "doc.text.fill", color: .systemOrange)
        registerBadge("config.json", label: "Module configuration", symbol: "gearshape.fill", color: .systemBlue)
        controller.directoryURLs = root.map { [$0.url] } ?? []
    }

    private func registerBadge(_ identifier: String, label: String, symbol: String, color: NSColor) {
        let image = NSImage(size: NSSize(width: 320, height: 320), flipped: false) { bounds in
            color.setFill()
            NSBezierPath(ovalIn: bounds).fill()
            let glyph = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(paletteColors: [.white]))
            glyph?.draw(in: bounds.insetBy(dx: 60, dy: 60))
            return true
        }
        controller.setBadgeImage(image, label: label, forBadgeIdentifier: identifier)
    }

    override func requestBadgeIdentifier(for url: URL) {
        if let badge = root?.badge(for: url) {
            controller.setBadgeIdentifier(badge, for: url)
        }
    }

    override var toolbarItemName: String { "MacFoundry Modules" }
    override var toolbarItemToolTip: String { "Choose the Modules folder to mark in Finder" }
    override var toolbarItemImage: NSImage {
        NSImage(systemSymbolName: "square.stack.3d.up", accessibilityDescription: toolbarItemName)!
    }

    override func menu(for menuKind: FIMenuKind) -> NSMenu? {
        guard menuKind == .toolbarItemMenu else { return nil }
        let menu = NSMenu()
        menu.addItem(withTitle: "Choose Modules Folder…", action: #selector(chooseFolder), keyEquivalent: "")
        if let root {
            menu.addItem(withTitle: "Stop Marking \(root.url.path)", action: #selector(stopMarking), keyEquivalent: "")
        }
        return menu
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
            self?.setRoot(root)
        }
    }

    @objc private func stopMarking() {
        setRoot(nil)
    }

    private func setRoot(_ newRoot: ModuleRoot?) {
        root = newRoot
        // Only the URL is needed for registration and name matching. No
        // security-scoped bookmark or persistent file-read grant is retained.
        UserDefaults.standard.set(newRoot?.url, forKey: Self.rootKey)
        controller.directoryURLs = newRoot.map { [$0.url] } ?? []
    }
}
