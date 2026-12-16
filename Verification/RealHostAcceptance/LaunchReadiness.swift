// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation

// A pre-AX process identity is not proof of document ownership.
struct B2LaunchInstance: Codable, Equatable {
    let pid: Int32
    let uid: UInt32
    let kernelStart: String
    let bundleID: String
    let bundlePath: String
    let executablePath: String
}
struct B2LaunchReadinessState {
    let instance: B2LaunchInstance
    let finishedLaunching: Bool
}
struct B2LaunchReadinessSnapshot: Codable {
    var state = "waiting_target_launch"
    let initialInstance: B2LaunchInstance
    var lastObservedInstance: B2LaunchInstance?
    var finishedLaunching: Bool?
    var error: String?
}

// One event subscription and one completion, bounded by the existing owner.
final class B2LaunchReadinessGate {
    private let sample: () throws -> B2LaunchReadinessState
    private let subscribe: (@escaping () -> Void) -> (() -> Void)
    private var completion: ((Result<Void, Error>) -> Void)?
    private var stopObservation: (() -> Void)?
    private var started = false
    private var closed = false
    private(set) var snapshot: B2LaunchReadinessSnapshot

    init(instance: B2LaunchInstance, sample: @escaping () throws -> B2LaunchReadinessState,
         subscribe: @escaping (@escaping () -> Void) -> (() -> Void),
         completion: @escaping (Result<Void, Error>) -> Void) {
        snapshot = B2LaunchReadinessSnapshot(initialInstance: instance)
        self.sample = sample; self.subscribe = subscribe; self.completion = completion
    }
    func start() {
        guard !started && !closed else { return }
        started = true
        let stop = subscribe { [weak self] in self?.changed() }
        // Registration may synchronously deliver an event before returning its handle.
        if closed { stop() } else { stopObservation = stop }
        changed()
    }
    private func changed() {
        guard !closed else { return }
        do {
            let observed = try sample()
            snapshot.lastObservedInstance = observed.instance
            snapshot.finishedLaunching = observed.finishedLaunching
            guard observed.instance == snapshot.initialInstance else {
                throw B2OwnershipError(description: "Launch readiness instance changed; no AX or ownership adoption")
            }
            guard observed.finishedLaunching else { return }
            resolve(.success(()))
        } catch { resolve(.failure(error)) }
    }
    private func resolve(_ result: Result<Void, Error>) {
        guard !closed else { return }
        closed = true
        switch result {
        case .success: snapshot.state = "target_launch_ready"
        case .failure(let error): snapshot.state = "target_launch_unconfirmed"; snapshot.error = String(describing: error)
        }
        let stop = stopObservation; stopObservation = nil; stop?()
        let callback = completion; completion = nil
        callback?(result)
    }
    func cancel() {
        guard !closed else { return }
        closed = true
        snapshot.state = "readiness_observation_closed"
        completion = nil
        let stop = stopObservation; stopObservation = nil; stop?()
    }
    deinit { cancel() }
}
