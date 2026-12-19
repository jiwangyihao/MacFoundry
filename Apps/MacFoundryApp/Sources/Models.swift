import Foundation

// MARK: - Generic JSON Value

enum JSONValue: Codable, Equatable, Hashable, Sendable {
    case string(String)
    case int(Int)
    case double(Double)
    case bool(Bool)
    case array([JSONValue])
    case object([String: JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let b = try? container.decode(Bool.self) {
            self = .bool(b)
        } else if let i = try? container.decode(Int.self) {
            self = .int(i)
        } else if let d = try? container.decode(Double.self) {
            self = .double(d)
        } else if let s = try? container.decode(String.self) {
            self = .string(s)
        } else if let arr = try? container.decode([JSONValue].self) {
            self = .array(arr)
        } else if let obj = try? container.decode([String: JSONValue].self) {
            self = .object(obj)
        } else {
            throw DecodingError.dataCorruptedError(in: container, debugDescription: "Unsupported JSON value")
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let v): try container.encode(v)
        case .int(let v): try container.encode(v)
        case .double(let v): try container.encode(v)
        case .bool(let v): try container.encode(v)
        case .array(let v): try container.encode(v)
        case .object(let v): try container.encode(v)
        case .null: try container.encodeNil()
        }
    }

    var stringValue: String? {
        if case .string(let s) = self { return s }
        return nil
    }

    var intValue: Int? {
        if case .int(let i) = self { return i }
        if case .double(let d) = self { return Int(d) }
        return nil
    }

    var doubleValue: Double? {
        if case .double(let d) = self { return d }
        if case .int(let i) = self { return Double(i) }
        return nil
    }

    var boolValue: Bool? {
        if case .bool(let b) = self { return b }
        return nil
    }

    var objectValue: [String: JSONValue]? {
        if case .object(let o) = self { return o }
        return nil
    }

    var arrayValue: [JSONValue]? {
        if case .array(let a) = self { return a }
        return nil
    }

    var displayString: String {
        switch self {
        case .string(let s): return s
        case .int(let i): return String(i)
        case .double(let d): return String(format: "%.2f", d)
        case .bool(let b): return b ? "true" : "false"
        case .null: return "null"
        case .array(let a): return "[\(a.map { $0.displayString }.joined(separator: ", "))]"
        case .object(let o):
            let pairs = o.keys.sorted().map { "\($0): \(o[$0]?.displayString ?? "null")" }
            return "{\(pairs.joined(separator: ", "))}"
        }
    }
}

// MARK: - Navigation & Status Badges

enum WorkbenchTab: String, CaseIterable, Identifiable {
    case environment = "Environment"
    case modules = "Modules"
    case ecosystem = "Ecosystem"
    case activity = "Activity & Logs"

    var id: String { rawValue }

    var symbolName: String {
        switch self {
        case .environment: return "stethoscope"
        case .modules: return "puzzlepiece.extension"
        case .ecosystem: return "square.grid.2x2"
        case .activity: return "waveform.path.ecg"
        }
    }

    var subtitle: String {
        switch self {
        case .environment: return "环境诊断引导"
        case .modules: return "模块审批与配置"
        case .ecosystem: return "历史索引与原生包"
        case .activity: return "实时状态与日志"
        }
    }
}

enum ManagerBadgeState: String, Codable, Sendable {
    case active = "Active"
    case resident = "Resident"
    case stale = "Stale"
    case disabled = "Disabled"
    case safeMode = "Safe Mode"
    case envWarning = "Env Warning"

    var symbolName: String {
        switch self {
        case .active: return "puzzlepiece.extension.fill"
        case .resident: return "clock.badge.exclamationmark"
        case .stale: return "arrow.triangle.2.circlepath"
        case .disabled: return "puzzlepiece.extension"
        case .safeMode: return "shield.lefthalf.filled"
        case .envWarning: return "exclamationmark.triangle.fill"
        }
    }

    var shortLabel: String {
        switch self {
        case .active: return "Active"
        case .resident: return "Resident"
        case .stale: return "Stale"
        case .disabled: return "Disabled"
        case .safeMode: return "Safe Mode"
        case .envWarning: return "Env Warning"
        }
    }

    var zhLabel: String {
        switch self {
        case .active: return "运行中"
        case .resident: return "常驻 · 窗口流未就绪"
        case .stale: return "数据已过期"
        case .disabled: return "已停用"
        case .safeMode: return "安全模式"
        case .envWarning: return "环境未就绪"
        }
    }
}

