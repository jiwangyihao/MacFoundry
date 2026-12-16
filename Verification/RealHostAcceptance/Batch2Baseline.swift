// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import AppKit
import ApplicationServices
import CoreText
import CryptoKit
import Darwin
import Foundation

struct BaselineFailure: Error { let message: String }
func require(_ value: Bool, _ message: String) throws {
    if !value { throw BaselineFailure(message: message) }
}
func attribute(_ element: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, key as CFString, &value) == .success ? value : nil
}
func descendants(_ element: AXUIElement, _ depth: Int = 0) -> [AXUIElement] {
    guard depth < 16 else { return [] }
    let children = attribute(element, kAXChildrenAttribute) as? [AXUIElement] ?? []
    return [element] + children.flatMap { descendants($0, depth + 1) }
}
func save(_ value: [String: Any], _ url: URL) throws {
    try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys]).write(to: url, options: .atomic)
}
func emit(_ value: [String: Any]) throws {
    print(String(decoding: try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]), as: UTF8.self))
}
func settle() { RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.05)) }
func unchangedForeground(_ previous: NSRunningApplication?, owned: NSRunningApplication?) throws {
    let current = NSWorkspace.shared.frontmostApplication
    guard current?.processIdentifier != previous?.processIdentifier else { return }
    if current?.processIdentifier == owned?.processIdentifier || current?.processIdentifier == getpid() {
        _ = previous?.activate(options: [])
    }
    throw BaselineFailure(message: "Foreground changed; stopped without further UI actions")
}
func kernelObservation(_ app: NSRunningApplication) -> [String: Any] {
    var facts: [String: Any] = [:]
    var errors: [String] = []
    var info = proc_bsdinfo()
    let size = MemoryLayout<proc_bsdinfo>.size
    let count = proc_pidinfo(app.processIdentifier, PROC_PIDTBSDINFO, 0, &info, Int32(size))
    guard count == size else {
        return ["status": "UNOBSERVED", "facts": facts,
                "errors": ["proc_pidinfo: returned \(count), expected \(size), errno \(errno)"]]
    }
    facts["pid"] = Int(info.pbi_pid); facts["uid"] = Int(info.pbi_uid)
    facts["kernelStart"] = String(format: "%llu.%06llu", info.pbi_start_tvsec, info.pbi_start_tvusec)
    var buffer = [CChar](repeating: 0, count: 4 * Int(PATH_MAX))
    if proc_pidpath(app.processIdentifier, &buffer, UInt32(buffer.count)) > 0 {
        facts["canonicalExecutable"] = canonical(URL(fileURLWithPath: String(cString: buffer))).path
    } else { errors.append("proc_pidpath: unavailable, errno \(errno)") }
    return ["status": errors.isEmpty ? "OBSERVED" : "UNOBSERVED", "facts": facts, "errors": errors]
}
func ownPDF(_ path: URL, _ label: String) throws {
    var box = CGRect(x: 0, y: 0, width: 420, height: 560)
    guard let consumer = CGDataConsumer(url: path as CFURL),
          let context = CGContext(consumer: consumer, mediaBox: &box, nil) else {
        throw BaselineFailure(message: "Cannot create the synthetic PDF")
    }
    context.beginPDFPage(nil)
    context.textPosition = CGPoint(x: 30, y: 490)
    CTLineDraw(CTLineCreateWithAttributedString(NSAttributedString(string: label,
        attributes: [.font: NSFont.systemFont(ofSize: 12)])), context)
    context.endPDFPage(); context.closePDF()
}
struct B2DocumentObservation {
    let window: AXUIElement?
    let record: [String: Any]
}
struct B2AXWindowsRead {
    let status: AXError
    let windows: [AXUIElement]?
    let context: [String: Any]
    var unobservedRecord: [String: Any] {
        ["status": "UNOBSERVED", "facts": [String: Any](), "readContext": context,
         "errors": ["AXWindows: error \(status.rawValue) or unavailable array"]]
    }
    static func capture(context: () -> [String: Any], uptime: () -> TimeInterval,
                        copy: () -> (AXError, CFTypeRef?)) -> B2AXWindowsRead {
        var observed = context()
        observed["readStartedUptime"] = uptime()
        let (status, value) = copy()
        observed["readFinishedUptime"] = uptime()
        observed["errorCode"] = Int(status.rawValue)
        let windows = value as? [AXUIElement]
        observed["valueState"] = value == nil ? "UNOBSERVED" : (windows == nil ? "UNEXPECTED_TYPE" : "WINDOW_ARRAY")
        return B2AXWindowsRead(status: status, windows: windows, context: observed)
    }
}

