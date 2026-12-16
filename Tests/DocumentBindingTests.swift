// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import Darwin

struct DocumentBindingTestFailure: Error { let message: String }
func documentCheck(_ value: @autoclosure () throws -> Bool, _ message: String) throws {
    if try !value() { throw DocumentBindingTestFailure(message: message) }
}
func physicalPath(_ url: URL) throws -> String {
    guard let bytes = url.path.withCString({ realpath($0, nil) }) else {
        throw DocumentBindingTestFailure(message: "Private fixture realpath failed: \(errno)")
    }
    defer { free(bytes) }
    return String(cString: bytes)
}
func documentComparisonName(_ value: Any?, document: URL) -> String {
    switch compareOwnedDocument(value, document: document) {
    case .unobserved: return "UNOBSERVED"
    case .other: return "OTHER"
    case .owned: return "OWNED"
    }
}
func privateDocumentProbe(_ root: URL) throws {
    let fm = FileManager.default
    let physicalRoot = URL(fileURLWithPath: try physicalPath(root), isDirectory: true)
    var rows: [[String: Any]] = []
    func sample(_ name: String, _ input: URL) throws {
        let passedRoot = canonical(input)
        let binding = B2DocumentBinding(root: passedRoot, group: "public-baseline-preview-02", target: "com.apple.Preview")
        let before = binding.document
        let appended = binding.output.appendingPathComponent(passedRoot.lastPathComponent + ".pdf")
        let physicalBase = URL(fileURLWithPath: try physicalPath(passedRoot), isDirectory: true)
        let physicalAppend = physicalBase.appendingPathComponent("public-baseline-preview-02/com.apple.Preview/" + passedRoot.lastPathComponent + ".pdf")
        try fm.createDirectory(at: binding.output, withIntermediateDirectories: true)
        try Data("Owned normalization fixture.\n".utf8).write(to: binding.document)
        let after = canonical(binding.document)
        let rebound = B2DocumentBinding(root: passedRoot, group: "public-baseline-preview-02", target: "com.apple.Preview")
        let actualPhysicalPath = try physicalPath(binding.document)
        let physicalURL = URL(fileURLWithPath: actualPhysicalPath)
        let link = binding.output.appendingPathComponent("alias document.pdf")
        try fm.createSymbolicLink(at: link, withDestinationURL: binding.document)
        let values: [(String, Any)] = [
            ("file-url-object", physicalURL), ("file-url-string", physicalURL.absoluteString),
            ("path-string", actualPhysicalPath), ("nsurl", physicalURL as NSURL),
            ("symlink-url", link), ("symlink-string", link.absoluteString)]
        var comparisons: [String: String] = [:]
        for (label, value) in values { comparisons[label] = documentComparisonName(value, document: before) }
        rows.append(["case": name, "inputRoot": input.absoluteString, "passedRoot": passedRoot.absoluteString,
            "bindingBeforeCreation": before.absoluteString, "canonicalAfterCreation": after.absoluteString,
            "bindingAfterCreation": rebound.document.absoluteString, "physicalDocumentPath": actualPhysicalPath,
            "beforeEqualsAfter": before == after, "beforeEqualsRebound": before == rebound.document,
            "comparisonsAgainstCapturedBinding": comparisons,
            "appendWithoutLeafCanonical": appended.absoluteString,
            "appendWithoutLeafCanonicalMatch": documentComparisonName(physicalURL, document: appended),
            "physicalRootAppend": physicalAppend.absoluteString,
            "physicalRootAppendMatch": documentComparisonName(physicalURL, document: physicalAppend),
            "comparisonAgainstPostCreationBinding": documentComparisonName(physicalURL.absoluteString, document: rebound.document)])
    }
    let lexical = root.appendingPathComponent("tmp-alias-case", isDirectory: true)
    try fm.createDirectory(at: lexical, withIntermediateDirectories: false)
    try sample("tmp-alias", lexical)
    let direct = physicalRoot.appendingPathComponent("physical-spelling-case", isDirectory: true)
    try fm.createDirectory(at: direct, withIntermediateDirectories: false)
    try sample("physical-spelling", direct)
    let real = root.appendingPathComponent("real-root", isDirectory: true)
    let alias = root.appendingPathComponent("linked-root", isDirectory: true)
    try fm.createDirectory(at: real, withIntermediateDirectories: false)
    try fm.createSymbolicLink(at: alias, withDestinationURL: real)
    try sample("symlink-root", alias)
    let escaped = root.appendingPathComponent("space ü root", isDirectory: true)
    try fm.createDirectory(at: escaped, withIntermediateDirectories: false)
    try sample("escaped-url", escaped)
    let data = try JSONSerialization.data(withJSONObject: ["mode": "private-file-measurement", "cases": rows], options: [.prettyPrinted, .sortedKeys])
    try data.write(to: root.appendingPathComponent("normalization-observation.json"), options: .atomic)
    print(String(decoding: data, as: UTF8.self))
}

