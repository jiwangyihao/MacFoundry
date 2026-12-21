import Foundation
import SwiftUI

private struct RefreshParts: OptionSet {
    let rawValue: Int
    static let status = Self(rawValue: 1)
    static let doctor = Self(rawValue: 2)
    static let policy = Self(rawValue: 4)
    static let modules = Self(rawValue: 8)
    static let all: Self = [.status, .doctor, .policy, .modules]
}

@MainActor
final class WorkbenchStore: ObservableObject {
    let bridge: EwctlBridge

    @Published var selectedTab: WorkbenchTab = .environment {
        didSet { refreshLogsIfNeeded() }
    }
    @Published var badgeState: ManagerBadgeState = .disabled
    @Published var doctor: DoctorReport? = nil
    @Published var status: ServiceStatusReport? = nil
    @Published var policy: PolicyReport? = nil
    @Published var modules: [ModuleDescriptor] = []
    @Published var supportsModuleSubcommands: Bool = false
    @Published var daemonCpuPercent: Double? = nil

    @Published var availableLogFiles: [URL] = []
    @Published var selectedLogURL: URL? = nil
    @Published var logEntries: [LogEntry] = []
    @Published var logSearchText: String = ""
    @Published var autoRefreshLogs: Bool = true {
        didSet { if autoRefreshLogs { refreshLogsIfNeeded() } }
    }

    @Published var isRefreshing: Bool = false
    @Published var isPerformingAction: Bool = false
    @Published var lastUpdated: Date? = nil
    @Published var isStale: Bool = true
    @Published var banner: BannerNotice? = nil
    @Published private(set) var lastRollbackReport: RollbackReport? = nil
    @Published private(set) var rollbackNotice: BannerNotice? = nil
    @Published var showRollbackConfirm: Bool = false
    @Published var showRollbackResult: Bool = false
    @Published private(set) var safeModeTriggered: Bool = false

    @Published var pendingApprovalModule: ModuleDescriptor? = nil
    @Published var pendingApprovalTarget: String? = nil
    @Published var pendingManualSessionModule: ModuleDescriptor? = nil
    @Published var pendingConfigModule: ModuleDescriptor? = nil

    var onStateChanged: (() -> Void)?

    private var refreshTimer: Timer?
    private var refreshTask: Task<Void, Never>?
    private var activeParts: RefreshParts = []
    private var pendingParts: RefreshParts = []
    private var failedParts: RefreshParts = []
    private var modulesRevision: String?
    private let logReader: LogTailReader

    init(bridge: EwctlBridge = EwctlBridge(), logReader: LogTailReader = LogTailReader()) {
        self.bridge = bridge
        self.logReader = logReader
    }

