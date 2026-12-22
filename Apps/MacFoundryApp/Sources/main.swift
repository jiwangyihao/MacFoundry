import AppKit
import Foundation

private func printUsage() {
    let text = """
    Usage: MacFoundry [options]
      --background                  Start menu bar agent without opening main window
      --ensure-approved-observer    Restore an already approved observer in the background; do not start watch
      --observer-report <json_path> Write the observer result to a new file
      --capture-desktop <png_path>  Capture the main display once, write a sibling .json result, and exit
      --capture-directory <dir>     Capture the main display on SIGUSR1
      --smoke-snapshot <png_path>   Non-activating launch, refresh via CLI, render own window PNG, and exit
      --smoke-ui-only               With --smoke-snapshot: draw Manager only, no CLI or checks; optional --smoke-tab/--smoke-report
      --smoke-report <json_path>    Optional JSON smoke report output path
      --smoke-tab <tab>             Tab to render in smoke mode: environment | modules | ecosystem | activity
      --smoke-hold-seconds <sec>    Keep live non-activating window open N seconds for external AX checks
      --selftest-parse <json_path>  Offline Codable/bridge parser self-test against a JSON fixture (no GUI)
      --selftest-resolve            Print CLI/root paths, app/runtime versions and refusal reason (no GUI or CLI execution)
      --help, -h                    Show this help text
    """
    print(text)
    #if MF_READING_WIDTH
    print("  --check-reading-width         Check the built-in ABI v1 plugin without Accessibility access")
    print("  --inspect-document-window PID /absolute/document.txt|pdf  Read TextEdit/Preview window JSON using existing Accessibility access")
    print("  --reading-width-textedit PID /absolute/document.txt WIDTH_PT (480-4096); blank Return restores")
    print("  --reading-width-preview PID /absolute/document.pdf WIDTH_PT (480-4096); blank Return restores")
    #endif
}

private func runResolveSelfTest(bridge: EwctlBridge = EwctlBridge()) -> Int32 {
    let outObj: [String: Any] = [
        "ok": bridge.cliPath != nil,
        "cliPath": bridge.cliPath?.path ?? "",
        "cliName": bridge.cliPath?.lastPathComponent ?? "",
        "repoRoot": bridge.repoRoot?.path ?? "",
        "isolated": bridge.isIsolatedStateMode,
        "appVersion": bridge.resolution.appVersion ?? "",
        "runtimeVersion": bridge.resolution.runtimeVersion ?? "",
        "runtimeStatus": bridge.resolution.status,
        "runtimeReason": bridge.resolution.error ?? "",
    ]
    if let data = try? JSONSerialization.data(withJSONObject: outObj, options: [.sortedKeys]) {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([0x0a]))
    }
    return bridge.cliPath != nil ? 0 : 1
}

private func runParserSelfTest(path: String) -> Int32 {
    let url = URL(fileURLWithPath: path)
    do {
        let data = try Data(contentsOf: url)
        let input = try JSONDecoder().decode(ParserSelfTestInput.self, from: data)
        let encoder = JSONEncoder()
        let decoder = JSONDecoder()

        var doctor: DoctorReport? = nil
        if let v = input.doctor, v != .null {
            doctor = try decoder.decode(DoctorReport.self, from: try encoder.encode(v))
        }
        var status: ServiceStatusReport? = nil
        if let v = input.status, v != .null {
            status = try decoder.decode(ServiceStatusReport.self, from: try encoder.encode(v))
        }
        var policy: PolicyReport? = nil
        if let v = input.policy, v != .null {
            policy = try decoder.decode(PolicyReport.self, from: try encoder.encode(v))
        }
        var moduleList: ModuleListReport? = nil
        if let v = input.listModules, v != .null {
            moduleList = try decoder.decode(ModuleListReport.self, from: try encoder.encode(v))
        }
        var rollback: RollbackReport? = nil
        if let v = input.rollback, v != .null {
            rollback = try decoder.decode(RollbackReport.self, from: try encoder.encode(v))
        }

        let synthesized = EwctlBridge.synthesizeLegacyModules(doctor: doctor, status: status, policy: policy)
        let badgeNormal = EwctlBridge.computeBadgeState(doctor: doctor, status: status, safeModeTriggered: false, isStale: false)
        let badgeSafe = EwctlBridge.computeBadgeState(doctor: doctor, status: status, safeModeTriggered: true, isStale: false)

        let summary: [String: Any] = [
            "ok": true,
            "badgeState": badgeNormal.rawValue,
            "safeModeBadgeState": badgeSafe.rawValue,
            "doctorCheckCount": doctor?.checks.count ?? 0,
            "doctorEnvironmentReady": doctor?.environmentReady ?? false,
            "statusLoaded": status != nil,
            "policyHideDebounceMs": policy?.hideDebounceMs ?? -1,
            "moduleCount": moduleList?.modules.count ?? 0,
            "synthesizedLegacyModuleCount": synthesized.count,
            "rollbackVerified": rollback.map { $0.verificationFailure == nil } ?? false,
            "rollbackStepCount": rollback?.steps.count ?? 0,
        ]
        let out = try JSONSerialization.data(withJSONObject: summary, options: [.sortedKeys])
        FileHandle.standardOutput.write(out)
        FileHandle.standardOutput.write(Data([0x0a]))
        return 0
    } catch {
        let errObj: [String: Any] = ["ok": false, "error": error.localizedDescription]
        if let out = try? JSONSerialization.data(withJSONObject: errObj, options: [.sortedKeys]) {
            FileHandle.standardError.write(out)
            FileHandle.standardError.write(Data([0x0a]))
        }
        return 1
    }
}

