// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import Foundation
import CoreFoundation

struct B2LifecycleTiming {
    let open: TimeInterval
    let termination: TimeInterval
    let overall: TimeInterval
    // Preserve the existing stage budgets; the extra boundary is a finite
    // ownership/callback lifetime, not another launch or extended open timeout.
    static let normal = B2LifecycleTiming(open: 10, termination: 3, overall: 13)
}

// This is the scheduler used by the ordinary entry and isolated consumers.
final class B2OwnedLifecycleRunner {
    let lifecycle: B2OwnedLaunchLifecycle
    let timing: B2LifecycleTiming
    init(lifecycle: B2OwnedLaunchLifecycle, timing: B2LifecycleTiming = .normal) {
        self.lifecycle = lifecycle; self.timing = timing
    }
    func run(baseline: (B2LaunchToken) throws -> Void) -> Int32 {
        let started = Date()
        let finalDate = started.addingTimeInterval(timing.overall)
        let loop = CFRunLoopGetCurrent()
        var exitTimer: Timer?
        var baselineStarted = false
        lifecycle.onStateChange = { snapshot in
            if snapshot.state == "termination_pending" && exitTimer == nil {
                let timer = Timer(timeInterval: self.timing.termination, repeats: false) { _ in
                    self.lifecycle.terminationTimedOut()
                }
                exitTimer = timer
                RunLoop.current.add(timer, forMode: .default)
            }
            // A state transition must wake the ordinary entry even when no
            // subsequent workspace notification is delivered.
            CFRunLoopStop(loop)
            CFRunLoopWakeUp(loop)
        }
        let finalTimer = Timer(fire: finalDate, interval: 0, repeats: false) { _ in
            self.lifecycle.finalDeadlineReached()
        }
        let openTimer = Timer(fire: started.addingTimeInterval(timing.open), interval: 0, repeats: false) { _ in
            self.lifecycle.openTimedOut()
        }
        // Install every possible return path before prepare/open can pend.
        RunLoop.current.add(finalTimer, forMode: .default)
        RunLoop.current.add(openTimer, forMode: .default)
        defer {
            finalTimer.invalidate(); openTimer.invalidate(); exitTimer?.invalidate()
            lifecycle.onStateChange = nil
        }
        lifecycle.start()
        while !lifecycle.finished {
            if Date() >= finalDate {
                lifecycle.finalDeadlineReached()
                break
            }
            if let token = lifecycle.ready, !baselineStarted {
                baselineStarted = true
                openTimer.invalidate()
                var failure: Error?
                do { try baseline(token) } catch { failure = error }
                if Date() >= finalDate { lifecycle.finalDeadlineReached(preserving: failure) }
                else { lifecycle.finish(failure) }
                continue
            }
            _ = RunLoop.current.run(mode: .default, before: finalDate)
        }
        return lifecycle.exitCode
    }
}
