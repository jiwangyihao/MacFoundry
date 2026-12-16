// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import AppKit
import ApplicationServices
import CoreText
import Foundation

let targets = ["com.apple.TextEdit": "/System/Applications/TextEdit.app",
               "com.apple.Preview": "/System/Applications/Preview.app",
               "com.apple.Terminal": "/System/Applications/Utilities/Terminal.app",
               "com.apple.finder": "/System/Library/CoreServices/Finder.app"]
struct Failure: Error { let message: String }
func require(_ value: Bool, _ message: String) throws { if !value { throw Failure(message: message) } }
func canonical(_ url: URL) -> URL { url.standardizedFileURL.resolvingSymlinksInPath() }
func command(_ executable: String, _ args: [String]) throws -> (Int32, String) {
    let process = Process(), pipe = Pipe()
    process.executableURL = URL(fileURLWithPath: executable); process.arguments = args
    process.standardInput = FileHandle.nullDevice; process.standardOutput = pipe; process.standardError = pipe
    try process.run()
    let data = pipe.fileHandleForReading.readDataToEndOfFile(); process.waitUntilExit()
    return (process.terminationStatus, String(decoding: data, as: UTF8.self))
}
func attribute(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success ? result : nil
}
func children(_ element: AXUIElement) -> [AXUIElement] { attribute(element, kAXChildrenAttribute) as? [AXUIElement] ?? [] }
func descendants(_ element: AXUIElement, _ depth: Int = 0) -> [AXUIElement] {
    if depth > 16 { return [] }
    return [element] + children(element).flatMap { descendants($0, depth + 1) }
}
func save(_ value: [String: Any], _ path: URL) throws {
    try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]).write(to: path, options: .atomic)
}
func emit(_ value: [String: Any]) throws {
    print(String(decoding: try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]), as: UTF8.self))
}
func settle(_ seconds: Double = 0.2) { RunLoop.current.run(until: Date(timeIntervalSinceNow: seconds)) }
let noActivate = ProcessInfo.processInfo.environment["MF_NO_ACTIVATE"] == "1"
func currentFrontmostPID() -> Int32 { NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1 }
func requireForegroundUnchanged(_ before: Int32, _ context: String) throws {
    guard noActivate, before > 0 else { return }
    let now = currentFrontmostPID()
    try require(now == before, "Foreground changed during \(context): before=\(before) now=\(now)")
}
func processStartIdentity(_ app: NSRunningApplication) throws -> Any {
    if let d = app.launchDate { return d.timeIntervalSince1970 }
    let (rc, out) = try command("/bin/ps", ["-p", String(app.processIdentifier), "-o", "lstart="])
    let trimmed = out.trimmingCharacters(in: .whitespacesAndNewlines)
    try require(rc == 0 && !trimmed.isEmpty, "Cannot read process start time for PID \(app.processIdentifier)")
    return "ps:" + trimmed
}
func processStartMatches(_ app: NSRunningApplication, _ recorded: Any?) -> Bool {
    if let expected = recorded as? Double, let d = app.launchDate { return d.timeIntervalSince1970 == expected }
    if let expected = recorded as? String, let actual = try? processStartIdentity(app) as? String { return actual == expected }
    return false
}
func cgsWindowSpaces(_ windowNumber: Int) -> [String: Any] {
    guard let h = dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_LAZY) else {
        return ["available": false]
    }
    typealias MainConnFn = @convention(c) () -> Int32
    typealias ActiveSpaceFn = @convention(c) (Int32) -> UInt64
    typealias ManagedSpacesFn = @convention(c) (Int32) -> Unmanaged<CFArray>?
    typealias CopySpacesForWinsFn = @convention(c) (Int32, Int32, CFArray) -> Unmanaged<CFArray>?
    guard let pConn = dlsym(h, "CGSMainConnectionID"),
          let pActive = dlsym(h, "CGSGetActiveSpace"),
          let pManaged = dlsym(h, "CGSCopyManagedDisplaySpaces"),
          let pWinSpaces = dlsym(h, "CGSCopySpacesForWindows") else {
        return ["available": false]
    }
    let mainConn = unsafeBitCast(pConn, to: MainConnFn.self)
    let activeSpace = unsafeBitCast(pActive, to: ActiveSpaceFn.self)
    let managed = unsafeBitCast(pManaged, to: ManagedSpacesFn.self)
    let winSpaces = unsafeBitCast(pWinSpaces, to: CopySpacesForWinsFn.self)
    let cid = mainConn()
    let active = activeSpace(cid)
    var allSpaces: [UInt64] = []
    if let displays = managed(cid)?.takeRetainedValue() as? [[String: Any]] {
        allSpaces = displays.flatMap { ($0["Spaces"] as? [[String: Any]] ?? []).compactMap { ($0["id64"] as? NSNumber)?.uint64Value } }
    }
    let ids = [NSNumber(value: windowNumber)] as CFArray
    let bound = (winSpaces(cid, 0x7, ids)?.takeRetainedValue() as? [NSNumber])?.map { $0.uint64Value } ?? []
    return ["available": true, "activeSpace": active, "allSpaces": allSpaces, "windowSpaces": bound,
            "coversAllSpaces": !allSpaces.isEmpty && Set(allSpaces).isSubset(of: Set(bound))]
}
func pdf(_ path: URL, _ text: String) throws {
    var box = CGRect(x: 0, y: 0, width: 420, height: 560)
    guard let consumer = CGDataConsumer(url: path as CFURL), let context = CGContext(consumer: consumer, mediaBox: &box, nil) else { throw Failure(message: "Cannot create owned PDF") }
    for page in 1...3 {
        context.beginPDFPage(nil)
        context.textPosition = CGPoint(x: 30, y: 490)
        let line = NSAttributedString(string: "\(text) page \(page)", attributes: [.font: NSFont.systemFont(ofSize: 12)])
        CTLineDraw(CTLineCreateWithAttributedString(line), context)
        context.endPDFPage()
    }
    context.closePDF()
}
func documentURL(_ value: CFTypeRef?) -> URL? {
    if let string = value as? String { return string.hasPrefix("file:") ? URL(string: string) : URL(fileURLWithPath: string) }
    return value as? URL
}
func geometry(_ window: AXUIElement) throws -> CGRect {
    guard let p = attribute(window, kAXPositionAttribute), let s = attribute(window, kAXSizeAttribute),
          CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else { throw Failure(message: "Owned window geometry unavailable") }
    var point = CGPoint.zero, size = CGSize.zero
    try require(AXValueGetValue(p as! AXValue, .cgPoint, &point) && AXValueGetValue(s as! AXValue, .cgSize, &size), "Cannot decode own window geometry")
    return CGRect(origin: point, size: size)
}
func cgInfo(_ number: Int) throws -> [String: Any] {
    guard let values = CGWindowListCopyWindowInfo(.optionIncludingWindow, CGWindowID(number)) as? [[String: Any]],
          let value = values.first(where: { ($0[kCGWindowNumber as String] as? NSNumber)?.intValue == number }) else { throw Failure(message: "Owned CG window absent") }
    return value
}
func inspect(_ host: [String: Any], _ root: URL) throws -> (NSRunningApplication, AXUIElement, [String: Any]) {
    guard let target = host["bundleId"] as? String, let appPath = targets[target], let pid = host["pid"] as? Int,
          let path = host["documentPath"] as? String,
          let app = NSRunningApplication(processIdentifier: pid_t(pid)), app.bundleIdentifier == target,
          canonical(app.bundleURL!) == canonical(URL(fileURLWithPath: appPath)),
          processStartMatches(app, host["processStart"]) else { throw Failure(message: "Owned PID/start/App identity changed") }
    let document = canonical(URL(fileURLWithPath: path))
    try require(document.path.hasPrefix(canonical(root).path + "/"), "Document outside this run")
    let (uidRC, uid) = try command("/bin/ps", ["-p", String(pid), "-o", "uid="])
    try require(uidRC == 0 && Int(uid.trimmingCharacters(in: .whitespacesAndNewlines)) == Int(getuid()), "Wrong target UID")
    let appElement = AXUIElementCreateApplication(pid_t(pid))
    _ = AXUIElementSetMessagingTimeout(appElement, 1)
    let windows = attribute(appElement, kAXWindowsAttribute) as? [AXUIElement] ?? []
    let matching = windows.filter { window in
        if let url = documentURL(attribute(window, kAXDocumentAttribute)), canonical(url) == document { return true }
        if target == "com.apple.finder" && (attribute(window, kAXTitleAttribute) as? String ?? "") == document.lastPathComponent { return true }
        return target == "com.apple.Terminal" && (attribute(window, kAXTitleAttribute) as? String ?? "").contains(host["runID"] as! String)
    }
    guard let window = matching.first, matching.count == 1 else { throw Failure(message: "Expected one owned document window, found \(matching.count)") }
    let frame = try geometry(window)
    var number = host["windowNumber"] as? Int
    if number == nil {
        let values = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        let ids = values.compactMap { value -> Int? in
            guard (value[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid_t(pid),
                  (value[kCGWindowLayer as String] as? NSNumber)?.intValue == 0,
                  let bounds = value[kCGWindowBounds as String] as? NSDictionary,
                  let rectangle = CGRect(dictionaryRepresentation: bounds),
                  abs(rectangle.minX - frame.minX) < 2, abs(rectangle.minY - frame.minY) < 2,
                  abs(rectangle.width - frame.width) < 2, abs(rectangle.height - frame.height) < 2 else { return nil }
            return (value[kCGWindowNumber as String] as? NSNumber)?.intValue
        }
        try require(ids.count == 1, "Own AX window did not identify one CG window")
        number = ids[0]
    }
    let cg = try cgInfo(number!)
    try require((cg[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid_t(pid), "CG window ownership changed")
    var result: [String: Any] = ["windowNumber": number!, "active": app.isActive,
        "bounds": ["x": frame.minX, "y": frame.minY, "width": frame.width, "height": frame.height],
        "title": attribute(window, kAXTitleAttribute) as? String ?? "",
        "documentURL": document.absoluteString,
        "layer": cg[kCGWindowLayer as String] ?? 0, "alpha": cg[kCGWindowAlpha as String] ?? 1,
        "onScreen": cg[kCGWindowIsOnscreen as String] ?? false]
    for (name, key) in [("close", kAXCloseButtonAttribute), ("minimize", kAXMinimizeButtonAttribute), ("zoom", kAXZoomButtonAttribute)] {
        if let button = attribute(window, key) {
            result[name] = ["present": true, "enabled": attribute(button as! AXUIElement, kAXEnabledAttribute) as? Bool ?? false]
        } else { result[name] = ["present": false] }
    }
    result["toolbarCount"] = descendants(window).filter { attribute($0, kAXRoleAttribute) as? String == kAXToolbarRole }.count
    result["sidebarWidths"] = descendants(window).compactMap { element -> Double? in
        guard ["AXOutline", "AXList", "AXBrowser"].contains(attribute(element, kAXRoleAttribute) as? String ?? ""),
              let box = try? geometry(element), box.width > 0, box.width < frame.width * 0.45,
              abs(box.minX - frame.minX) < 45 else { return nil }
        return Double(box.width)
    }
    return (app, window, result)
}

func key(_ app: NSRunningApplication, _ code: CGKeyCode, _ flags: CGEventFlags = []) throws {
    try require(NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier, "Owned App lost foreground; no input sent")
    for down in [true, false] {
        let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)!
        event.flags = flags; event.postToPid(app.processIdentifier)
    }
    settle()
}
func registryOperation(_ root: URL, _ target: String, _ package: String, _ mode: String) throws -> [String: Any] {
    let environment = ProcessInfo.processInfo.environment
    guard let repo = environment["MF_REPO_ROOT"], !repo.isEmpty,
          let python = environment["MF_VENV_PYTHON"], !python.isEmpty else {
        throw Failure(message: "The test runner must supply MF_REPO_ROOT and MF_VENV_PYTHON")
    }
    let script = URL(fileURLWithPath: repo).appendingPathComponent("Verification/RealHostAcceptance/run.py").path
    let (rc, output) = try command(python, [script, mode, root.path, target, package])
    try require(rc == 0, "Isolated registry operation failed: " + output)
    guard let object = try JSONSerialization.jsonObject(with: Data(output.utf8)) as? [String: Any] else { throw Failure(message: "Invalid registry response") }
    return object
}

func nativeMenuSearch(_ app: NSRunningApplication, _ target: String, _ directory: URL) throws -> [String: Any] {
    _ = app.activate(options: [.activateAllWindows]); settle()
    try key(app, 40, [.maskCommand, .maskAlternate])
    let application = AXUIElementCreateApplication(app.processIdentifier)
    var panel: AXUIElement?
    for _ in 0..<20 {
        panel = (attribute(application, kAXWindowsAttribute) as? [AXUIElement] ?? []).first { attribute($0, kAXTitleAttribute) as? String == "Find Menu Command" }
        if panel != nil { break }; settle(0.05)
    }
    guard let panel, let field = descendants(panel).first(where: { attribute($0, kAXRoleAttribute) as? String == "AXTextField" }) else { throw Failure(message: "Native menu-search panel or search field absent") }
    let before = descendants(panel).filter { attribute($0, kAXRoleAttribute) as? String == "AXButton" }.count
    let query = target == "com.apple.TextEdit" ? "前置全部窗口" : "所有项目的实际大小"
    try require(AXUIElementSetAttributeValue(field, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success, "Cannot focus own search field")
    try key(app, 0, .maskCommand)
    let characters = Array(query.utf16)
    for down in [true, false] {
        let event = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: down)!
        characters.withUnsafeBufferPointer { event.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress) }
        event.postToPid(app.processIdentifier)
    }
    settle(0.3)
    let buttons = descendants(panel).filter { attribute($0, kAXRoleAttribute) as? String == "AXButton" }
    let matches = buttons.filter {
        let title = attribute($0, kAXTitleAttribute) as? String ?? ""
        return title == (target == "com.apple.TextEdit" ? "窗口 › 前置全部窗口" : "显示 › 所有项目的实际大小")
    }
    let box = try geometry(panel)
    let windows = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    let ids = windows.compactMap { value -> Int? in
        guard (value[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == app.processIdentifier,
              let bounds = value[kCGWindowBounds as String] as? NSDictionary, let frame = CGRect(dictionaryRepresentation: bounds),
              abs(frame.minX-box.minX)<2, abs(frame.minY-box.minY)<2, abs(frame.width-box.width)<2, abs(frame.height-box.height)<2 else { return nil }
        return (value[kCGWindowNumber as String] as? NSNumber)?.intValue
    }
    try require(ids.count == 1, "Own native search panel CG identity was ambiguous")
    let image = directory.appendingPathComponent("MenuFinder-native-search.png")
    let (rc, error) = try command("/usr/sbin/screencapture", ["-x", "-l", String(ids[0]), image.path])
    try require(rc == 0, "Own panel capture failed: " + error)
    let state = try registryOperation(directory.deletingLastPathComponent(), target, "MenuFinder", "status")
    let input = attribute(field, kAXValueAttribute) as? String ?? ""
    let diagnostic: [String: Any] = ["expectedQuery":query, "actualAXValue":input,
        "sdkState":state["runtimeState"] ?? [:], "matchingSafeCommands":matches.count,
        "returnPressed":false, "panelImage":image.path]
    try save(diagnostic, directory.appendingPathComponent("MenuFinder-input.json"))
    try require(input == query, "Expected query did not enter the native field: " + input)
    try require(matches.count == 1, "Native query did not isolate one harmless command (matches=\(matches.count))")
    let commandTitle = attribute(matches[0], kAXTitleAttribute) as? String ?? ""
    try require(AXUIElementPerformAction(matches[0], kAXPressAction as CFString) == .success, "Harmless native command press rejected")
    settle()
    return ["query":query, "buttonsBefore":before, "matchingCommands":matches.count,
            "command":commandTitle, "nativePressAccepted":true, "panelImage":image.path]
}

struct ClipboardSnapshot {
    struct Item {
        let types: [NSPasteboard.PasteboardType]
        let data: [Data]
    }
    let items: [Item]
    let writableItems: [NSPasteboardItem]
    let changeCount: Int

    init(_ pasteboard: NSPasteboard) throws {
        let version = pasteboard.changeCount
        guard let source = pasteboard.pasteboardItems, !source.isEmpty || (pasteboard.types ?? []).isEmpty else {
            throw Failure(message: "Clipboard items unavailable; clipboard was not touched")
        }
        var captured: [Item] = []
        var writable: [NSPasteboardItem] = []
        for original in source {
            let types = original.types
            try require(!types.isEmpty, "Clipboard item types unavailable; clipboard was not touched")
            let copy = NSPasteboardItem()
            var values: [Data] = []
            for type in types {
                guard let bytes = original.data(forType: type) else { throw Failure(message: "Clipboard backup incomplete; clipboard was not touched") }
                try require(copy.setData(bytes, forType: type), "Clipboard type could not be backed up; clipboard was not touched")
                values.append(bytes)
            }
            try require(original.types == types, "Clipboard types changed while backing up; clipboard was not touched")
            captured.append(Item(types: types, data: values)); writable.append(copy)
        }
        try require(pasteboard.changeCount == version, "Clipboard changed while backing up; clipboard was not touched")
        items = captured; writableItems = writable; changeCount = version
    }

    func matches(_ pasteboard: NSPasteboard) -> Bool {
        let version = pasteboard.changeCount
        guard let current = pasteboard.pasteboardItems, current.count == items.count else { return false }
        if current.isEmpty && !(pasteboard.types ?? []).isEmpty { return false }
        for index in items.indices {
            let expected = items[index], actual = current[index]
            guard actual.types == expected.types else { return false }
            for typeIndex in expected.types.indices {
                guard let bytes = actual.data(forType: expected.types[typeIndex]), bytes == expected.data[typeIndex] else { return false }
                if actual.types != expected.types { return false }
            }
        }
        return pasteboard.changeCount == version
    }
}

private typealias SelectionObservation = (generation: Int, text: String?)
private typealias ClipboardResult = (enabledMatch: Bool, disabledUnchanged: Bool, writeBack: Bool, exact: Bool)

// The only expected ownership transfer is the completed, enabled selection.
// Reuse its exact representation as the disabled baseline; never seed the board.
private func withSelectionCopy(_ board: NSPasteboard, canary: String,
                               select: (_ checkOriginal: () throws -> Void) throws -> SelectionObservation,
                               checkDisabled: (_ checkOwned: () throws -> Void) throws -> Void) throws -> ClipboardResult {
    try require(!canary.isEmpty, "Missing owned selection")
    let original = try ClipboardSnapshot(board)
    let (generation, selected) = try select {
        try require(board.changeCount == original.changeCount, "Clipboard changed before selection; refusing to copy")
    }
    let expected = Data(canary.utf8)
    var ownershipLost = false

    func ownsCopy() -> Bool {
        guard !ownershipLost, board.changeCount == generation, let items = board.pasteboardItems, items.count == 1,
              items[0].types == [.string], items[0].data(forType: .string) == expected,
              items[0].types == [.string], board.changeCount == generation else {
            ownershipLost = true
            return false
        }
        return true
    }
    let enabledMatch = selected == canary && generation != original.changeCount && ownsCopy()
    try require(enabledMatch, "Enabled selection did not produce an owned copy")
    // On either return path there is just one cleanup attempt. Never adopt a
    // later generation, even when another writer copied exactly the same text.
    let result = Result {
        try checkDisabled { try require(ownsCopy(), "Clipboard ownership lost; selection stopped") }
    }
    let disabledUnchanged = ownsCopy()
    try require(disabledUnchanged, "Clipboard ownership lost; leaving current contents untouched")
    // AppKit has no compare-and-swap. Check immediately before clearing and
    // again before publishing; never retry a failed or interrupted restore.
    let cleared = board.prepareForNewContents(with: .currentHostOnly)
    try require(cleared != generation && board.changeCount == cleared, "Clipboard changed during cleanup; refusing to write back")
    let written = original.writableItems.isEmpty || board.writeObjects(original.writableItems)
    let exact = written && original.matches(board)
    try require(exact, "Clipboard exact in-memory restoration failed; writeBackSucceeded=\(written)")
    try result.get()
    return (enabledMatch, disabledUnchanged, written, exact)
}

final class UnavailableClipboardFixture: NSObject, NSPasteboardItemDataProvider {
    func pasteboard(_ pasteboard: NSPasteboard?, item: NSPasteboardItem, provideDataForType type: NSPasteboard.PasteboardType) {
        // This negative fixture deliberately cannot provide its promised bytes.
    }
}

func clipboardSelftest() throws -> [String: Any] {
    let board = NSPasteboard.withUniqueName()
    defer { board.releaseGlobally() }
    let raw = NSPasteboard.PasteboardType("com.macfoundry.synthetic-binary")
    func fixture(_ text: String, _ bytes: [UInt8]? = nil) throws -> NSPasteboardItem {
        let item = NSPasteboardItem()
        try require(item.setData(Data(text.utf8), forType: .string), "Synthetic string setup failed")
        if let bytes { try require(item.setData(Data(bytes), forType: raw), "Synthetic binary setup failed") }
        return item
    }
    let canary = "SYNTHETIC-SELECTION-" + UUID().uuidString
    var checks = 0
    func check(_ condition: Bool, _ reason: String) throws {
        try require(condition, reason)
        checks += 1
    }
    func publish(_ items: [NSPasteboardItem]) throws {
        board.clearContents()
        try require(items.isEmpty || board.writeObjects(items), "Synthetic pasteboard setup failed")
    }
    func originals() throws -> [NSPasteboardItem] {
        [try fixture("SYNTHETIC-A", [0, 255, 10, 65]), try fixture("SYNTHETIC-B", [128, 0, 1])]
    }
    func copy(_ checkOriginal: () throws -> Void) throws -> SelectionObservation {
        try checkOriginal()
        _ = board.prepareForNewContents(with: .currentHostOnly)
        try require(board.setString(canary, forType: .string), "Synthetic selection write failed")
        return (board.changeCount, canary)
    }
    func rejected(_ operation: () throws -> Void) -> Bool {
        do { try operation(); return false } catch { return true }
    }

    try publish(try originals())
    let snapshot = try ClipboardSnapshot(board)
    let restored = try withSelectionCopy(board, canary: canary, select: copy) { try $0() }
    try check(restored.writeBack && restored.exact && snapshot.matches(board), "Multi-item binary restoration failed")
    let reversedTypes = NSPasteboardItem()
    try require(reversedTypes.setData(Data([0, 255, 10, 65]), forType: raw) &&
                reversedTypes.setData(Data("SYNTHETIC-A".utf8), forType: .string), "Cannot create reversed types")
    let mutations = [
        [try fixture("SYNTHETIC-A", [0, 255, 10, 66]), try fixture("SYNTHETIC-B", [128, 0, 1])],
        Array(try originals().reversed()),
        [try fixture("SYNTHETIC-A"), try fixture("SYNTHETIC-B", [128, 0, 1])],
        [reversedTypes, try fixture("SYNTHETIC-B", [128, 0, 1])],
        [try fixture("SYNTHETIC-A", [0, 255, 10, 65])]
    ]
    for mutation in mutations {
        try publish(mutation)
        try check(!snapshot.matches(board), "Changed bytes, item/type order or count accepted")
    }
    let unavailable = NSPasteboardItem(), provider = UnavailableClipboardFixture()
    let promised = NSPasteboard.PasteboardType("com.macfoundry.synthetic-unavailable")
    try require(unavailable.setDataProvider(provider, forTypes: [promised]), "Synthetic provider setup failed")
    board.clearContents(); try require(board.writeObjects([unavailable]), "Synthetic unavailable item setup failed")
    let before = board.changeCount
    let refused = withExtendedLifetime(provider) {
        rejected { _ = try withSelectionCopy(board, canary: canary, select: copy) { try $0() } }
    }
    try check(refused && board.changeCount == before, "Unavailable provider did not abort before writes")
    try publish([])
    let empty = try ClipboardSnapshot(board)
    let emptyResult = try withSelectionCopy(board, canary: canary, select: copy) { try $0() }
    try check(emptyResult.exact && empty.matches(board), "Empty clipboard failed to restore")

    // Mutate the real named board at each boundary, then require both unchanged
    // generation and byte-exact preservation of the intervening writer's data.
    enum Interruption: CaseIterable {
        case before, during, sameBeforeReadback, mismatch, extraType, extraItem, disabled, identical, cleanup, cleanupError
    }
    for phase in Interruption.allCases {
        try publish(try originals())
        var foreign: ClipboardSnapshot?
        var enteredDisabled = false
        func replace(_ items: [NSPasteboardItem]) throws {
            try publish(items)
            foreign = try ClipboardSnapshot(board)
        }
        let failed = rejected {
            _ = try withSelectionCopy(board, canary: canary, select: { checkOriginal in
                if phase == .before { try replace([try fixture("BEFORE", [0, 245])]) }
                let observed = try copy(checkOriginal)
                switch phase {
                case .during: try replace([try fixture("DURING", [1, 255])])
                case .sameBeforeReadback: try replace([try fixture(canary)])
                case .mismatch: foreign = try ClipboardSnapshot(board); return (observed.generation, "NOT-SELECTED")
                case .extraType, .extraItem:
                    let items = phase == .extraType ? [try fixture(canary, [255])] : [try fixture(canary), try fixture("OTHER")]
                    try replace(items)
                    return (board.changeCount, canary)
                default: break
                }
                return observed
            }, checkDisabled: { checkOwned in
                enteredDisabled = true
                switch phase {
                case .disabled: try replace([try fixture("DISABLED", [2])]); try checkOwned()
                case .identical: try replace([try fixture(canary)]); try checkOwned()
                case .cleanup, .cleanupError:
                    try checkOwned()
                    try replace([try fixture("NEW", [3]), try fixture("SECOND")])
                    if phase == .cleanupError { throw Failure(message: "Interrupted check") }
                default: break
                }
            })
        }
        guard let foreign else { throw Failure(message: "Synthetic interruption was not reached") }
        let shouldEnter = [Interruption.disabled, .identical, .cleanup, .cleanupError].contains(phase)
        try check(failed && enteredDisabled == shouldEnter && board.changeCount == foreign.changeCount &&
                  foreign.matches(board), "Lost foreign clipboard at \(phase)")
    }
    try publish(try originals())
    let untouched = board.changeCount
    let noCopy = rejected {
        _ = try withSelectionCopy(board, canary: canary, select: { try $0(); return (board.changeCount, nil) }) { try $0() }
    }
    try check(noCopy && board.changeCount == untouched, "A missing copy caused a clipboard write")
    let emptyCanary = rejected {
        _ = try withSelectionCopy(board, canary: "", select: copy) { try $0() }
    }
    try check(emptyCanary && board.changeCount == untouched, "An empty selection caused a clipboard write")
    let interrupted = rejected {
        _ = try withSelectionCopy(board, canary: canary, select: copy) { _ in throw Failure(message: "Interrupted check") }
    }
    try check(interrupted && board.changeCount != untouched && snapshot.matches(board), "Owned error cleanup failed")
    try publish([try fixture(canary)])
    let unchanged = board.changeCount
    let staleCanary = rejected {
        _ = try withSelectionCopy(board, canary: canary, select: { try $0(); return (unchanged, canary) }) { try $0() }
    }
    try check(staleCanary && board.changeCount == unchanged, "Pre-existing canary mistaken for a fresh copy")
    return ["syntheticEdgeChecksPassed":checks, "generalClipboardAccessed":false,
            "originalClipboardContentOrDigestRecorded":false]
}

func terminalSelection(_ app: NSRunningApplication, _ window: AXUIElement, _ root: URL) throws -> [String: Any] {
    _ = app.activate(options: [.activateAllWindows]); _ = AXUIElementPerformAction(window, kAXRaiseAction as CFString); settle()
    guard let area = descendants(window).first(where: { attribute($0, kAXRoleAttribute) as? String == "AXTextArea" }),
          let text = attribute(area, kAXValueAttribute) as? String else { throw Failure(message: "Own Terminal text area unavailable") }
    let canary = "MACFOUNDRY_SELECTION_" + root.lastPathComponent
    let range = (text as NSString).range(of: canary)
    try require(range.location != NSNotFound, "Generated selection canary absent from our Terminal window")
    let pasteboard = NSPasteboard.general
    func select(_ count: Int, checking checkBoard: () throws -> Void) throws -> SelectionObservation {
        var selected = CFRange(location: range.location, length: count)
        let parameter = AXValueCreate(.cfRange, &selected)!
        var value: CFTypeRef?
        try require(AXUIElementCopyParameterizedAttributeValue(area, "AXBoundsForRange" as CFString, parameter, &value) == .success && value != nil, "Own selection range geometry unavailable")
        var box = CGRect.zero
        try require(AXValueGetValue(value as! AXValue, .cgRect, &box) && box.width > 0 && box.height > 0, "Own canary has no visible geometry")
        let points = [CGPoint(x:box.minX+1,y:box.midY), CGPoint(x:box.maxX-1,y:box.midY), CGPoint(x:box.maxX-1,y:box.midY)]
        let types: [CGEventType] = [.leftMouseDown,.leftMouseDragged,.leftMouseUp]
        for index in 0..<3 {
            try require(NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier, "Own Terminal lost foreground; selection stopped")
            let event = CGEvent(mouseEventSource:nil,mouseType:types[index],mouseCursorPosition:points[index],mouseButton:.left)!
            if index == 0 { try checkBoard() }
            event.post(tap:.cghidEventTap); settle(0.12)
        }
        // Pin the observed transfer before waiting for AX. A later identical copy
        // must not confer permission to restore over a new owner's generation.
        let generation = pasteboard.changeCount
        settle(0.2)
        return (generation, attribute(area, kAXSelectedTextAttribute) as? String)
    }
    func setCopy(_ enabled: Bool) throws {
        let response = try registryOperation(root, "com.apple.Terminal", "TerminalCopyOnSelect", enabled ? "copy-on" : "copy-off")
        try require((response["ipcResponse"] as? [String: Any])?["ok"] as? Bool == true, "Copy-on-select change was not acknowledged")
    }
    let recovery = try withSelectionCopy(pasteboard, canary: canary, select: { checkOriginal in
        try select(range.length, checking: checkOriginal)
    }, checkDisabled: { checkOwned in
        try setCopy(false)
        let result = Result {
            try checkOwned()
            try key(app, 124)
            let shorter = try select(10, checking: checkOwned)
            try checkOwned()
            try require(shorter.text == String(canary.prefix(10)), "Disabled selection did not select the shorter canary")
        }
        try setCopy(true)
        try result.get()
    })
    return ["enabledCanaryMatched":recovery.enabledMatch, "disabledClipboardUnchanged":recovery.disabledUnchanged,
            "clipboardWriteBackSucceeded":recovery.writeBack, "clipboardRestored":recovery.exact,
            "clipboardComparisonInMemory":true, "originalClipboardPersisted":false,
            "otherTerminalSessionsRead":false]
}

func bgMenuFinder(_ app: NSRunningApplication, _ target: String, _ frontBefore: Int32) throws -> [String: Any] {
    let application = AXUIElementCreateApplication(app.processIdentifier)
    guard let bar = attribute(application, kAXMenuBarAttribute) else { throw Failure(message: "Own menu bar unavailable") }
    let topItems = children(bar as! AXUIElement)
    try require(topItems.count >= 2, "App menu absent")
    let appSubmenuItems = descendants(topItems[1], 0).filter { (attribute($0, kAXRoleAttribute) as? String) == kAXMenuItemRole }
    guard let launcherItem = appSubmenuItems.first(where: { (attribute($0, kAXTitleAttribute) as? String ?? "").contains("Find Menu Command") }) else {
        throw Failure(message: "MenuFinder launcher item absent from App submenu")
    }
    let title = attribute(launcherItem, kAXTitleAttribute) as? String ?? ""
    let pressErr = AXUIElementPerformAction(launcherItem, kAXPressAction as CFString)
    settle(0.3)
    try requireForegroundUnchanged(frontBefore, "bg-menu-finder")
    return ["launcherFound": true, "launcherTitle": title, "axPressError": Int(pressErr.rawValue),
            "foregroundUnchanged": currentFrontmostPID() == frontBefore]
}

func terminalSelectionBg(_ app: NSRunningApplication, _ window: AXUIElement, _ host: [String: Any], _ root: URL, _ frontBefore: Int32) throws -> [String: Any] {
    guard let winNum = host["windowNumber"] as? Int, winNum > 0 else { throw Failure(message: "Missing Terminal windowNumber") }
    guard let area = descendants(window).first(where: { attribute($0, kAXRoleAttribute) as? String == "AXTextArea" }),
          let text = attribute(area, kAXValueAttribute) as? String else { throw Failure(message: "Own Terminal text area unavailable") }
    let canary = "MACFOUNDRY_SELECTION_" + root.lastPathComponent
    let range = (text as NSString).range(of: canary)
    try require(range.location != NSNotFound, "Generated selection canary absent from our Terminal window")
    let winFrame = try geometry(window)
    let pasteboard = NSPasteboard.general
    let environment = ProcessInfo.processInfo.environment
    guard let repo = environment["MF_REPO_ROOT"], !repo.isEmpty,
          let python = environment["MF_VENV_PYTHON"], !python.isEmpty else {
        throw Failure(message: "The test runner must supply MF_REPO_ROOT and MF_VENV_PYTHON")
    }
    let script = URL(fileURLWithPath: repo).appendingPathComponent("Verification/RealHostAcceptance/run.py").path
    func dragLocal(_ loc: Int, _ count: Int, checking checkBoard: () throws -> Void) throws -> SelectionObservation {
        var selected = CFRange(location: loc, length: count)
        let parameter = AXValueCreate(.cfRange, &selected)!
        var value: CFTypeRef?
        try require(AXUIElementCopyParameterizedAttributeValue(area, "AXBoundsForRange" as CFString, parameter, &value) == .success && value != nil, "Own selection range geometry unavailable")
        var box = CGRect.zero
        try require(AXValueGetValue(value as! AXValue, .cgRect, &box) && box.width > 0 && box.height > 0, "Own canary has no visible geometry")
        // Convert AX top-left screen coordinates to AppKit bottom-left window coordinates
        let x1 = box.minX - winFrame.minX + 1.0
        let x2 = box.maxX - winFrame.minX - 1.0
        let y = winFrame.height - (box.midY - winFrame.minY)
        try checkBoard()
        try requireForegroundUnchanged(frontBefore, "terminal-selection-bg-before-drag")
        let (rc, out) = try command(python, [script, "terminal-drag", root.path, "com.apple.Terminal", "TerminalCopyOnSelect",
            "--drag", "\(winNum),\(x1),\(y),\(x2),\(y)"])
        try require(rc == 0, "Background Terminal NSEvent drag failed: " + out)
        try requireForegroundUnchanged(frontBefore, "terminal-selection-bg-after-drag")
        let generation = pasteboard.changeCount
        settle(0.2)
        return (generation, attribute(area, kAXSelectedTextAttribute) as? String)
    }
    func setCopy(_ enabled: Bool) throws {
        let response = try registryOperation(root, "com.apple.Terminal", "TerminalCopyOnSelect", enabled ? "copy-on" : "copy-off")
        try require((response["ipcResponse"] as? [String: Any])?["ok"] as? Bool == true, "Copy-on-select change was not acknowledged")
    }
    let recovery = try withSelectionCopy(pasteboard, canary: canary, select: { checkOriginal in
        try dragLocal(range.location, range.length, checking: checkOriginal)
    }, checkDisabled: { checkOwned in
        try setCopy(false)
        let result = Result {
            try checkOwned()
            // Clear the previous selection with a single click in empty space so TTView starts a fresh drag.
            let clearX = max(20.0, winFrame.width - 30.0)
            let clearY = 40.0
            _ = try command(python, [script, "terminal-drag", root.path, "com.apple.Terminal", "TerminalCopyOnSelect",
                "--drag", "\(winNum),\(clearX),\(clearY),\(clearX),\(clearY)"])
            settle(0.1)
            let shorter = try dragLocal(range.location, 10, checking: checkOwned)
            try checkOwned()
            try require(shorter.text == String(canary.prefix(10)), "Disabled selection did not select the shorter canary (got \(String(describing: shorter.text)))")
        }
        try setCopy(true)
        try result.get()
    })
    try requireForegroundUnchanged(frontBefore, "terminal-selection-bg-end")
    return ["enabledCanaryMatched":recovery.enabledMatch, "disabledClipboardUnchanged":recovery.disabledUnchanged,
            "clipboardWriteBackSucceeded":recovery.writeBack, "clipboardRestored":recovery.exact,
            "clipboardComparisonInMemory":true, "originalClipboardPersisted":false,
            "otherTerminalSessionsRead":false, "foregroundUnchanged":currentFrontmostPID() == frontBefore]
}

let args = Array(CommandLine.arguments.dropFirst())
do {
    if args.first == "clipboard-selftest" {
        try require(getuid() != 0, "Run clipboard-selftest as a normal user")
        try emit(try clipboardSelftest())
        exit(0)
    }
    try require(getuid() != 0 && args.count >= 3, "Usage: OwnedWindow <launch|capture|activate|menu-search|close> <run-root> <fixed-bundle-id> [label]")
    let mode = args[0], root = canonical(URL(fileURLWithPath: args[1])), target = args[2]
    try require(root.deletingLastPathComponent() == canonical(URL(fileURLWithPath: "/tmp/macforge-3261")) && root.lastPathComponent.hasPrefix("MF-") && targets[target] != nil, "Only this run's root and four fixed Apple Apps are accepted")
    let directory = root.appendingPathComponent(target)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    let hostFile = directory.appendingPathComponent("host.json")
    let frontBefore = currentFrontmostPID()
    if mode == "launch" && target == "com.apple.finder" {
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: target).first else { throw Failure(message: "Finder singleton absent; never start it for this test") }
        let appURL = URL(fileURLWithPath: targets[target]!)
        let (signatureRC, error) = try command("/usr/bin/codesign", ["--verify", "--deep", "--strict", "-R=anchor apple and identifier \"\(target)\"", appURL.path])
        try require(signatureRC == 0 && canonical(app.bundleURL!) == canonical(appURL), "Finder Apple identity failed: " + error)
        let (uidRC, uidText) = try command("/bin/ps", ["-p", String(app.processIdentifier), "-o", "uid="])
        try require(uidRC == 0 && Int(uidText.trimmingCharacters(in: .whitespacesAndNewlines)) == Int(getuid()), "Finder UID differs from the logged-in test user")
        let application = AXUIElementCreateApplication(app.processIdentifier)
        let existing = (attribute(application, kAXWindowsAttribute) as? [AXUIElement] ?? []).filter { attribute($0, kAXSubroleAttribute) as? String != "AXDesktop" }.count
        try save(["runID":root.lastPathComponent, "bundleId":target, "existingUnownedWindowCount":existing,
                  "moduleLoaded":false], directory.appendingPathComponent("window-boundary.json"))
        let manifest = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent("packages/FinderSidebar/module.json"))) as! [String: Any]
        let properties = (manifest["configSchema"] as? [String:Any])?["properties"] as? [String:Any] ?? [:]
        try require(existing == 0 || properties["windowNumber"] != nil, "Finder has \(existing) unowned windows and this package cannot select just our window; no module was loaded")
        let folder = directory.appendingPathComponent(root.lastPathComponent + "-folder")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let script = "tell application id \"com.apple.finder\" to id of (make new Finder window to POSIX file \"\(folder.path)\")"
        let (openRC, output) = try command("/usr/bin/osascript", ["-e", script])
        try require(openRC == 0, "Cannot open our Finder directory window: " + output)
        try requireForegroundUnchanged(frontBefore, "finder-launch")
        var host: [String: Any] = ["runID":root.lastPathComponent, "bundleId":target,
            "pid":Int(app.processIdentifier), "uid":Int(getuid()), "processStart":try processStartIdentity(app),
            "appPath":appURL.path, "documentPath":folder.path, "createdNewInstance":false,
            "createdOwnWindow":true, "appleSignatureVerified":true]
        if let wid = Int(output.trimmingCharacters(in: .whitespacesAndNewlines)), wid > 0 { host["windowNumber"] = wid }
        var found: [String: Any]?
        for _ in 0..<40 { if let value = try? inspect(host, root) { found = value.2; break }; settle(0.05) }
        guard let found else { throw Failure(message: "Finder did not expose our exact directory URL") }
        host["windowNumber"] = found["windowNumber"]; host["baseline"] = found
        host["foregroundUnchanged"] = (currentFrontmostPID() == frontBefore)
        try save(host, hostFile); try emit(host); exit(0)
    }
    if mode == "launch" {
        try require(target != "com.apple.finder", "Finder must use a separately owned directory window; never launch or quit its singleton")
        let appURL = URL(fileURLWithPath: targets[target]!), bundle = Bundle(url: appURL)!
        let (signatureRC, signature) = try command("/usr/bin/codesign", ["--verify", "--deep", "--strict", "-R=anchor apple and identifier \"\(target)\"", appURL.path])
        try require(signatureRC == 0, "Original Apple signature rejected: " + signature)
        let runID = root.lastPathComponent
        let ext = target == "com.apple.Preview" ? "pdf" : target == "com.apple.Terminal" ? "command" : "txt"
        let document = directory.appendingPathComponent("\(runID).\(ext)")
        if ext == "pdf" { try pdf(document, runID) }
        else if ext == "command" {
            let stopPath = document.path + ".stop"
            try? FileManager.default.removeItem(atPath: stopPath)
            let text = noActivate
                ? "#!/bin/sh\nprintf '\\033]0;\(runID)\\007\\nMACFOUNDRY_SELECTION_\(runID)\\n'\nwhile [ ! -f '\(stopPath)' ]; do sleep 0.2; done\n"
                : "#!/bin/sh\nprintf '\\033]0;\(runID)\\007\\nMACFOUNDRY_SELECTION_\(runID)\\n'\nread -r unused\n"
            try text.write(to: document, atomically: true, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: document.path)
        } else { try ("\(runID)\nMacFoundry owned test document.\n").write(to: document, atomically: true, encoding: .utf8) }
        let existing = Set(NSRunningApplication.runningApplications(withBundleIdentifier: target).map(\.processIdentifier))
        let launcher = NSApplication.shared
        _ = launcher.setActivationPolicy(.accessory); launcher.finishLaunching()
        let config = NSWorkspace.OpenConfiguration(); config.createsNewApplicationInstance = true
        config.activates = !noActivate; config.addsToRecentItems = false; config.arguments = ["-ApplePersistenceIgnoreState", "YES", "-AppleWindowTabbingMode", "manual"]
        var child: NSRunningApplication?, error: Error?, done = false
        NSWorkspace.shared.open([document], withApplicationAt: appURL, configuration: config) { app, failure in child = app; error = failure; done = true }
        let deadline = Date(timeIntervalSinceNow: 12)
        while !done && Date() < deadline { settle(0.05) }
        guard let app = child else { throw Failure(message: "Launch failed: \(String(describing: error))") }
        try require(!existing.contains(app.processIdentifier), "Launch reused an existing user App; refusing it")
        if !noActivate { launcher.yieldActivation(to: app); _ = app.activate(options: [.activateAllWindows]) }
        try requireForegroundUnchanged(frontBefore, "launch-\(target)")
        var host: [String: Any] = ["runID": runID, "bundleId": target, "pid": Int(app.processIdentifier), "uid": Int(getuid()),
            "processStart": try processStartIdentity(app), "appPath": appURL.path,
            "executablePath": app.executableURL!.path, "version": bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") ?? "",
            "build": bundle.object(forInfoDictionaryKey: "CFBundleVersion") ?? "", "documentPath": document.path,
            "appleSignatureVerified": true, "createdNewInstance": true, "foregroundUnchanged": currentFrontmostPID() == frontBefore]
        var observation: [String: Any]?
        while Date() < deadline {
            if let value = try? inspect(host, root) { observation = value.2; break }
            settle(0.1)
        }
        guard let observation else { throw Failure(message: "New instance did not expose its own document window") }
        host["windowNumber"] = observation["windowNumber"]; host["baseline"] = observation
        try save(host, hostFile); try emit(host)
    } else {
        guard let host = try JSONSerialization.jsonObject(with: Data(contentsOf: hostFile)) as? [String: Any],
              host["bundleId"] as? String == target, host["runID"] as? String == root.lastPathComponent else {
            throw Failure(message: "Window receipt does not belong to this run and target")
        }
        let (app, window, observation) = try inspect(host, root)
        if mode == "capture" {
            let label = args.count == 4 ? args[3] : "capture"
            try require(!label.contains("/") && !label.contains(".."), "Capture label must be a basename")
            let image = directory.appendingPathComponent(label + ".png")
            let (rc, error) = try command("/usr/sbin/screencapture", ["-x", "-l", String(observation["windowNumber"] as! Int), image.path])
            try require(rc == 0, "Own-window capture failed: " + error)
            var value = observation; value["image"] = image.path; value["runID"] = host["runID"]
            try save(value, directory.appendingPathComponent(label + ".json")); try emit(value)
        } else if mode == "activate" {
            if !noActivate {
                _ = app.activate(options: target == "com.apple.finder" ? [] : [.activateAllWindows]); _ = AXUIElementPerformAction(window, kAXRaiseAction as CFString); settle()
            }
            try requireForegroundUnchanged(frontBefore, "activate")
            try emit(["active": app.isActive, "pid": Int(app.processIdentifier), "foregroundUnchanged": currentFrontmostPID() == frontBefore])
        } else if mode == "menus" {
            if !noActivate {
                try require(NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier, "Own App lost foreground before menu capture")
            }
            let application = AXUIElementCreateApplication(app.processIdentifier)
            guard let bar = attribute(application, kAXMenuBarAttribute) else { throw Failure(message: "Own menu bar unavailable") }
            let items = children(bar as! AXUIElement)
            let topMenus = items.compactMap { attribute($0, kAXTitleAttribute) as? String }
            if noActivate {
                var appMenuItems: [String] = []
                if items.count >= 2 {
                    appMenuItems = descendants(items[1], 0).filter { (attribute($0, kAXRoleAttribute) as? String) == kAXMenuItemRole }.compactMap { attribute($0, kAXTitleAttribute) as? String }.filter { !$0.isEmpty }
                }
                var windowMenuItems: [String] = []
                if let winMenu = items.first(where: { ["Window", "窗口"].contains(attribute($0, kAXTitleAttribute) as? String ?? "") }) {
                    windowMenuItems = descendants(winMenu, 0).filter { (attribute($0, kAXRoleAttribute) as? String) == kAXMenuItemRole }.compactMap { attribute($0, kAXTitleAttribute) as? String }.filter { !$0.isEmpty }
                }
                try requireForegroundUnchanged(frontBefore, "menus-bg")
                try emit(["topMenus": topMenus, "appMenuItems": appMenuItems, "windowMenuItems": windowMenuItems,
                          "foregroundPid": Int(currentFrontmostPID()), "foregroundUnchanged": currentFrontmostPID() == frontBefore])
            } else {
                let rectangles = items.compactMap { try? geometry($0) }.filter { $0.width > 0 && $0.height > 0 }
                guard let first = rectangles.first, let last = rectangles.last else { throw Failure(message: "Own menu bar item bounds absent") }
                let box = CGRect(x: first.minX, y: first.minY, width: last.maxX-first.minX, height: max(first.height,last.height))
                let name = "menus-" + UUID().uuidString
                let image = directory.appendingPathComponent(name + ".png")
                let rectangle = "\(Int(box.minX)),\(Int(box.minY)),\(Int(ceil(box.width))),\(Int(ceil(box.height)))"
                let (rc, error) = try command("/usr/sbin/screencapture", ["-x", "-R", rectangle, image.path])
                try require(rc == 0, "Own left menu bar capture failed: " + error)
                var value: [String: Any] = ["topMenus":topMenus, "menuBarImage":image.path, "foregroundPid":Int(app.processIdentifier)]
                if let more = items.first(where: { attribute($0, kAXTitleAttribute) as? String == "More" }) {
                    _ = AXUIElementPerformAction(more, kAXPressAction as CFString); settle()
                    guard let menu = children(more).first else { throw Failure(message: "Own More popup unavailable") }
                    var cancelAttempted = false
                    defer { if !cancelAttempted { _ = AXUIElementPerformAction(menu, kAXCancelAction as CFString) } }
                    let popup = try geometry(menu)
                    try require(popup.width > 0 && popup.height > 0, "Own More popup has no visible bounds")
                    let output = directory.appendingPathComponent(name + "-More.png")
                    let area = "\(Int(popup.minX)),\(Int(popup.minY)),\(Int(ceil(popup.width))),\(Int(ceil(popup.height)))"
                    let (captureRC, message) = try command("/usr/sbin/screencapture", ["-x", "-R", area, output.path])
                    try require(captureRC == 0, "Own More popup capture failed: " + message)
                    value["morePopupImage"] = output.path
                    let cancelled = AXUIElementPerformAction(menu, kAXCancelAction as CFString)
                    cancelAttempted = true
                    try require(cancelled == .success, "Own More popup cancel action was rejected")
                    value["ownPopupCancelled"] = true
                    _ = app.activate(options: []); settle()
                }
                try emit(value)
            }
        } else if mode == "menu-finder-bg" {
            try require(target == "com.apple.TextEdit" || target == "com.apple.Preview", "MenuFinder bg check is limited to document Apps")
            try emit(try bgMenuFinder(app, target, frontBefore))
        } else if mode == "window-spaces" {
            let wid = observation["windowNumber"] as! Int
            try requireForegroundUnchanged(frontBefore, "window-spaces")
            try emit(cgsWindowSpaces(wid))
        } else if mode == "menu-search" {
            try require(target == "com.apple.TextEdit" || target == "com.apple.Preview", "Menu search is limited to the two owned document Apps")
            try emit(try nativeMenuSearch(app, target, directory))
        } else if mode == "preview-show-sidebar" {
            try require(target == "com.apple.Preview", "Sidebar action is Preview-only")
            if !noActivate { _ = app.activate(options: [.activateAllWindows]); _ = AXUIElementPerformAction(window, kAXRaiseAction as CFString); settle() }
            let application = AXUIElementCreateApplication(app.processIdentifier)
            guard let bar = attribute(application, kAXMenuBarAttribute), let view = children(bar as! AXUIElement).first(where: { ["显示", "View"].contains(attribute($0, kAXTitleAttribute) as? String ?? "") }) else { throw Failure(message: "Own Preview View menu absent") }
            if !noActivate { _ = AXUIElementPerformAction(view, kAXPressAction as CFString); settle() }
            guard let thumbnails = descendants(view).first(where: { ["缩略图", "Thumbnails"].contains(attribute($0, kAXTitleAttribute) as? String ?? "") }) else { throw Failure(message: "Public Thumbnails command absent") }
            try require(AXUIElementPerformAction(thumbnails, kAXPressAction as CFString) == .success, "Public sidebar command rejected")
            try requireForegroundUnchanged(frontBefore, "preview-show-sidebar")
            settle(); try emit(try inspect(host, root).2)
        } else if mode == "new-document" || mode == "new-control" {
            try require(target == "com.apple.Preview" || (mode == "new-control" && target == "com.apple.TextEdit"), "New document must belong to our exact document-App instance")
            let suffix = mode == "new-control" ? "-space-control" : "-sidebar"
            let ext = target == "com.apple.Preview" ? "pdf" : "txt"
            let document = directory.appendingPathComponent(root.lastPathComponent + suffix + "." + ext)
            if !FileManager.default.fileExists(atPath: document.path) {
                if ext == "pdf" { try pdf(document, root.lastPathComponent + suffix) }
                else { try (root.lastPathComponent + suffix + "\nOwned Space control document.\n").write(to: document, atomically: true, encoding: .utf8) }
            }
            let event = NSAppleEventDescriptor(eventClass: 0x61657674, eventID: 0x6f646f63,
                targetDescriptor: NSAppleEventDescriptor(processIdentifier: app.processIdentifier), returnID: -1, transactionID: 0)
            let files = NSAppleEventDescriptor.list(); files.insert(NSAppleEventDescriptor(fileURL: document), at: 1)
            event.setParam(files, forKeyword: 0x2d2d2d2d)
            _ = try event.sendEvent(options: .waitForReply, timeout: 5)
            var next = host; next["documentPath"] = document.path; next.removeValue(forKey: "windowNumber")
            var found: [String: Any]?
            for _ in 0..<40 { if let value = try? inspect(next, root) { found = value.2; break }; settle(0.05) }
            guard let found else { throw Failure(message: "New owned document did not appear in the same PID") }
            try requireForegroundUnchanged(frontBefore, mode)
            next["windowNumber"] = found["windowNumber"]; try save(next, hostFile); try emit(next)
        } else if mode == "terminal-selection" {
            try require(target == "com.apple.Terminal" && host["createdNewInstance"] as? Bool == true, "Only our newly launched Terminal instance may be selected")
            if noActivate { try emit(try terminalSelectionBg(app, window, host, root, frontBefore)) }
            else { try emit(try terminalSelection(app, window, root)) }
        } else if mode == "terminal-finish" {
            try require(target == "com.apple.Terminal", "Only our Terminal script may be finished")
            if noActivate {
                let stopPath = (host["documentPath"] as! String) + ".stop"
                FileManager.default.createFile(atPath: stopPath, contents: Data())
                settle(0.4)
                try requireForegroundUnchanged(frontBefore, "terminal-finish")
                try emit(["ownReadCommandFinished":true, "foregroundUnchanged":currentFrontmostPID() == frontBefore])
            } else {
                _ = app.activate(options: [.activateAllWindows]); settle(); try key(app, 36)
                try emit(["ownReadCommandFinished":true])
            }
        } else if mode == "close-finder-window" {
            try require(target == "com.apple.finder" && host["createdOwnWindow"] as? Bool == true, "Only our exact Finder directory window may be closed")
            if let button = attribute(window, kAXCloseButtonAttribute),
               AXUIElementPerformAction(button as! AXUIElement, kAXPressAction as CFString) == .success {
                settle()
            } else if let wid = host["windowNumber"] as? Int {
                let (rc, out) = try command("/usr/bin/osascript", ["-e", "tell application id \"com.apple.finder\" to close (first Finder window whose id is \(wid))"])
                try require(rc == 0, "Own Finder directory close rejected: " + out)
                settle()
            } else {
                throw Failure(message: "Own Finder close button unavailable")
            }
            try requireForegroundUnchanged(frontBefore, "close-finder-window")
            try emit(["closedOwnDirectoryWindow":true, "finderQuit":false, "foregroundUnchanged":currentFrontmostPID() == frontBefore])
        } else if mode == "close-document" {
            try require(target == "com.apple.Preview", "Close-document is limited to our Preview PDF")
            guard let button = attribute(window, kAXCloseButtonAttribute) else { throw Failure(message: "Own close button unavailable") }
            try require(AXUIElementPerformAction(button as! AXUIElement, kAXPressAction as CFString) == .success, "Own PDF close rejected")
            settle(); try emit(["closedOwnDocument":true])
        } else if mode == "close" {
            try require(target != "com.apple.finder" && host["createdNewInstance"] as? Bool == true, "Never terminate an existing App or Finder")
            try require(app.terminate(), "Owned App rejected graceful termination")
            try emit(["terminationRequested": true, "pid": Int(app.processIdentifier)])
        } else { throw Failure(message: "Unknown action; no arbitrary UI actions are accepted") }
    }
} catch {
    fputs("\(error)\n", stderr); exit(1)
}
