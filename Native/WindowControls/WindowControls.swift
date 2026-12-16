// SPDX-License-Identifier: MPL-2.0
// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
//
// Feature reference only: INTrafficLightsDisabler (catalog history-82f6f6e4fa7a9a14)
// https://github.com/indragiek/INTrafficLightsDisabler
// Independent implementation; no upstream code included. The catalog lists
// the upstream license as unknown. MPL-2.0 applies to this source file.

import AppKit

/// Opt-in visibility control for an AppKit application's own windows.
/// Add this file to the app target. Call `WindowControls.hide(in: window)`
/// to begin and `WindowControls.restore(in: window)` to end a hiding cycle.
@MainActor
public enum WindowControls {
    private struct Original {
        weak var button: NSButton?
        let wasHidden: Bool
    }

    @MainActor
    private final class Snapshot: NSObject {
        var originals: [NSWindow.ButtonType: Original] = [:]

        @objc func willClose(_ notification: Notification) {
            if let window = notification.object as? NSWindow {
                WindowControls.restore(in: window)
            }
        }
    }

    private static let snapshots = NSMapTable<NSWindow, Snapshot>(
        keyOptions: [.weakMemory, .objectPointerPersonality], valueOptions: .strongMemory
    )

    /// Hide the available close, minimize and zoom buttons. Repeated calls
    /// preserve each button's first value and pick up newly created buttons.
    public static func hide(in window: NSWindow) {
        let snapshot = snapshots.object(forKey: window) ?? Snapshot()
        for kind in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
            guard let button = window.standardWindowButton(kind) else { continue }
            if snapshot.originals.isEmpty {
                snapshots.setObject(snapshot, forKey: window)
                NotificationCenter.default.addObserver(
                    snapshot, selector: #selector(Snapshot.willClose(_:)),
                    name: NSWindow.willCloseNotification, object: window
                )
            }
            if snapshot.originals[kind]?.button !== button {
                snapshot.originals[kind] = Original(button: button, wasHidden: button.isHidden)
            }
            if !button.isHidden { button.isHidden = true }
        }
    }

    /// Restore only the original controls still installed in this window.
    /// Closing the window also ends the cycle, even if the app reuses it.
    public static func restore(in window: NSWindow) {
        guard let snapshot = snapshots.object(forKey: window) else { return }
        snapshots.removeObject(forKey: window)
        NotificationCenter.default.removeObserver(
            snapshot, name: NSWindow.willCloseNotification, object: window
        )
        for (kind, original) in snapshot.originals {
            guard let button = original.button, window.standardWindowButton(kind) === button else { continue }
            if button.isHidden != original.wasHidden { button.isHidden = original.wasHidden }
        }
    }
}
