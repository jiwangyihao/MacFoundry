// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import AppKit
import ApplicationServices
import CryptoKit
import Foundation
import Darwin

enum B2IdentityObservationRecorder {
    static func write(binding: B2RunBinding, launchCallback: [String: Any], kernel: [String: Any],
                      document: [String: Any], bindingErrors: [String], to destination: URL) throws {
        let originalErrors = bindingErrors + (kernel["errors"] as? [String] ?? []) + (document["errors"] as? [String] ?? [])
        do {
            let expected = try JSONSerialization.jsonObject(with: JSONEncoder().encode(binding))
            try save(["schemaVersion": 1, "expectedBinding": expected, "launchCallback": launchCallback,
                      "kernelObservation": kernel, "ownedDocumentObservation": document,
                      "bindingErrors": bindingErrors], destination)
        } catch {
            throw B2OwnershipError(description: "identity_diagnostic_io: \(error); original observations: \(originalErrors.joined(separator: "; "))")
        }
    }
}

final class B2AppKitHostOperations: B2HostOperations {
    let target: String
    let appURL: URL
    let output: URL
    let document: URL
    private(set) var originalData: Data?
    private var ownsOutput = false
    private var apps: [UUID: NSRunningApplication] = [:]
    private var proofs: [UUID: B2OwnedIdentity] = [:]
    private var exitObserver: NSObjectProtocol?
    private var existingPIDs: Set<Int32> = []
    private var launchReceipts: [UUID: [String: Any]] = [:]
    private var inspectionSequence = 0
    private var launchInstances: [UUID: B2LaunchInstance] = [:]
    private var launchGate: B2LaunchReadinessGate?
    private var documentGate: B2DocumentReadinessGate?
    private var documentEvents: B2AXDocumentEvents?
    private var launchCallbacksClosed = false
    let previousFront: NSRunningApplication?

