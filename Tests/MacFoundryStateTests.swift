import Foundation
import AppKit
import SwiftUI

private enum StateTestError: Error { case failed(String) }
private func require(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
    if try condition() == false { throw StateTestError.failed(message) }
}
private func counts(_ root: URL) -> [String: Int] {
    let raw = (try? String(contentsOf: root.appendingPathComponent("calls"))) ?? ""
    return raw.split(separator: "\n").reduce(into: [:]) { $0[String($1), default: 0] += 1 }
}
private func append(_ data: Data, to url: URL) throws {
    let file = try FileHandle(forWritingTo: url); defer { try? file.close() }
    try file.seekToEnd(); try file.write(contentsOf: data)
}
private class CountingTail: LogTailReader {
    var calls = 0
    override func read(from url: URL) throws -> [LogEntry]? { calls += 1; return try super.read(from: url) }
}

private func checkTail(_ root: URL) throws {
    let url = root.appendingPathComponent("tail.log")
    let tail = LogTailReader()
    try Data(String(repeating: "old line 1234567890\n", count: 15000).utf8).write(to: url)
    let initial = try tail.read(from: url) ?? []
    try require(initial.count <= tail.entryLimit && initial.reduce(0) { $0 + $1.rawLine.utf8.count } <= tail.retainedBudget, "tail retention is not bounded")
    try require(tail.bytesRead <= tail.readBudget + 64, "initial tail read the whole large log")
    let before = tail.bytesRead
    try require(try tail.read(from: url) == nil, "unchanged tail republished entries")
    try require(tail.bytesRead == before, "unchanged file performed data IO")
    tail.reset(); try Data("base\n".utf8).write(to: url); _ = try tail.read(from: url)
    try append(Data([0xe4, 0xb8]), to: url)
    try require(try tail.read(from: url) == nil, "incomplete UTF8 was prematurely decoded")
    try append(Data([0xad, 10]), to: url)
    try require(try tail.read(from: url)?.last?.rawLine == "中", "split UTF8 line was corrupted")
    let file = try FileHandle(forWritingTo: url)
    try file.truncate(atOffset: 0); try file.write(contentsOf: Data(String(repeating: "replacement\n", count: 300).utf8)); try file.close()
    let replaced = try tail.read(from: url) ?? []
    try require(!replaced.isEmpty && replaced.allSatisfy { $0.rawLine == "replacement" }, "same-inode larger truncation retained old lines")
    try Data("short\n".utf8).write(to: url)
    try require(try tail.read(from: url)?.map(\.rawLine) == ["short"], "short truncation did not reset")
    try FileManager.default.moveItem(at: url, to: root.appendingPathComponent("tail.rotated"))
    try Data("rotated\n".utf8).write(to: url)
    try require(try tail.read(from: url)?.map(\.rawLine) == ["rotated"], "rotation retained the previous file")
    try Data((String(repeating: "x", count: 200000) + "\nafter huge line\n").utf8).write(to: url)
    let huge = try tail.read(from: url) ?? []
    try require(huge.map(\.rawLine) == ["after huge line"], "oversized line exceeded buffer or hid the following line")
}

@MainActor
private func waitFor(_ name: String, until condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(3)
    while !condition() {
        try require(Date() < deadline, "Timed out waiting for " + name)
        try await Task.sleep(nanoseconds: 5_000_000)
    }
}

@MainActor
private final class StateSurface {
    let store: WorkbenchStore
    let output: URL?
    let previousFront: NSRunningApplication?
    var window: NSWindow?