#if DOCUMENT_BINDING_PROBE
@main
struct DocumentBindingProbeMain {
    static func main() {
        do {
            guard getuid() == 501, CommandLine.arguments.count == 2 else { throw DocumentBindingTestFailure(message: "Expected ordinary-user private fixture root") }
            let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            guard root.lastPathComponent == "fixtures", root.deletingLastPathComponent().lastPathComponent.hasPrefix("MF-DOC-CANON.") else {
                throw DocumentBindingTestFailure(message: "Unexpected private probe root")
            }
            try privateDocumentProbe(root)
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
#endif

#if !DOCUMENT_BINDING_PROBE
import ApplicationServices

final class PrivateDocumentHost: B2HostOperations {
    let layout: B2DocumentBinding
    let binding: B2RunBinding
    let token = B2LaunchToken(id: UUID(), pid: 72001)
    let existedAtCapture: Bool
    var rawDocument: Any?
    var useSymlink = false
    var terminations = 0
    var snapshots: [B2LifecycleSnapshot] = []
    var exitCallback: ((B2ExitEvidence) -> Void)?
    init(root: URL) {
        layout = B2DocumentBinding(root: canonical(root), group: "documents", target: "com.apple.Preview")
        existedAtCapture = FileManager.default.fileExists(atPath: layout.document.path)
        binding = B2RunBinding(uid: 501, bundleID: "com.apple.Preview", bundlePath: "/System/Applications/Preview.app",
            executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview", documentPath: layout.document.path)
    }
    func prepare() throws -> Set<Int32> {
        try FileManager.default.createDirectory(at: layout.output, withIntermediateDirectories: true)
        try Data("Owned Core-binding fixture.\n".utf8).write(to: layout.document)
        if useSymlink {
            let alias = layout.output.appendingPathComponent("owned alias.pdf")
            try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: layout.document)
            rawDocument = alias.absoluteString
        } else { rawDocument = URL(fileURLWithPath: try physicalPath(layout.document)).absoluteString }
        return []
    }
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws { completion(.success(token)) }
    func cancelLaunchWatch() { /* The private-file OS fixture has no readiness subscription. */ }
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        guard case .owned(let actual) = compareOwnedDocument(rawDocument, document: layout.document) else {
            throw B2OwnershipError(description: "Actual private document does not match the captured binding")
        }
        return B2OwnedIdentity(pid: token.pid, uid: 501, kernelStart: "200.000001", bundleID: binding.bundleID,
            bundlePath: binding.bundlePath, executablePath: binding.executablePath, documentPath: actual.path)
    }
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws { exitCallback = completion }
    func cancelExitWatch() { exitCallback = nil }
    func requestTermination(_ token: B2LaunchToken) throws -> Bool {
        terminations += 1
        exitCallback?(B2ExitEvidence(identity: try inspect(token), sameInstanceExited: true))
        return true
    }
    func owner() -> B2OwnedLaunchLifecycle {
        B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: self),
            write: { self.snapshots.append($0) }, reportError: { _ in })
    }
}

