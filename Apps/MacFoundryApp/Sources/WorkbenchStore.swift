import Foundation
import SwiftUI

@MainActor
final class WorkbenchStore: ObservableObject {
    let bridge: EwctlBridge

    @Published var selectedTab: WorkbenchTab = .environment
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
    @Published var autoRefreshLogs: Bool = true

    @Published var isRefreshing: Bool = false
    @Published var isPerformingAction: Bool = false
    @Published var lastUpdated: Date? = nil
    @Published var banner: BannerNotice? = nil
    @Published var lastRollbackReport: RollbackReport? = nil
    @Published var showRollbackConfirm: Bool = false
    @Published var showRollbackResult: Bool = false
    @Published var safeModeTriggered: Bool = false

    @Published var pendingApprovalModule: ModuleDescriptor? = nil
    @Published var pendingApprovalTarget: String? = nil
    @Published var pendingConfigModule: ModuleDescriptor? = nil

    var onStateChanged: (() -> Void)?

    private var refreshTimer: Timer?

    init(bridge: EwctlBridge = EwctlBridge()) {
        self.bridge = bridge
    }

    func startAutoRefresh(interval: TimeInterval = 5.0) {
        stopAutoRefresh()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.autoRefreshLogs, !self.isRefreshing, !self.isPerformingAction else { return }
                await self.refreshAll(silent: true)
            }
        }
    }

    func stopAutoRefresh() {
        refreshTimer?.invalidate()
        refreshTimer = nil
    }

    func refreshAll(silent: Bool = false) async {
        if !silent { isRefreshing = true }
        defer { if !silent { isRefreshing = false } }

        async let docRes = bridge.fetchDoctor()
        async let stRes = bridge.fetchStatus()
        async let polRes = bridge.fetchPolicy()
        async let modRes = bridge.fetchModulesList()

        let (doc, st, pol, mods) = await (docRes, stRes, polRes, modRes)

        var errors: [String] = []
        switch doc {
        case .success(let report): self.doctor = report
        case .failure(let err): errors.append("doctor: \(err.localizedDescription)")
        }
        switch st {
        case .success(let report): self.status = report
        case .failure(let err): errors.append("status: \(err.localizedDescription)")
        }
        switch pol {
        case .success(let report): self.policy = report
        case .failure(let err): errors.append("policy: \(err.localizedDescription)")
        }

        switch mods {
        case .live(let liveModules):
            self.supportsModuleSubcommands = true
            self.modules = liveModules
        case .unsupportedSubcommand:
            self.supportsModuleSubcommands = false
            var merged = EwctlBridge.synthesizeLegacyModules(doctor: self.doctor, status: self.status, policy: self.policy)
            let diskManifests = bridge.scanInstalledModuleManifests()
            let existingIds = Set(merged.map { $0.id })
            merged.append(contentsOf: diskManifests.filter { !existingIds.contains($0.id) })
            self.modules = merged
        case .failed(let msg):
            self.supportsModuleSubcommands = false
            self.modules = bridge.scanInstalledModuleManifests()
            if !silent { errors.append("list-modules: \(msg)") }
        }

        if let pid = self.status?.launchctl.pid, pid > 0 {
            self.daemonCpuPercent = await bridge.sampleProcessCPU(pid: pid)
        } else {
            self.daemonCpuPercent = self.status?.daemon.daemonCpuPercent
        }

        reloadLogs()
        if self.status?.launchctl.loaded == true && self.status?.daemon.loaded == true && self.status?.admission.envOptIn == true {
            self.safeModeTriggered = false
        }
        self.badgeState = EwctlBridge.computeBadgeState(doctor: self.doctor, status: self.status, safeModeTriggered: self.safeModeTriggered)
        self.lastUpdated = Date()
        if !errors.isEmpty && !silent {
            self.banner = BannerNotice(severity: .warning, title: "Partial Refresh Warning", detail: errors.joined(separator: " · "))
        }
        onStateChanged?()
    }

    func reloadLogs() {
        let files = bridge.discoverLogFiles()
        self.availableLogFiles = files
        if let current = selectedLogURL, files.contains(current) {
            self.logEntries = bridge.readLogEntries(from: current)
        } else if let first = files.first {
            self.selectedLogURL = first
            self.logEntries = bridge.readLogEntries(from: first)
        } else {
            self.selectedLogURL = nil
            self.logEntries = []
        }
    }

    func selectLogFile(_ url: URL) {
        selectedLogURL = url
        logEntries = bridge.readLogEntries(from: url)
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
        await refreshAll(silent: true)
    }

    func executeEmergencyRollback() async {
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.rollbackService()
        switch res {
        case .success(let report):
            lastRollbackReport = report
            safeModeTriggered = true
            showRollbackResult = true
            banner = BannerNotice(
                severity: report.rolledBack ? .success : .warning,
                title: report.rolledBack ? "Safe Mode Active — Rollback Complete" : "Rollback Completed With Warnings",
                detail: "Gate 1 disabled (env_opt_in=false), LaunchAgent unloaded, Dock health checked."
            )
        case .failure(let err):
            safeModeTriggered = true
            banner = BannerNotice(severity: .error, title: "Rollback Error", detail: err.localizedDescription)
        }
        await refreshAll(silent: true)
    }

    func importModule(directory: URL) async {
        guard supportsModuleSubcommands else { return }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.installModule(directory: directory)
        handleCLIActionResult(res, successTitle: "Module Installed — Disabled",
                              failTitle: "Install Failed",
                              detail: "Review the installed SHA-256 and approve each intended target. Import does not enable code.")
        await refreshAll(silent: true)
    }

    func approveModule(_ mod: ModuleDescriptor, target: String) async -> Bool {
        guard supportsModuleSubcommands || mod.isDockModule else { return false }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res: CLIExecutionResult
        if supportsModuleSubcommands {
            guard let digest = mod.fullSHA256 else { return false }
            res = await bridge.approveModule(id: mod.id, target: target, sha256: digest)
        } else {
            res = await bridge.enableService(note: "approve known legacy Dock module via MacFoundry.app")
        }
        handleCLIActionResult(res, successTitle: "Target Approved", failTitle: "Approve Failed",
                              detail: "Approved reviewed SHA-256 of \(mod.id) for \(target) only.")
        await refreshAll(silent: true)
        return res.exitCode == 0
    }

    func revokeModule(_ mod: ModuleDescriptor, target: String) async -> Bool {
        guard supportsModuleSubcommands || mod.isDockModule else { return false }
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res: CLIExecutionResult
        if supportsModuleSubcommands {
            res = await bridge.revokeModule(id: mod.id, target: target)
        } else {
            res = await bridge.disableService(note: "revoke known legacy Dock module via MacFoundry.app")
        }
        handleCLIActionResult(res, successTitle: "Target Approval Revoked", failTitle: "Revoke Failed",
                              detail: "Revoked \(target); module disabled. See live state for host acknowledgement.")
        await refreshAll(silent: true)
        return res.exitCode == 0
    }

    func toggleModule(_ mod: ModuleDescriptor, enabled: Bool) async {
        guard supportsModuleSubcommands || mod.isDockModule else { return }
        isPerformingAction = true
        defer { isPerformingAction = false }
        if supportsModuleSubcommands {
            let res = await bridge.toggleModule(id: mod.id, on: enabled)
            handleCLIActionResult(res, successTitle: "Module Intent Saved", failTitle: "Toggle Failed",
                                  detail: "\(mod.id) -> \(enabled ? "on" : "off"). Execution requires a live host acknowledgement.")
        } else {
            let res = enabled ? await bridge.enableService(note: "toggle \(mod.id) on") : await bridge.disableService(note: "toggle \(mod.id) off")
            handleCLIActionResult(res, successTitle: enabled ? "Enabled" : "Disabled", failTitle: "Toggle Failed", detail: "Updated \(mod.id) via MacFoundry CLI.")
        }
        await refreshAll(silent: true)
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
        await refreshAll(silent: true)
    }

    func saveModuleConfig(_ mod: ModuleDescriptor, configJSON: String) async -> Bool {
        isPerformingAction = true
        defer { isPerformingAction = false }
        let res = await bridge.setModuleConfig(id: mod.id, configJSON: configJSON)
        handleCLIActionResult(res, successTitle: "Module Config Saved", failTitle: "Config Save Failed",
                              detail: "Saved configuration for \(mod.id). Disk delivery alone does not prove a running host applied it.")
        await refreshAll(silent: true)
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