    init(store: WorkbenchStore) throws {
        self.store = store
        previousFront = NSWorkspace.shared.frontmostApplication
        output = ProcessInfo.processInfo.environment["MF_MANAGER_STATE_CAPTURE_DIR"].map { URL(fileURLWithPath: $0) }
        guard let output else { return }
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        guard let screen = NSScreen.main else { throw StateTestError.failed("No display for the isolated UI test") }
        _ = NSApplication.shared.setActivationPolicy(.accessory)
        let frame = screen.visibleFrame
        let size = NSSize(width: min(1100, frame.width - 60), height: min(760, frame.height - 60))
        let own = NSWindow(contentRect: NSRect(x: frame.minX + 30, y: frame.minY + 30, width: size.width, height: size.height),
                           styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        own.title = "MacFoundry P1-02 — Isolated Verification"
        own.isReleasedWhenClosed = false
        own.contentView = NSHostingView(rootView: MainWorkbenchView(store: store))
        window = own
        own.orderBack(nil)
    }

    func record(_ name: String, capture: Bool = false) async throws {
        let state: [String: Any] = ["case": name, "badge": store.badgeState.rawValue, "stale": store.isStale,
            "lastUpdated": store.lastUpdated?.timeIntervalSince1970 ?? -1,
            "serviceResident": store.status?.serviceResident ?? false,
            "windowStreamReady": store.status?.windowStreamReady ?? false,
            "banner": store.banner?.title ?? "none"]
        print(String(decoding: try JSONSerialization.data(withJSONObject: state, options: [.sortedKeys]), as: UTF8.self))
        guard capture, let output, let window else { return }
        window.contentView?.layoutSubtreeIfNeeded()
        window.displayIfNeeded()
        try await Task.sleep(nanoseconds: 100_000_000)
        let image = output.appendingPathComponent(name + ".png")
        let result = await store.bridge.runProcess(executable: URL(fileURLWithPath: "/usr/sbin/screencapture"),
            arguments: ["-x", "-o", "-l", String(window.windowNumber), image.path], timeout: 3)
        try require(result.exitCode == 0, "Own window capture failed: " + result.stderr)
        let unchanged = NSWorkspace.shared.frontmostApplication?.processIdentifier == previousFront?.processIdentifier
        if !unchanged { previousFront?.activate(options: []) }
        try require(unchanged, "Foreground changed during isolated UI verification; stopped after restoring it")
        print("P1_UI_IMAGE " + image.path + " foregroundUnchanged=true")
    }

    func close() { window?.close(); window = nil }
}

@MainActor
private func checkStatusMenu(_ delegate: WorkbenchAppDelegate) throws {
    let menu = delegate.makeStatusMenu()
    let commands = menu.items.filter { $0.action != nil || !$0.keyEquivalent.isEmpty }
    let titles = commands.map(\.title)
    try require(titles == ["Open MacFoundry Manager", "Safe Mode & Emergency Rollback...", "Refresh Status", "Quit MacFoundry"],
                "Unexpected status menu commands: \(titles)")
    let shortcuts = commands.map(\.keyEquivalent)
    try require(shortcuts == ["o", "r", "", "q"], "Unexpected status menu shortcuts: \(shortcuts)")
    try require(commands.allSatisfy { !$0.isHidden && $0.isEnabled && $0.action != nil && $0.target === delegate },
                "Status menu commands must be visible and actionable")
}

@main
struct MacFoundryStateTests {
    @MainActor
    static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        var environment = ProcessInfo.processInfo.environment
        environment["MF_CLI_PATH"] = root.appendingPathComponent("fixture-cli").path
        environment["MF_REPO_ROOT"] = root.path
        environment["MF_STATE_DIR"] = root.appendingPathComponent("state").path
        environment["MF_STATE_PATH"] = root.appendingPathComponent("state/admission.json").path
        environment["MF_POLICY_PATH"] = root.appendingPathComponent("policy.json").path
        environment["MF_MODULES_DIR"] = root.appendingPathComponent("modules").path
        environment["MF_LOG_DIR"] = root.appendingPathComponent("logs").path
        let bridge = EwctlBridge(environment: environment, bundleURL: root.appendingPathComponent("Test.app"))
        let logs = root.appendingPathComponent("logs", isDirectory: true)
        try FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
        try Data("first\n".utf8).write(to: logs.appendingPathComponent("own.log"))
        let reader = CountingTail()
        let store = WorkbenchStore(bridge: bridge, logReader: reader)
        let delegate = WorkbenchAppDelegate(smokeOptions: SmokeOptions(), store: store)
        try checkStatusMenu(delegate)
        let surface = try StateSurface(store: store)
        defer { store.stopAutoRefresh(); surface.close() }
        let mode = root.appendingPathComponent("mode")
        let statusFile = root.appendingPathComponent("status.json")
        func setMode(_ value: String) throws { try value.write(to: mode, atomically: true, encoding: .utf8) }
        func writeStatus(_ value: [String: Any]) throws { try JSONSerialization.data(withJSONObject: value).write(to: statusFile, options: .atomic) }
        try setMode("ok")
        await store.refreshAll(silent: true)
        try require(!store.isStale && store.lastUpdated != nil && store.badgeState == .active, "initial actual Runtime stream was not ready")
        try require(store.doctor?.checks.isEmpty == false && store.policy?.excludeBundles.isEmpty == false && !store.modules.isEmpty,
                    "Retention cases require nonempty successful data")
        try checkStatusMenu(delegate)
        try await surface.record("01-active", capture: true)

