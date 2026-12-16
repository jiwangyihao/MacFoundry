// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation

struct ReadinessTestFailure: Error { let message: String }
func readinessCheck(_ value: @autoclosure () -> Bool, _ message: String) throws {
    if !value() { throw ReadinessTestFailure(message: message) }
}
func testInstance(pid: Int32 = 71001, uid: UInt32 = 501, start: String = "100.000001",
                  bundle: String = "com.apple.Preview", path: String = "/System/Applications/Preview.app",
                  executable: String = "/System/Applications/Preview.app/Contents/MacOS/Preview") -> B2LaunchInstance {
    B2LaunchInstance(pid: pid, uid: uid, kernelStart: start, bundleID: bundle, bundlePath: path, executablePath: executable)
}

// Only the OS property/event source is substituted; the gate and owner are production code.
final class ControlledReadiness {
    var instance = testInstance()
    var finished = false
    var failSample = false
    var readyDuringSubscription = false
    var subscriptions = 0, cancellations = 0, samples = 0
    var event: (() -> Void)?
    var lateEvent: (() -> Void)?
    func sample() throws -> B2LaunchReadinessState {
        samples += 1
        if failSample { throw B2OwnershipError(description: "original kernel sample failure") }
        return B2LaunchReadinessState(instance: instance, finishedLaunching: finished)
    }
    func subscribe(_ event: @escaping () -> Void) -> (() -> Void) {
        subscriptions += 1; self.event = event; lateEvent = event
        if readyDuringSubscription { finished = true; event() }
        return { self.cancellations += 1; self.event = nil }
    }
    func emit() { event?() }
    func emitLate() { lateEvent?() }
}
final class ReadinessHost: B2HostOperations {
    let source: ControlledReadiness
    let token: B2LaunchToken
    let binding = B2RunBinding(uid: 501, bundleID: "com.apple.Preview",
        bundlePath: "/System/Applications/Preview.app",
        executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview", documentPath: "/tmp/synthetic-owned.pdf")
    var gate: B2LaunchReadinessGate?
    var deferOpen = false
    var closed = false
    var docOwned = true
    var openCount = 0, inspections = 0, earlyInspections = 0, terminations = 0
    var openCompletion: ((Result<B2LaunchToken, Error>) -> Void)?
    var exitCompletion: ((B2ExitEvidence) -> Void)?
    var snapshots: [B2LifecycleSnapshot] = []
    init(_ source: ControlledReadiness) {
        self.source = source; token = B2LaunchToken(id: UUID(), pid: source.instance.pid)
    }
    func prepare() throws -> Set<Int32> { [] }
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws {
        openCount += 1; openCompletion = completion
        if !deferOpen { deliverOpen() }
    }
    func deliverOpen() {
        guard !closed, let completion = openCompletion else { return }
        openCompletion = nil
        let gate = B2LaunchReadinessGate(instance: source.instance,
            sample: source.sample, subscribe: source.subscribe) { result in
                switch result {
                case .success: completion(.success(self.token))
                case .failure(let error): completion(.failure(error))
                }
            }
        self.gate = gate; gate.start()
    }
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        inspections += 1
        if !source.finished { earlyInspections += 1; throw B2OwnershipError(description: "AX phase before target readiness") }
        let value = source.instance
        return B2OwnedIdentity(pid: value.pid, uid: value.uid, kernelStart: value.kernelStart,
            bundleID: value.bundleID, bundlePath: value.bundlePath, executablePath: value.executablePath,
            documentPath: docOwned ? binding.documentPath : "/tmp/not-the-owned-document.pdf")
    }
    func cancelLaunchWatch() { closed = true; gate?.cancel() }
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws { exitCompletion = completion }
    func cancelExitWatch() { exitCompletion = nil }
    func requestTermination(_ token: B2LaunchToken) throws -> Bool {
        terminations += 1
        let value = try inspect(token)
        exitCompletion?(B2ExitEvidence(identity: value, sameInstanceExited: true))
        return true
    }
    func owner() -> B2OwnedLaunchLifecycle {
        B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: self),
            write: { self.snapshots.append($0) }, reportError: { _ in })
    }
}