func ownedDocumentObservation(_ app: NSRunningApplication, document: URL) -> B2DocumentObservation {
    let application = AXUIElementCreateApplication(app.processIdentifier)
    let timeoutStatus = AXUIElementSetMessagingTimeout(application, 1)
    let read = B2AXWindowsRead.capture(context: {
        ["readerPID": Int(getpid()), "readerUID": Int(getuid()), "readerAXTrusted": AXIsProcessTrusted(),
         "targetFinishedLaunching": app.isFinishedLaunching, "requestedMessagingTimeoutSeconds": 1,
         "messagingTimeoutSetErrorCode": Int(timeoutStatus.rawValue)]
    }, uptime: { ProcessInfo.processInfo.systemUptime }, copy: {
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(application, kAXWindowsAttribute as CFString, &value)
        return (status, value)
    })
    guard read.status == .success, let windows = read.windows else {
        return B2DocumentObservation(window: nil, record: read.unobservedRecord)
    }
    var matching: [(AXUIElement, URL)] = []
    var counts = B2DocumentMatchCounts(totalWindowCount: windows.count)
    var documentErrors: [String] = []
    var attributeErrors: [Int] = []
    for window in windows {
        var rawDocument: CFTypeRef?
        let result = AXUIElementCopyAttributeValue(window, kAXDocumentAttribute as CFString, &rawDocument)
        guard result == .success else {
            _ = counts.observe(.unobserved)
            attributeErrors.append(Int(result.rawValue))
            documentErrors.append("AXDocument: error \(result.rawValue)"); continue
        }
        let comparison = compareOwnedDocument(rawDocument, document: document)
        if case .unobserved = comparison { documentErrors.append("AXDocument: URL type/value UNOBSERVED") }
        if let actual = counts.observe(comparison) { matching.append((window, actual)) }
    }
    var readContext = read.context
    readContext["documentAttributeErrorCodes"] = attributeErrors
    var facts = counts.facts(document: document)
    if matching.count == 1 {
        facts["documentPath"] = matching[0].1.path
        return B2DocumentObservation(window: matching[0].0, record: ["status": "OBSERVED", "facts": facts, "readContext": readContext, "errors": documentErrors])
    }
    return B2DocumentObservation(window: nil, record: ["status": "UNOBSERVED", "facts": facts, "readContext": readContext,
        "errors": documentErrors + [matching.isEmpty ? "AXDocument:no_exact_match" : "AXDocument:nonunique_exact_match"]])
}
func ownedWindow(_ app: NSRunningApplication, document: URL) -> AXUIElement? {
    return ownedDocumentObservation(app, document: document).window
}
func captureWindow(_ window: AXUIElement, app: NSRunningApplication, output: URL) throws -> [String: Double] {
    var geometry: [String: Double]?
    var axErrors: [String] = []
    if let rawPosition = attribute(window, kAXPositionAttribute), let rawSize = attribute(window, kAXSizeAttribute),
       CFGetTypeID(rawPosition) == AXValueGetTypeID(), CFGetTypeID(rawSize) == AXValueGetTypeID() {
        var position = CGPoint.zero, size = CGSize.zero
        if AXValueGetValue(rawPosition as! AXValue, .cgPoint, &position) && AXValueGetValue(rawSize as! AXValue, .cgSize, &size) {
            geometry = ["x": Double(position.x), "y": Double(position.y), "width": Double(size.width), "height": Double(size.height)]
        } else { axErrors.append("AXGeometry:DECODE_FAILED") }
    } else { axErrors.append("AXPositionOrSize:UNOBSERVED") }
    func diagnosticValue(_ value: Any?) -> Any {
        guard let value else { return NSNull() }
        if let number = value as? NSNumber, !number.doubleValue.isFinite { return String(describing: number) }
        if let dictionary = value as? [String: Any] { return dictionary.mapValues { diagnosticValue($0) } }
        return value
    }
    let rows = CGWindowListCopyWindowInfo(.optionAll, kCGNullWindowID) as? [[String: Any]]
    let owned = rows?.filter { ($0[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == app.processIdentifier }
    let candidates: [[String: Any]]? = owned?.map { row in
        ["ownerPID": diagnosticValue(row[kCGWindowOwnerPID as String]),
         "layer": diagnosticValue(row[kCGWindowLayer as String]),
         "windowNumber": diagnosticValue(row[kCGWindowNumber as String]),
         "bounds": diagnosticValue(row[kCGWindowBounds as String]),
         "onScreen": diagnosticValue(row[kCGWindowIsOnscreen as String]),
         "alpha": diagnosticValue(row[kCGWindowAlpha as String])]
    }
    let observation = output.appendingPathComponent("capture-observation.json")
    let report = output.appendingPathComponent("capture-candidates.json")
    try save(["expectedPID": Int(app.processIdentifier), "expectedAXGeometry": diagnosticValue(geometry),
              "axObservationErrors": axErrors, "candidates": diagnosticValue(candidates)], observation)
    let matcher = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("window_match.py")
    let match = Process(), summaryPipe = Pipe()
    match.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
    match.arguments = [matcher.path, observation.path, report.path]
    match.standardInput = FileHandle.nullDevice
    match.standardOutput = summaryPipe
    match.standardError = FileHandle.standardError
    try match.run()
    let summaryData = summaryPipe.fileHandleForReading.readDataToEndOfFile()
    match.waitUntilExit()
    try require(match.terminationStatus == 0, "Owned document match refused (exit \(match.terminationStatus)); diagnostics: \(report.path)")
    guard let summary = try JSONSerialization.jsonObject(with: summaryData) as? [String: Any],
          summary["status"] as? String == "MATCHED", summary["geometryMatchCount"] as? Int == 1,
          let selected = summary["selectedWindowNumber"] as? Int, selected > 0, let geometry else {
        throw BaselineFailure(message: "Invalid unique-match response; no screenshot was taken")
    }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    process.arguments = ["-x", "-l", String(selected), output.appendingPathComponent("baseline.png").path]
    process.standardInput = FileHandle.nullDevice
    try process.run(); process.waitUntilExit()
    try require(process.terminationStatus == 0, "Own window screenshot failed")
    return geometry.merging(["windowNumber": Double(selected)]) { _, next in next }
}
func observe(_ target: String, path: String, root: URL, group: String = "public-baseline") throws {
    let operations = B2AppKitHostOperations(target: target, path: path, root: root, group: group)
    let adapter = B2OwnedHostAdapter(binding: operations.binding, operations: operations)
    let lifecycle = B2OwnedLaunchLifecycle(adapter: adapter, write: operations.writeSnapshot,
        reportError: { message in fputs("LIFECYCLE_ERROR " + message + "\n", stderr) })
    let runner = B2OwnedLifecycleRunner(lifecycle: lifecycle)
    var baselineIdentity: B2OwnedIdentity?
    var axToolbarElementsSeen: Int?
    let runExit = runner.run { token in
        guard let initialIdentity = lifecycle.snapshot.identity else {
            throw B2OwnershipError(description: "Runner has no confirmed owned identity")
        }
        baselineIdentity = initialIdentity
        let app = try operations.application(token)
        let identity = try adapter.confirm(token)
        try require(identity == initialIdentity, "Owned identity changed before baseline observation")
        guard let window = ownedWindow(app, document: operations.document), let originalData = operations.originalData else {
            throw B2OwnershipError(description: "Owned document window/data is unobserved")
        }
        try unchangedForeground(operations.previousFront, owned: app)
        let beforeTitle = attribute(window, kAXTitleAttribute) as? String
        axToolbarElementsSeen = descendants(window).filter { attribute($0, kAXRoleAttribute) as? String == kAXToolbarRole }.count
        var observed: [String: Any] = ["bundleId": target, "pid": Int(identity.pid), "uid": Int(identity.uid),
            "kernelStart": identity.kernelStart, "canonicalExecutable": identity.executablePath,
            "windowTitle": beforeTitle.map { $0 as Any } ?? NSNull(), "windowTitleObserved": beforeTitle != nil,
            "documentURL": operations.document.absoluteString, "axToolbarElementsSeen": axToolbarElementsSeen!,
            "appKitToolbarPresence": "UNOBSERVED", "appKitToolbarStyle": "UNOBSERVED", "appKitHasShadow": "UNOBSERVED",
            "documentSHA256": SHA256.hash(data: originalData).map { String(format: "%02x", $0) }.joined(),
            "foregroundUnchanged": true, "captureStatus": "NOT_RUN", "moduleLoad": "NOT_RUN", "functionalAcceptance": "NOT_RUN"]
        try save(observed, operations.output.appendingPathComponent("baseline-observed.json"))
        let geometry = try captureWindow(window, app: app, output: operations.output)
        try require(attribute(window, kAXTitleAttribute) as? String == beforeTitle, "Owned document title changed")
        try require(try adapter.confirm(token) == identity, "Owned process/document changed during baseline")
        try require(try Data(contentsOf: operations.document) == originalData, "Synthetic document bytes changed")
        try unchangedForeground(operations.previousFront, owned: app)
        observed["geometry"] = geometry; observed["captureStatus"] = "CAPTURED"
        try save(observed, operations.output.appendingPathComponent("baseline.json"))
    }
    guard runExit == 0, let initialIdentity = baselineIdentity else {
        throw B2OwnershipError(description: lifecycle.snapshot.errors.joined(separator: " | "))
    }
    try unchangedForeground(operations.previousFront, owned: nil)
    try emit(["target": target, "pid": Int(initialIdentity.pid), "kernelStart": initialIdentity.kernelStart,
              "axToolbarElementsSeen": axToolbarElementsSeen.map { $0 as Any } ?? NSNull(), "appKitToolbarPresence": "UNOBSERVED",
              "normalTerminationRequested": lifecycle.snapshot.normalTerminationRequested,
              "sameInstanceExitConfirmed": lifecycle.snapshot.sameInstanceExitConfirmed,
              "ackPersisted": lifecycle.snapshot.ackPersisted, "foregroundUnchanged": true,
              "moduleLoad": "NOT_RUN", "functionalAcceptance": "NOT_RUN"])
}

#if !B2_LIFECYCLE_TEST
@main
struct Batch2BaselineMain {
    static func main() {
        do {
            let previewOnly = CommandLine.arguments.count == 3 && CommandLine.arguments[2] == "--preview-only"
            try require(getuid() == 501 && (CommandLine.arguments.count == 2 || previewOnly), "Use the fixed Batch2 run root and optional --preview-only")
            let root = canonical(URL(fileURLWithPath: CommandLine.arguments[1]))
            let expectedParent = canonical(URL(fileURLWithPath: "/tmp", isDirectory: true)).path
            try require(root.deletingLastPathComponent().path == expectedParent && root.lastPathComponent.hasPrefix("MF-BATCH2."), "Unexpected Batch2 run root: \(root.path)")
            try require(AXIsProcessTrusted(), "AX metadata permission unavailable; no host launched")
            if previewOnly {
                try observe("com.apple.Preview", path: "/System/Applications/Preview.app", root: root, group: "public-baseline-preview-02")
            } else {
                try observe("com.apple.TextEdit", path: "/System/Applications/TextEdit.app", root: root)
                try observe("com.apple.Preview", path: "/System/Applications/Preview.app", root: root)
            }
            print("BATCH2_PUBLIC_BASELINE_EXIT=0; no module loaded")
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
#endif
