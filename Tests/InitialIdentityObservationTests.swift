// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import ApplicationServices

struct IdentityRecorderTestFailure: Error { let message: String }
func identityCheck(_ value: @autoclosure () throws -> Bool, _ message: String) throws {
    let accepted = try value()
    if !accepted { throw IdentityRecorderTestFailure(message: message) }
}
func identityObject(_ value: Any?, _ label: String) throws -> [String: Any] {
    guard let object = value as? [String: Any] else { throw IdentityRecorderTestFailure(message: label) }
    return object
}
func identityFacts(_ report: [String: Any], _ section: String) throws -> [String: Any] {
    try identityObject(identityObject(report[section], section)["facts"], section + ".facts")
}
struct IdentityRecorderFixture {
    let binding = B2RunBinding(uid: 501, bundleID: "com.apple.Preview",
        bundlePath: "/System/Applications/Preview.app",
        executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview",
        documentPath: "/tmp/synthetic-expected.pdf")
    var callback: [String: Any] = ["pid": 771, "token": "synthetic-launch", "appKitLaunchDate": 10.25]
    var kernel: [String: Any] = ["status": "OBSERVED", "facts": ["pid": 771, "uid": 501,
        "kernelStart": "10.000001", "canonicalExecutable": "/System/Applications/Preview.app/Contents/MacOS/Preview"], "errors": [String]()]
    var document: [String: Any] = ["status": "OBSERVED", "facts": ["documentPath": "/tmp/synthetic-observed.pdf", "exactMatchCount": 1], "errors": [String]()]
    var bindingErrors: [String] = []
    func write(_ destination: URL) throws {
        try B2IdentityObservationRecorder.write(binding: binding, launchCallback: callback,
            kernel: kernel, document: document, bindingErrors: bindingErrors, to: destination)
    }
    func report(_ destination: URL) throws -> [String: Any] {
        try write(destination)
        return try identityObject(JSONSerialization.jsonObject(with: Data(contentsOf: destination)), "report")
    }
}

