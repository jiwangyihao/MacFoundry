// SPDX-License-Identifier: MPL-2.0
// Standalone consumer of WindowControlsKit. Build only for the offscreen check
// with -D WINDOW_CONTROLS_SAMPLE -parse-as-library; not part of the app target.
#if WINDOW_CONTROLS_SAMPLE
import AppKit
import WindowControlsKit

@main @MainActor
private enum OwnedAppKit {
    private static let kinds: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]
    private static let hidden: [Bool?] = [true, true, true]

    private static func require(_ ok: Bool, _ message: String) {
        if !ok {
            print("FAIL: \(message)")
            exit(EXIT_FAILURE)
        }
    }

    private static func makeWindow(_ style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]) -> NSWindow {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 570, height: 212),
                              styleMask: style, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.isRestorable = false
        window.appearance = NSAppearance(named: .aqua)
        return window
    }

    private static func states(_ window: NSWindow) -> [Bool?] {
        kinds.map { window.standardWindowButton($0)?.isHidden }
    }

    private static func expect(_ window: NSWindow, _ expected: [Bool?], _ name: String) {
        let actual = states(window)
        let values = actual.map { $0.map { $0 ? "hidden" : "visible" } ?? "absent" }.joined(separator: ",")
        require(actual == expected && !window.isVisible && !NSApp.isActive, "\(name): \(values) / offscreen")
        print("PASS \(name): \(values)")
    }

    // Cache the sample's own frame and content. Never capture a screen or draw surrogate buttons.
    private static func capture(_ window: NSWindow, _ title: String, _ file: String) throws {
        guard let content = window.contentView, let frame = content.superview else { throw CocoaError(.coderValueNotFound) }
        let panel = NSView(frame: content.bounds)
        content.addSubview(panel)
        defer { panel.removeFromSuperview() }
        func label(_ text: String, _ x: CGFloat, _ y: CGFloat, _ font: NSFont, _ color: NSColor) {
            let field = NSTextField(labelWithString: text)
            field.font = font
            field.textColor = color
            field.sizeToFit()
            field.setFrameOrigin(NSPoint(x: x, y: y))
            panel.addSubview(field)
        }
        label(title, 30, 148, .systemFont(ofSize: 25, weight: .semibold), .labelColor)
        for (i, name) in ["关闭  /  Close", "最小化  /  Minimize", "缩放  /  Zoom"].enumerated() {
            let x = 30 + CGFloat(i) * 180
            label(name, x, 104, .systemFont(ofSize: 13), .secondaryLabelColor)
            let value = window.standardWindowButton(kinds[i])?.isHidden
            let text = value.map { $0 ? "隐藏" : "显示" } ?? "缺失"
            label(text, x, 70, .systemFont(ofSize: 20, weight: .medium), value == false ? .systemBlue : .labelColor)
        }
        label("自有 AppKit 样例   ·   原生离屏绘制   ·   非系统宿主验收", 30, 22, .systemFont(ofSize: 13), .secondaryLabelColor)
        frame.layoutSubtreeIfNeeded()
        guard let bitmap = frame.bitmapImageRepForCachingDisplay(in: frame.bounds) else { throw CocoaError(.fileWriteUnknown) }
        frame.cacheDisplay(in: frame.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { throw CocoaError(.fileWriteUnknown) }
        try png.write(to: URL(fileURLWithPath: file))
    }

    private static func run() throws {
        weak var closed: NSWindow?
        try autoreleasepool {
            let a = makeWindow(), b = makeWindow(), empty = makeWindow(.borderless)
            closed = b
            a.titleVisibility = .hidden
            a.standardWindowButton(.miniaturizeButton)?.isHidden = true
            b.standardWindowButton(.zoomButton)?.isHidden = true
            let originalA: [Bool?] = [false, true, false]
            let originalB: [Bool?] = [false, false, true]
            expect(a, originalA, "A before opt-in")
            WindowControls.restore(in: a)
            expect(a, originalA, "A restore without hide")
            try capture(a, "01    初始状态", "01-original.png")
            WindowControls.hide(in: a)
            WindowControls.hide(in: a)
            expect(a, hidden, "A hide twice")
            expect(b, originalB, "B untouched")
            try capture(a, "02    隐藏窗口按钮", "02-hidden.png")
            WindowControls.hide(in: b)
            WindowControls.restore(in: a)
            WindowControls.restore(in: a)
            expect(a, originalA, "A restore twice, preserve hidden minimize")
            expect(b, hidden, "B still hidden")
            try capture(a, "03    恢复原始状态", "03-restored.png")

            WindowControls.hide(in: empty)
            expect(empty, [nil, nil, nil], "borderless hide")
            WindowControls.restore(in: empty)
            expect(empty, [nil, nil, nil], "borderless restore")
            empty.close()

            a.standardWindowButton(.miniaturizeButton)?.isHidden = false
            WindowControls.restore(in: a)
            expect(a, [false, false, false], "A no stale restore")
            WindowControls.hide(in: a)
            b.close()
            expect(b, originalB, "B auto-restore on close")
            expect(a, hidden, "A unaffected by closing B")
            WindowControls.restore(in: a)
            expect(a, [false, false, false], "A second cycle uses fresh values")
            a.close()
        }
        require(closed == nil, "closed B was retained")
        print("PASS closed B released")
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        require(app.activationPolicy() == .prohibited && !app.isActive, "activation prohibited")
        print("Owned AppKit sample only; offscreen, not system-host acceptance. Order: close,minimize,zoom")
        do {
            try run()
            require(!app.isActive, "sample activated")
            print("PASS inactive, never ordered on screen")
        } catch {
            print("FAIL: \(error)")
            exit(EXIT_FAILURE)
        }
    }
}
#endif
