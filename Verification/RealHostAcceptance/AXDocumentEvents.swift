// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import ApplicationServices
import CoreFoundation

// Application-element registration receives child notifications from this one process.
final class B2AXDocumentEvents {
    private let instance: B2LaunchInstance
    private let validate: () throws -> Void
    private var observer: AXObserver?
    private var loop: CFRunLoop?
    private var event: ((Result<Void, Error>) -> Void)?
    private var started = false
    private var closed = false

    init(instance: B2LaunchInstance, validate: @escaping () throws -> Void) {
        self.instance = instance; self.validate = validate
    }
    func start(_ event: @escaping (Result<Void, Error>) -> Void) throws -> (() -> Void) {
        guard !started && !closed else { throw B2OwnershipError(description: "Document AX observation is not restartable") }
        started = true
        do {
            try validate()
            var created: AXObserver?
            let status = AXObserverCreate(instance.pid, { _, _, _, context in
                guard let context else { return }
                let source = Unmanaged<B2AXDocumentEvents>.fromOpaque(context).takeUnretainedValue()
                source.received()
            }, &created)
            guard status == .success, let created else {
                throw B2AXDocumentError(operation: "AXObserverCreate", code: status.rawValue)
            }
            self.event = event; observer = created; loop = CFRunLoopGetCurrent()
            CFRunLoopAddSource(loop, AXObserverGetRunLoopSource(created), .commonModes)
            let application = AXUIElementCreateApplication(instance.pid)
            let context = Unmanaged.passUnretained(self).toOpaque()
            for notification in [kAXWindowCreatedNotification, kAXTitleChangedNotification,
                                 kAXLayoutChangedNotification, kAXUIElementDestroyedNotification] {
                try validate()
                let result = AXObserverAddNotification(created, application, notification as CFString, context)
                guard result == .success else {
                    throw B2AXDocumentError(operation: "AXObserverAddNotification(\(notification))", code: result.rawValue)
                }
            }
            return { [weak self] in self?.close() }
        } catch { close(); throw error }
    }
    private func received() {
        if Thread.isMainThread { deliver() }
        else { DispatchQueue.main.async { [weak self] in self?.deliver() } }
    }
    private func deliver() {
        guard !closed else { return }
        event?(.success(()))
    }
    func close() {
        guard !closed else { return }
        closed = true; event = nil
        if let observer, let loop {
            CFRunLoopRemoveSource(loop, AXObserverGetRunLoopSource(observer), .commonModes)
        }
        // Releasing the observer unregisters its notifications; no invalid destroyed element is queried.
        observer = nil; loop = nil
    }
    deinit { close() }
}