    init(target: String, path: String, root: URL, group: String) {
        self.target = target; appURL = canonical(URL(fileURLWithPath: path))
        let owned = B2DocumentBinding(root: root, group: group, target: target)
        output = owned.output
        document = owned.document
        previousFront = NSWorkspace.shared.frontmostApplication
    }
    var binding: B2RunBinding {
        let executable = target == "com.apple.Preview" ? "Preview" : "TextEdit"
        return B2RunBinding(uid: getuid(), bundleID: target, bundlePath: appURL.path,
            executablePath: appURL.appendingPathComponent("Contents/MacOS/" + executable).path, documentPath: document.path)
    }
    func prepare() throws -> Set<Int32> {
        let fixed = ["com.apple.TextEdit": "/System/Applications/TextEdit.app", "com.apple.Preview": "/System/Applications/Preview.app"]
        try require(getuid() == 501 && fixed[target] == appURL.path, "Unsupported owned host binding")
        try require(!FileManager.default.fileExists(atPath: output.path), "Output exists; no launch or overwrite permitted")
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        ownsOutput = true
        if target == "com.apple.Preview" { try ownPDF(document, output.deletingLastPathComponent().lastPathComponent) }
        else { try "Owned synthetic Batch2 baseline.\n".write(to: document, atomically: true, encoding: .utf8) }
        originalData = try Data(contentsOf: document)
        try unchangedForeground(previousFront, owned: nil)
        existingPIDs = Set(NSRunningApplication.runningApplications(withBundleIdentifier: target).map(\.processIdentifier))
        return existingPIDs
    }
    func open(_ completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws {
        try require(ownsOutput && originalData != nil && !launchCallbacksClosed, "Owned launch preparation is not active")
        let config = NSWorkspace.OpenConfiguration()
        config.activates = false; config.createsNewApplicationInstance = true; config.addsToRecentItems = false
        config.arguments = ["-ApplePersistenceIgnoreState", "YES", "-AppleWindowTabbingMode", "manual"]
        NSWorkspace.shared.open([document], withApplicationAt: appURL, configuration: config) { [self] app, error in
            let callbackReceivedUptime = ProcessInfo.processInfo.systemUptime
            let deliver = { [self] in
                guard !self.launchCallbacksClosed else { return }
                guard let app else {
                    completion(.failure(error ?? B2OwnershipError(description: "Launch returned no instance"))); return
                }
                let token = B2LaunchToken(id: UUID(), pid: app.processIdentifier)
                self.apps[token.id] = app
                self.launchReceipts[token.id] = ["token": token.id.uuidString, "pid": Int(app.processIdentifier),
                    "bundleID": app.bundleIdentifier.map { $0 as Any } ?? NSNull(),
                    "bundlePath": app.bundleURL.map { canonical($0).path as Any } ?? NSNull(),
                    "appKitLaunchDate": app.launchDate.map { $0.timeIntervalSince1970 as Any } ?? NSNull(),
                    "notPresentBeforeOpen": !self.existingPIDs.contains(app.processIdentifier),
                    "callbackReceivedUptime": callbackReceivedUptime,
                    "callbackDeliveredUptime": ProcessInfo.processInfo.systemUptime]
                do {
                    let instance = try self.launchInstance(token)
                    self.launchInstances[token.id] = instance
                    let gate = B2LaunchReadinessGate(instance: instance, sample: { [weak self] in
                        guard let self else { throw B2OwnershipError(description: "Launch reader was released") }
                        let instance = try self.launchInstance(token)
                        return B2LaunchReadinessState(instance: instance,
                            finishedLaunching: try self.application(token).isFinishedLaunching)
                    }, subscribe: { changed in
                        let observation = app.observe(\.isFinishedLaunching, options: [.new]) { _, _ in
                            if Thread.isMainThread { changed() }
                            else { DispatchQueue.main.async(execute: changed) }
                        }
                        return { observation.invalidate() }
                    }, completion: { [self] result in
                        switch result {
                        case .success:
                            self.launchReceipts[token.id]?["launchReadyUptime"] = ProcessInfo.processInfo.systemUptime
                            do { try self.awaitOwnedDocument(token, instance: instance, completion: completion) }
                            catch { completion(.failure(error)) }
                        case .failure(let error): completion(.failure(error))
                        }
                    })
                    self.launchGate = gate
                    gate.start()
                } catch { completion(.failure(error)) }
            }
            if Thread.isMainThread { deliver() } else { DispatchQueue.main.async(execute: deliver) }
        }
    }
    func application(_ token: B2LaunchToken) throws -> NSRunningApplication {
        guard let app = apps[token.id], app.processIdentifier == token.pid else {
            throw B2OwnershipError(description: "Unknown launch token; no PID adoption")
        }
        return app
    }
    private func launchInstance(_ token: B2LaunchToken) throws -> B2LaunchInstance {
        let app = try application(token)
        guard token.pid > 0, !existingPIDs.contains(token.pid), !app.isTerminated,
              app.bundleIdentifier == target, app.bundleURL.map(canonical) == appURL else {
            throw B2OwnershipError(description: "Pre-AX launch instance/path is unconfirmed")
        }
        let kernel = kernelObservation(app)
        let facts = kernel["facts"] as? [String: Any] ?? [:]
        guard kernel["status"] as? String == "OBSERVED", let pid = facts["pid"] as? Int,
              pid == Int(token.pid), let uid = facts["uid"] as? Int, uid == Int(binding.uid),
              let start = facts["kernelStart"] as? String, !start.isEmpty,
              let executable = facts["canonicalExecutable"] as? String, executable == binding.executablePath else {
            throw B2OwnershipError(description: "Pre-AX UID/PID/kernel-start/executable is unconfirmed; \((kernel["errors"] as? [String] ?? []).joined(separator: "; "))")
        }
        return B2LaunchInstance(pid: Int32(pid), uid: UInt32(uid), kernelStart: start,
            bundleID: app.bundleIdentifier!, bundlePath: canonical(app.bundleURL!).path,
            executablePath: executable)
    }
    private func awaitOwnedDocument(_ token: B2LaunchToken, instance: B2LaunchInstance,
                                   completion: @escaping (Result<B2LaunchToken, Error>) -> Void) throws {
        guard !launchCallbacksClosed else { return }
        let verify: () throws -> B2LaunchInstance = { [weak self] in
            guard let self else { throw B2OwnershipError(description: "Document reader was released") }
            let current = try self.launchInstance(token)
            guard current == instance else { throw B2OwnershipError(description: "Document readiness instance changed") }
            guard try self.application(token).isFinishedLaunching else {
                throw B2OwnershipError(description: "Target launch readiness changed")
            }
            guard AXIsProcessTrusted() else {
                throw B2AXDocumentError(operation: "AXIsProcessTrusted", code: AXError.apiDisabled.rawValue)
            }
            return current
        }
        let events = B2AXDocumentEvents(instance: instance, validate: { _ = try verify() })
        documentEvents = events
        let gate = B2DocumentReadinessGate(instance: instance, document: document, verify: verify,
            subscribe: events.start, sample: { [weak self] in
                guard let self else { throw B2OwnershipError(description: "Document reader was released") }
                return ownedDocumentObservation(try self.application(token), document: self.document).record
            }, publish: { [weak self] observed, current in
                guard let self else { throw B2OwnershipError(description: "Document writer was released") }
                let kernel: [String: Any] = ["status": "OBSERVED", "errors": [String](),
                    "facts": ["pid": Int(current.pid), "uid": Int(current.uid), "kernelStart": current.kernelStart,
                              "canonicalExecutable": current.executablePath]]
                _ = try self.recordIdentity(token, kernel: kernel, documentObservation: observed, bindingErrors: [])
            }, enqueue: { DispatchQueue.main.async(execute: $0) }, completion: { [weak self] result in
                switch result {
                case .success:
                    self?.launchReceipts[token.id]?["documentReadyUptime"] = ProcessInfo.processInfo.systemUptime
                    completion(.success(token))
                case .failure(let error): completion(.failure(error))
                }
            })
        documentGate = gate
        gate.start()
    }
    private func recordIdentity(_ token: B2LaunchToken, kernel: [String: Any], documentObservation: [String: Any], bindingErrors: [String]) throws -> URL {
        inspectionSequence += 1
        let report = output.appendingPathComponent(String(format: "identity-observation-%03d.json", inspectionSequence))
        let callback = launchReceipts[token.id] ?? ["status": "UNOBSERVED", "tokenFromCaller": token.id.uuidString, "pidFromToken": Int(token.pid)]
        try B2IdentityObservationRecorder.write(binding: binding, launchCallback: callback, kernel: kernel,
            document: documentObservation, bindingErrors: bindingErrors, to: report)
        return report
    }
    func inspect(_ token: B2LaunchToken) throws -> B2OwnedIdentity {
        let app: NSRunningApplication
        do { app = try application(token) }
        catch {
            _ = try recordIdentity(token, kernel: ["status": "NOT_RUN", "facts": [:], "errors": [String(describing: error)]],
                documentObservation: ["status": "NOT_RUN", "facts": [:], "errors": ["AXDocument:NOT_RUN no bound instance"]], bindingErrors: [String(describing: error)])
            throw error
        }
        var bindingErrors: [String] = []
        let originalInstance = !existingPIDs.contains(token.pid) && !app.isTerminated && app.bundleIdentifier == target && app.bundleURL.map(canonical) == appURL
        if !originalInstance { bindingErrors.append("instance_or_original_path_unconfirmed") }
        let kernel: [String: Any] = originalInstance ? kernelObservation(app) : ["status": "NOT_RUN", "facts": [:], "errors": ["kernel:NOT_RUN instance binding unconfirmed"]]
        let facts = kernel["facts"] as? [String: Any] ?? [:]
        let pid = facts["pid"] as? Int, uid = facts["uid"] as? Int
        let start = facts["kernelStart"] as? String, executable = facts["canonicalExecutable"] as? String
        let captured = launchInstances[token.id]
        let kernelBound = kernel["status"] as? String == "OBSERVED" && pid == Int(token.pid) && uid == Int(binding.uid) && !(start ?? "").isEmpty && executable == binding.executablePath && captured?.kernelStart == start
        if kernel["status"] as? String == "OBSERVED" && !kernelBound { bindingErrors.append("observed_kernel_binding_or_generation_mismatch") }
        let documentObservation: [String: Any]
        if originalInstance && kernelBound { documentObservation = ownedDocumentObservation(app, document: document).record }
        else { documentObservation = ["status": "NOT_RUN", "facts": [:], "errors": ["AXDocument:NOT_RUN kernel binding unconfirmed"]] }
        let report = try recordIdentity(token, kernel: kernel, documentObservation: documentObservation, bindingErrors: bindingErrors)
        let documentFacts = documentObservation["facts"] as? [String: Any] ?? [:]
        guard originalInstance, kernelBound, let pid, let uid, let start, let executable,
              documentObservation["status"] as? String == "OBSERVED", documentFacts["exactMatchCount"] as? Int == 1,
              let actualDocument = documentFacts["documentPath"] as? String else {
            let errors = bindingErrors + (kernel["errors"] as? [String] ?? []) + (documentObservation["errors"] as? [String] ?? [])
            throw B2OwnershipError(description: "kernel_observation=\(kernel["status"] ?? "UNOBSERVED"); owned_document_observation=\(documentObservation["status"] ?? "UNOBSERVED"); \(errors.joined(separator: "; ")); diagnostics: \(report.path)")
        }
        let value = B2OwnedIdentity(pid: Int32(pid), uid: UInt32(uid), kernelStart: start,
            bundleID: app.bundleIdentifier!, bundlePath: canonical(app.bundleURL!).path,
            executablePath: executable, documentPath: actualDocument)
        proofs[token.id] = value
        return value
    }
    func watchExit(_ token: B2LaunchToken, identity: B2OwnedIdentity,
                   completion: @escaping (B2ExitEvidence) -> Void) throws {
        cancelExitWatch()
        let app = try application(token), launchDate = try application(token).launchDate
        if app.isTerminated { completion(B2ExitEvidence(identity: identity, sameInstanceExited: true)); return }
        exitObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { note in
            guard let ended = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  ended.processIdentifier == token.pid, ended.launchDate == launchDate,
                  ended.bundleIdentifier == identity.bundleID,
                  ended.bundleURL.map(canonical)?.path == identity.bundlePath, app.isTerminated else { return }
            completion(B2ExitEvidence(identity: identity, sameInstanceExited: true))
        }
        if app.isTerminated { completion(B2ExitEvidence(identity: identity, sameInstanceExited: true)) }
    }
    func cancelLaunchWatch() {
        launchCallbacksClosed = true
        documentGate?.cancel()
        documentEvents?.close()
        launchGate?.cancel()
    }
    func cancelExitWatch() {
        if let exitObserver { NSWorkspace.shared.notificationCenter.removeObserver(exitObserver) }
        exitObserver = nil
    }
    func requestTermination(_ token: B2LaunchToken) throws -> Bool {
        guard let expected = proofs[token.id] else { throw B2OwnershipError(description: "No verified termination proof") }
        let current = try inspect(token)
        guard current == expected else { throw B2OwnershipError(description: "Final kernel/document proof changed; no termination") }
        return try application(token).terminate()
    }
    func writeSnapshot(_ snapshot: B2LifecycleSnapshot) throws {
        try require(ownsOutput, "No owned output directory; refusing ACK overwrite")
        let data = try JSONEncoder().encode(snapshot)
        var value = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        if let launchGate {
            value["launchReadiness"] = try JSONSerialization.jsonObject(with: JSONEncoder().encode(launchGate.snapshot))
        }
        if let originalData { value["documentBytesUnchanged"] = try Data(contentsOf: document) == originalData }
        else { value["documentBytesState"] = "UNOBSERVED" }
        value["foregroundUnchanged"] = NSWorkspace.shared.frontmostApplication?.processIdentifier == previousFront?.processIdentifier
        value["moduleLoad"] = "NOT_RUN"
        try save(value, output.appendingPathComponent("cleanup.json"))
    }
    deinit { cancelLaunchWatch(); cancelExitWatch() }
}