        let original = try JSONSerialization.jsonObject(with: Data(contentsOf: statusFile)) as! [String: Any]
        var stopped = original
        var launchctl = original["launchctl"] as! [String: Any]
        launchctl["loaded"] = false
        stopped["launchctl"] = launchctl
        try writeStatus(stopped); await store.refreshStatus()
        try require(store.status?.serviceResident == false, "Expected a nonresident service fixture")
        try checkStatusMenu(delegate)

        let streamPatches: [[String: Any]] = [["censusCount": 0], ["connected": false], ["axTrusted": false], ["sourceGeneration": 0], ["censusGeneration": 999], ["censusAgeMs": 5001], ["ownerAppStart": NSNull()], ["censusAgeMs": NSNull()]]
        for (index, patch) in streamPatches.enumerated() {
            var data = original; var daemon = data["daemon"] as! [String: Any]; var observer = daemon["observer"] as! [String: Any]
            observer.merge(patch) { _, next in next }; daemon["observer"] = observer; data["daemon"] = daemon
            try writeStatus(data); await store.refreshStatus()
            try require(store.status?.serviceResident == true && store.badgeState == .resident && !store.isStale, "invalid or absent AX census became Active")
            try await surface.record("02-resident-stream-\(index)", capture: index == 2)
        }
        try writeStatus(original); await store.refreshStatus()
        try require(store.badgeState == .active, "Restored stream stayed resident")
        try await surface.record("03-stream-restored", capture: true)

        let first = counts(root)
        for _ in 0..<3 { await store.refreshStatus() }
        let repeated = counts(root)
        try require(repeated["status", default: 0] - first["status", default: 0] == 3, "state-only refresh count wrong")
        for command in ["doctor", "policy", "list-modules"] { try require(repeated[command] == first[command], "state tick reran \(command)") }
        try require(reader.calls == 0, "state refresh read logs outside Activity")
        try setMode("status-slow")
        let beforeConcurrent = counts(root)["status", default: 0]
        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<8 { group.addTask { await store.refreshStatus() } }
        }
        try require(counts(root)["status", default: 0] == beforeConcurrent + 1, "overlapping state requests were not single-flight")
        try setMode("ok")

