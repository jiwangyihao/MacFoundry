// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.
import AppKit
import Foundation
import Dispatch

func fail(_ message: String) -> Never {
    fputs(message + "\n", stderr)
    exit(2)
}
let args = CommandLine.arguments
guard args.count == 5, ["arm64", "arm64e"].contains(args[1]), UUID(uuidString: args[4]) != nil else {
    fail("Usage: LaunchFixture <arm64|arm64e> <execution-root> <evidence-dir> <run-id>")
}
let arch = args[1]
let base = URL(fileURLWithPath: args[0]).standardizedFileURL.deletingLastPathComponent()
let appURL = base.appendingPathComponent("fixture/Fixture-\(arch).app").standardizedFileURL
let expectedExecutable = appURL.appendingPathComponent("Contents/MacOS/Batch2WindowFixture").standardizedFileURL
let execution = URL(fileURLWithPath: args[2]).standardizedFileURL
let evidence = URL(fileURLWithPath: args[3]).standardizedFileURL
let runID = args[4]
guard execution.path == base.appendingPathComponent("execution/\(arch)").standardizedFileURL.path,
      evidence.path == base.appendingPathComponent("fixture/run-\(arch)-\(runID)").standardizedFileURL.path,
      Bundle(url: appURL)?.bundleIdentifier == "com.macfoundry.ecosystem.batch2-fixture" else {
    fail("Only this build's exact batch2 fixture and private execution/evidence paths are allowed")
}

let launcher = NSApplication.shared
guard launcher.setActivationPolicy(.accessory) else { fail("Cannot accept fixture activation") }
launcher.finishLaunching()
let workspace = NSWorkspace.shared
let config = NSWorkspace.OpenConfiguration()
config.createsNewApplicationInstance = true
config.activates = true
config.addsToRecentItems = false
config.arguments = [execution.path, evidence.path, runID]
config.environment = ["MF_FIXTURE_LAUNCHER_PID": String(ProcessInfo.processInfo.processIdentifier)]
var owned: NSRunningApplication?
var terminated = false
var finished = false
var failure: String?
var launchedBundleID: String?
let handoff = NotificationCenter.default.addObserver(forName: NSApplication.didBecomeActiveNotification,
                                                      object: launcher, queue: .main) { _ in
    if let child = owned { launcher.yieldActivation(to: child) }
}
func finish() {
    finished = true
    CFRunLoopStop(CFRunLoopGetMain())
}
let observer = workspace.notificationCenter.addObserver(forName: NSWorkspace.didTerminateApplicationNotification,
                                                       object: nil, queue: .main) { note in
    guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
          let child = owned, app.processIdentifier == child.processIdentifier else { return }
    terminated = true
    finish()
}
let timeout = Timer.scheduledTimer(withTimeInterval: 30, repeats: false) { _ in
    failure = "Timed out waiting for the exact owned batch2 fixture"
    // Only the instance returned by this launch and verified against our exact executable can be stopped.
    if let child = owned, child.executableURL?.standardizedFileURL.path == expectedExecutable.path {
        _ = child.forceTerminate()
    }
    finish()
}
workspace.openApplication(at: appURL, configuration: config) { app, error in
    DispatchQueue.main.async {
        guard let app = app else {
            failure = error?.localizedDescription ?? "LaunchServices did not return an application"
            finish()
            return
        }
        guard app.bundleIdentifier == "com.macfoundry.ecosystem.batch2-fixture",
              app.executableURL?.standardizedFileURL.path == expectedExecutable.path else {
            failure = "LaunchServices returned a different application; refusing to control it"
            finish()
            return
        }
        launchedBundleID = app.bundleIdentifier
        owned = app
        if app.isTerminated { terminated = true; finish() }
    }
}
if !finished { CFRunLoopRun() }
timeout.invalidate()
workspace.notificationCenter.removeObserver(observer)
NotificationCenter.default.removeObserver(handoff)
guard failure == nil, let child = owned, let bundleID = launchedBundleID, terminated else {
    fail(failure ?? "Owned fixture termination was not observed")
}
let result: [String: Any] = ["hostPid": child.processIdentifier,
    "hostBundleId": bundleID, "executablePath": expectedExecutable.path,
    "runID": runID, "terminationObserved": terminated]
let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