// MARK: - ewctl doctor --json

struct DoctorCheck: Codable, Identifiable, Equatable, Sendable {
    let name: String
    let ok: Bool
    let summary: String
    let details: [String: JSONValue]?
    let remediation: String?

    var id: String { name }
}

struct DoctorRemediation: Codable, Identifiable, Equatable, Sendable {
    let check: String
    let fix: String

    var id: String { check }
}

struct DoctorReport: Codable, Equatable, Sendable {
    let schemaVersion: Int?
    let command: String?
    let checkedAtUTC: String?
    let repoRoot: String?
    let environmentReady: Bool
    let ready: Bool
    let exitCode: Int?
    let checks: [DoctorCheck]
    let missing: [String]?
    let remediation: [DoctorRemediation]?
}

// MARK: - ewctl status --json

struct LaunchctlStatus: Codable, Equatable, Sendable {
    let loaded: Bool
    let pid: Int?
    let lastExitCode: JSONValue?
    let state: String?
    let rawError: String?
}

struct ObserverStreamStatus: Codable, Equatable, Sendable {
    let alive: Bool?
    let connected: Bool?
    let pid: Int?
    let startTime: String?
    let backend: String?
    let axTrusted: Bool?
    let launchMethod: String?
    let ownerAppPid: Int?
    let ownerAppStart: String?
    let sourceGeneration: Int?
    let censusCount: Int?
    let censusGeneration: Int?
    let censusAgeMs: Double?
}

struct DaemonStatus: Codable, Equatable, Sendable {
    let statusFile: String?
    let statusPresent: Bool?
    let watchedDockPid: Int?
    let loaded: Bool
    let hiddenBundles: [String]
    let hideDebounceMs: Int?
    let restartReadmissionCount: Int
    let observerRestartCount: Int
    let daemonRssKb: Int?
    let daemonCpuPercent: Double?
    let lastAction: String?
    let lastError: String?
    let counters: [String: JSONValue]?
    let observer: ObserverStreamStatus?
    let windowStreamReady: Bool?

    enum CodingKeys: String, CodingKey {
        case statusFile, statusPresent, watchedDockPid, loaded, hiddenBundles
        case hideDebounceMs, restartReadmissionCount, observerRestartCount
        case daemonRssKb, daemonCpuPercent, lastAction, lastError, counters
        case observer, windowStreamReady
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        statusFile = try c.decodeIfPresent(String.self, forKey: .statusFile)
        statusPresent = try c.decodeIfPresent(Bool.self, forKey: .statusPresent)
        watchedDockPid = try c.decodeIfPresent(Int.self, forKey: .watchedDockPid)
        loaded = (try c.decodeIfPresent(Bool.self, forKey: .loaded)) ?? false
        hiddenBundles = (try c.decodeIfPresent([String].self, forKey: .hiddenBundles)) ?? []
        hideDebounceMs = try c.decodeIfPresent(Int.self, forKey: .hideDebounceMs)
        restartReadmissionCount = (try c.decodeIfPresent(Int.self, forKey: .restartReadmissionCount)) ?? 0
        observerRestartCount = (try c.decodeIfPresent(Int.self, forKey: .observerRestartCount)) ?? 0
        daemonRssKb = try c.decodeIfPresent(Int.self, forKey: .daemonRssKb)
        daemonCpuPercent = try c.decodeIfPresent(Double.self, forKey: .daemonCpuPercent)
        lastAction = try c.decodeIfPresent(String.self, forKey: .lastAction)
        lastError = try c.decodeIfPresent(String.self, forKey: .lastError)
        counters = try c.decodeIfPresent([String: JSONValue].self, forKey: .counters)
        observer = try c.decodeIfPresent(ObserverStreamStatus.self, forKey: .observer)
        windowStreamReady = try c.decodeIfPresent(Bool.self, forKey: .windowStreamReady)
    }
}

struct AdmissionSummary: Codable, Equatable, Sendable {
    let storePath: String?
    let corrupt: Bool
    let envOptIn: Bool
    let approvalCount: Int
    let probeAllowed: Bool?
    let probeCode: String?
    let dylibAllowed: Bool?
    let dylibCode: String?