@main
struct LaunchReadinessTests {
    static func main() {
        do {
            var passed = 0
            func run(_ name: String, _ body: () throws -> Void) throws {
                try body(); passed += 1; print("PASS " + name)
            }
            try run("already-ready-normal-owner") {
                let source = ControlledReadiness(); source.finished = true
                let host = ReadinessHost(source), owner = host.owner()
                var baselines = 0
                let code = B2OwnedLifecycleRunner(lifecycle: owner).run { _ in baselines += 1 }
                try readinessCheck(code == 0 && baselines == 1 && host.terminations == 1, "Ready normal owner did not complete once")
                try readinessCheck(host.openCount == 1 && host.earlyInspections == 0 && source.subscriptions == 1 && source.cancellations == 1, "Repeated work or unclosed readiness observation")
                try readinessCheck(owner.snapshot.sameInstanceExitConfirmed && owner.snapshot.ackPersisted, "Owner omitted exit/ACK proof")
            }
            try run("callback-before-ready-remains-pending") {
                let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner()
                owner.start()
                try readinessCheck(!owner.finished && owner.ready == nil && owner.snapshot.errors.isEmpty && host.inspections == 0, "Normal not-ready state became identity failure or AX")
                source.finished = true; source.emit()
                try readinessCheck(owner.ready == host.token && host.inspections == 1, "Ready event did not release the existing owner")
                owner.finish()
                try readinessCheck(owner.exitCode == 0 && host.openCount == 1 && host.terminations == 1 && host.earlyInspections == 0, "Readiness changed open/termination ownership")
            }
            try run("ready-before-open-callback-is-not-lost") {
                let source = ControlledReadiness(); let host = ReadinessHost(source); host.deferOpen = true
                let owner = host.owner(); owner.start()
                source.finished = true; source.emit(); host.deliverOpen()
                try readinessCheck(owner.ready == host.token && source.subscriptions == 1, "Earlier readiness was lost before observer registration")
                owner.finish()
                try readinessCheck(owner.exitCode == 0 && host.openCount == 1 && host.earlyInspections == 0, "Earlier readiness bypassed safe normal completion")
            }
            try run("ready-during-registration-closes-returned-handle") {
                let source = ControlledReadiness(); source.readyDuringSubscription = true
                let host = ReadinessHost(source), owner = host.owner(); owner.start()
                try readinessCheck(owner.ready == host.token && source.cancellations == 1, "Inline ready event leaked the returned observation handle")
                owner.finish()
                try readinessCheck(owner.exitCode == 0 && source.cancellations == 1 && host.terminations == 1, "Registration race repeated completion or cancellation")
            }
            try run("duplicate-events-release-only-once") {
                let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner(); owner.start()
                source.emit(); source.emit()
                try readinessCheck(host.inspections == 0 && owner.snapshot.errors.isEmpty, "False readiness event caused AX or an identity failure")
                source.finished = true; source.emit()
                let reads = host.inspections, samples = source.samples
                source.emitLate(); source.emitLate(); host.gate?.start()
                try readinessCheck(host.inspections == reads && source.samples == samples && source.subscriptions == 1, "Duplicate event restarted readiness/AX")
                owner.finish()
                try readinessCheck(owner.exitCode == 0 && host.terminations == 1, "Duplicate ready event repeated termination")
            }
            try run("sample-failure-preserves-original-without-AX") {
                let source = ControlledReadiness(); source.failSample = true
                let host = ReadinessHost(source), owner = host.owner(); owner.start()
                try readinessCheck(owner.finished && host.inspections == 0 && host.terminations == 0, "Unknown instance reached AX or termination")
                try readinessCheck(owner.snapshot.errors.contains { $0.contains("original kernel sample failure") } && source.cancellations == 1, "Original identity failure or observation cleanup was lost")
            }
            try run("never-ready-uses-owner-real-deadlines") {
                let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner()
                var baselines = 0
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.01, overall: 0.035)).run { _ in baselines += 1 }
                try readinessCheck(code != 0 && owner.snapshot.openTimedOut && owner.snapshot.finalDeadlineExpired, "Never-ready launch escaped the existing stage/overall deadlines")
                try readinessCheck(host.inspections == 0 && host.terminations == 0 && baselines == 0 && host.openCount == 1, "Timeout caused AX, reopen or unknown termination")
                try readinessCheck(owner.snapshot.pendingLaunchAtReturn && source.cancellations == 1 && host.gate?.snapshot.state == "readiness_observation_closed", "Timeout falsely reported no pending launch or left the readiness watch active")
            }
            try run("ready-after-open-timeout-before-overall-cleans-owned-only") {
                let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner()
                let timer = Timer.scheduledTimer(withTimeInterval: 0.02, repeats: false) { _ in source.finished = true; source.emit() }
                defer { timer.invalidate() }
                var baselines = 0
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.03, overall: 0.1)).run { _ in baselines += 1 }
                try readinessCheck(code != 0 && owner.snapshot.openTimedOut && owner.snapshot.sameInstanceExitConfirmed, "Late ready event lost the original timeout or owned cleanup")
                try readinessCheck(baselines == 0 && host.terminations == 1 && host.openCount == 1 && host.earlyInspections == 0, "Late readiness reran baseline/open or bypassed readiness")
            }
            try run("ready-after-final-close-does-nothing") {
                let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner()
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.01, overall: 0.025)).run { _ in throw ReadinessTestFailure(message: "Late baseline") }
                source.finished = true; source.emitLate()
                try readinessCheck(code != 0 && host.inspections == 0 && host.terminations == 0 && source.cancellations == 1, "Closed callback window accepted late readiness")
                try readinessCheck(!owner.snapshot.sameInstanceExitConfirmed && owner.snapshot.callbackHandlingWindowClosed, "Late event forged a clean exit")
            }
            try run("open-callback-after-final-close-does-nothing") {
                let source = ControlledReadiness(); let host = ReadinessHost(source); host.deferOpen = true
                let owner = host.owner()
                let code = B2OwnedLifecycleRunner(lifecycle: owner, timing: B2LifecycleTiming(open: 0.005, termination: 0.01, overall: 0.025)).run { _ in throw ReadinessTestFailure(message: "Late baseline") }
                source.finished = true; host.deliverOpen()
                try readinessCheck(code != 0 && host.inspections == 0 && host.terminations == 0 && source.subscriptions == 0, "Late open result created a readiness/AX session after close")
            }
            try run("ready-but-unowned-document-never-terminates") {
                let source = ControlledReadiness(); source.finished = true
                let host = ReadinessHost(source); host.docOwned = false
                let owner = host.owner(); owner.start()
                try readinessCheck(owner.finished && owner.exitCode != 0 && host.terminations == 0 && owner.snapshot.identity == nil, "Launch readiness was mistaken for document ownership")
            }
            try run("generation-change-before-termination-still-rejected") {
                let source = ControlledReadiness(); source.finished = true
                let host = ReadinessHost(source), owner = host.owner()
                let code = B2OwnedLifecycleRunner(lifecycle: owner).run { _ in source.instance = testInstance(start: "101.000002") }
                try readinessCheck(code != 0 && host.terminations == 0 && !owner.snapshot.sameInstanceExitConfirmed, "Changed generation was terminated using an old proof")
            }
            let changes: [(String, B2LaunchInstance)] = [
                ("pid", testInstance(pid: 71002)), ("uid", testInstance(uid: 502)),
                ("reused-pid-new-start", testInstance(start: "101.000002")),
                ("bundle", testInstance(bundle: "com.apple.TextEdit")),
                ("bundle-path", testInstance(path: "/tmp/other.app")),
                ("executable", testInstance(executable: "/tmp/other-executable"))]
            for (name, instance) in changes {
                try run("readiness-instance-change-" + name) {
                    let source = ControlledReadiness(); let host = ReadinessHost(source), owner = host.owner(); owner.start()
                    source.instance = instance; source.finished = true; source.emit()
                    try readinessCheck(owner.finished && host.inspections == 0 && host.terminations == 0, "Changed launch instance reached AX or termination")
                    try readinessCheck(owner.snapshot.errors.contains { $0.contains("instance changed") } && host.gate?.snapshot.lastObservedInstance == instance, "Changed generation was hidden or original error lost")
                }
            }
            try run("cancel-before-start-never-subscribes") {
                let source = ControlledReadiness(); var completions = 0
                let gate = B2LaunchReadinessGate(instance: source.instance, sample: source.sample,
                    subscribe: source.subscribe) { _ in completions += 1 }
                gate.cancel(); gate.start(); source.finished = true; source.emitLate()
                try readinessCheck(completions == 0 && source.subscriptions == 0 && source.samples == 0, "Closed gate registered or delivered later work")
            }
            print("LAUNCH_READINESS_NATIVE_CASES=\(passed)")
        } catch { fputs("\(error)\n", stderr); exit(1) }
    }
}
