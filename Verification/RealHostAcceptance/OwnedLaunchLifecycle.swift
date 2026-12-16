// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation

struct B2LaunchToken: Hashable { let id: UUID; let pid: Int32 }
struct B2OwnedIdentity: Codable, Equatable {
    let pid: Int32
    let uid: UInt32
    let kernelStart: String
    let bundleID: String
    let bundlePath: String
    let executablePath: String
    let documentPath: String
}
struct B2RunBinding: Codable {
    let uid: UInt32
    let bundleID: String
    let bundlePath: String
    let executablePath: String
    let documentPath: String
}
struct B2ExitEvidence {
    let identity: B2OwnedIdentity
    let sameInstanceExited: Bool
}
struct B2OwnershipError: Error, CustomStringConvertible {
    let description: String
}
protocol B2HostOperations: AnyObject {
    func prepare() throws -> Set<Int32>
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws
    func cancelLaunchWatch()
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws
    func cancelExitWatch()
    func requestTermination(_ token: B2LaunchToken) throws -> Bool
}

// The production adapter and isolated tests use this same ownership guard.
final class B2OwnedHostAdapter {
    let binding: B2RunBinding
    let operations: B2HostOperations
    private var existing: Set<Int32> = []
    init(binding: B2RunBinding, operations: B2HostOperations) {
        self.binding = binding; self.operations = operations
    }
    func prepare() throws { existing = try operations.prepare() }
    func confirm(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        let identity = try operations.inspect(token)
        guard token.pid > 0, !existing.contains(token.pid), identity.pid == token.pid,
              identity.uid == binding.uid, !identity.kernelStart.isEmpty,
              identity.bundleID == binding.bundleID, identity.bundlePath == binding.bundlePath,
              identity.executablePath == binding.executablePath,
              identity.documentPath == binding.documentPath else {
            throw B2OwnershipError(description: "Instance UID/PID/kernel-start/path/document ownership is unconfirmed")
        }
        return identity
    }
    func terminate(_ token: B2LaunchToken, confirmed: B2OwnedIdentity,
                   onExit: @escaping (B2ExitEvidence) -> Void) throws -> Bool {
        try operations.watchExit(token, identity: confirmed, completion: onExit)
        do {
            let current = try confirm(token)
            guard current == confirmed else {
                throw B2OwnershipError(description: "Instance generation or document changed before termination")
            }
            return try operations.requestTermination(token)
        } catch {
            operations.cancelExitWatch()
            throw error
        }
    }
}

struct B2LifecycleSnapshot: Codable {
    var state = "prepared"
    var openInvocationStarted = false
    var openTimedOut = false
    var finalDeadlineExpired = false
    var pendingLaunchAtReturn = false
    var pendingExitAtReturn = false
    var callbackHandlingWindowClosed = false
    var launchPID: Int32?
    var launchToken: UUID?
    var expectedBinding: B2RunBinding?
    var identity: B2OwnedIdentity?
    var normalTerminationRequested = false
    var sameInstanceExitConfirmed = false
    var ackPersisted = false
    var errors: [String] = []
}

final class B2OwnedLaunchLifecycle {
    let adapter: B2OwnedHostAdapter
    private let write: (B2LifecycleSnapshot) throws -> Void
    private let reportError: (String) -> Void
    var onStateChange: ((B2LifecycleSnapshot) -> Void)?
    private(set) var snapshot = B2LifecycleSnapshot()
    private(set) var ready: B2LaunchToken?
    private(set) var finished = false
    private var token: B2LaunchToken?
    private var cleanupStarted = false
    private var requestingTermination = false
    private var pendingExit: B2ExitEvidence?
    var exitCode: Int32 { snapshot.errors.isEmpty && snapshot.sameInstanceExitConfirmed && snapshot.ackPersisted ? 0 : 1 }