    enum CodingKeys: String, CodingKey {
        case storePath
        case corrupt
        case envOptIn = "env_opt_in"
        case approvalCount
        case probeAllowed
        case probeCode
        case dylibAllowed
        case dylibCode
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        storePath = try c.decodeIfPresent(String.self, forKey: .storePath)
        corrupt = (try c.decodeIfPresent(Bool.self, forKey: .corrupt)) ?? false
        envOptIn = (try c.decodeIfPresent(Bool.self, forKey: .envOptIn)) ?? false
        approvalCount = (try c.decodeIfPresent(Int.self, forKey: .approvalCount)) ?? 0
        probeAllowed = try c.decodeIfPresent(Bool.self, forKey: .probeAllowed)
        probeCode = try c.decodeIfPresent(String.self, forKey: .probeCode)
        dylibAllowed = try c.decodeIfPresent(Bool.self, forKey: .dylibAllowed)
        dylibCode = try c.decodeIfPresent(String.self, forKey: .dylibCode)
    }
}

struct PolicySummary: Codable, Equatable, Sendable {
    let policyPath: String?
    let corrupt: Bool
    let mode: String
    let protectDefaults: Bool
    let hideDebounceMs: Int
    let excludeCount: Int?
    let includeCount: Int?

    enum CodingKeys: String, CodingKey {
        case policyPath
        case corrupt
        case mode
        case protectDefaults = "protect_defaults"
        case hideDebounceMs = "hide_debounce_ms"
        case excludeCount
        case includeCount
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        policyPath = try c.decodeIfPresent(String.self, forKey: .policyPath)
        corrupt = (try c.decodeIfPresent(Bool.self, forKey: .corrupt)) ?? false
        mode = (try c.decodeIfPresent(String.self, forKey: .mode)) ?? "all_non_pinned"
        protectDefaults = (try c.decodeIfPresent(Bool.self, forKey: .protectDefaults)) ?? true
        hideDebounceMs = (try c.decodeIfPresent(Int.self, forKey: .hideDebounceMs)) ?? 250
        excludeCount = try c.decodeIfPresent(Int.self, forKey: .excludeCount)
        includeCount = try c.decodeIfPresent(Int.self, forKey: .includeCount)
    }
}

struct ServiceStatusReport: Codable, Equatable, Sendable {
    let schemaVersion: Int?
    let command: String?
    let checkedAtUTC: String?
    let label: String?
    let domain: String?
    let plistPath: String?
    let plistExists: Bool?
    let launchctl: LaunchctlStatus
    let daemon: DaemonStatus
    let admission: AdmissionSummary
    let policy: PolicySummary
    let exitCode: Int?
    let modulesRevision: String?

    var serviceResident: Bool { launchctl.loaded && daemon.loaded && admission.envOptIn }

    var windowStreamReady: Bool {
        guard serviceResident, daemon.windowStreamReady == true, let stream = daemon.observer,
              stream.alive == true, stream.connected == true, stream.axTrusted == true,
              stream.backend == "accessibility", stream.launchMethod == "main_app_session",
              (stream.pid ?? 0) > 0, !(stream.startTime ?? "").isEmpty,
              (stream.ownerAppPid ?? 0) > 0, !(stream.ownerAppStart ?? "").isEmpty,
              (stream.sourceGeneration ?? 0) > 0, (stream.censusCount ?? 0) > 0,
              stream.censusGeneration == stream.sourceGeneration,
              let age = stream.censusAgeMs, age.isFinite, age >= 0, age <= 5000 else { return false }
        return true
    }
}

// MARK: - ewctl policy --json

struct PolicyReport: Codable, Equatable, Sendable {
    let policyPath: String?
    let corrupt: Bool
    let error: String?
    let mode: String
    let protectDefaults: Bool
    let hideDebounceMs: Int
    let excludeBundles: [String]
    let includeBundles: [String]
    let effectiveExcludeBundles: [String]
    let defaultProtectedBundles: [String]

    enum CodingKeys: String, CodingKey {
        case policyPath, corrupt, error, mode
        case protectDefaults = "protect_defaults"
        case hideDebounceMs = "hide_debounce_ms"
        case excludeBundles = "exclude_bundles"
        case includeBundles = "include_bundles"
        case effectiveExcludeBundles = "effective_exclude_bundles"
        case defaultProtectedBundles = "default_protected_bundles"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        policyPath = try c.decodeIfPresent(String.self, forKey: .policyPath)
        corrupt = (try c.decodeIfPresent(Bool.self, forKey: .corrupt)) ?? false
        error = try c.decodeIfPresent(String.self, forKey: .error)
        mode = (try c.decodeIfPresent(String.self, forKey: .mode)) ?? "all_non_pinned"
        protectDefaults = (try c.decodeIfPresent(Bool.self, forKey: .protectDefaults)) ?? true
        hideDebounceMs = (try c.decodeIfPresent(Int.self, forKey: .hideDebounceMs)) ?? 250
        excludeBundles = (try c.decodeIfPresent([String].self, forKey: .excludeBundles)) ?? []
        includeBundles = (try c.decodeIfPresent([String].self, forKey: .includeBundles)) ?? []
        effectiveExcludeBundles = (try c.decodeIfPresent([String].self, forKey: .effectiveExcludeBundles)) ?? []
        defaultProtectedBundles = (try c.decodeIfPresent([String].self, forKey: .defaultProtectedBundles)) ?? []
    }
}

