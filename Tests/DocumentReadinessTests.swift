// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import ApplicationServices

struct DocumentReadyTestFailure: Error { let message: String }
func readyCheck(_ condition: @autoclosure () -> Bool, _ message: String) throws {
    if !condition() { throw DocumentReadyTestFailure(message: message) }
}
func readyInstance(pid: Int32 = 73001, uid: UInt32 = 501, start: String = "300.000001",
                   bundle: String = "com.apple.Preview", path: String = "/System/Applications/Preview.app",
                   executable: String = "/System/Applications/Preview.app/Contents/MacOS/Preview") -> B2LaunchInstance {
    B2LaunchInstance(pid: pid, uid: uid, kernelStart: start, bundleID: bundle, bundlePath: path, executablePath: executable)
}
final class ControlledDocumentEvents {
    var instance = readyInstance()
    var launched = true
    var trusted = true
    var documents: [Any?] = []
    var sampleOverride: [String: Any]?
    var registrationError: Error?
    var sampleError: Error?
    var publishError: Error?
    var inlineEvents = 0
    var changeDuringRegistration = false
    var changeDuringSample = false
    var changeAfterPublish = false
    var automaticQueue = false
    var verifies = 0, subscriptions = 0, stops = 0, samples = 0
    var active = false
    var event: ((Result<Void, Error>) -> Void)?
    var lateEvent: ((Result<Void, Error>) -> Void)?
    var launchEvent: (() -> Void)?
    var queue: [() -> Void] = []
    var published: [[String: Any]] = []
    let document = URL(fileURLWithPath: "/tmp/synthetic-owned-event.pdf")
    func verify() throws -> B2LaunchInstance {
        verifies += 1
        guard trusted else { throw B2AXDocumentError(operation: "AXIsProcessTrusted", code: AXError.apiDisabled.rawValue) }
        return instance
    }
    func subscribe(_ event: @escaping (Result<Void, Error>) -> Void) throws -> (() -> Void) {
        subscriptions += 1; active = true; self.event = event; lateEvent = event
        if changeDuringRegistration { instance = readyInstance(start: "301.000002") }
        for _ in 0..<inlineEvents { event(.success(())) }
        if let registrationError { close(); throw registrationError }
        return { self.close() }
    }
    func close() { guard active else { return }; active = false; stops += 1; event = nil }
    func emit() { event?(.success(())) }
    func emitLate() { lateEvent?(.success(())) }
    func enqueue(_ action: @escaping () -> Void) {
        if automaticQueue { DispatchQueue.main.async(execute: action) }
        else { queue.append(action) }
    }
    func turn() { let actions = queue; queue = []; for action in actions { action() } }
    func sample() throws -> [String: Any] {
        samples += 1
        if let sampleError { throw sampleError }
        var counts = B2DocumentMatchCounts(totalWindowCount: documents.count)
        var matching: [URL] = []
        for value in documents {
            if let actual = counts.observe(compareOwnedDocument(value, document: document)) { matching.append(actual) }
        }
        var facts = counts.facts(document: document)
        if matching.count == 1 { facts["documentPath"] = matching[0].path }
        let observed: [String: Any] = ["status": matching.count == 1 ? "OBSERVED" : "UNOBSERVED", "facts": facts,
            "readContext": ["errorCode": 0, "readerAXTrusted": trusted, "documentAttributeErrorCodes": [Int]()],
            "errors": matching.count == 1 ? [String]() : ["owned document pending"]]
        if changeDuringSample { instance = readyInstance(start: "301.000002") }
        return sampleOverride ?? observed
    }
    func publish(_ record: [String: Any], _ instance: B2LaunchInstance) throws {
        if let publishError { throw publishError }
        published.append(record)
        if changeAfterPublish { documents = ["/tmp/different-after-sample.pdf"] }
    }
}
final class DocumentEventHost: B2HostOperations {
    let source: ControlledDocumentEvents
    let token = B2LaunchToken(id: UUID(), pid: 73001)
    let binding = B2RunBinding(uid: 501, bundleID: "com.apple.Preview", bundlePath: "/System/Applications/Preview.app",
        executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview", documentPath: "/tmp/synthetic-owned-event.pdf")
    var launchGate: B2LaunchReadinessGate?
    var documentGate: B2DocumentReadinessGate?
    var closed = false
    var openCount = 0, confirms = 0, earlyReads = 0, terminations = 0
    var exitCallback: ((B2ExitEvidence) -> Void)?
    var snapshots: [B2LifecycleSnapshot] = []
    init(_ source: ControlledDocumentEvents) { self.source = source }
    func prepare() throws -> Set<Int32> { [] }
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws {
        openCount += 1
        let initial = source.instance
        let gate = B2LaunchReadinessGate(instance: initial, sample: {
            B2LaunchReadinessState(instance: self.source.instance, finishedLaunching: self.source.launched)
        }, subscribe: { event in self.source.launchEvent = event; return { self.source.launchEvent = nil } }) { result in
            switch result {
            case .failure(let error): completion(.failure(error))
            case .success:
                guard !self.closed else { return }
                let documents = B2DocumentReadinessGate(instance: initial, document: self.source.document,
                    verify: self.source.verify, subscribe: self.source.subscribe, sample: self.source.sample,
                    publish: self.source.publish, enqueue: self.source.enqueue) { result in
                        switch result {
                        case .success: completion(.success(self.token))
                        case .failure(let error): completion(.failure(error))
                        }
                    }
                self.documentGate = documents; documents.start()
            }
        }
        launchGate = gate; gate.start()
    }
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        confirms += 1
        if !source.launched { earlyReads += 1; throw B2OwnershipError(description: "AX before launch readiness") }
        let current = try source.verify()
        let observed = try source.sample()
        let facts = observed["facts"] as? [String: Any] ?? [:]
        guard current == readyInstance(), observed["status"] as? String == "OBSERVED",
              facts["exactMatchCount"] as? Int == 1, let path = facts["documentPath"] as? String,
              path == binding.documentPath else { throw B2OwnershipError(description: "Fresh Core document ownership is unconfirmed") }
        return B2OwnedIdentity(pid: current.pid, uid: current.uid, kernelStart: current.kernelStart,
            bundleID: current.bundleID, bundlePath: current.bundlePath, executablePath: current.executablePath, documentPath: path)
    }
    func cancelLaunchWatch() { closed = true; documentGate?.cancel(); source.close(); launchGate?.cancel() }
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws { exitCallback = completion }
    func cancelExitWatch() { exitCallback = nil }
    func requestTermination(_ token: B2LaunchToken) throws -> Bool {
        let value = try inspect(token); terminations += 1
        exitCallback?(B2ExitEvidence(identity: value, sameInstanceExited: true)); return true
    }
    func owner() -> B2OwnedLaunchLifecycle {
        B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: self),
            write: { self.snapshots.append($0) }, reportError: { _ in })
    }
}