func documentBindingCases(_ root: URL) throws {
    let fm = FileManager.default
    try fm.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    var passed = 0
    func run(_ name: String, _ body: (URL) throws -> Void) throws {
        let directory = root.appendingPathComponent(name, isDirectory: true)
        try fm.createDirectory(at: directory, withIntermediateDirectories: false)
        try body(directory); passed += 1; print("PASS " + name)
    }
    func create(_ directory: URL) throws -> B2DocumentBinding {
        let layout = B2DocumentBinding(root: canonical(directory), group: "documents", target: "com.apple.Preview")
        try fm.createDirectory(at: layout.output, withIntermediateDirectories: true)
        try Data("Owned normalization regression.\n".utf8).write(to: layout.document)
        return layout
    }
    try run("binding-before-and-after-creation") { directory in
        let captured = B2DocumentBinding(root: canonical(directory), group: "documents", target: "com.apple.Preview")
        try documentCheck(!fm.fileExists(atPath: captured.document.path), "Fixture did not exercise early capture")
        _ = try create(directory)
        let after = B2DocumentBinding(root: canonical(directory), group: "documents", target: "com.apple.Preview")
        try documentCheck(captured.document == canonical(captured.document) && captured.document == after.document, "Binding drifted after preparation")
        try documentCheck(documentComparisonName(URL(fileURLWithPath: try physicalPath(captured.document)).absoluteString, document: captured.document) == "OWNED", "Actual post-creation document mismatched the early binding")
    }
    try run("tmp-and-physical-spelling") { directory in
        let layout = try create(directory)
        let physicalRoot = URL(fileURLWithPath: try physicalPath(directory), isDirectory: true)
        let second = B2DocumentBinding(root: canonical(physicalRoot), group: "documents", target: "com.apple.Preview")
        try documentCheck(layout.document == second.document, "Physical /tmp spelling changed the production binding")
        try documentCheck(documentComparisonName(URL(fileURLWithPath: try physicalPath(layout.document)), document: layout.document) == "OWNED", "Physical file URL was not normalized")
    }
    try run("linked-root-and-document") { directory in
        let real = directory.appendingPathComponent("real", isDirectory: true)
        let alias = directory.appendingPathComponent("alias", isDirectory: true)
        try fm.createDirectory(at: real, withIntermediateDirectories: false)
        try fm.createSymbolicLink(at: alias, withDestinationURL: real)
        let before = B2DocumentBinding(root: canonical(alias), group: "documents", target: "com.apple.Preview")
        let layout = try create(real)
        let link = layout.output.appendingPathComponent("document alias.pdf")
        try fm.createSymbolicLink(at: link, withDestinationURL: layout.document)
        try documentCheck(before.document == layout.document && documentComparisonName(link.absoluteString, document: before.document) == "OWNED", "Owned symlink changed the captured identity")
    }
    try run("space-ü-URL-representations") { directory in
        let layout = try create(directory)
        let physical = URL(fileURLWithPath: try physicalPath(layout.document))
        let values: [Any] = [physical, physical.absoluteString, physical.path, physical as NSURL]
        for value in values {
            try documentCheck(documentComparisonName(value, document: layout.document) == "OWNED", "Readable URL representation lost its normalization")
        }
    }
    try run("different-document-is-not-owned-or-exposed") { directory in
        let layout = try create(directory)
        let other = directory.appendingPathComponent("DO-NOT-EMIT-WINDOW-PATH.pdf")
        try Data("Other private fixture.\n".utf8).write(to: other)
        var counts = B2DocumentMatchCounts(totalWindowCount: 1)
        let matched = counts.observe(compareOwnedDocument(other.absoluteString, document: layout.document))
        let facts = counts.facts(document: layout.document)
        try documentCheck(matched == nil && facts["exactMatchCount"] as? Int == 0 && facts["readableDocumentAttributeCount"] as? Int == 1, "Different document became an owned match or unreadable value")
        try documentCheck(facts["nonMatchingDocumentCount"] as? Int == 1 && facts["documentComparisonState"] as? String == "NO_MATCH", "Lost actual readable mismatch classification")
        let serialized = String(decoding: try JSONSerialization.data(withJSONObject: facts), as: UTF8.self)
        try documentCheck(!serialized.contains(other.lastPathComponent), "Comparison facts leaked an unrelated document path")
    }
    try run("unobserved-values-do-not-become-readable") { directory in
        let layout = try create(directory)
        var counts = B2DocumentMatchCounts(totalWindowCount: 2)
        _ = counts.observe(compareOwnedDocument(nil, document: layout.document))
        _ = counts.observe(compareOwnedDocument(NSNull(), document: layout.document))
        let facts = counts.facts(document: layout.document)
        try documentCheck(facts["totalWindowCount"] as? Int == 2 && facts["readableDocumentAttributeCount"] as? Int == 0 && facts["unobservedDocumentAttributeCount"] as? Int == 2, "Unreadable attributes became empty or readable documents")
        try documentCheck(facts["documentComparisonState"] as? String == "NO_READABLE_DOCUMENTS", "Lost unreadable-versus-empty distinction")
    }
    try run("observed-empty-window-array") { directory in
        let layout = try create(directory)
        let facts = B2DocumentMatchCounts(totalWindowCount: 0).facts(document: layout.document)
        try documentCheck(facts["totalWindowCount"] as? Int == 0 && facts["documentComparisonState"] as? String == "NO_WINDOWS", "Observed empty window array was reclassified")
    }
    try run("AX-array-failure-does-not-invent-zero-windows") { _ in
        let read = B2AXWindowsRead.capture(context: { [String: Any]() }, uptime: { 1 }, copy: { (.cannotComplete, nil) })
        let facts = read.unobservedRecord["facts"] as! [String: Any]
        try documentCheck(facts["totalWindowCount"] == nil && facts["exactMatchCount"] == nil, "Unobserved array acquired zero-count facts")
    }
    try run("mixed-readable-and-unobserved-counts") { directory in
        let layout = try create(directory)
        let other = directory.appendingPathComponent("other.pdf")
        try Data("Other fixture.\n".utf8).write(to: other)
        var counts = B2DocumentMatchCounts(totalWindowCount: 3)
        _ = counts.observe(.unobserved)
        _ = counts.observe(compareOwnedDocument(other, document: layout.document))
        _ = counts.observe(compareOwnedDocument(layout.document, document: layout.document))
        let facts = counts.facts(document: layout.document)
        try documentCheck(facts["totalWindowCount"] as? Int == 3 && facts["readableDocumentAttributeCount"] as? Int == 2 && facts["unobservedDocumentAttributeCount"] as? Int == 1, "Comparison counters lost actual observations")
        try documentCheck(facts["exactMatchCount"] as? Int == 1 && facts["nonMatchingDocumentCount"] as? Int == 1 && facts["documentComparisonState"] as? String == "UNIQUE_MATCH", "Unique ownership count was weakened")
        try documentCheck(facts["bindingCanonicalAtRead"] as? Bool == true, "Stable own binding normalization was not recorded")
    }
    try run("duplicate-owned-documents-stay-nonunique") { directory in
        let layout = try create(directory)
        var counts = B2DocumentMatchCounts(totalWindowCount: 2)
        _ = counts.observe(compareOwnedDocument(layout.document, document: layout.document))
        _ = counts.observe(compareOwnedDocument(layout.document.absoluteString, document: layout.document))
        let facts = counts.facts(document: layout.document)
        try documentCheck(facts["exactMatchCount"] as? Int == 2 && facts["documentComparisonState"] as? String == "NONUNIQUE_MATCH", "Duplicate ownership was selected as a unique match")
    }
    try run("Core-captures-binding-before-prepare") { directory in
        let host = PrivateDocumentHost(root: directory)
        let owner = host.owner()
        let captured = owner.snapshot.expectedBinding?.documentPath
        try documentCheck(!host.existedAtCapture && !fm.fileExists(atPath: host.layout.document.path), "Core was not constructed before document preparation")
        let code = B2OwnedLifecycleRunner(lifecycle: owner).run { _ in }
        try documentCheck(code == 0 && host.terminations == 1 && owner.snapshot.sameInstanceExitConfirmed, "Early Core binding no longer matched the prepared actual document")
        try documentCheck(owner.snapshot.expectedBinding?.documentPath == captured && owner.snapshot.identity?.documentPath == captured, "Preparation silently rebound an already captured Core identity")
    }
    try run("Core-owned-symlink-uses-same-proof") { directory in
        let host = PrivateDocumentHost(root: directory); host.useSymlink = true
        let owner = host.owner()
        let code = B2OwnedLifecycleRunner(lifecycle: owner).run { _ in }
        try documentCheck(code == 0 && host.terminations == 1 && owner.snapshot.identity?.documentPath == host.binding.documentPath, "Owned document symlink changed the Core path proof")
    }
    try run("Core-rejects-different-document-before-termination") { directory in
        let host = PrivateDocumentHost(root: directory), owner = host.owner()
        let other = directory.appendingPathComponent("not-owned.pdf")
        try Data("Other fixture.\n".utf8).write(to: other)
        let code = B2OwnedLifecycleRunner(lifecycle: owner).run { _ in host.rawDocument = other.absoluteString }
        try documentCheck(code != 0 && host.terminations == 0 && !owner.snapshot.sameInstanceExitConfirmed, "A changed document was terminated with an old ownership proof")
    }
    print("DOCUMENT_BINDING_NATIVE_CASES=\(passed)")
}

@main
struct DocumentBindingTests {
    static func main() {
        do {
            guard CommandLine.arguments.count == 2 else { throw DocumentBindingTestFailure(message: "Expected private consumer root") }
            try documentBindingCases(URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true))
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
#endif