    init(adapter: B2OwnedHostAdapter, write: @escaping (B2LifecycleSnapshot) throws -> Void,
         reportError: @escaping (String) -> Void) {
        self.adapter = adapter; self.write = write; self.reportError = reportError
        self.snapshot.expectedBinding = adapter.binding
    }
    private func fail(_ stage: String, _ error: Error) {
        let message = stage + ": " + String(describing: error)
        snapshot.errors.append(message); reportError(message)
    }
    @discardableResult private func persist() -> Bool {
        defer { onStateChange?(snapshot) }
        var record = snapshot; record.ackPersisted = true
        do {
            try write(record)
            snapshot.ackPersisted = true
            return true
        } catch {
            snapshot.ackPersisted = false
            fail("ACK_IO_FAILURE", error)
            return false
        }
    }
    private func terminal(_ state: String) {
        snapshot.state = state
        finished = true; ready = nil
        snapshot.pendingLaunchAtReturn = snapshot.openInvocationStarted && token == nil
        snapshot.pendingExitAtReturn = snapshot.identity != nil && !snapshot.sameInstanceExitConfirmed
        snapshot.callbackHandlingWindowClosed = true
        adapter.operations.cancelLaunchWatch()
        adapter.operations.cancelExitWatch()
        persist()
    }
    func start() {
        guard !snapshot.openInvocationStarted && !finished else { return }
        do { try adapter.prepare() }
        catch { fail("prepare", error); terminal("prepare_failed"); return }
        snapshot.state = "opening"
        guard persist() else {
            finished = true; snapshot.state = "ack_failed_before_open"
            snapshot.callbackHandlingWindowClosed = true
            return
        }
        snapshot.openInvocationStarted = true
        do {
            // The completion retains this owner even if the caller's timer expires.
            try adapter.operations.open { result in self.receive(result) }
        } catch { fail("open", error); terminal("open_failed") }
    }
    func openTimedOut() {
        guard !finished && token == nil else { return }
        snapshot.openTimedOut = true
        snapshot.state = "launch_timeout_awaiting_callback"
        fail("open_timeout", B2OwnershipError(description: "Open result remains pending; callback ownership retained"))
        persist()
        // Do not return a false clean result or issue another open.
    }
    private func receive(_ result: Result<B2LaunchToken, Error>) {
        guard !finished else { return }
        switch result {
        case .failure(let error): fail("open_callback", error); terminal("open_failed")
        case .success(let handle):
            token = handle
            snapshot.launchPID = handle.pid
            snapshot.launchToken = handle.id
            do { snapshot.identity = try adapter.confirm(handle) }
            catch { fail("initial_identity", error); terminal("ownership_unconfirmed"); return }
            if snapshot.openTimedOut { cleanup() }
            else {
                snapshot.state = "owned"
                if persist() { ready = handle }
                else { cleanup() }
            }
        }
    }
    func finish(_ error: Error? = nil) {
        guard !finished else { return }
        if let error { fail("baseline", error) }
        ready = nil
        if token == nil && snapshot.openInvocationStarted {
            snapshot.openTimedOut = true
            snapshot.state = "abandoned_awaiting_launch_callback"
            persist()
            return
        }
        cleanup()
    }
    private func cleanup() {
        guard !cleanupStarted else { return }
        guard let token, let identity = snapshot.identity else {
            if !finished { terminal("ownership_unconfirmed") }
            return
        }
        cleanupStarted = true
        snapshot.state = "termination_pending"
        persist()
        requestingTermination = true
        do {
            let requested = try adapter.terminate(token, confirmed: identity) { evidence in
                if self.requestingTermination { self.pendingExit = evidence }
                else { self.receiveExit(evidence) }
            }
            requestingTermination = false
            snapshot.normalTerminationRequested = requested
            snapshot.state = requested ? "termination_requested" : "termination_rejected"
            persist()
            if let evidence = pendingExit {
                pendingExit = nil; receiveExit(evidence)
            } else if !requested {
                fail("terminate", B2OwnershipError(description: "Normal termination was not accepted"))
                terminal("cleanup_unconfirmed")
            }
        } catch {
            requestingTermination = false; pendingExit = nil
            fail("pre_termination_identity", error)
            terminal("cleanup_unconfirmed")
        }
    }
    private func receiveExit(_ evidence: B2ExitEvidence) {
        guard !finished else { return }
        guard evidence.sameInstanceExited, evidence.identity == snapshot.identity else {
            fail("exit_identity", B2OwnershipError(description: "Exit notification is not the confirmed owned instance"))
            terminal("cleanup_unconfirmed"); return
        }
        snapshot.sameInstanceExitConfirmed = true
        terminal("terminated")
    }
    func terminationTimedOut() {
        guard cleanupStarted && !finished else { return }
        fail("termination_timeout", B2OwnershipError(description: "Exit remains unconfirmed; no second termination requested"))
        terminal("cleanup_unconfirmed")
    }
    func finalDeadlineReached(preserving error: Error? = nil) {
        guard !finished else { return }
        if let error { fail("baseline", error) }
        snapshot.finalDeadlineExpired = true
        fail("final_deadline", B2OwnershipError(description: "Unconfirmed work remains; callback handling ends when this tool returns/exits, with no promise of later cleanup"))
        terminal("final_deadline_unconfirmed")
    }
}