// MARK: - ewctl rollback --json

struct RollbackStep: Codable, Equatable, Sendable {
    let step: String
    let ok: Bool
    let error: String?
    let exitCode: Int?
    let dockPid: Int?
    let result: [String: JSONValue]?

    var failure: String? {
        if let error, !error.isEmpty { return "\(step): \(error)" }
        guard ok else { return "\(step): ok=false" }
        if let exitCode, exitCode != 0 { return "\(step): exitCode=\(exitCode)" }
        if step == "stop_daemon", let result {
            if let error = result["error"]?.stringValue, !error.isEmpty { return "\(step): \(error)" }
            // A successful step flag cannot override a failed nested stop receipt.
            for (key, expected) in [("exitCode", JSONValue.int(0)), ("bootoutExitCode", .int(0)),
                                    ("stopped", .bool(true)), ("processExited", .bool(true)),
                                    ("fridaCacheLeftovers", .array([]))] where result[key] != expected {
                return "\(step): \(key)=\(result[key]?.displayString ?? "unknown")"
            }
        }
        return nil
    }
}

struct RollbackReport: Codable, Equatable, Sendable {
    let schemaVersion: Int?
    let command: String?
    let rolledBackAtUTC: String?
    let rolledBack: Bool
    let exitCode: Int?
    let error: String?
    let unloadPending: Bool?
    let label: String?
    let envOptInAfter: Bool?
    let daemonExited: Bool?
    let plistRemoved: Bool?
    let dockPid: Int?
    let dockHealth: [String: JSONValue]?
    let dockRecoveryAttempted: Bool?
    let fridaCacheLeftovers: [String]?
    let steps: [RollbackStep]

    var auditSummary: String {
        "rolledBack=\(rolledBack) · exitCode=\(exitCode.map(String.init) ?? "unknown") · " +
        "envOptInAfter=\(envOptInAfter.map(String.init) ?? "unknown") · " +
        "daemonExited=\(daemonExited.map(String.init) ?? "unknown") · plistRemoved=\(plistRemoved.map(String.init) ?? "unknown")"
    }

    var verificationFailure: String? {
        if let error, !error.isEmpty { return error }
        if let command, command != "rollback" { return "Unexpected command: \(command)" }
        for step in steps {
            if let failure = step.failure { return failure }
        }
        guard rolledBack, exitCode == 0, envOptInAfter == false, daemonExited == true, plistRemoved == true else {
            return auditSummary
        }
        if unloadPending == true { return "Dock unload pending (unloadPending=true)" }
        if let leftovers = fridaCacheLeftovers, !leftovers.isEmpty { return "fridaCacheLeftovers: \(leftovers.joined(separator: ", "))" }
        if let dockHealth, dockHealth["responsive"] != .bool(true) { return "Dock responsiveness not confirmed" }
        if let axError = dockHealth?["axError"], axError != .int(0) { return "Dock axError=\(axError.displayString)" }
        return nil
    }
}

// MARK: - Milestone 6 ewctl list-modules --json (with backward-compatible target decoding)

struct ModuleTarget: Codable, Equatable, Hashable, Sendable {
    let bundleId: String
    let minOsVersion: String?

    enum CodingKeys: String, CodingKey {
        case bundleId, minOsVersion
    }

    init(bundleId: String, minOsVersion: String? = nil) {
        self.bundleId = bundleId
        self.minOsVersion = minOsVersion
    }

    init(from decoder: Decoder) throws {
        if let single = try? decoder.singleValueContainer(), let s = try? single.decode(String.self) {
            self.bundleId = s
            self.minOsVersion = nil
            return
        }
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.bundleId = try c.decode(String.self, forKey: .bundleId)
        self.minOsVersion = try c.decodeIfPresent(String.self, forKey: .minOsVersion)
    }
}