let args = Array(CommandLine.arguments.dropFirst())
if args.contains(where: { $0.hasPrefix("--inspect-document-window") }) {
    #if MF_READING_WIDTH
    if args.first == "--inspect-document-window" { exit(MFInspectDocumentWindow()) }
    #endif
    fputs("Expected --inspect-document-window first in a signed Manager build.\n", stderr)
    exit(2)
}
if args.contains(where: { $0.hasPrefix("--reading-width") || $0.hasPrefix("--check-reading-width") }) {
    #if MF_READING_WIDTH
    if args == ["--check-reading-width"] {
        exit(MFCheckReadingWidth())
    }
    if args.first == "--reading-width-preview" {
        exit(ReadingWidthPreview.run())
    }
    if args.first == "--reading-width-textedit" {
        exit(MFReadingWidth("TextEdit"))
    }
    #endif
    fputs("Expected a supported Reading Width command first in a signed Manager build.\n", stderr)
    exit(2)
}
if args.contains(UIOnlySnapshot.flag) {
    guard let snapshot = UIOnlySnapshot(arguments: args) else {
        fputs("Expected --smoke-ui-only --smoke-snapshot <png> [--smoke-tab <tab>] [--smoke-report <json>]\n", stderr)
        exit(2)
    }
    exit(MainActor.assumeIsolated { snapshot.render() })
}

var smokeOptions = SmokeOptions()
var selfTestPath: String? = nil
var selfTestResolve = false
var i = 0
if args.contains(where: { ["--ensure-approved-observer", "--observer-report", "--capture-desktop", "--capture-directory"].contains($0) }) {
    guard let options = SmokeOptions(operatorArguments: args) else {
        fputs("Expected --capture-desktop PNG alone, or [--background] [--ensure-approved-observer [--observer-report PATH]] [--capture-directory DIR]\n", stderr)
        exit(2)
    }
    smokeOptions = options
    i = args.count
}
while i < args.count {
    let arg = args[i]
    switch arg {
    case "--help", "-h":
        printUsage()
        exit(0)
    case "--background":
        smokeOptions.backgroundOnly = true
    case "--smoke-snapshot":
        guard i + 1 < args.count else { fputs("Missing value for --smoke-snapshot\n", stderr); exit(2) }
        i += 1
        smokeOptions.smokeSnapshotPath = args[i]
    case "--smoke-report":
        guard i + 1 < args.count else { fputs("Missing value for --smoke-report\n", stderr); exit(2) }
        i += 1
        smokeOptions.smokeReportPath = args[i]
    case "--smoke-tab":
        guard i + 1 < args.count else { fputs("Missing value for --smoke-tab\n", stderr); exit(2) }
        i += 1
        guard let tab = WorkbenchTab(smokeName: args[i]) else {
            fputs("Unknown --smoke-tab value\n", stderr); exit(2)
        }
        smokeOptions.smokeTab = tab
    case "--smoke-hold-seconds":
        guard i + 1 < args.count, let v = Double(args[i + 1]), v >= 0 else {
            fputs("Invalid --smoke-hold-seconds value\n", stderr)
            exit(2)
        }
        i += 1
        smokeOptions.smokeHoldSeconds = v
    case "--selftest-parse":
        guard i + 1 < args.count else { fputs("Missing value for --selftest-parse\n", stderr); exit(2) }
        i += 1
        selfTestPath = args[i]
    case "--selftest-resolve":
        selfTestResolve = true
    default:
        break
    }
    i += 1
}

if selfTestResolve {
    exit(runResolveSelfTest())
}

if let path = selfTestPath {
    exit(runParserSelfTest(path: path))
}

MainActor.assumeIsolated {
    let app = NSApplication.shared
    let store = WorkbenchStore()
    if let reason = store.bridge.resolution.error {
        store.banner = BannerNotice(severity: .warning, title: "Runtime unavailable / 运行时不可用", detail: reason)
    }
    let delegate = WorkbenchAppDelegate(smokeOptions: smokeOptions, store: store)
    app.delegate = delegate
    withExtendedLifetime(delegate) {
        app.run()
    }
}
