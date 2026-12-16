// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import ApplicationServices

struct B2AXDocumentError: Error, CustomStringConvertible {
    let operation: String
    let code: Int32
    var description: String { "\(operation): AX error \(code)" }
}

// A fixed-instance event gate, not a retry loop. The existing owner supplies its lifetime.
final class B2DocumentReadinessGate {
    private let instance: B2LaunchInstance
    private let document: URL
    private let verify: () throws -> B2LaunchInstance
    private let subscribe: (@escaping (Result<Void, Error>) -> Void) throws -> (() -> Void)
    private let sample: () throws -> [String: Any]
    private let publish: ([String: Any], B2LaunchInstance) throws -> Void
    private let enqueue: (@escaping () -> Void) -> Void
    private var completion: ((Result<Void, Error>) -> Void)?
    private var stopObservation: (() -> Void)?
    private var started = false
    private var closed = false
    private var queued = false
    private(set) var state = "waiting_owned_document"
    private(set) var lastObservation: [String: Any]?

    init(instance: B2LaunchInstance, document: URL,
         verify: @escaping () throws -> B2LaunchInstance,
         subscribe: @escaping (@escaping (Result<Void, Error>) -> Void) throws -> (() -> Void),
         sample: @escaping () throws -> [String: Any],
         publish: @escaping ([String: Any], B2LaunchInstance) throws -> Void,
         enqueue: @escaping (@escaping () -> Void) -> Void,
         completion: @escaping (Result<Void, Error>) -> Void) {
        self.instance = instance; self.document = document; self.verify = verify
        self.subscribe = subscribe; self.sample = sample; self.enqueue = enqueue; self.completion = completion
        self.publish = publish
    }
    @discardableResult private func verifyCurrent() throws -> B2LaunchInstance {
        let current = try verify()
        guard current == instance else {
            throw B2OwnershipError(description: "Document readiness instance changed; no AX or ownership adoption")
        }
        return current
    }
    func start() {
        guard !started && !closed else { return }
        started = true
        do {
            try verifyCurrent()
            let stop = try subscribe { [weak self] result in self?.event(result) }
            if closed { stop() } else { stopObservation = stop }
            queueSample()
        } catch { resolve(.failure(error)) }
    }
    private func event(_ result: Result<Void, Error>) {
        guard !closed else { return }
        do {
            try verifyCurrent()
            try result.get()
            queueSample()
        } catch { resolve(.failure(error)) }
    }
    private func queueSample() {
        guard !closed && !queued else { return }
        queued = true
        enqueue { [weak self] in self?.read() }
    }
    private func read() {
        guard !closed else { return }
        queued = false
        do {
            try verifyCurrent()
            let observed = try sample()
            let current = try verifyCurrent()
            let context = observed["readContext"] as? [String: Any] ?? [:]
            let attributeErrors = context["documentAttributeErrorCodes"] as? [Int] ?? []
            if context["readerAXTrusted"] as? Bool == false || context["errorCode"] as? Int == Int(AXError.apiDisabled.rawValue) || attributeErrors.contains(Int(AXError.apiDisabled.rawValue)) {
                throw B2AXDocumentError(operation: "Document readiness permission", code: AXError.apiDisabled.rawValue)
            }
            try publish(observed, current)
            lastObservation = observed
            let facts = observed["facts"] as? [String: Any] ?? [:]
            guard observed["status"] as? String == "OBSERVED",
                  facts["exactMatchCount"] as? Int == 1,
                  facts["documentPath"] as? String == document.path else { return }
            resolve(.success(()))
        } catch { resolve(.failure(error)) }
    }
    private func resolve(_ result: Result<Void, Error>) {
        guard !closed else { return }
        closed = true
        switch result {
        case .success: state = "owned_document_ready"
        case .failure: state = "document_readiness_failed"
        }
        let stop = stopObservation; stopObservation = nil; stop?()
        let callback = completion; completion = nil; callback?(result)
    }
    func cancel() {
        guard !closed else { return }
        closed = true; state = "document_observation_closed"; completion = nil
        let stop = stopObservation; stopObservation = nil; stop?()
    }
    deinit { cancel() }
}