struct ModuleDescriptor: Codable, Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let version: String
    let license: String?
    let targets: [ModuleTarget]
    let capabilities: [String]
    let dylibSha256: String?
    let approved: Bool
    let enabled: Bool
    let installedPath: String?
    let config: [String: JSONValue]
    let runtimeState: String?
    let source: String
    var approvedTargets: [String] = []
    var manualSessionTargets: [String] = []
    var stagingTargets: [String] = []
    var runtimeDetails: [String: JSONValue] = [:]
    var instances: [ModuleInstanceStatus] = []

    var isDockModule: Bool {
        id == "com.macfoundry.dock-zero-slot" ||
        (source == "legacy-fallback" && targets.map(\.bundleId) == ["com.apple.dock"])
    }

    var runtimeReason: String? { runtimeDetails["reason"]?.stringValue }

    var fullSHA256: String? {
        guard let digest = dylibSha256, digest.utf8.count == 64,
              digest.allSatisfy({ $0.isASCII && $0.isHexDigit }) else { return nil }
        return digest
    }

    private func isApprovedTarget(_ target: String) -> Bool {
        !isDockModule && approvedTargets.contains(target) && targets.contains { $0.bundleId == target }
    }

    var approvedManualSessionTargets: [String] {
        manualSessionTargets.filter(isApprovedTarget)
    }

    func canStageTarget(_ target: String) -> Bool {
        stagingTargets.contains(target) && isApprovedTarget(target) && fullSHA256 != nil
    }

    var needsManualSession: Bool {
        guard manualSessionTargets.contains(where: isApprovedTarget) else { return false }
        if runtimeDetails["ipcConnected"]?.boolValue == false { return true }
        // A disabled SDK instance can still receive On over its existing connection.
        return !instances.contains { instance in
            instance.approved && instance.pid != nil && instance.processStart?.isEmpty == false &&
            (instance.state == "active" || instance.state == "disabled") &&
            manualSessionTargets.contains(instance.bundleId) && isApprovedTarget(instance.bundleId)
        }
    }

    enum CodingKeys: String, CodingKey {
        case id, name, version, license, targets, capabilities
        case dylibSha256, approved, enabled, installedPath, config, runtimeState, source
        case approvedTargets, manualSessionTargets, stagingTargets, runtimeDetails, instances
    }

    init(
        id: String,
        name: String,
        version: String,
        license: String? = "MPL-2.0",
        targets: [ModuleTarget],
        capabilities: [String],
        dylibSha256: String?,
        approved: Bool,
        enabled: Bool,
        installedPath: String? = nil,
        config: [String: JSONValue] = [:],
        runtimeState: String? = nil,
        source: String = "ewctl"
    ) {
        self.id = id
        self.name = name
        self.version = version
        self.license = license
        self.targets = targets
        self.capabilities = capabilities
        self.dylibSha256 = dylibSha256
        self.approved = approved
        self.enabled = enabled
        self.installedPath = installedPath
        self.config = config
        self.runtimeState = runtimeState
        self.source = source
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        name = (try c.decodeIfPresent(String.self, forKey: .name)) ?? id
        version = (try c.decodeIfPresent(String.self, forKey: .version)) ?? "0.1.0"
        license = try c.decodeIfPresent(String.self, forKey: .license)
        targets = (try c.decodeIfPresent([ModuleTarget].self, forKey: .targets)) ?? []
        capabilities = (try c.decodeIfPresent([String].self, forKey: .capabilities)) ?? []
        dylibSha256 = try c.decodeIfPresent(String.self, forKey: .dylibSha256)
        approved = (try c.decodeIfPresent(Bool.self, forKey: .approved)) ?? false
        enabled = (try c.decodeIfPresent(Bool.self, forKey: .enabled)) ?? false
        installedPath = try c.decodeIfPresent(String.self, forKey: .installedPath)
        config = (try c.decodeIfPresent([String: JSONValue].self, forKey: .config)) ?? [:]
        if let stateStr = try? c.decodeIfPresent(String.self, forKey: .runtimeState) {
            runtimeState = stateStr
        } else if let stateObj = try? c.decodeIfPresent([String: JSONValue].self, forKey: .runtimeState) {
            runtimeState = stateObj["state"]?.stringValue
        } else {
            runtimeState = nil
        }
        approvedTargets = (try c.decodeIfPresent([String].self, forKey: .approvedTargets)) ?? []
        manualSessionTargets = try c.decodeIfPresent([String].self, forKey: .manualSessionTargets) ?? []
        stagingTargets = try c.decodeIfPresent([String].self, forKey: .stagingTargets) ?? []
        runtimeDetails = (try c.decodeIfPresent([String: JSONValue].self, forKey: .runtimeDetails)) ??
            ((try? c.decodeIfPresent([String: JSONValue].self, forKey: .runtimeState)) ?? [:])
        instances = (try c.decodeIfPresent([ModuleInstanceStatus].self, forKey: .instances)) ?? []
        source = (try c.decodeIfPresent(String.self, forKey: .source)) ?? "ewctl"
    }

    var shortSha256: String {
        guard let sha = dylibSha256, !sha.isEmpty else { return "unavailable" }
        if sha.count <= 16 { return sha }
        return "\(sha.prefix(12))…\(sha.suffix(8))"
    }
}