@main
struct DocumentReadinessTests {
    static func main() {
        do {
            var passed = 0
            func run(_ name: String, _ body: () throws -> Void) throws { try body(); passed += 1; print("PASS " + name) }
            try run("document-before-subscription") {
                let source = ControlledDocumentEvents(); source.documents = [source.document]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start()
                try readyCheck(source.samples == 0 && source.subscriptions == 1 && owner.ready == nil, "Sample ran before subscriptions or synchronously inside open")
                source.turn()
                try readyCheck(owner.ready == host.token && source.stops == 1 && host.confirms == 1, "Existing own document did not reach fresh Core confirmation")
                owner.finish()
                try readyCheck(owner.exitCode == 0 && host.openCount == 1 && host.terminations == 1, "Normal completion repeated open/termination")
            }
            try run("document-after-initial-empty-array") {
                let source = ControlledDocumentEvents(); let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(!owner.finished && owner.ready == nil && owner.snapshot.errors.isEmpty && host.confirms == 0 && source.samples == 1, "Normal missing document became identity failure or Core-owned")
                source.documents = [source.document]; source.emit(); source.turn()
                try readyCheck(owner.ready == host.token && host.openCount == 1, "Document event did not release the original open")
                owner.finish(); try readyCheck(owner.exitCode == 0 && host.terminations == 1, "Late document skipped ownership cleanup")
            }
            try run("window-before-readable-document-attribute") {
                let source = ControlledDocumentEvents(); source.documents = [nil]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.ready == nil && host.confirms == 0 && source.published.count == 1, "Unread attribute became owned")
                source.emit(); source.turn()
                try readyCheck(owner.ready == nil && host.terminations == 0, "Window event without a document granted ownership")
                source.documents = [source.document.absoluteString]; source.emit(); source.turn(); owner.finish()
                try readyCheck(owner.exitCode == 0 && host.earlyReads == 0, "Later attribute event was lost")
            }
            try run("event-before-initial-sample-coalesces") {
                let source = ControlledDocumentEvents(); let host = DocumentEventHost(source), owner = host.owner(); owner.start()
                source.documents = [source.document]; source.emit(); source.emit()
                try readyCheck(source.queue.count == 1 && source.samples == 0, "Pre-sample events duplicated AX")
                source.turn(); owner.finish()
                try readyCheck(owner.exitCode == 0 && source.stops == 1 && host.terminations == 1, "Earlier document event was lost or repeated")
            }
            try run("inline-registration-events-subscribe-before-sample") {
                let source = ControlledDocumentEvents(); source.inlineEvents = 3; source.documents = [source.document]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start()
                try readyCheck(source.queue.count == 1 && source.samples == 0, "Inline registration event ran AX or duplicated sampling")
                source.turn(); let samples = source.samples, verifies = source.verifies
                source.emitLate(); source.emitLate(); source.turn()
                try readyCheck(source.samples == samples && source.verifies == verifies && source.stops == 1, "Closed gate accepted duplicate events")
                owner.finish(); try readyCheck(owner.exitCode == 0 && host.terminations == 1, "Inline event repeated Core completion")
            }
            try run("pending-event-bursts-sample-once-per-turn") {
                let source = ControlledDocumentEvents(); source.documents = ["/tmp/other.pdf"]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                for _ in 0..<5 { source.emit() }
                try readyCheck(source.queue.count == 1, "Duplicate event burst scheduled repeated AX")
                source.turn(); try readyCheck(source.samples == 2 && host.confirms == 0, "Event burst retried or adopted another document")
                source.documents = [source.document]; source.emit(); source.emit(); source.turn(); owner.finish()
                try readyCheck(owner.exitCode == 0 && host.openCount == 1 && host.terminations == 1, "Event burst duplicated launch/termination")
            }
            let pending: [(String, [Any?])] = [("no-windows", []), ("unread-document", [nil]),
                ("other-document", ["/tmp/other.pdf"]), ("nonunique-document", ["/tmp/synthetic-owned-event.pdf", "/tmp/synthetic-owned-event.pdf"])]
            for (name, values) in pending {
                try run("pending-deadline-" + name) {
                    let source = ControlledDocumentEvents(); source.automaticQueue = true; source.documents = values
                    let host = DocumentEventHost(source), owner = host.owner(); var baselines = 0
                    let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.01, overall: 0.035)).run { _ in baselines += 1 }
                    try readyCheck(code != 0 && owner.snapshot.openTimedOut && owner.snapshot.finalDeadlineExpired, "Pending document escaped existing deadlines")
                    try readyCheck(source.samples == 1 && host.confirms == 0 && host.terminations == 0 && baselines == 0, "Pending state polled, became owned or terminated")
                    try readyCheck(source.stops == 1 && owner.snapshot.pendingLaunchAtReturn && !owner.snapshot.sameInstanceExitConfirmed, "Deadline leaked observer or forged cleanup")
                }
            }
            for inline in [false, true] {
                try run("registration-error-\(inline)") {
                    let source = ControlledDocumentEvents(); source.inlineEvents = inline ? 2 : 0
                    source.registrationError = B2AXDocumentError(operation: "AXObserverAddNotification", code: AXError.notificationUnsupported.rawValue)
                    let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                    try readyCheck(owner.finished && source.samples == 0 && host.confirms == 0 && host.terminations == 0, "Registration failure reached AX or ownership")
                    try readyCheck(source.stops == 1 && owner.snapshot.errors.contains { $0.contains("-25207") }, "Registration error/cleanup was suppressed")
                }
            }
            try run("permission-before-observer") {
                let source = ControlledDocumentEvents(); source.trusted = false
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.finished && source.subscriptions == 0 && source.samples == 0 && host.terminations == 0, "Permission failure registered or read AX")
                try readyCheck(owner.snapshot.errors.contains { $0.contains("-25211") }, "Actual permission code was lost")
            }
            let denied: [(String, [String: Any])] = [("reader", ["readerAXTrusted": false]),
                ("windows", ["readerAXTrusted": true, "errorCode": -25211]),
                ("attribute", ["readerAXTrusted": true, "errorCode": 0, "documentAttributeErrorCodes": [-25211]])]
            for (name, context) in denied {
                try run("permission-during-sample-" + name) {
                    let source = ControlledDocumentEvents(); source.sampleOverride = ["status": "UNOBSERVED", "facts": [:], "readContext": context]
                    let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                    try readyCheck(owner.finished && source.samples == 1 && source.published.isEmpty && host.confirms == 0 && host.terminations == 0, "Permission error was retained as normal pending/success")
                    try readyCheck(owner.snapshot.errors.contains { $0.contains("-25211") }, "Permission error did not reach owner")
                }
            }
            try run("cannot-complete-waits-for-an-event-not-a-retry") {
                let source = ControlledDocumentEvents()
                source.sampleOverride = ["status": "UNOBSERVED", "facts": [:], "readContext": ["errorCode": -25204, "readerAXTrusted": true], "errors": ["AXWindows: -25204"]]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn(); source.turn()
                try readyCheck(!owner.finished && source.samples == 1 && source.published.count == 1 && host.confirms == 0, "Transient pending silently retried or failed as identity")
                source.sampleOverride = nil; source.documents = [source.document]; source.emit(); source.turn(); owner.finish()
                try readyCheck(owner.exitCode == 0 && host.terminations == 1, "Later event could not complete the original open")
            }
            let changed: [(String, B2LaunchInstance)] = [("pid", readyInstance(pid: 73002)), ("uid", readyInstance(uid: 502)),
                ("start", readyInstance(start: "301.000002")), ("bundle", readyInstance(bundle: "other")),
                ("bundle-path", readyInstance(path: "/tmp/other.app")), ("exe", readyInstance(executable: "/tmp/other"))]
            for (name, value) in changed {
                try run("event-generation-change-" + name) {
                    let source = ControlledDocumentEvents(); let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                    source.instance = value; source.documents = [source.document]; source.emit(); source.turn()
                    try readyCheck(owner.finished && source.samples == 1 && host.confirms == 0 && host.terminations == 0, "Changed instance caused another AX read or ownership")
                    try readyCheck(source.stops == 1 && owner.snapshot.errors.contains { $0.contains("instance changed") }, "Changed identity or cancellation was lost")
                }
            }
            try run("generation-change-between-event-and-queued-read") {
                let source = ControlledDocumentEvents(); let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                source.documents = [source.document]; source.emit(); source.instance = readyInstance(start: "301.000002"); source.turn()
                try readyCheck(owner.finished && source.samples == 1 && host.confirms == 0 && host.terminations == 0, "Queued sample used a stale event identity")
            }
            try run("generation-change-during-sample-discards") {
                let source = ControlledDocumentEvents(); source.documents = [source.document]; source.changeDuringSample = true
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.finished && source.samples == 1 && source.published.isEmpty && host.confirms == 0, "Changed-generation sample was published or adopted")
            }
            try run("fresh-Core-confirmation-after-gate-is-still-required") {
                let source = ControlledDocumentEvents(); source.documents = [source.document]; source.changeAfterPublish = true
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.finished && host.confirms == 1 && host.terminations == 0 && owner.snapshot.identity == nil, "Readiness result bypassed the original Core ownership check")
            }
            try run("late-document-before-overall-only-cleans-confirmed-owner") {
                let source = ControlledDocumentEvents(); source.automaticQueue = true
                let host = DocumentEventHost(source), owner = host.owner(); var baselines = 0
                let timer = Timer.scheduledTimer(withTimeInterval: 0.02, repeats: false) { _ in source.documents = [source.document]; source.emit() }
                defer { timer.invalidate() }
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.03, overall: 0.1)).run { _ in baselines += 1 }
                try readyCheck(code != 0 && owner.snapshot.openTimedOut && owner.snapshot.sameInstanceExitConfirmed && baselines == 0, "Late document lost timeout or reran baseline")
                try readyCheck(host.openCount == 1 && host.terminations == 1 && source.stops == 1, "Late owned cleanup repeated launch/termination")
            }
            try run("late-document-after-close-does-not-read") {
                let source = ControlledDocumentEvents(); source.automaticQueue = true
                let host = DocumentEventHost(source), owner = host.owner()
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.01, overall: 0.025)).run { _ in throw DocumentReadyTestFailure(message: "Unexpected baseline") }
                let samples = source.samples, verifies = source.verifies
                source.documents = [source.document]; source.emitLate(); source.turn()
                try readyCheck(code != 0 && source.samples == samples && source.verifies == verifies && host.terminations == 0 && source.stops == 1, "Closed observer accepted late work")
            }
            try run("launch-readiness-still-precedes-document-subscription") {
                let source = ControlledDocumentEvents(); source.launched = false; source.documents = [source.document]
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(source.subscriptions == 0 && source.samples == 0 && host.confirms == 0, "Document AX ran before actual launch readiness")
                source.launched = true; source.launchEvent?(); source.turn(); owner.finish()
                try readyCheck(owner.exitCode == 0 && host.earlyReads == 0 && host.terminations == 1, "Earlier document arrival was lost after launch")
            }
            try run("publish-error-is-not-hidden") {
                let source = ControlledDocumentEvents(); source.documents = [source.document]
                source.publishError = B2OwnershipError(description: "original diagnostic IO failure")
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.finished && host.confirms == 0 && host.terminations == 0 && source.stops == 1, "Publish failure allowed Core ownership")
                try readyCheck(owner.snapshot.errors.contains { $0.contains("original diagnostic IO failure") }, "Original IO failure was suppressed")
            }
            let falseReady: [[String: Any]] = [
                ["status": "OBSERVED", "facts": ["exactMatchCount": 2, "documentPath": "/tmp/synthetic-owned-event.pdf"]],
                ["status": "OBSERVED", "facts": ["exactMatchCount": 1, "documentPath": "/tmp/other.pdf"]],
                ["status": "UNOBSERVED", "facts": ["exactMatchCount": 1, "documentPath": "/tmp/synthetic-owned-event.pdf"]]]
            for (index, record) in falseReady.enumerated() {
                try run("non-owned-record-cannot-release-Core-\(index)") {
                    let source = ControlledDocumentEvents(); source.sampleOverride = record
                    let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                    try readyCheck(!owner.finished && owner.ready == nil && host.confirms == 0 && host.terminations == 0, "Nonunique/unobserved/other document was promoted to OWNED")
                    owner.finalDeadlineReached()
                    try readyCheck(source.stops == 1, "Pending invalid record leaked its observer")
                }
            }
            try run("generation-change-inside-registration-closes-returned-handle") {
                let source = ControlledDocumentEvents(); source.inlineEvents = 1; source.changeDuringRegistration = true
                let host = DocumentEventHost(source), owner = host.owner(); owner.start(); source.turn()
                try readyCheck(owner.finished && source.stops == 1 && source.samples == 0 && host.confirms == 0, "Inline changed instance leaked its registration or reached AX")
            }
            print("DOCUMENT_READINESS_NATIVE_CASES=\(passed)")
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