    func startAutoRefresh(interval: TimeInterval = 5.0) {
        stopAutoRefresh()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, !self.isRefreshing, !self.isPerformingAction else { return }
                await self.refreshStatus()
                self.refreshLogsIfNeeded()
            }
        }
    }

    func stopAutoRefresh() {
        refreshTimer?.invalidate()
        refreshTimer = nil
    }

    func refreshAll(silent: Bool = false) async {
        await refresh(.all, force: false, silent: silent)
    }

    func refreshStatus() async {
        await refresh(.status, force: false, silent: true)
    }

    func refreshEnvironment() async {
        await refresh([.status, .doctor], force: false, silent: false)
    }

    private func refreshAfterAction(_ parts: RefreshParts) async {
        await refresh(parts, force: true, silent: true)
    }

    private func refresh(_ parts: RefreshParts, force: Bool, silent: Bool) async {
        pendingParts.formUnion(force ? parts : parts.subtracting(activeParts))
        if let running = refreshTask { await running.value; return }
        guard !pendingParts.isEmpty else { return }
        isRefreshing = true
        let task = Task { @MainActor in
            defer { self.refreshTask = nil; self.isRefreshing = false }
            while !self.pendingParts.isEmpty {
                let batch = self.pendingParts
                self.pendingParts = []
                self.activeParts = batch
                await self.performRefresh(batch, silent: silent)
                self.activeParts = []
            }
            if !self.isStale { self.lastUpdated = Date() }
        }
        refreshTask = task
        await task.value
    }

    private func performRefresh(_ parts: RefreshParts, silent: Bool) async {
        if let reason = bridge.resolution.error {
            failedParts.formUnion(parts)
            isStale = true
            badgeState = EwctlBridge.computeBadgeState(doctor: doctor, status: status, safeModeTriggered: safeModeTriggered, isStale: true)
            banner = BannerNotice(severity: .warning, title: "Runtime unavailable / 运行时不可用", detail: reason)
            onStateChanged?()
            return
        }
        var failures: RefreshParts = []
        var errors: [String] = []
        if parts.contains(.status) {
            switch await bridge.fetchStatus() {
            case .success(let report):
                if let old = status, old.policy != report.policy, !parts.contains(.policy) { pendingParts.insert(.policy) }
                if let revision = report.modulesRevision, revision != modulesRevision {
                    modulesRevision = revision
                    if !parts.contains(.modules) { pendingParts.insert(.modules) }
                }
                status = report
                daemonCpuPercent = report.daemon.daemonCpuPercent
            case .failure(let error): failures.insert(.status); errors.append("status: \(error.localizedDescription)")
            }
        }
        if parts.contains(.doctor) {
            switch await bridge.fetchDoctor() {
            case .success(let report): doctor = report
            case .failure(let error): failures.insert(.doctor); errors.append("doctor: \(error.localizedDescription)")
            }
        }
        if parts.contains(.policy) {
            switch await bridge.fetchPolicy() {
            case .success(let report): policy = report
            case .failure(let error): failures.insert(.policy); errors.append("policy: \(error.localizedDescription)")
            }
        }
        if parts.contains(.modules) {
            switch await bridge.fetchModulesList() {
            case .live(let reports): supportsModuleSubcommands = true; modules = reports
            case .unsupportedSubcommand:
                supportsModuleSubcommands = false
                var merged = EwctlBridge.synthesizeLegacyModules(doctor: doctor, status: status, policy: policy)
                let ids = Set(merged.map { $0.id })
                merged.append(contentsOf: bridge.scanInstalledModuleManifests().filter { !ids.contains($0.id) })
                modules = merged
            case .failed(let message): failures.insert(.modules); errors.append("list-modules: \(message)")
            }
        }
        failedParts.subtract(parts)
        failedParts.formUnion(failures)
        isStale = !failedParts.isEmpty || !pendingParts.isEmpty || status?.launchctl.isUnknown == true
        if safeModeTriggered, let issue = rollbackStatusIssue {
            safeModeTriggered = false
            let notice = rollbackFailureNotice(issue)
            if banner?.id == rollbackNotice?.id { banner = notice }
            rollbackNotice = notice
        }
        badgeState = EwctlBridge.computeBadgeState(doctor: doctor, status: status, safeModeTriggered: safeModeTriggered, isStale: isStale)
        if !errors.isEmpty && !silent { banner = BannerNotice(severity: .warning, title: "Partial Refresh Warning", detail: errors.joined(separator: " · ")) }
        onStateChanged?()
    }

    var moduleRows: [ModuleApprovalCoverage] {
        // Keep reported instances above manifest-only cards in the first viewport.
        modules.sorted { !$0.instances.isEmpty && $1.instances.isEmpty }.map {
            ModuleApprovalCoverage($0, supportsModuleSubcommands: supportsModuleSubcommands)
        }
    }

    func moduleSnapshotReport() -> [String: Any] {
        var hasProcess = false
        let targets = moduleRows.flatMap { row in
            row.targetStatuses.map { target -> [String: Any] in
                let instances = target.instances.map { instance -> [String: Any] in
                    let receipt = row.currentReceipt(instance, snapshotStale: isStale)
                    if !receipt.stale, row.targets.contains(target.id),
                       instance.pid != nil, instance.processStart?.isEmpty == false {
                        hasProcess = true
                    }
                    return ["pid": instance.pid as Any, "processStart": instance.processStart as Any,
                            "reportedState": instance.state, "approved": instance.approved,
                            "activeHooks": instance.activeHooks, "configVersion": instance.configVersion as Any,
                            "receipt": receipt.label]
                }
                return ["moduleId": row.id, "bundleId": target.id, "summary": target.summary, "instances": instances]
            }
        }
        return ["targets": targets, "stale": isStale,
                "hasFreshProcessData": supportsModuleSubcommands && !isStale && hasProcess]
    }

    func refreshLogsIfNeeded() {
        if selectedTab == .activity && autoRefreshLogs { reloadLogs() }
    }

    func reloadLogs() {
        let files = bridge.discoverLogFiles()
        availableLogFiles = files
        let chosen = selectedLogURL.flatMap { files.contains($0) ? $0 : nil } ?? files.first
        guard let chosen else { selectedLogURL = nil; logReader.reset(); logEntries = []; return }
        if selectedLogURL != chosen { logReader.reset(); selectedLogURL = chosen }
        do { if let entries = try logReader.read(from: chosen) { logEntries = entries } }
        catch { banner = BannerNotice(severity: .warning, title: "Log Read Failed", detail: error.localizedDescription) }
    }

    func selectLogFile(_ url: URL) {
        if selectedLogURL != url { logReader.reset() }
        selectedLogURL = url
        do { if let entries = try logReader.read(from: url) { logEntries = entries } }
        catch { banner = BannerNotice(severity: .warning, title: "Log Read Failed", detail: error.localizedDescription) }
    }

    var filteredLogEntries: [LogEntry] {
        let q = logSearchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if q.isEmpty { return logEntries }
        return logEntries.filter {
            $0.rawLine.lowercased().contains(q) || $0.summary.lowercased().contains(q) || $0.level.lowercased().contains(q)
        }
    }

    // MARK: - Actions

    func toggleService(enable: Bool) async {
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = enable ? await bridge.enableService() : await bridge.disableService()
        if res.exitCode == 0 {
            if enable { safeModeTriggered = false }
            banner = BannerNotice(
                severity: .success,
                title: enable ? "Service Enabled" : "Service Disabled",
                detail: enable ? "Two-gate admission approved and LaunchAgent started." : "Gate 1 disabled and LaunchAgent stopped cleanly."
            )
        } else {
            banner = BannerNotice(
                severity: .error,
                title: enable ? "Enable Failed (exit \(res.exitCode))" : "Disable Failed (exit \(res.exitCode))",
                detail: extractErrorMessage(from: res)
            )
        }
        await refreshAfterAction([.status, .doctor, .modules])
    }

    private var rollbackStatusIssue: String? {
        guard !failedParts.contains(.status), let status else { return "Could not refresh service status after rollback." }
        guard !status.launchctl.isUnknown, let loaded = status.launchctl.loaded else {
            return "launchctl.loaded=unknown · \(status.launchctl.rawError ?? "Service state unavailable")"
        }
        if let code = status.exitCode, code != 0 { return "Service status exitCode=\(code)" }
        if status.admission.corrupt { return "Gate 1 status is corrupt." }
        if loaded || status.daemon.loaded || status.admission.envOptIn || status.plistExists == true {
            return "Current status: launchctl.loaded=\(loaded), daemon.loaded=\(status.daemon.loaded), " +
                "env_opt_in=\(status.admission.envOptIn), plistExists=\(status.plistExists.map(String.init) ?? "unknown")"
        }
        return nil
    }

    private func rollbackFailureNotice(_ detail: String) -> BannerNotice {
        BannerNotice(severity: .error, title: "Rollback Not Verified / 回滚未确认", detail: detail)
    }

    func executeEmergencyRollback() async {
        guard !isPerformingAction else { return }
        isPerformingAction = true
        defer { isPerformingAction = false }
        showRollbackResult = false
        lastRollbackReport = nil
        rollbackNotice = nil
        banner = nil
        if safeModeTriggered {
            safeModeTriggered = false
            badgeState = EwctlBridge.computeBadgeState(doctor: doctor, status: status, safeModeTriggered: false, isStale: isStale)
            onStateChanged?()
        }

        let result = await bridge.rollbackService()
        await refreshAfterAction([.status, .modules])
        switch result {
        case .success(let report):
            lastRollbackReport = report
            if let issue = rollbackStatusIssue {
                rollbackNotice = rollbackFailureNotice(issue)
            } else {
                safeModeTriggered = true
                badgeState = .safeMode
                rollbackNotice = BannerNotice(severity: .success, title: "Emergency Rollback Verified / 应急回滚已验证",
                                              detail: "Gate 1 is off, the daemon is stopped and the LaunchAgent plist is absent." +
                                                  (report.dockRecoveryAttempted == true ? " Dock responsiveness verified after recovery." : ""))
            }
        case .failure(let failure):
            lastRollbackReport = failure.report
            rollbackNotice = rollbackFailureNotice(failure.detail)
        }
        banner = rollbackNotice
        showRollbackResult = lastRollbackReport != nil
        onStateChanged?()
    }

    var moduleCommandsDisabled: Bool { isPerformingAction || !supportsModuleSubcommands }

    func importModule(directory: URL) async {
        guard supportsModuleSubcommands else { return }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.installModule(directory: directory)
        handleCLIActionResult(res, successTitle: "Module Installed — Disabled",
                              failTitle: "Install Failed",
                              detail: "Review the installed SHA-256 and approve each intended target. Import does not enable code.")
        await refreshAfterAction([.status, .modules])
    }

    func approveModule(_ mod: ModuleDescriptor, target: String) async -> Bool {
        guard supportsModuleSubcommands, let digest = mod.fullSHA256 else { return false }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.approveModule(id: mod.id, target: target, sha256: digest)
        handleCLIActionResult(res, successTitle: "Target Approved", failTitle: "Approve Failed",
                              detail: "Approved reviewed SHA-256 of \(mod.id) for \(target) only.")
        await refreshAfterAction([.status, .modules])
        return res.exitCode == 0
    }

    func revokeModule(_ mod: ModuleDescriptor, target: String) async -> Bool {
        guard supportsModuleSubcommands else { return false }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.revokeModule(id: mod.id, target: target)
        handleCLIActionResult(res, successTitle: "Target Approval Revoked", failTitle: "Revoke Failed",
                              detail: "Revoked \(target); module disabled. See live state for host acknowledgement.")
        await refreshAfterAction([.status, .modules])
        return res.exitCode == 0
    }

    func stageModule(_ mod: ModuleDescriptor, target: String) async -> Bool {
        guard !isPerformingAction else { return false }
        guard supportsModuleSubcommands, let digest = mod.fullSHA256, mod.canStageTarget(target),
              let current = modules.first(where: { $0.id == mod.id }),
              current.dylibSha256 == digest, current.canStageTarget(target) else {
            banner = BannerNotice(severity: .error, title: "Copy Not Prepared",
                                  detail: "Review the current module digest and target approval again.")
            return false
        }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.stageModule(id: mod.id, target: target, sha256: digest)
        handleCLIActionResult(res, successTitle: "Target Copy Prepared", failTitle: "Preparation Failed",
                              detail: "Verified a copy of \(mod.id) for \(target). This does not load or enable the module.")
        await refreshAfterAction([.status, .modules])
        return res.exitCode == 0
    }

    func startManualSession(_ request: ManualSessionRequest) async -> Bool {
        guard !isPerformingAction else { return false }
        guard supportsModuleSubcommands, let current = modules.first(where: { $0.id == request.moduleID }),
              current.dylibSha256 == request.sha256, current.needsManualSession,
              current.approvedManualSessionTargets.contains(request.target) else {
            banner = BannerNotice(severity: .error, title: "Session Not Started",
                                  detail: "Module, approval or host status changed. Review the current instance report and digest again.")
            return false
        }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.startManualSession(id: request.moduleID, target: request.target,
                                                  pid: request.pid, sha256: request.sha256)
        handleCLIActionResult(res, successTitle: "Manual Session Started", failTitle: "Manual Session Failed",
                              detail: "See the instance report for the current state of \(request.moduleID) in \(request.target).")
        await refreshAfterAction([.status, .modules])
        return res.exitCode == 0
    }

    func toggleModule(_ mod: ModuleDescriptor, enabled: Bool) async {
        guard supportsModuleSubcommands else { return }
        if enabled && mod.needsManualSession {
            pendingManualSessionModule = mod
            return
        }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.toggleModule(id: mod.id, on: enabled)
        handleCLIActionResult(res, successTitle: "Module Intent Saved", failTitle: "Toggle Failed",
                              detail: "\(mod.id) -> \(enabled ? "on" : "off"). Execution requires a live host acknowledgement.")
        await refreshAfterAction([.status, .modules])
    }

    func savePolicyConfig(mode: String, protectDefaults: Bool, hideDebounceMs: Int, addExclude: [String], removeExclude: [String]) async {
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.updatePolicy(
            mode: mode,
            protectDefaults: protectDefaults,
            hideDebounceMs: hideDebounceMs,
            addExclude: addExclude,
            removeExclude: removeExclude
        )
        switch res {
        case .success(let updated):
            self.policy = updated
            banner = BannerNotice(
                severity: .success,
                title: "Policy Saved",
                detail: "mode=\(updated.mode), hideDebounceMs=\(updated.hideDebounceMs)ms, excludes=\(updated.excludeBundles.count)"
            )
        case .failure(let err):
            banner = BannerNotice(severity: .error, title: "Policy Save Failed", detail: err.localizedDescription)
        }
        await refreshAfterAction([.status, .policy, .modules])
    }

    func saveModuleConfig(_ mod: ModuleDescriptor, configJSON: String) async -> Bool {
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.setModuleConfig(id: mod.id, configJSON: configJSON)
        handleCLIActionResult(res, successTitle: "Module Config Saved", failTitle: "Config Save Failed",
                              detail: "Saved configuration for \(mod.id). Disk delivery alone does not prove a running host applied it.")
        await refreshAfterAction([.status, .modules])
        return res.exitCode == 0
    }

    private func handleCLIActionResult(_ res: CLIExecutionResult, successTitle: String, failTitle: String, detail: String) {
        if res.exitCode == 0 {
            banner = BannerNotice(severity: .success, title: successTitle, detail: detail)
        } else {
            banner = BannerNotice(severity: .error, title: "\(failTitle) (exit \(res.exitCode))", detail: extractErrorMessage(from: res))
        }
    }

    private func extractErrorMessage(from res: CLIExecutionResult) -> String {
        if let data = res.stdout.data(using: .utf8),
           let obj = try? JSONDecoder().decode([String: JSONValue].self, from: data) {
            if let err = obj["error"]?.stringValue { return err }
            if let rem = obj["remediation"]?.stringValue { return rem }
            if let reason = obj["reason"]?.stringValue { return reason }
        }
        let errText = res.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
        return errText.isEmpty ? "CLI exited with code \(res.exitCode)" : errText
    }
}
