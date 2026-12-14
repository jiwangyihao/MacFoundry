import Foundation

// Strictly ordinary-user CLI bridge for MacFoundry (modern successor to MacForge).
// Prefers Scripts/macfoundry (MF_CLI_PATH / MF_REPO_ROOT) and falls back cleanly
// to Scripts/ewctl (EW_CLI_PATH / EW_REPO_ROOT). Never elevates privileges or hardcodes personal paths.

struct CLIExecutionResult: Sendable {
    let exitCode: Int32
    let stdout: String
    let stderr: String
    let commandLine: [String]
}

final class EwctlBridge: @unchecked Sendable {
    let cliPath: URL?
    let repoRoot: URL?
    let environment: [String: String]

    init(environment: [String: String] = ProcessInfo.processInfo.environment, bundleURL: URL = Bundle.main.bundleURL) {
        self.environment = environment
        let resolved = EwctlBridge.resolvePaths(environment: environment, bundleURL: bundleURL)
        self.cliPath = resolved.cli
        self.repoRoot = resolved.repoRoot
    }

    private static func envValue(_ keys: [String], in env: [String: String]) -> String? {
        for key in keys {
            if let raw = env[key]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
                return raw
            }
        }
        return nil
    }

    private static func homeDir(in env: [String: String], fm: FileManager) -> URL {
        if let raw = env["HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
            return URL(fileURLWithPath: raw)
        }
        return fm.homeDirectoryForCurrentUser
    }

    private static func findCliUnder(root: URL, fm: FileManager) -> URL? {
        for rel in ["Scripts/macfoundry", "Scripts/ewctl"] {
            let cand = root.appendingPathComponent(rel)
            if fm.isExecutableFile(atPath: cand.path) {
                return cand
            }
        }
        return nil
    }

    static func resolvePaths(environment: [String: String], bundleURL: URL) -> (cli: URL?, repoRoot: URL?) {
        let fm = FileManager.default
        let home = homeDir(in: environment, fm: fm)

        if let explicitCli = envValue(["MF_CLI_PATH", "EW_CLI_PATH"], in: environment) {
            let url = URL(fileURLWithPath: explicitCli)
            if fm.isExecutableFile(atPath: url.path) {
                let root = resolveRepoRoot(explicit: envValue(["MF_REPO_ROOT", "EW_REPO_ROOT"], in: environment), fallbackFromCli: url, home: home, fm: fm)
                return (url, root)
            }
        }

        if let explicitRoot = envValue(["MF_REPO_ROOT", "EW_REPO_ROOT"], in: environment) {
            let rootUrl = URL(fileURLWithPath: explicitRoot)
            if let found = findCliUnder(root: rootUrl, fm: fm) {
                return (found, rootUrl)
            }
        }

        // (a) Embedded runtime inside MacFoundry.app/Contents/Resources/runtime
        let bundledRuntime = bundleURL.standardizedFileURL.appendingPathComponent("Contents/Resources/runtime")
        if let found = findCliUnder(root: bundledRuntime, fm: fm) {
            return (found, bundledRuntime)
        }

        var cursor = bundleURL.standardizedFileURL.deletingLastPathComponent()
        for _ in 0..<8 {
            if let found = findCliUnder(root: cursor, fm: fm) {
                return (found, cursor)
            }
            let parent = cursor.deletingLastPathComponent()
            if parent.path == cursor.path { break }
            cursor = parent
        }

        var cwd = URL(fileURLWithPath: fm.currentDirectoryPath).standardizedFileURL
        for _ in 0..<6 {
            if let found = findCliUnder(root: cwd, fm: fm) {
                return (found, cwd)
            }
            let parent = cwd.deletingLastPathComponent()
            if parent.path == cwd.path { break }
            cwd = parent
        }

        // (b) Standard user production runtime: ~/.local/share/MacFoundry/runtime/Scripts/macfoundry
        let stdRuntime = home.appendingPathComponent(".local/share/MacFoundry/runtime")
        if let found = findCliUnder(root: stdRuntime, fm: fm) {
            return (found, stdRuntime)
        }

        // (c) Standard installed CLI shims / Homebrew symlinks (dereferenced to real runtime root)
        let binCandidates: [URL] = [
            home.appendingPathComponent(".local/bin/macfoundry"),
            URL(fileURLWithPath: "/opt/homebrew/bin/macfoundry"),
            URL(fileURLWithPath: "/usr/local/bin/macfoundry"),
            home.appendingPathComponent(".local/bin/ewctl"),
            URL(fileURLWithPath: "/opt/homebrew/bin/ewctl"),
            URL(fileURLWithPath: "/usr/local/bin/ewctl"),
        ]
        for cand in binCandidates {
            if fm.isExecutableFile(atPath: cand.path) {
                let root = resolveRepoRoot(explicit: envValue(["MF_REPO_ROOT", "EW_REPO_ROOT"], in: environment), fallbackFromCli: cand, home: home, fm: fm)
                return (cand, root)
            }
        }

        let fallbackRoot = envValue(["MF_REPO_ROOT", "EW_REPO_ROOT"], in: environment).map { URL(fileURLWithPath: $0) }
        return (nil, fallbackRoot)
    }

    private static func resolveRepoRoot(explicit: String?, fallbackFromCli cli: URL, home: URL, fm: FileManager) -> URL {
        if let e = explicit, !e.isEmpty {
            return URL(fileURLWithPath: e)
        }
        let resolvedCli = cli.resolvingSymlinksInPath().standardizedFileURL
        let scriptsDir = resolvedCli.deletingLastPathComponent()
        if scriptsDir.lastPathComponent == "Scripts" {
            return scriptsDir.deletingLastPathComponent()
        }
        let stdRuntime = home.appendingPathComponent(".local/share/MacFoundry/runtime")
        if fm.fileExists(atPath: stdRuntime.path) {
            return stdRuntime
        }
        return scriptsDir
    }

    var stateDirURL: URL {
        if let explicit = EwctlBridge.envValue(["MF_STATE_DIR", "EW_STATE_DIR"], in: environment) {
            return URL(fileURLWithPath: explicit)
        }
        if let store = EwctlBridge.envValue(["MF_STATE_PATH", "EW_STATE_PATH"], in: environment) {
            return URL(fileURLWithPath: store).deletingLastPathComponent()
        }
        let fm = FileManager.default
        let home = EwctlBridge.homeDir(in: environment, fm: fm)
        let mfDir = home.appendingPathComponent(".config/MacFoundry")
        let legacyDir = home.appendingPathComponent(".config/ExtensionWorkbench")
        if fm.fileExists(atPath: mfDir.path) || !fm.fileExists(atPath: legacyDir.path) {
            return mfDir
        }
        return legacyDir
    }

    var logDirURL: URL {
        if let explicit = EwctlBridge.envValue(["MF_LOG_DIR", "EW_LOG_DIR"], in: environment) {
            return URL(fileURLWithPath: explicit)
        }
        let fm = FileManager.default
        let home = EwctlBridge.homeDir(in: environment, fm: fm)
        let mfLogs = home.appendingPathComponent("Library/Logs/MacFoundry")
        let legacyLogs = home.appendingPathComponent("Library/Logs/ExtensionWorkbench")
        if fm.fileExists(atPath: mfLogs.path) || !fm.fileExists(atPath: legacyLogs.path) {
            return mfLogs
        }
        return legacyLogs
    }

    var modulesDirURL: URL {
        if let explicit = EwctlBridge.envValue(["MF_MODULES_DIR", "EW_MODULES_DIR"], in: environment) {
            return URL(fileURLWithPath: explicit)
        }
        let fm = FileManager.default
        let home = EwctlBridge.homeDir(in: environment, fm: fm)
        let mfMods = home.appendingPathComponent(".local/share/MacFoundry/modules")
        let legacyMods = home.appendingPathComponent(".local/share/ExtensionWorkbench/modules")
        if fm.fileExists(atPath: mfMods.path) || !fm.fileExists(atPath: legacyMods.path) {
            return mfMods
        }
        return legacyMods
    }

    var isIsolatedStateMode: Bool {
        EwctlBridge.envValue(["MF_STATE_PATH", "EW_STATE_PATH", "MF_POLICY_PATH", "EW_POLICY_PATH", "MF_MODULES_DIR", "EW_MODULES_DIR"], in: environment) != nil
    }

    private func isolationFlags() -> [String] {
        var flags: [String] = []
        if let repo = repoRoot {
            flags += ["--repo-root", repo.path]
        }
        if let store = EwctlBridge.envValue(["MF_STATE_PATH", "EW_STATE_PATH"], in: environment) {
            flags += ["--store", store]
            if EwctlBridge.envValue(["MF_STATE_DIR", "EW_STATE_DIR"], in: environment) == nil {
                flags += ["--state-dir", URL(fileURLWithPath: store).deletingLastPathComponent().path]
            }
        }
        if let stateDir = EwctlBridge.envValue(["MF_STATE_DIR", "EW_STATE_DIR"], in: environment) {
            flags += ["--state-dir", stateDir]
        }
        if let policy = EwctlBridge.envValue(["MF_POLICY_PATH", "EW_POLICY_PATH"], in: environment) {
            flags += ["--policy-file", policy]
        }
        if let logDir = EwctlBridge.envValue(["MF_LOG_DIR", "EW_LOG_DIR"], in: environment) {
            flags += ["--log-dir", logDir]
        }
        if let laDir = EwctlBridge.envValue(["MF_LAUNCH_AGENTS_DIR", "EW_LAUNCH_AGENTS_DIR"], in: environment) {
            flags += ["--launch-agents-dir", laDir]
        }
        if let py = EwctlBridge.envValue(["MF_VENV_PYTHON", "EW_VENV_PYTHON"], in: environment) {
            flags += ["--python", py]
        }
        if let modsDir = EwctlBridge.envValue(["MF_MODULES_DIR", "EW_MODULES_DIR"], in: environment) {
            flags += ["--modules-dir", modsDir]
        }
        return flags
    }

    func runEwctl(subcommand: [String], timeout: TimeInterval = 20.0) async -> CLIExecutionResult {
        guard let cli = cliPath else {
            return CLIExecutionResult(
                exitCode: 127,
                stdout: "",
                stderr: "CLI not found (checked Scripts/macfoundry and Scripts/ewctl). Set MF_CLI_PATH or MF_REPO_ROOT.",
                commandLine: subcommand
            )
        }
        let args = subcommand + ["--json"] + isolationFlags()
        return await runProcess(executable: cli, arguments: args, timeout: timeout)
    }

    func runProcess(executable: URL, arguments: [String], timeout: TimeInterval = 20.0) async -> CLIExecutionResult {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let proc = Process()
                proc.executableURL = executable
                proc.arguments = arguments
                proc.environment = self.environment

                let outPipe = Pipe()
                let errPipe = Pipe()
                proc.standardOutput = outPipe
                proc.standardError = errPipe
                proc.standardInput = FileHandle.nullDevice

                let group = DispatchGroup()
                var outData = Data()
                var errData = Data()

                group.enter()
                DispatchQueue.global(qos: .utility).async {
                    outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                    group.leave()
                }
                group.enter()
                DispatchQueue.global(qos: .utility).async {
                    errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                    group.leave()
                }

                do {
                    try proc.run()
                } catch {
                    continuation.resume(returning: CLIExecutionResult(
                        exitCode: 127,
                        stdout: "",
                        stderr: error.localizedDescription,
                        commandLine: [executable.path] + arguments
                    ))
                    return
                }

                let deadline = DispatchTime.now() + timeout
                let waiter = DispatchSemaphore(value: 0)
                proc.terminationHandler = { _ in waiter.signal() }
                if waiter.wait(timeout: deadline) == .timedOut {
                    proc.terminate()
                    _ = waiter.wait(timeout: .now() + 2.0)
                }
                _ = group.wait(timeout: .now() + 3.0)

                let stdout = String(data: outData, encoding: .utf8) ?? ""
                let stderr = String(data: errData, encoding: .utf8) ?? ""
                continuation.resume(returning: CLIExecutionResult(
                    exitCode: proc.terminationStatus,
                    stdout: stdout,
                    stderr: stderr,
                    commandLine: [executable.path] + arguments
                ))
            }
        }
    }

    func fetchDoctor() async -> Result<DoctorReport, Error> {
        let res = await runEwctl(subcommand: ["doctor"], timeout: 20.0)
        return decodeJSON(DoctorReport.self, from: res)
    }

    func fetchStatus() async -> Result<ServiceStatusReport, Error> {
        let res = await runEwctl(subcommand: ["status"], timeout: 15.0)
        return decodeJSON(ServiceStatusReport.self, from: res)
    }

    func fetchPolicy() async -> Result<PolicyReport, Error> {
        let res = await runEwctl(subcommand: ["policy", "show"], timeout: 10.0)
        return decodeJSON(PolicyReport.self, from: res)
    }

    func updatePolicy(
        mode: String?,
        protectDefaults: Bool?,
        hideDebounceMs: Int?,
        addExclude: [String],
        removeExclude: [String]
    ) async -> Result<PolicyReport, Error> {
        var cmd = ["policy", "set"]
        if let mode { cmd += ["--mode", mode] }
        if let protectDefaults { cmd += ["--protect-defaults", protectDefaults ? "true" : "false"] }
        if let hideDebounceMs { cmd += ["--hide-debounce-ms", String(hideDebounceMs)] }
        for b in addExclude { cmd += ["--add-exclude", b] }
        for b in removeExclude { cmd += ["--remove-exclude", b] }
        let res = await runEwctl(subcommand: cmd, timeout: 15.0)
        return decodeJSON(PolicyReport.self, from: res)
    }

    func enableService(note: String = "MacFoundry.app") async -> CLIExecutionResult {
        await runEwctl(subcommand: ["enable", "--note", note], timeout: 30.0)
    }

    func disableService(note: String = "MacFoundry.app") async -> CLIExecutionResult {
        await runEwctl(subcommand: ["disable", "--note", note], timeout: 25.0)
    }

    func rollbackService() async -> Result<RollbackReport, Error> {
        let res = await runEwctl(subcommand: ["rollback"], timeout: 30.0)
        return decodeJSON(RollbackReport.self, from: res)
    }

    enum ModuleListResult: Sendable {
        case live([ModuleDescriptor])
        case unsupportedSubcommand
        case failed(String)
    }

    func fetchModulesList() async -> ModuleListResult {
        let res = await runEwctl(subcommand: ["list-modules"], timeout: 15.0)
        if let data = res.stdout.data(using: .utf8),
           let parsed = try? JSONDecoder().decode(ModuleListReport.self, from: data) {
            return .live(parsed.modules)
        }
        let combined = (res.stderr + "\n" + res.stdout).lowercased()
        if res.exitCode == 2 && (combined.contains("invalid choice") || combined.contains("unrecognized") || combined.contains("usage:")) {
            return .unsupportedSubcommand
        }
        return .failed(res.stderr.isEmpty ? "exit \(res.exitCode)" : res.stderr.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    func approveModule(id: String, target: String?) async -> CLIExecutionResult {
        var cmd = ["approve", id]
        if let target, !target.isEmpty { cmd += ["--target", target] }
        return await runEwctl(subcommand: cmd, timeout: 15.0)
    }

    func revokeModule(id: String) async -> CLIExecutionResult {
        await runEwctl(subcommand: ["revoke", id], timeout: 15.0)
    }

    func toggleModule(id: String, on: Bool) async -> CLIExecutionResult {
        await runEwctl(subcommand: ["toggle-module", id, on ? "--on" : "--off"], timeout: 20.0)
    }

    func setModuleConfig(id: String, configJSON: String) async -> CLIExecutionResult {
        await runEwctl(subcommand: ["module-config", id, "--set-json", configJSON], timeout: 15.0)
    }

    func sampleProcessCPU(pid: Int) async -> Double? {
        guard pid > 0 else { return nil }
        let res = await runProcess(executable: URL(fileURLWithPath: "/bin/ps"), arguments: ["-p", String(pid), "-o", "%cpu="], timeout: 3.0)
        guard res.exitCode == 0 else { return nil }
        return Double(res.stdout.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    func scanInstalledModuleManifests() -> [ModuleDescriptor] {
        let fm = FileManager.default
        let root = modulesDirURL
        guard let dirs = try? fm.contentsOfDirectory(at: root, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) else {
            return []
        }
        var found: [ModuleDescriptor] = []
        for dir in dirs.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) {
            let manifestURL = dir.appendingPathComponent("module.json")
            guard let data = try? Data(contentsOf: manifestURL),
                  let manifest = try? JSONDecoder().decode(DeclarativeModuleManifest.self, from: data) else {
                continue
            }
            var config: [String: JSONValue] = manifest.defaultConfig ?? [:]
            let cfgURL = dir.appendingPathComponent("config.json")
            if let cfgData = try? Data(contentsOf: cfgURL),
               let parsedCfg = try? JSONDecoder().decode([String: JSONValue].self, from: cfgData) {
                config = parsedCfg
            }
            var runtimeState: String? = nil
            let stURL = dir.appendingPathComponent("state.json")
            if let stData = try? Data(contentsOf: stURL),
               let parsedSt = try? JSONDecoder().decode([String: JSONValue].self, from: stData) {
                runtimeState = parsedSt["state"]?.stringValue
            }
            found.append(ModuleDescriptor(
                id: manifest.id,
                name: manifest.name ?? manifest.id,
                version: manifest.version ?? "0.1.0",
                license: manifest.license ?? "MPL-2.0",
                targets: manifest.targets ?? [],
                capabilities: manifest.capabilities ?? [],
                dylibSha256: nil,
                approved: false,
                enabled: false,
                installedPath: dir.path,
                config: config,
                runtimeState: runtimeState ?? "installed (fail-closed)",
                source: "local-modules-dir"
            ))
        }
        return found
    }

    static func synthesizeLegacyModules(doctor: DoctorReport?, status: ServiceStatusReport?, policy: PolicyReport?) -> [ModuleDescriptor] {
        let admCheck = doctor?.checks.first(where: { $0.name == "admission" })?.details
        let probeDec = admCheck?["probeDecision"]?.objectValue
        let dylibDec = admCheck?["dylibDecision"]?.objectValue

        let dylibSha = dylibDec?["actualSha256"]?.stringValue ?? dylibDec?["approvedSha256"]?.stringValue
        let probeSha = probeDec?["actualSha256"]?.stringValue ?? probeDec?["approvedSha256"]?.stringValue

        let dylibApproved = (dylibDec?["gate2ModuleApproved"]?.boolValue) ?? (status?.admission.dylibAllowed ?? false)
        let probeApproved = (probeDec?["gate2ModuleApproved"]?.boolValue) ?? (status?.admission.probeAllowed ?? false)
        let daemonLoaded = status?.daemon.loaded ?? false

        var sharedConfig: [String: JSONValue] = [
            "mode": .string(policy?.mode ?? status?.policy.mode ?? "all_non_pinned"),
            "protect_defaults": .bool(policy?.protectDefaults ?? status?.policy.protectDefaults ?? true),
            "hide_debounce_ms": .int(policy?.hideDebounceMs ?? status?.policy.hideDebounceMs ?? 250),
        ]
        if let excludes = policy?.excludeBundles {
            sharedConfig["exclude_bundles"] = .array(excludes.map { .string($0) })
        }

        return [
            ModuleDescriptor(
                id: "dock-zero-slot-dylib",
                name: "Dock Zero-Slot Native Module",
                version: "0.2.0",
                license: "MPL-2.0",
                targets: [ModuleTarget(bundleId: "com.apple.dock", minOsVersion: "14.0")],
                capabilities: ["observe", "hook_layout", "config_ipc"],
                dylibSha256: dylibSha,
                approved: dylibApproved,
                enabled: daemonLoaded && dylibApproved,
                installedPath: "build/dock-zero-slot/libew_dock_zero_slot_arm64e.dylib",
                config: sharedConfig,
                runtimeState: daemonLoaded ? "active" : "disabled",
                source: "legacy-fallback"
            ),
            ModuleDescriptor(
                id: "dock-zero-slot-probe",
                name: "Dock Zero-Slot Controller Probe",
                version: "0.2.0",
                license: "MPL-2.0",
                targets: [ModuleTarget(bundleId: "com.apple.dock", minOsVersion: "14.0")],
                capabilities: ["observe", "hook_readonly", "config_ipc"],
                dylibSha256: probeSha,
                approved: probeApproved,
                enabled: daemonLoaded && probeApproved,
                installedPath: "Verification/DockZeroSlot/DockZeroSlotProbe.js",
                config: sharedConfig,
                runtimeState: daemonLoaded ? "active" : "disabled",
                source: "legacy-fallback"
            ),
        ]
    }

    func discoverLogFiles() -> [URL] {
        let fm = FileManager.default
        var urls: [URL] = []
        var seenPaths = Set<String>()

        if let stateItems = try? fm.contentsOfDirectory(at: stateDirURL, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) {
            for item in stateItems where item.lastPathComponent.hasSuffix(".events.jsonl") || item.lastPathComponent == "events.jsonl" {
                if seenPaths.insert(item.path).inserted { urls.append(item) }
            }
        }

        var candidateLogDirs: [URL] = [logDirURL]
        if EwctlBridge.envValue(["MF_LOG_DIR", "EW_LOG_DIR"], in: environment) == nil {
            let home = fm.homeDirectoryForCurrentUser
            for sub in ["Library/Logs/MacFoundry", "Library/Logs/ExtensionWorkbench"] {
                let d = home.appendingPathComponent(sub)
                if !candidateLogDirs.contains(d) { candidateLogDirs.append(d) }
            }
        }
        for dir in candidateLogDirs {
            if let logItems = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) {
                for item in logItems where item.pathExtension == "log" || item.lastPathComponent.hasSuffix(".jsonl") {
                    if seenPaths.insert(item.path).inserted { urls.append(item) }
                }
            }
        }
        return urls.sorted { $0.lastPathComponent < $1.lastPathComponent }
    }

    func readLogEntries(from url: URL, maxLines: Int = 200) -> [LogEntry] {
        guard let raw = try? String(contentsOf: url, encoding: .utf8) else { return [] }
        let allLines = raw.components(separatedBy: .newlines).filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
        let slice = allLines.suffix(maxLines)
        var entries: [LogEntry] = []
        for (idx, line) in slice.enumerated() {
            if line.hasPrefix("{"),
               let data = line.data(using: .utf8),
               let obj = try? JSONDecoder().decode([String: JSONValue].self, from: data) {
                let ts = obj["timestampUTC"]?.stringValue ?? obj["ts"]?.stringValue ?? obj["at"]?.stringValue
                let event = obj["event"]?.stringValue ?? obj["action"]?.stringValue ?? "event"
                let dec = obj["decisionCode"]?.stringValue ?? obj["decision"]?.stringValue
                let level = (event.contains("fail") || event.contains("error") || event.contains("denied") || event.contains("circuit")) ? "WARN" : "INFO"
                let summary = dec != nil ? "\(event) (\(dec!))" : event
                entries.append(LogEntry(id: idx, timestamp: ts, level: level, summary: summary, rawLine: line))
            } else {
                let lower = line.lowercased()
                let level = (lower.contains("error") || lower.contains("traceback") || lower.contains("exception")) ? "ERROR" : (lower.contains("warn") ? "WARN" : "INFO")
                entries.append(LogEntry(id: idx, timestamp: nil, level: level, summary: line, rawLine: line))
            }
        }
        return entries
    }

    func decodeJSON<T: Decodable>(_ type: T.Type, from res: CLIExecutionResult) -> Result<T, Error> {
        let trimmed = res.stdout.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let data = trimmed.data(using: .utf8) else {
            let msg = res.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
            return .failure(NSError(
                domain: "MacFoundryBridge",
                code: Int(res.exitCode),
                userInfo: [NSLocalizedDescriptionKey: msg.isEmpty ? "Empty stdout (exit \(res.exitCode))" : msg]
            ))
        }
        do {
            let decoded = try JSONDecoder().decode(type, from: data)
            return .success(decoded)
        } catch {
            return .failure(error)
        }
    }

    static func computeBadgeState(doctor: DoctorReport?, status: ServiceStatusReport?, safeModeTriggered: Bool) -> ManagerBadgeState {
        if safeModeTriggered {
            return .safeMode
        }
        if let st = status, (st.admission.corrupt || st.policy.corrupt) {
            return .envWarning
        }
        if let doc = doctor, !doc.environmentReady {
            return .envWarning
        }
        if let st = status, st.launchctl.loaded && st.daemon.loaded && st.admission.envOptIn {
            return .active
        }
        return .disabled
    }
}
