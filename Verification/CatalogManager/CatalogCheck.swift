// This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import AppKit
import SwiftUI

@main
struct CatalogCheck {
    struct Failure: LocalizedError {
        let errorDescription: String?
        init(_ message: String) { errorDescription = message }
    }

    @MainActor static func main() async {
        do {
            try await run()
        } catch {
            FileHandle.standardError.write(Data("Catalog check failed: \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }

    @MainActor static func run() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let scratch = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
        let catalog = try EcosystemCatalog.load()
        let all = catalog.entries
        var filter = CatalogFilter(query: "captainFullscreen")
        guard all.filter(filter.matches).map(\.name) == ["_fullscreenER"] else { throw Failure("alias") }
        filter = CatalogFilter(query: "me.inket", source: "inket/GlobalNoWindow", host: "AppKit",
                               priority: "P0", license: "GPL-3.0-or-later")
        guard Set(all.filter(filter.matches).map(\.name)) == ["GlobalNoWindowIcon", "GlobalNoWindowTitle"] else {
            throw Failure("combined search")
        }
        filter.host = "com.apple.Terminal"
        guard all.filter(filter.matches).isEmpty else { throw Failure("host filter") }
        filter = CatalogFilter(query: "Mousecape")
        guard !all.filter(filter.matches).contains(where: { $0.name == "Mousecape" }) else { throw Failure("exclusion") }
        filter.showExcluded = true
        guard let excluded = all.filter(filter.matches).first(where: { $0.name == "Mousecape" }),
              NativeCatalogPackage.resolve(excluded, repoRoot: root) == nil else { throw Failure("excluded package") }
        let absent = Data(#"{"bundleId":"org.example.Editor","approved":false,"state":"host_absent","activeHooks":0}"#.utf8)
        let status = try JSONDecoder().decode(ModuleInstanceStatus.self, from: absent)
        guard status.pid == nil, status.processStart == nil, !status.approved else { throw Failure("absent host") }
        let reports = Data(#"""
        [{"bundleId":"org.example.Editor","pid":42,"approved":true,"state":"active","activeHooks":1},
         {"bundleId":"org.example.Editor","pid":0,"processStart":"123","approved":true,"state":"active","activeHooks":2},
         {"bundleId":"org.example.Editor","pid":42,"processStart":" ","approved":true,"state":"active","activeHooks":1},
         {"bundleId":"org.example.Editor","pid":42,"processStart":"123","approved":true,"state":"active","activeHooks":3}]
        """#.utf8)
        let decoded = try JSONDecoder().decode([ModuleInstanceStatus].self, from: reports)
        guard decoded.prefix(3).allSatisfy({ $0.state == "identity_missing" && $0.activeHooks == 0 }),
              decoded.last?.state == "active", decoded.last?.activeHooks == 3 else { throw Failure("identity gate") }
        let packages = all.compactMap { NativeCatalogPackage.resolve($0, repoRoot: root) }
        let required = ProcessInfo.processInfo.environment["MF_CATALOG_REQUIRE_PACKAGE"] == "1"
        let associations = all.compactMap(\.native)
        let expected = Set(associations.filter { $0.verification?.binarySHA256 != nil }.map(\.id))
        let matched = Set(packages.filter { $0.status == .verified }.map(\.id))
        guard matched.isSubset(of: expected) else {
            throw Failure("Verified without evidence: \(matched.subtracting(expected).sorted())")
        }
        if required && matched != expected {
            throw Failure("Missing, undecodable or mismatched packages: \(expected.subtracting(matched).sorted())")
        }
        print("Fixture-matched (\(matched.count)): \(matched.sorted())")
        print("No current binary hash evidence: \(associations.filter { $0.verification?.binarySHA256 == nil }.map(\.id).sorted())")
        // The rebuilt title module has fixture evidence, not the old image's direct App checks.
        let directChecks = Set(["com.macfoundry.no-shadows", "com.macfoundry.window-icon-hider"])
        for package in packages {
            let hosts = package.directSDKHosts
            if directChecks.contains(package.id) && package.status == .verified {
                guard hosts.count == 2, hosts.allSatisfy({ $0.steps == 13 }),
                      hosts.first(where: { $0.bundleId == "com.apple.TextEdit" })?.proxyHiddenAtBaseline == false,
                      hosts.first(where: { $0.bundleId == "com.apple.Preview" })?.proxyHiddenAtBaseline == true
                else { throw Failure("Missing direct SDK evidence: \(package.id)") }
            } else if !hosts.isEmpty {
                throw Failure("Unverified host scope: \(package.id)")
            }
        }
        guard let item = packages.first(where: { $0.id == "com.macfoundry.no-shadows" }) else {
            throw Failure("first-batch association missing")
        }
        let fm = FileManager.default
        let isolated = scratch.appendingPathComponent("isolated")
        let source = isolated.appendingPathComponent("Modules/NoShadows")
        let build = isolated.appendingPathComponent("build/classic-window-modules/NoShadows")
        try fm.createDirectory(at: source, withIntermediateDirectories: true)
        let newer = source.appendingPathComponent("module.json")
        let sourceData = try Data(contentsOf: root.appendingPathComponent("Modules/NoShadows/module.json"))
        var updated = try JSONSerialization.jsonObject(with: sourceData) as! [String: Any]
        updated.removeValue(forKey: "description")
        try JSONSerialization.data(withJSONObject: updated).write(to: newer)
        guard let sourceOnly = NativeCatalogPackage.resolve(item.entry, repoRoot: isolated),
              sourceOnly.status == .sourceOnly, sourceOnly.manifest.description == nil,
              sourceOnly.directSDKHosts.isEmpty else {
            throw Failure("source-only manifest without description was dropped or given invented text")
        }
        try fm.createDirectory(at: build, withIntermediateDirectories: true)
        guard NativeCatalogPackage.resolve(item.entry, repoRoot: isolated)?.status == .invalid else {
            throw Failure("incomplete package")
        }
        guard item.status == .verified else {
            print("No matching built artifact; checked discovery only, no CLI import")
            return
        }
        let original = root.appendingPathComponent("build/classic-window-modules/NoShadows")
        for file in ["module.json", item.manifest.entryDylib] {
            try fm.copyItem(at: original.appendingPathComponent(file), to: build.appendingPathComponent(file))
        }
        updated["version"] = "99.0.0"
        updated["targets"] = [["bundleId": "org.example.NewTarget"]]
        try JSONSerialization.data(withJSONObject: updated).write(to: newer)
        guard let before = NativeCatalogPackage.resolve(item.entry, repoRoot: isolated), before.status == .verified,
              before.manifest.version == item.manifest.version,
              before.manifest.targets.map(\.bundleId) == item.manifest.targets.map(\.bundleId) else {
            throw Failure("source changes overrode the frozen package")
        }
        try Data([0]).write(to: build.appendingPathComponent(item.manifest.entryDylib))
        let forwarded = await before.install(repoRoot: isolated) { _ in exit(2) }
        guard !forwarded, let changed = NativeCatalogPackage.resolve(item.entry, repoRoot: isolated),
              changed.status == .untested, changed.directSDKHosts.isEmpty else {
            throw Failure("changed artifact accepted")
        }
        var env = ProcessInfo.processInfo.environment
        env["MF_CLI_PATH"] = root.appendingPathComponent("Scripts/macfoundry").path
        env["MF_REPO_ROOT"] = root.path
        env["MF_SERVICE_LABEL"] = "org.example.catalog-check"
        for (key, path) in ["STATE_DIR": "state", "STATE_PATH": "state/admission.json", "POLICY_PATH": "policy.json",
                            "MODULES_DIR": "modules", "LOG_DIR": "logs", "LAUNCH_AGENTS_DIR": "agents"] {
            env["MF_" + key] = scratch.appendingPathComponent(path).path
        }
        let bridge = EwctlBridge(environment: env)
        var cli: CLIExecutionResult?
        let delivered = await item.install(repoRoot: root) { directory in
            cli = await bridge.installModule(directory: directory)
        }
        guard delivered, cli?.exitCode == 0 else { throw Failure(cli?.stderr ?? "no import") }
        guard case let .live(modules) = await bridge.fetchModulesList(),
              let installed = modules.first(where: { $0.id == item.id }), !installed.enabled,
              !installed.approved, installed.approvedTargets.isEmpty,
              installed.dylibSha256 == item.entry.native?.verification?.binarySHA256,
              installed.installedPath.map({ URL(fileURLWithPath: $0).resolvingSymlinksInPath().path.hasPrefix(scratch.resolvingSymlinksInPath().path + "/") }) == true else {
            throw Failure("isolated registry did not return the disabled, unapproved artifact")
        }
        print("Real Manager bridge → install-module → list-modules: disabled, unapproved, matching SHA-256")
    }
}