func identityRecorderCases(_ root: URL) throws {
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
        attributes: [.posixPermissions: 0o700])
    var passed = 0
    func run(_ name: String, _ body: (URL) throws -> Void) throws {
        try body(root.appendingPathComponent(name + ".json"))
        passed += 1
        print("PASS " + name)
    }
    try run("kernel-unobserved") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.kernel = ["status": "UNOBSERVED", "facts": [String: Any](), "errors": ["proc_pidinfo: denied"]]
        let report = try fixture.report(destination)
        let kernel = try identityObject(report["kernelObservation"], "kernel")
        let document = try identityFacts(report, "ownedDocumentObservation")
        try identityCheck(kernel["status"] as? String == "UNOBSERVED", "Lost kernel status")
        try identityCheck(try identityFacts(report, "kernelObservation").isEmpty, "Kernel facts filled from binding or callback")
        try identityCheck(kernel["errors"] as? [String] == ["proc_pidinfo: denied"], "Lost original kernel error")
        try identityCheck(document["documentPath"] as? String == "/tmp/synthetic-observed.pdf", "Lost separately observed document")
        try identityCheck(document["exactMatchCount"] as? Int == 1, "Lost exact-match count")
    }
    try run("document-unobserved") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.document = ["status": "UNOBSERVED", "facts": ["exactMatchCount": 0], "errors": ["AXDocument: error -25204"]]
        let report = try fixture.report(destination)
        let kernel = try identityFacts(report, "kernelObservation")
        let document = try identityObject(report["ownedDocumentObservation"], "document")
        let facts = try identityFacts(report, "ownedDocumentObservation")
        try identityCheck(kernel["kernelStart"] as? String == "10.000001", "Lost observed kernel start")
        try identityCheck(document["status"] as? String == "UNOBSERVED", "Lost document status")
        try identityCheck(facts["documentPath"] == nil && facts["exactMatchCount"] as? Int == 0, "Filled expected document or changed match count")
        try identityCheck(document["errors"] as? [String] == ["AXDocument: error -25204"], "Lost AX error code")
    }
    try run("both-unobserved") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.kernel = ["status": "UNOBSERVED", "facts": [String: Any](), "errors": ["kernel:unavailable"]]
        fixture.document = ["status": "UNOBSERVED", "facts": [String: Any](), "errors": ["AXWindows:unavailable"]]
        let report = try fixture.report(destination)
        for key in ["kernelObservation", "ownedDocumentObservation"] {
            let section = try identityObject(report[key], key)
            try identityCheck(section["status"] as? String == "UNOBSERVED", "Promoted unobserved branch")
            try identityCheck(try identityFacts(report, key).isEmpty, "Created observed facts")
        }
        let kernel = try identityObject(report["kernelObservation"], "kernel")
        let document = try identityObject(report["ownedDocumentObservation"], "document")
        try identityCheck(kernel["errors"] as? [String] == ["kernel:unavailable"], "Lost kernel error")
        try identityCheck(document["errors"] as? [String] == ["AXWindows:unavailable"], "Lost document error")
    }
    try run("partial-kernel-not-run-document") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.kernel = ["status": "UNOBSERVED", "facts": ["pid": 771, "uid": 501, "kernelStart": "10.000001"], "errors": ["proc_pidpath: unavailable"]]
        fixture.document = ["status": "NOT_RUN", "facts": [String: Any](), "errors": ["AXDocument:NOT_RUN kernel binding unconfirmed"]]
        let report = try fixture.report(destination)
        let facts = try identityFacts(report, "kernelObservation")
        let document = try identityObject(report["ownedDocumentObservation"], "document")
        let kernel = try identityObject(report["kernelObservation"], "kernel")
        try identityCheck(facts["pid"] as? Int == 771 && facts["uid"] as? Int == 501, "Lost partial PID/UID")
        try identityCheck(facts["kernelStart"] as? String == "10.000001" && facts["canonicalExecutable"] == nil, "Filled missing executable or lost start")
        try identityCheck(document["status"] as? String == "NOT_RUN", "Lost not-run distinction")
        try identityCheck(kernel["errors"] as? [String] == ["proc_pidpath: unavailable"], "Lost partial kernel failure")
        try identityCheck(document["errors"] as? [String] == ["AXDocument:NOT_RUN kernel binding unconfirmed"], "Lost document skip reason")
    }
    try run("expected-callback-os-separate") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.kernel["facts"] = ["pid": 772, "uid": 502, "kernelStart": "20.000001", "canonicalExecutable": "/tmp/synthetic-observed-executable"]
        fixture.bindingErrors = ["pid_mismatch", "uid_mismatch"]
        let report = try fixture.report(destination)
        let expected = try identityObject(report["expectedBinding"], "expected")
        let callback = try identityObject(report["launchCallback"], "callback")
        let actual = try identityFacts(report, "kernelObservation")
        let document = try identityFacts(report, "ownedDocumentObservation")
        try identityCheck(expected["uid"] as? Int == 501 && callback["pid"] as? Int == 771, "Changed expected/callback layer")
        try identityCheck(actual["pid"] as? Int == 772 && actual["uid"] as? Int == 502, "Replaced actual PID/UID with expected values")
        try identityCheck(actual["kernelStart"] as? String == "20.000001", "Replaced actual start with callback date")
        try identityCheck(actual["canonicalExecutable"] as? String == "/tmp/synthetic-observed-executable", "Replaced actual executable with binding")
        try identityCheck(expected["documentPath"] as? String == "/tmp/synthetic-expected.pdf" && document["documentPath"] as? String == "/tmp/synthetic-observed.pdf", "Replaced observed document with expectation")
        try identityCheck(report["bindingErrors"] as? [String] == fixture.bindingErrors, "Lost binding failures")
    }
    try run("missing-and-null-stay-unobserved") { destination in
        var fixture = IdentityRecorderFixture()
        fixture.kernel = ["status": "UNOBSERVED", "facts": ["kernelStart": NSNull()], "errors": ["kernel:missing"]]
        fixture.document = ["status": "NOT_RUN", "facts": [String: Any](), "errors": ["document:not-run"]]
        let report = try fixture.report(destination)
        let facts = try identityFacts(report, "kernelObservation")
        let document = try identityFacts(report, "ownedDocumentObservation")
        let callback = try identityObject(report["launchCallback"], "callback")
        try identityCheck(facts["pid"] == nil && facts["uid"] == nil && facts["canonicalExecutable"] == nil, "Filled missing OS fields")
        try identityCheck(facts["kernelStart"] is NSNull && document["documentPath"] == nil, "Filled null start or missing document")
        try identityCheck(callback["pid"] as? Int == 771 && callback["appKitLaunchDate"] as? Double == 10.25, "Lost callback provenance")
    }
    try run("non-directory-parent-failure-keeps-existing-bytes") { destination in
        var fixture = IdentityRecorderFixture()
        try fixture.write(destination)
        let original = try Data(contentsOf: destination)
        let blocked = destination.appendingPathComponent("child.json")
        fixture.kernel["errors"] = ["kernel:original failure"]
        var failure: Error?
        do { try fixture.write(blocked) } catch { failure = error }
        try identityCheck(failure.map { String(describing: $0).contains("identity_diagnostic_io:") } == true, "Filesystem I/O failure did not propagate")
        try identityCheck(failure.map { String(describing: $0).contains("kernel:original failure") } == true, "Lost original error on persistence failure")
        try identityCheck(!FileManager.default.fileExists(atPath: blocked.path), "Failed write created a report")
        try identityCheck(try Data(contentsOf: destination) == original, "I/O failure changed existing parent file bytes")
    }
    for trusted in [false, true] {
        try run("cannot-complete-trusted-\(trusted)") { destination in
            var ticks = [100.25, 100.75].makeIterator()
            var copies = 0
            let read = B2AXWindowsRead.capture(context: {
                ["readerPID": 9001, "readerUID": 501, "readerAXTrusted": trusted,
                 "targetFinishedLaunching": false, "messagingTimeoutSetErrorCode": 0,
                 "requestedMessagingTimeoutSeconds": 1]
            }, uptime: { ticks.next()! }, copy: { copies += 1; return (.cannotComplete, nil) })
            var fixture = IdentityRecorderFixture()
            fixture.callback["callbackReceivedUptime"] = 99.75
            fixture.callback["callbackDeliveredUptime"] = 100.0
            fixture.document = read.unobservedRecord
            let report = try fixture.report(destination)
            let document = try identityObject(report["ownedDocumentObservation"], "document")
            let context = try identityObject(document["readContext"], "readContext")
            let callback = try identityObject(report["launchCallback"], "callback")
            try identityCheck(copies == 1 && read.windows == nil, "AX failure caused a retry or fabricated window array")
            try identityCheck(context["errorCode"] as? Int == -25204 && context["readerAXTrusted"] as? Bool == trusted, "Inferred trust from CannotComplete instead of retaining the snapshot")
            try identityCheck(context["readerPID"] as? Int == 9001 && context["targetFinishedLaunching"] as? Bool == false, "Lost reader role or actual launch state")
            try identityCheck(context["readStartedUptime"] as? Double == 100.25 && context["readFinishedUptime"] as? Double == 100.75, "Lost error-path call timing")
            try identityCheck(context["messagingTimeoutSetErrorCode"] as? Int == 0 && context["requestedMessagingTimeoutSeconds"] as? Int == 1, "Lost timeout request versus API-result distinction")
            try identityCheck(callback["callbackReceivedUptime"] as? Double == 99.75 && callback["callbackDeliveredUptime"] as? Double == 100.0, "Lost separate callback timing")
            try identityCheck(try identityFacts(report, "ownedDocumentObservation").isEmpty, "Filled document facts after CannotComplete")
            try identityCheck(document["errors"] as? [String] == ["AXWindows: error -25204 or unavailable array"], "Lost original AX error")
        }
    }
    try run("api-disabled-is-a-distinct-code") { destination in
        let read = B2AXWindowsRead.capture(context: { ["readerAXTrusted": true] },
            uptime: { 10 }, copy: { (.apiDisabled, nil) })
        var fixture = IdentityRecorderFixture(); fixture.document = read.unobservedRecord
        let report = try fixture.report(destination)
        let document = try identityObject(report["ownedDocumentObservation"], "document")
        let context = try identityObject(document["readContext"], "readContext")
        try identityCheck(context["errorCode"] as? Int == -25211 && context["readerAXTrusted"] as? Bool == true, "Conflated API-disabled with CannotComplete or overwrote trust")
        try identityCheck(document["status"] as? String == "UNOBSERVED", "Promoted a failed AX query")
    }
    try run("successful-code-with-unobserved-array") { destination in
        let read = B2AXWindowsRead.capture(context: { [String: Any]() },
            uptime: { 10 }, copy: { (.success, nil) })
        var fixture = IdentityRecorderFixture(); fixture.document = read.unobservedRecord
        let report = try fixture.report(destination)
        let document = try identityObject(report["ownedDocumentObservation"], "document")
        let context = try identityObject(document["readContext"], "readContext")
        try identityCheck(read.windows == nil && context["valueState"] as? String == "UNOBSERVED", "Turned unavailable data into an empty window list")
        try identityCheck(context["errorCode"] as? Int == 0 && context["readerAXTrusted"] == nil, "Invented an error or missing trust snapshot")
        try identityCheck(try identityFacts(report, "ownedDocumentObservation").isEmpty, "Invented zero matches from an unobserved array")
    }
    try run("observed-empty-array-is-not-unobserved") { _ in
        let read = B2AXWindowsRead.capture(context: { [String: Any]() },
            uptime: { 10 }, copy: { (.success, [] as NSArray) })
        try identityCheck(read.windows?.isEmpty == true && read.context["valueState"] as? String == "WINDOW_ARRAY", "Lost the distinction between observed empty and unavailable data")
    }
    print("INITIAL_IDENTITY_NATIVE_CASES=\(passed)")
}

@main
struct InitialIdentityObservationTests {
    static func main() {
        do {
            guard CommandLine.arguments.count == 3 else { throw IdentityRecorderTestFailure(message: "Expected isolated mode and output path") }
            let destination = URL(fileURLWithPath: CommandLine.arguments[2])
            switch CommandLine.arguments[1] {
            case "--cases": try identityRecorderCases(destination)
            case "--io-failure":
                var fixture = IdentityRecorderFixture()
                fixture.bindingErrors = ["binding:original failure"]
                fixture.kernel = ["status": "UNOBSERVED", "facts": ["pid": 771], "errors": ["proc_pidinfo:original failure"]]
                fixture.document = ["status": "NOT_RUN", "facts": [String: Any](), "errors": ["AXDocument:original not-run reason"]]
                try fixture.write(destination)
            default: throw IdentityRecorderTestFailure(message: "Unsupported isolated mode")
            }
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