// Display only. The CLI's `approved` means any target, not the entire module.
struct ModuleApprovalCoverage: Identifiable {
    enum Level { case unapproved, partial, full }

    let module: ModuleDescriptor
    let targets: [String]
    let approvedTargets: Set<String>
    var id: String { module.id }

    init(_ module: ModuleDescriptor, supportsModuleSubcommands: Bool) {
        self.module = module
        var declared = Set<String>()
        targets = module.targets.compactMap { target in
            let id = target.bundleId
            guard !id.isEmpty, !id.contains("*"), !id.contains(where: \.isWhitespace),
                  declared.insert(id).inserted else { return nil }
            return id
        }
        if !supportsModuleSubcommands && module.isDockModule && module.approved && targets == ["com.apple.dock"] {
            approvedTargets = declared
        } else {
            approvedTargets = declared.intersection(module.approvedTargets)
        }
    }

    var level: Level {
        if approvedTargets.isEmpty { return .unapproved }
        return approvedTargets.count == targets.count ? .full : .partial
    }

    var badgeTitle: String {
        switch level {
        case .unapproved: return "Unapproved"
        case .partial: return "Partially approved (\(approvedTargets.count)/\(targets.count))"
        case .full: return "Fully approved"
        }
    }

    func targetLabel(_ target: String) -> String {
        approvedTargets.contains(target) ? "✓ \(target)" : target
    }

    static func summary(_ rows: [Self]) -> String {
        var full = 0, partial = 0, unapproved = 0, enabled = 0
        for row in rows {
            switch row.level {
            case .full: full += 1
            case .partial: partial += 1
            case .unapproved: unapproved += 1
            }
            if row.module.enabled { enabled += 1 }
        }
        return "\(full) fully approved · \(partial) partial · \(unapproved) unapproved · \(enabled) requested on"
    }
}

struct ManualSessionRequest: Sendable {
    let moduleID: String
    let target: String
    let pid: Int
    let sha256: String

    init?(module: ModuleDescriptor, target: String, pidText: String) {
        guard let pid = Int32(pidText), pid > 0, pidText.allSatisfy({ $0.isASCII && $0.isNumber }),
              module.approvedManualSessionTargets.contains(target), let digest = module.fullSHA256 else { return nil }
        self.moduleID = module.id
        self.target = target
        self.pid = Int(pid)
        self.sha256 = digest
    }
}

struct ModuleListReport: Codable, Equatable, Sendable {
    let modules: [ModuleDescriptor]
}

// Declarative module.json manifest stored under ~/.local/share/ExtensionWorkbench/modules/<id>/
struct DeclarativeModuleManifest: Codable, Equatable, Sendable {
    let schemaVersion: Int?
    let id: String
    let name: String?
    let version: String?
    let license: String?
    let abiVersion: Int?
    let entryDylib: String?
    let targets: [ModuleTarget]?
    let capabilities: [String]?
    let conflictPolicy: String?
    let defaultConfig: [String: JSONValue]?
}

// MARK: - Activity Logs & UI Notices

struct LogEntry: Identifiable, Equatable, Sendable {
    let id: Int
    let timestamp: String?
    let level: String
    let summary: String
    let rawLine: String
}

struct BannerNotice: Identifiable, Equatable, Sendable {
    enum Severity { case info, success, warning, error }
    let id = UUID()
    let severity: Severity
    let title: String
    let detail: String
}

// MARK: - Self-Test Input/Output Payloads

struct ParserSelfTestInput: Codable {
    let doctor: JSONValue?
    let status: JSONValue?
    let policy: JSONValue?
    let listModules: JSONValue?
    let rollback: JSONValue?
}
