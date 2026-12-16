// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation

struct TestFailure: Error { let message: String }
func check(_ value: @autoclosure () -> Bool, _ message: String) throws {
    if !value() { throw TestFailure(message: message) }
}
final class FakeHostOperations: B2HostOperations {
    let token = B2LaunchToken(id: UUID(), pid: 70001)
    var current = B2OwnedIdentity(pid: 70001, uid: 501, kernelStart: "100.000001",
        bundleID: "com.apple.Preview", bundlePath: "/System/Applications/Preview.app",
        executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview", documentPath: "/tmp/owned.pdf")
    var existing: Set<Int32> = []
    var failPrepare = false, failInspect = false, failOpen = false
    var inspectCount = 0, openCount = 0, terminationCount = 0
    var accepted = true, exitInline = false
    var completionDelay: TimeInterval?
    var completionTimer: Timer?
    var openCallback: ((Result<B2LaunchToken, Error>) -> Void)?
    var exitCallback: ((B2ExitEvidence) -> Void)?
    var inspected: [B2OwnedIdentity] = []
    func prepare() throws -> Set<Int32> {
        if failPrepare { throw TestFailure(message: "prepare") }
        return existing
    }
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws {
        openCount += 1
        if failOpen { throw TestFailure(message: "open") }
        openCallback = completion
        if let completionDelay {
            completionTimer = Timer.scheduledTimer(withTimeInterval: completionDelay, repeats: false) { _ in self.deliverOpen() }
        }
    }
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        inspectCount += 1
        if failInspect { throw TestFailure(message: "identity unavailable") }
        inspected.append(current); return current
    }
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws { exitCallback = completion }
    func cancelExitWatch() { exitCallback = nil }
    func cancelLaunchWatch() { /* This OS fixture has no readiness subscription. */ }
    func requestTermination(_ token: B2LaunchToken) throws -> Bool {
        terminationCount += 1
        if exitInline { exitCallback?(B2ExitEvidence(identity: current, sameInstanceExited: true)) }
        return accepted
    }
    func deliverOpen() { let callback = openCallback; openCallback = nil; callback?(.success(token)) }
    func deliverExit(identity: B2OwnedIdentity? = nil) {
        exitCallback?(B2ExitEvidence(identity: identity ?? current, sameInstanceExited: true))
    }
}
struct Fixture {
    let io: FakeHostOperations
    let lifecycle: B2OwnedLaunchLifecycle
    init(_ io: FakeHostOperations = FakeHostOperations(), writer: @escaping (B2LifecycleSnapshot) throws -> Void = { _ in }) {
        self.io = io
        let binding = B2RunBinding(uid: 501, bundleID: "com.apple.Preview", bundlePath: "/System/Applications/Preview.app",
            executablePath: "/System/Applications/Preview.app/Contents/MacOS/Preview", documentPath: "/tmp/owned.pdf")
        lifecycle = B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: io),
            write: writer, reportError: { _ in })
    }
}
@main
struct OwnedLaunchLifecycleTests {
    static func main() throws {
        var passed = 0
        func run(_ name: String, _ body: () throws -> Void) throws {
            try body(); passed += 1; print("PASS " + name)
        }
        try run("open timeout retains late callback and cleans the confirmed late instance") {
            let f = Fixture(); f.lifecycle.start(); f.lifecycle.openTimedOut()
            try check(!f.lifecycle.finished && f.io.openCount == 1 && f.io.terminationCount == 0, "timeout discarded the launch owner")
            f.io.deliverOpen()
            try check(f.io.terminationCount == 1 && f.lifecycle.snapshot.normalTerminationRequested, "late owned instance was not normally cleaned")
            f.io.deliverExit()
            try check(f.lifecycle.finished && f.lifecycle.snapshot.sameInstanceExitConfirmed && f.lifecycle.snapshot.ackPersisted, "late cleanup not confirmed")
            try check(f.lifecycle.exitCode != 0, "launch timeout incorrectly returned success")
        }
        try run("identity read failure never terminates") {
            let io = FakeHostOperations(); io.failInspect = true
            let f = Fixture(io); f.lifecycle.start(); io.deliverOpen()
            try check(io.terminationCount == 0 && f.lifecycle.snapshot.state == "ownership_unconfirmed", "unconfirmed identity was terminated")
            try check(f.lifecycle.exitCode != 0 && !f.lifecycle.snapshot.sameInstanceExitConfirmed, "unconfirmed identity reported clean")
            try check(f.lifecycle.snapshot.launchPID == io.token.pid && f.lifecycle.snapshot.expectedBinding?.documentPath == "/tmp/owned.pdf", "unconfirmed launch lost its diagnostic identity")
        }
        try run("preparation and initial ACK failures cannot dispatch open") {
            let io = FakeHostOperations(); io.failPrepare = true
            let f = Fixture(io); f.lifecycle.start()
            try check(io.openCount == 0 && f.lifecycle.exitCode != 0, "preparation failure dispatched GUI")
            let g = Fixture(writer: { _ in throw TestFailure(message: "ACK denied") }); g.lifecycle.start()
            try check(g.io.openCount == 0 && !g.lifecycle.snapshot.ackPersisted && g.lifecycle.exitCode != 0, "initial ACK failure dispatched GUI")
        }
        try run("open synchronous failure is preserved without termination") {
            let io = FakeHostOperations(); io.failOpen = true
            let f = Fixture(io); f.lifecycle.start()
            try check(f.lifecycle.finished && io.terminationCount == 0 && f.lifecycle.exitCode != 0, "open error was swallowed")
        }
        try run("existing user process is not adopted") {
            let io = FakeHostOperations(); io.existing = [io.token.pid]
            let f = Fixture(io); f.lifecycle.start(); io.deliverOpen()
            try check(io.terminationCount == 0 && f.lifecycle.snapshot.state == "ownership_unconfirmed", "existing process adopted")
        }
        try run("UID PID start path and document mismatch before termination refuse signals") {
            let base = FakeHostOperations().current
            let variants = [
                B2OwnedIdentity(pid: 70002, uid: base.uid, kernelStart: base.kernelStart, bundleID: base.bundleID, bundlePath: base.bundlePath, executablePath: base.executablePath, documentPath: base.documentPath),
                B2OwnedIdentity(pid: base.pid, uid: 502, kernelStart: base.kernelStart, bundleID: base.bundleID, bundlePath: base.bundlePath, executablePath: base.executablePath, documentPath: base.documentPath),
                B2OwnedIdentity(pid: base.pid, uid: base.uid, kernelStart: "200.000002", bundleID: base.bundleID, bundlePath: base.bundlePath, executablePath: base.executablePath, documentPath: base.documentPath),
                B2OwnedIdentity(pid: base.pid, uid: base.uid, kernelStart: base.kernelStart, bundleID: base.bundleID, bundlePath: "/tmp/Preview.app", executablePath: base.executablePath, documentPath: base.documentPath),
                B2OwnedIdentity(pid: base.pid, uid: base.uid, kernelStart: base.kernelStart, bundleID: base.bundleID, bundlePath: base.bundlePath, executablePath: "/tmp/exe", documentPath: base.documentPath),
                B2OwnedIdentity(pid: base.pid, uid: base.uid, kernelStart: base.kernelStart, bundleID: base.bundleID, bundlePath: base.bundlePath, executablePath: base.executablePath, documentPath: "/tmp/not-owned.pdf")]
            for identity in variants {
                let f = Fixture(); f.lifecycle.start(); f.io.deliverOpen(); f.io.current = identity; f.lifecycle.finish()
                try check(f.io.terminationCount == 0 && f.lifecycle.exitCode != 0 && !f.lifecycle.snapshot.sameInstanceExitConfirmed, "changed identity was terminated or called clean")
            }
        }
        try run("identity read failure during cleanup does not signal") {
            let f = Fixture(); f.lifecycle.start(); f.io.deliverOpen(); f.io.failInspect = true; f.lifecycle.finish()
            try check(f.io.terminationCount == 0 && f.lifecycle.snapshot.state == "cleanup_unconfirmed", "cleanup read failure signalled")
        }
        try run("request acceptance is separate from actual exit and ACK") {
            let f = Fixture(); f.lifecycle.start(); f.io.deliverOpen(); f.lifecycle.finish()
            try check(f.lifecycle.snapshot.normalTerminationRequested && !f.lifecycle.snapshot.sameInstanceExitConfirmed && !f.lifecycle.finished, "request was treated as exit")
            f.io.deliverExit()
            try check(f.lifecycle.exitCode == 0 && f.lifecycle.snapshot.sameInstanceExitConfirmed && f.lifecycle.snapshot.ackPersisted, "confirmed exit did not finish")
        }
        try run("wrong generation exit evidence cannot confirm cleanup") {
            let f = Fixture(); f.lifecycle.start(); f.io.deliverOpen(); f.lifecycle.finish()
            let x = f.io.current
            f.io.deliverExit(identity: B2OwnedIdentity(pid: x.pid, uid: x.uid, kernelStart: "other", bundleID: x.bundleID, bundlePath: x.bundlePath, executablePath: x.executablePath, documentPath: x.documentPath))
            try check(!f.lifecycle.snapshot.sameInstanceExitConfirmed && f.lifecycle.exitCode != 0, "wrong exit accepted")
        }
        try run("ACK write failure after actual exit stays nonzero without another GUI action") {
            let f = Fixture(writer: { snapshot in if snapshot.sameInstanceExitConfirmed { throw TestFailure(message: "disk full") } })
            f.lifecycle.start(); f.io.deliverOpen(); f.lifecycle.finish(); f.io.deliverExit()
            try check(f.lifecycle.snapshot.normalTerminationRequested && f.lifecycle.snapshot.sameInstanceExitConfirmed && !f.lifecycle.snapshot.ackPersisted, "three cleanup layers were conflated")
            try check(f.lifecycle.exitCode != 0 && f.io.terminationCount == 1, "ACK failure replayed termination or returned success")
        }
        try run("inline exit callback cannot lose termination request state") {
            let io = FakeHostOperations(); io.exitInline = true
            let f = Fixture(io); f.lifecycle.start(); io.deliverOpen(); f.lifecycle.finish()
            try check(f.lifecycle.exitCode == 0 && f.lifecycle.snapshot.normalTerminationRequested && io.terminationCount == 1, "inline exit raced request state")
        }
        try run("termination rejection and timeout stay unconfirmed without retry") {
            let io = FakeHostOperations(); io.accepted = false
            let f = Fixture(io); f.lifecycle.start(); io.deliverOpen(); f.lifecycle.finish()
            try check(f.lifecycle.exitCode != 0 && !f.lifecycle.snapshot.sameInstanceExitConfirmed && io.terminationCount == 1, "rejected request became clean")
            let g = Fixture(); g.lifecycle.start(); g.io.deliverOpen(); g.lifecycle.finish(); g.lifecycle.terminationTimedOut()
            try check(g.lifecycle.exitCode != 0 && !g.lifecycle.snapshot.sameInstanceExitConfirmed && g.io.terminationCount == 1, "exit timeout retried or fabricated cleanup")
        }
        try run("late callback retains ownership after the caller releases its reference") {
            let io = FakeHostOperations(); var records: [B2LifecycleSnapshot] = []
            let x = io.current
            let binding = B2RunBinding(uid: x.uid, bundleID: x.bundleID, bundlePath: x.bundlePath,
                executablePath: x.executablePath, documentPath: x.documentPath)
            var owner: B2OwnedLaunchLifecycle? = B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: io),
                write: { records.append($0) }, reportError: { _ in })
            weak var retained = owner
            owner!.start(); owner!.openTimedOut(); owner = nil
            try check(retained != nil, "timeout discarded the outstanding callback owner")
            io.deliverOpen(); io.deliverExit()
            try check(io.openCount == 1 && io.terminationCount == 1 && records.last?.sameInstanceExitConfirmed == true,
                      "late success escaped required cleanup")
        }
        try run("duplicate finish does not replay a termination or lose its exit observer") {
            let f = Fixture(); f.lifecycle.start(); f.io.deliverOpen(); f.lifecycle.finish(); f.lifecycle.finish()
            try check(f.io.terminationCount == 1 && !f.lifecycle.finished, "cleanup was replayed or prematurely completed")
            f.io.deliverExit(); try check(f.lifecycle.exitCode == 0, "duplicate finish lost confirmation")
        }
        try run("ACK failure while open is pending keeps late cleanup and reports the error") {
            let io = FakeHostOperations(); let x = io.current; var errors: [String] = []
            let binding = B2RunBinding(uid: x.uid, bundleID: x.bundleID, bundlePath: x.bundlePath,
                executablePath: x.executablePath, documentPath: x.documentPath)
            let owner = B2OwnedLaunchLifecycle(adapter: B2OwnedHostAdapter(binding: binding, operations: io),
                write: { record in if record.state == "launch_timeout_awaiting_callback" { throw TestFailure(message: "ACK I/O") } },
                reportError: { errors.append($0) })
            owner.start(); owner.openTimedOut()
            try check(!owner.finished && errors.contains(where: { $0.hasPrefix("ACK_IO_FAILURE") }), "pending ACK error was swallowed or abandoned open")
            io.deliverOpen(); io.deliverExit()
            try check(io.terminationCount == 1 && owner.snapshot.sameInstanceExitConfirmed && owner.exitCode != 0,
                      "ACK error erased failure or replayed cleanup")
        }
        try run("ordinary runner returns bounded pending launch when open never completes") {
            let f = Fixture(); var baselineCalls = 0
            let started = Date()
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.01, termination: 0.015, overall: 0.04)).run { _ in baselineCalls += 1 }
            try check(code != 0 && Date().timeIntervalSince(started) < 1, "ordinary open wait did not return finite failure")
            try check(f.io.openCount == 1 && f.io.terminationCount == 0 && baselineCalls == 0, "pending open replayed actions or ran baseline")
            try check(f.lifecycle.snapshot.finalDeadlineExpired && f.lifecycle.snapshot.pendingLaunchAtReturn && f.lifecycle.snapshot.callbackHandlingWindowClosed,
                      "final return hid pending launch or promised indefinite callback cleanup")
            try check(f.lifecycle.snapshot.errors.contains(where: { $0.hasPrefix("open_timeout") }), "original open timeout was lost")
        }
        try run("ordinary runner clocks cleanup for late success even without ready or exit event") {
            let io = FakeHostOperations(); io.completionDelay = 0.03
            let f = Fixture(io); var baselineCalls = 0
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.01, termination: 0.015, overall: 0.5)).run { _ in baselineCalls += 1 }
            try check(code != 0 && baselineCalls == 0 && io.openCount == 1 && io.terminationCount == 1, "late cleanup needed ready or replayed actions")
            try check(f.lifecycle.snapshot.normalTerminationRequested && !f.lifecycle.snapshot.sameInstanceExitConfirmed && f.lifecycle.snapshot.pendingExitAtReturn,
                      "late cleanup without exit was called clean")
            try check(f.lifecycle.snapshot.errors.contains(where: { $0.hasPrefix("open_timeout") }) && f.lifecycle.snapshot.errors.contains(where: { $0.hasPrefix("termination_timeout") }),
                      "runner did not preserve both timeout decisions")
        }
        try run("ordinary runner clocks owned ACK failure cleanup without ready or exit event") {
            let io = FakeHostOperations(); io.completionDelay = 0.005
            let f = Fixture(io, writer: { record in if record.state == "owned" { throw TestFailure(message: "owned ACK failed") } })
            var baselineCalls = 0
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.2, termination: 0.015, overall: 0.5)).run { _ in baselineCalls += 1 }
            try check(code != 0 && baselineCalls == 0 && io.terminationCount == 1, "owned ACK cleanup waited forever for ready")
            try check(!f.lifecycle.snapshot.sameInstanceExitConfirmed && f.lifecycle.snapshot.pendingExitAtReturn && f.lifecycle.snapshot.ackPersisted,
                      "pending cleanup ACK did not distinguish request and exit")
            try check(f.lifecycle.snapshot.errors.contains(where: { $0.hasPrefix("ACK_IO_FAILURE") }), "original ACK failure was overwritten")
        }
        try run("ordinary final deadline is installed before ready and before open phase timeout") {
            let f = Fixture(); var baselineCalls = 0
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.2, termination: 0.015, overall: 0.02)).run { _ in baselineCalls += 1 }
            try check(code != 0 && !f.lifecycle.snapshot.openTimedOut && f.lifecycle.snapshot.finalDeadlineExpired,
                      "final decision depended on the open timer or ready")
            try check(f.lifecycle.snapshot.pendingLaunchAtReturn && f.lifecycle.snapshot.ackPersisted && baselineCalls == 0 && f.io.terminationCount == 0,
                      "deadline-before-ready hid pending state or signalled an unknown instance")
        }
        try run("ordinary runner safely handles a late exit within its finite callback window") {
            let io = FakeHostOperations(); io.completionDelay = 0.03; io.exitInline = true
            let f = Fixture(io)
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.01, termination: 0.015, overall: 0.5)).run { _ in throw TestFailure(message: "late launch must not become baseline") }
            try check(code != 0 && io.openCount == 1 && io.terminationCount == 1 && f.lifecycle.snapshot.sameInstanceExitConfirmed,
                      "finite late handling lost safe cleanup or forgot the original timeout")
            try check(!f.lifecycle.snapshot.pendingExitAtReturn && f.lifecycle.snapshot.callbackHandlingWindowClosed, "late cleanup boundary was misreported")
        }
        try run("ordinary ready path also bounds accepted termination with no exit event") {
            let io = FakeHostOperations(); io.completionDelay = 0.005
            let f = Fixture(io); var baselineCalls = 0
            let code = B2OwnedLifecycleRunner(lifecycle: f.lifecycle,
                timing: B2LifecycleTiming(open: 0.2, termination: 0.015, overall: 0.5)).run { _ in baselineCalls += 1 }
            try check(code != 0 && baselineCalls == 1 && io.terminationCount == 1 && f.lifecycle.snapshot.pendingExitAtReturn,
                      "normal entry did not bound the post-baseline exit wait")
        }
        print("OWNED_LAUNCH_LIFECYCLE_TESTS=\(passed); real_GUI_operations=0")
    }
}
