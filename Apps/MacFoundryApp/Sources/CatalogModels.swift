// This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import CryptoKit
import Foundation

struct ModuleInstanceStatus: Codable, Equatable, Identifiable, Sendable {
    let bundleId: String
    let pid: Int?
    let processStart: String?
    let approved: Bool
    let state: String
    let activeHooks: Int
    let configVersion: Int?
    let lastError: String?

    struct Identity: Hashable {
        let bundleId: String
        let pid: Int?
        let start: String?
    }

    var id: Identity { Identity(bundleId: bundleId, pid: pid, start: processStart) }
}

extension ModuleInstanceStatus {
    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        let reported = try values.decode(String.self, forKey: .state)
        let rawPID = try values.decodeIfPresent(Int.self, forKey: .pid)
        let start = try values.decodeIfPresent(String.self, forKey: .processStart)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let missingIdentity = reported == "active" && ((rawPID ?? 0) <= 0 || (start ?? "").isEmpty)
        let hooks = try values.decode(Int.self, forKey: .activeHooks)
        let error = try values.decodeIfPresent(String.self, forKey: .lastError)
        self.init(bundleId: try values.decode(String.self, forKey: .bundleId),
                  pid: reported == "host_absent" ? nil : rawPID.flatMap { $0 > 0 ? $0 : nil },
                  processStart: reported == "host_absent" ? nil : start,
                  approved: try values.decode(Bool.self, forKey: .approved),
                  state: missingIdentity ? "identity_missing" : reported,
                  activeHooks: missingIdentity || reported == "host_absent" ? 0 : hooks,
                  configVersion: try values.decodeIfPresent(Int.self, forKey: .configVersion),
                  lastError: error ?? (missingIdentity ? "Missing PID or process start time" : nil))
    }
}

struct CatalogEntry: Decodable, Identifiable, Sendable {
    struct Package: Decodable, Sendable {
        let bundleId: String
        let versions: [String]
        let historicalOnly: Bool
        let targets: [String]
    }

    struct Association: Decodable, Sendable {
        struct Verification: Decodable, Sendable {
            struct DirectSDK: Decodable, Sendable {
                struct Host: Decodable, Sendable {
                    let bundleId: String
                    let steps: Int
                    let proxyHiddenAtBaseline: Bool
                }
                let hosts: [Host]
            }
            let directSDK: DirectSDK?
            let host: String
            let manifestSHA256: String
            let binarySHA256: String
        }
        let id: String
        let directory: String
        let group: String
        let verification: Verification?
    }

    enum Kind: String, Decodable, Sendable { case candidate, excluded }
    let id: String
    let kind: Kind
    let name: String
    let aliases: [String]
    let bundleIds: [String]
    let packages: [Package]
    let host: String
    let feature: String
    let sourceURLs: [URL]
    let upstreamLicense: String
    let priority: String?
    let reason: String
    let evidenceGaps: [String]
    let native: Association?

    var repositories: [String] {
        sourceURLs.map { $0.pathComponents.dropFirst().prefix(2).joined(separator: "/") }
    }
}

struct CatalogFilter: Equatable {
    var query = ""
    var source = ""
    var host = ""
    var priority = ""
    var license = ""
    var showExcluded = false

    func matches(_ entry: CatalogEntry) -> Bool {
        guard (showExcluded || entry.kind == .candidate),
              priority.isEmpty || priority == entry.priority,
              license.isEmpty || license == entry.upstreamLicense,
              source.isEmpty || entry.sourceURLs.contains(where: { $0.absoluteString.localizedCaseInsensitiveContains(source) }),
              host.isEmpty || entry.host.localizedCaseInsensitiveContains(host) ||
                entry.packages.contains(where: { $0.targets.contains { $0.localizedCaseInsensitiveContains(host) } })
        else { return false }
        if query.isEmpty { return true }
        func contains(_ value: String) -> Bool { value.localizedCaseInsensitiveContains(query) }
        return contains(entry.name) || entry.aliases.contains(where: contains) ||
            entry.bundleIds.contains(where: contains) || contains(entry.feature) ||
            contains(entry.native?.id ?? "") || entry.packages.contains { $0.versions.contains(where: contains) }
    }
}

struct EcosystemCatalog: Decodable, Sendable {
    let schemaVersion: Int
    let entries: [CatalogEntry]

