// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import AppKit
import ApplicationServices

let args = CommandLine.arguments
func fail(_ message: String) -> Never { fputs(message + "\n", stderr); exit(2) }
guard args.count >= 3, let pid = Int32(args[1]),
      let running = NSRunningApplication(processIdentifier: pid),
      running.bundleIdentifier == "com.macfoundry.Manager",
      running.executableURL?.path.hasSuffix("/build/manager-app/MacFoundry.app/Contents/MacOS/MacFoundry") == true
else { fail("Only the isolated built MacFoundry Manager PID is accepted") }
guard AXIsProcessTrusted() else { fail("Accessibility permission required for this UI probe") }
let app = AXUIElementCreateApplication(pid)
func attribute(_ node: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(node, name as CFString, &result) == .success else { return nil }
    return result
}
func text(_ node: AXUIElement, _ name: String) -> String { attribute(node, name) as? String ?? "" }
var nodes: [AXUIElement] = []
func visit(_ node: AXUIElement, _ depth: Int) {
    guard depth < 30 && nodes.count < 4000 else { return }
    nodes.append(node)
    for child in attribute(node, kAXChildrenAttribute) as? [AXUIElement] ?? [] { visit(child, depth + 1) }
}
visit(app, 0)
let action = args[2]
if action == "dump" {
    let descriptions = nodes.map { node -> [String: String] in
        ["role": text(node, kAXRoleAttribute), "title": text(node, kAXTitleAttribute),
         "id": text(node, kAXIdentifierAttribute), "value": text(node, kAXValueAttribute),
         "description": text(node, kAXDescriptionAttribute)]
    }
    let data = try JSONSerialization.data(withJSONObject: descriptions, options: [.sortedKeys])
    print(String(decoding: data, as: UTF8.self))
} else if action == "enabled" {
    guard args.count == 4 else { fail("Provide a control identifier") }
    let node = nodes.first(where: { text($0, kAXIdentifierAttribute) == args[3] })
    print(node.flatMap { attribute($0, kAXEnabledAttribute) as? Bool } == true ? "true" : "false")
} else if action == "press-button" {
    guard args.count == 4, let node = nodes.first(where: {
        text($0, kAXRoleAttribute) == "AXButton" &&
            (text($0, kAXTitleAttribute) == args[3] || text($0, kAXDescriptionAttribute) == args[3])
    }) else { fail("Exact native button not found") }
    guard attribute(node, kAXEnabledAttribute) as? Bool == true,
          AXUIElementPerformAction(node, kAXPressAction as CFString) == .success else { fail("Native button rejected") }
} else if action == "press" || action == "press-text" {
    guard args.count == 4 else { fail("Provide exact accessibility identifier or text") }
    guard let node = nodes.first(where: { action == "press" ? text($0, kAXIdentifierAttribute) == args[3] :
        (text($0, kAXRoleAttribute) == "AXMenuItem" && text($0, kAXTitleAttribute) == args[3]) }) else { fail("Control not found: " + args[3]) }
    guard attribute(node, kAXEnabledAttribute) as? Bool == true else { fail("Control is disabled") }
    guard AXUIElementPerformAction(node, kAXPressAction as CFString) == .success else { fail("AXPress rejected") }
} else if action == "key" {
    running.activate(options: [])
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.1))
    guard CGPreflightPostEventAccess() else { fail("Native event-post permission missing") }
    guard args.count >= 4 else { fail("Provide key name") }
    let source = CGEventSource(stateID: .combinedSessionState)
    var code: CGKeyCode = 36
    var flags: CGEventFlags = []
    switch args[3] {
    case "goto": code = 5; flags = [.maskCommand, .maskShift]
    case "all": code = 0; flags = [.maskCommand]
    case "escape": code = 53
    case "return": code = 36
    case "down": code = 125
    case "up": code = 126
    case "text": code = 0
    default: fail("Unknown key")
    }
    for down in [true, false] {
        guard let event = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: down) else { fail("Cannot create key event") }
        event.flags = flags
        if args[3] == "text" {
            guard args.count == 5 else { fail("Provide text") }
            let chars = Array(args[4].utf16)
            event.keyboardSetUnicodeString(stringLength: chars.count, unicodeString: chars)
        }
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else {
            fail("Foreground changed; refusing to send keys outside the isolated Manager")
        }
        event.post(tap: .cghidEventTap)
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.1))
    }
} else if action == "set-text" {
    guard args.count == 5, let node = nodes.first(where: {
        var settable: DarwinBoolean = false
        return text($0, kAXIdentifierAttribute) == args[3] &&
            AXUIElementIsAttributeSettable($0, kAXValueAttribute as CFString, &settable) == .success && settable.boolValue
    }) else { fail("Editable text control not found") }
    guard AXUIElementSetAttributeValue(node, kAXValueAttribute as CFString, args[4] as CFString) == .success else { fail("AXValue rejected") }
} else if action == "resize" {
    guard let window = nodes.first(where: { text($0, kAXIdentifierAttribute) == "mf.manager.window" }) else { fail("Own Manager window missing") }
    var size = CGSize(width: 1200, height: 900)
    var point = CGPoint(x: 100, y: 30)
    guard let sizeValue = AXValueCreate(.cgSize, &size), let pointValue = AXValueCreate(.cgPoint, &point),
          AXUIElementSetAttributeValue(window, kAXSizeAttribute as CFString, sizeValue) == .success,
          AXUIElementSetAttributeValue(window, kAXPositionAttribute as CFString, pointValue) == .success else { fail("Own window resize rejected") }

} else { fail("Unknown operation") }