        var changed = original
        changed["modulesRevision"] = "changed-configuration"
        var policy = changed["policy"] as! [String: Any]; policy["mode"] = "scoped"; changed["policy"] = policy
        try writeStatus(changed)
        var fullPolicy = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent("policy.json"))) as! [String: Any]
        fullPolicy["mode"] = "scoped"
        try JSONSerialization.data(withJSONObject: fullPolicy).write(to: root.appendingPathComponent("policy.json"))
        let beforeChange = counts(root); await store.refreshStatus()
        try require(counts(root)["list-modules", default: 0] == beforeChange["list-modules", default: 0] + 1, "changed module revision did not refresh once")
        try require(counts(root)["policy", default: 0] == beforeChange["policy", default: 0] + 1, "changed policy did not refresh once")
        let afterChange = counts(root); await store.refreshStatus()
        try require(counts(root)["policy"] == afterChange["policy"] && counts(root)["list-modules"] == afterChange["list-modules"], "unchanged configuration kept refetching")

        for failedCommand in ["status", "doctor", "policy", "list-modules"] {
            let lastSuccess = store.lastUpdated
            let savedStatus = store.status, savedDoctor = store.doctor, savedPolicy = store.policy
            let savedModules = store.modules
            try setMode(failedCommand); await store.refreshAll(silent: false)
            try require(store.isStale && store.lastUpdated == lastSuccess && store.badgeState == .stale, "partial failure advanced success or stayed Active: \(failedCommand)")
            switch failedCommand {
            case "status": try require(store.status == savedStatus, "Failed status replaced the successful cache")
            case "doctor": try require(store.doctor == savedDoctor, "Failed doctor replaced the successful cache")
            case "policy": try require(store.policy == savedPolicy, "Failed policy replaced the successful cache")
            default: try require(store.modules == savedModules, "Failed modules replaced the successful cache")
            }
            try await surface.record("04-failure-" + failedCommand, capture: true)
            try setMode("ok")
            if failedCommand != "status" {
                let beforeStatus = counts(root)
                await store.refreshStatus()
                try require(store.isStale && store.lastUpdated == lastSuccess && store.badgeState == .stale, "status-only success masked \(failedCommand)")
                try require(counts(root)[failedCommand] == beforeStatus[failedCommand], "status-only request retried a failed unrelated domain")
                try await surface.record("05-status-only-" + failedCommand, capture: true)
            }
            await store.refreshAll(silent: true)
            try require(!store.isStale && store.badgeState == .active && store.lastUpdated! > lastSuccess!, "full recovery failed to clear stale and advance time")
            try await surface.record("06-recovered-" + failedCommand, capture: true)
        }

        let beforeMultiple = store.lastUpdated
        try setMode("fail:doctor,policy,list-modules"); await store.refreshAll(silent: false)
        try require(store.isStale && store.lastUpdated == beforeMultiple, "multiple failures advanced successful time")
        try await surface.record("07-multiple-failures", capture: true)
        try setMode("fail:policy,list-modules"); await store.refreshEnvironment()
        try require(store.isStale && store.lastUpdated == beforeMultiple, "doctor recovery hid the other failed domains")
        try await surface.record("08-doctor-recovered-others-stale", capture: true)
        try setMode("fail:list-modules"); await store.refreshAll(silent: true)
        try require(store.isStale && store.lastUpdated == beforeMultiple, "policy recovery hid the final modules failure")
        try await surface.record("09-last-domain-still-stale", capture: true)
        try setMode("ok"); await store.refreshAll(silent: true)
        try require(!store.isStale && store.badgeState == .active && store.lastUpdated! > beforeMultiple!, "last domain recovery did not clear stale and advance time")
        try await surface.record("10-last-domain-recovered", capture: true)

        try setMode("doctor-unready"); await store.refreshAll(silent: true)
        try require(!store.isStale && store.badgeState == .envWarning, "valid nonzero doctor diagnostic was discarded")
        try setMode("ok"); await store.refreshAll(silent: true)

        let pendingDock = ModuleDescriptor(id: "com.macfoundry.dock-zero-slot", name: "Dock", version: "1",
                                           targets: [], capabilities: [], dylibSha256: nil, approved: true,
                                           enabled: false, runtimeState: "disable_requested")
        let priorModules = store.modules
        store.modules = [pendingDock]
        let timerBefore = counts(root), readsBefore = reader.calls
        store.startAutoRefresh(interval: 0.04)
        try await waitFor("real status-only timer") { counts(root)["status", default: 0] >= timerBefore["status", default: 0] + 2 && !store.isRefreshing }
        store.stopAutoRefresh()
        try require(store.badgeState == .active && store.modules == [pendingDock],
                    "A service timer tick replaced the pending Dock module report")
        store.modules = priorModules
        for command in ["doctor", "policy", "list-modules"] { try require(counts(root)[command] == timerBefore[command], "Timer reran \(command)") }
        try require(reader.calls == readsBefore, "Timer read logs outside Activity")
        store.selectedTab = .activity
        try require(reader.calls == readsBefore + 1, "Entering Activity Auto did not read the selected tail")
        let autoBefore = counts(root), autoReads = reader.calls, bytesBefore = reader.bytesRead
        store.startAutoRefresh(interval: 0.04)
        try await waitFor("Activity Auto timer") { counts(root)["status", default: 0] >= autoBefore["status", default: 0] + 2 && reader.calls >= autoReads + 2 && !store.isRefreshing }
        store.stopAutoRefresh()
        try require(reader.bytesRead == bytesBefore, "Unchanged Auto tail reread data")
        store.autoRefreshLogs = false
        let paused = reader.calls, pausedCounts = counts(root)
        store.startAutoRefresh(interval: 0.04)
        try await waitFor("Auto-off status timer") { counts(root)["status", default: 0] >= pausedCounts["status", default: 0] + 2 && !store.isRefreshing }
        store.stopAutoRefresh()
        try require(reader.calls == paused, "Auto off still read logs")
        store.autoRefreshLogs = true
        store.selectedTab = .environment
        let left = reader.calls; await store.refreshStatus(); store.refreshLogsIfNeeded()
        try require(reader.calls == left, "Leaving Activity still read logs")
        store.reloadLogs(); try require(reader.calls == left + 1, "Explicit log refresh was ignored")
        for command in ["doctor", "policy", "list-modules"] { try require(counts(root)[command] == timerBefore[command], "Activity timer reran \(command)") }
        try await surface.record("11-status-timer-and-log-gating")

        var gated = changed, daemon = changed["daemon"] as! [String: Any]
        daemon["daemonCpuPercent"] = 1.0; gated["daemon"] = daemon
        try writeStatus(gated); try setMode("status-gated")
        let beforeForced = counts(root), previousBanner = store.banner?.id
        let slow = Task { await store.refreshStatus() }
        try await waitFor("owned status process gate") { FileManager.default.fileExists(atPath: root.appendingPathComponent("status-gate-entered").path) }
        daemon["daemonCpuPercent"] = 17.0; gated["daemon"] = daemon; try writeStatus(gated)
        let partial = Task { await store.refreshEnvironment() }
        let all = Task { await store.refreshAll(silent: true) }
        let action = Task { await store.toggleService(enable: true) }
        try await waitFor("completed fixture action and forced refresh") { store.banner?.title == "Service Enabled" && store.banner?.id != previousBanner }
        try "release".write(to: root.appendingPathComponent("release-status"), atomically: true, encoding: .utf8)
        await slow.value; await partial.value; await all.value; await action.value
        let afterForced = counts(root)
        try require(afterForced["status", default: 0] == beforeForced["status", default: 0] + 2, "Action forced status request was lost behind active status")
        for command in ["doctor", "policy", "list-modules"] { try require(afterForced[command, default: 0] == beforeForced[command, default: 0] + 1, "Concurrent partial refresh lost or duplicated \(command)") }
        try require(store.status?.daemon.daemonCpuPercent == 17 && !store.isStale && !store.isRefreshing && !store.isPerformingAction, "Concurrent refresh returned the pre-action snapshot or left work pending")
        try setMode("ok")
        try await surface.record("12-concurrent-partial-and-forced-recovered", capture: true)
        try checkTail(root)
        print("P1 state/UI failure and recovery cases passed; actual timer, forced refresh, nonempty caches and bounded tails verified")
    }
}