    static func load(bundle: Bundle = .main) throws -> Self {
        guard let url = bundle.url(forResource: "EcosystemCatalog", withExtension: "json") else {
            throw CocoaError(.fileNoSuchFile)
        }
        let catalog = try JSONDecoder().decode(Self.self, from: Data(contentsOf: url))
        guard catalog.schemaVersion == 1, !catalog.entries.isEmpty,
              Set(catalog.entries.map(\.id)).count == catalog.entries.count,
              catalog.entries.allSatisfy({ entry in
                  !entry.sourceURLs.isEmpty && entry.sourceURLs.allSatisfy {
                      $0.scheme == "https" && $0.host == "github.com"
                  } && (entry.kind == .candidate || entry.native == nil)
              }) else { throw CocoaError(.fileReadCorruptFile) }
        return catalog
    }
}

struct NativeCatalogPackage: Identifiable, Sendable {
    struct Manifest: Decodable, Sendable {
        struct Target: Decodable, Sendable { let bundleId: String }
        let schemaVersion: Int
        let abiVersion: Int
        let id: String
        let name: String
        let version: String
        let license: String
        let description: String?
        let entryDylib: String
        let targets: [Target]
    }

    enum Status: String, Sendable {
        case sourceOnly = "Source only · Not packaged"
        case invalid = "Incomplete or mismatched package"
        case untested = "Packaged · No matching test evidence"
        case verified = "Verified in fixture only"
    }

    let entry: CatalogEntry
    let manifest: Manifest
    let status: Status
    private let directory: URL
    var id: String { manifest.id }

    var directSDKHosts: [CatalogEntry.Association.Verification.DirectSDK.Host] {
        guard status == .verified, let evidence = entry.native?.verification?.directSDK else { return [] }
        return evidence.hosts.filter { host in manifest.targets.contains { $0.bundleId == host.bundleId } }
    }

    private static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    // Locations come only from the bundled association, never from a historical URL or a ZIP.
    static func resolve(_ entry: CatalogEntry, repoRoot: URL) -> Self? {
        guard entry.kind == .candidate, let native = entry.native, repoRoot.isFileURL,
              [native.directory, native.group].allSatisfy({ !$0.isEmpty && !$0.contains("/") && !$0.hasPrefix(".") })
        else { return nil }
        let root = repoRoot.standardizedFileURL.resolvingSymlinksInPath()
        func localData(_ url: URL) -> Data? {
            guard url.resolvingSymlinksInPath().path == url.path,
                  (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else { return nil }
            return try? Data(contentsOf: url)
        }
        func decodeManifest(_ data: Data) -> Manifest? {
            guard let manifest = try? JSONDecoder().decode(Manifest.self, from: data),
                  manifest.id == native.id, manifest.license == "MPL-2.0", manifest.schemaVersion == 1,
                  manifest.abiVersion == 1, manifest.entryDylib == "lib\(native.directory).dylib",
                  !manifest.targets.isEmpty, !manifest.version.isEmpty else { return nil }
            return manifest
        }
        let directory = root.appendingPathComponent("build/\(native.group)/\(native.directory)", isDirectory: true)
        // A frozen package may predate the working tree's targets or version.
        guard let built = localData(directory.appendingPathComponent("module.json")),
              let manifest = decodeManifest(built) else {
            let source = root.appendingPathComponent("Modules/\(native.directory)/module.json")
            guard let declaration = localData(source), let manifest = decodeManifest(declaration) else { return nil }
            let status: Status = FileManager.default.fileExists(atPath: directory.path) ? .invalid : .sourceOnly
            return Self(entry: entry, manifest: manifest, status: status, directory: directory)
        }
        func package(_ status: Status) -> Self {
            Self(entry: entry, manifest: manifest, status: status, directory: directory)
        }
        guard let binary = localData(directory.appendingPathComponent(manifest.entryDylib)), !binary.isEmpty
        else { return package(.invalid) }
        guard let proof = native.verification, digest(built) == proof.manifestSHA256,
              digest(binary) == proof.binarySHA256 else { return package(.untested) }
        return package(.verified)
    }

    @MainActor
    func install(repoRoot: URL, onInstall: (URL) async -> Void) async -> Bool {
        guard status == .verified,
              let current = Self.resolve(entry, repoRoot: repoRoot), current.status == .verified,
              current.directory == directory else { return false }
        await onInstall(directory)
        return true // The Manager reports the CLI outcome, not this handoff.
    }
}
