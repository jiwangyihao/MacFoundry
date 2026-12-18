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
            struct HistoricalFixture: Decodable, Sendable {
                let manifestSHA256: String
                let binarySHA256: String
            }
            let directSDK: DirectSDK?
            let host: String?
            let sourceVerified: Bool?
            let sourceTest: String?
            let binaryVerification: String?
            let manifestSHA256: String
            let binarySHA256: String?
            let historicalFixture: HistoricalFixture?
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

// Index claims are display evidence only. They never participate in package resolution or admission.
struct CatalogIndexEvidence: Sendable {
    enum Status: String, Sendable {
        case notProvided = "Local index not provided"
        case mismatched = "Index or local files inconsistent or incomplete"
        case digestsMatch = "Index and local file hashes match · Not verified"
    }

    struct Module: Identifiable, Sendable {
        let id: String
        let directory: String
        let status: Status
        let detail: String
        let manifestSHA256: String
        let binarySHA256: String
    }

    private struct Document: Decodable {
        struct Record: Decodable {
            let id: String
            let directory: String
            let entryDylib: String
            let manifestSHA256: String
            let binarySHA256: String
            let targets: [String]
        }
        let schemaVersion: Int
        let modules: [Record]
    }

    private struct JSONFrame {
        var keys = Set<String>()
        var expectsKey: Bool
        let object: Bool
    }

    private struct InvalidMetadata: Error {}
    static let relativePath = "build/ecosystem-modules/index.json"
    static let unavailable = Self(status: .notProvided, detail: "Repository unavailable.", modules: [])
    let status: Status
    let detail: String
    let modules: [Module]

    private static func segment(_ value: String) -> Bool {
        !value.isEmpty && !value.hasPrefix(".") &&
            !value.contains { $0 == "/" || $0 == "\\" || $0.isNewline || $0.asciiValue == 0 }
    }

    private static func hashClaim(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    private static func withRegularFile<T>(_ url: URL, _ read: (FileHandle, Int) throws -> T) throws -> T {
        guard url.resolvingSymlinksInPath().path == url.path else { throw InvalidMetadata() }
        var file = stat()
        guard lstat(url.path, &file) == 0 else {
            if errno == ENOENT { throw CocoaError(.fileNoSuchFile) }
            throw InvalidMetadata()
        }
        guard file.st_mode & S_IFMT == S_IFREG, file.st_nlink == 1, file.st_size > 0 else { throw InvalidMetadata() }

        // A replacement between inspection and open must not follow a link or block on a FIFO.
        let fd = open(url.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw InvalidMetadata() }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        func sameFile(_ other: stat) -> Bool {
            other.st_dev == file.st_dev && other.st_ino == file.st_ino &&
                other.st_nlink == 1 && other.st_size == file.st_size
        }
        var current = stat()
        guard fstat(fd, &current) == 0, sameFile(current) else { throw InvalidMetadata() }
        let result = try read(handle, Int(file.st_size))
        guard lstat(url.path, &current) == 0, sameFile(current) else { throw InvalidMetadata() }
        return result
    }

    private static func metadata(_ url: URL, limit: Int) throws -> Data {
        try withRegularFile(url) { handle, size in
            guard size <= limit, let data = try handle.read(upToCount: size), data.count == size else {
                throw InvalidMetadata()
            }
            return data
        }
    }

    private static func binaryDigest(_ url: URL) throws -> String {
        try withRegularFile(url) { handle, size in
            var hash = SHA256()
            var remaining = size
            while remaining > 0 {
                guard let chunk = try handle.read(upToCount: min(remaining, 262_144)), !chunk.isEmpty else {
                    throw InvalidMetadata()
                }
                hash.update(data: chunk)
                remaining -= chunk.count
            }
            return hash.finalize().map { String(format: "%02x", $0) }.joined()
        }
    }

    private static func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        let value = try JSONDecoder().decode(type, from: data)
        // JSONDecoder accepts duplicate object keys. Reject even escaped aliases before displaying agreement.
        var stack: [JSONFrame] = []
        var offset = 0
        while offset < data.count {
            switch data[offset] {
            case 123, 91: // object, array
                guard stack.count < 64 else { throw InvalidMetadata() }
                let object = data[offset] == 123
                stack.append(JSONFrame(expectsKey: object, object: object))
            case 125, 93:
                stack.removeLast()
            case 44:
                if let last = stack.indices.last, stack[last].object { stack[last].expectsKey = true }
            case 34:
                let start = offset
                offset += 1
                while offset < data.count, data[offset] != 34 {
                    if data[offset] == 92 { offset += 1 }
                    offset += 1
                }
                if let last = stack.indices.last, stack[last].expectsKey {
                    let key = try JSONDecoder().decode(String.self, from: data.subdata(in: start..<(offset + 1)))
                    guard stack[last].keys.insert(key).inserted else { throw InvalidMetadata() }
                    stack[last].expectsKey = false
                }
            default: break
            }
            offset += 1
        }
        return value
    }

    static func load(repoRoot: URL?, catalog: EcosystemCatalog) -> Self {
        guard let repoRoot else { return .unavailable }
        func mismatch(_ detail: String) -> Self { Self(status: .mismatched, detail: detail, modules: []) }
        guard repoRoot.isFileURL else { return mismatch("Repository is not a local file URL.") }
        let root = repoRoot.standardizedFileURL.resolvingSymlinksInPath()
        let index = root.appendingPathComponent(relativePath)
        let data: Data
        do {
            data = try metadata(index, limit: 1_048_576)
        } catch let error as CocoaError where error.code == .fileNoSuchFile || error.code == .fileReadNoSuchFile {
            return Self(status: .notProvided, detail: "No existing local index.json; nothing was generated.", modules: [])
        } catch {
            return mismatch("Local index is unreadable, linked, non-regular or exceeds 1 MiB.")
        }
        guard let document = try? decode(Document.self, from: data), document.schemaVersion == 1,
              !document.modules.isEmpty,
              document.modules.allSatisfy({ row in
                  !row.id.isEmpty && segment(row.directory) && hashClaim(row.manifestSHA256) &&
                      hashClaim(row.binarySHA256) && !row.targets.isEmpty &&
                      row.targets.allSatisfy({ !$0.isEmpty }) && Set(row.targets).count == row.targets.count
              }),
              Set(document.modules.map(\.id)).count == document.modules.count,
              Set(document.modules.map(\.directory)).count == document.modules.count else {
            return mismatch("Index schema, records, hashes or unique identities are invalid.")
        }
        let natives = catalog.entries.filter { $0.kind == .candidate }.compactMap(\.native)
        guard catalog.schemaVersion == 1, !natives.isEmpty,
              natives.allSatisfy({ segment($0.directory) }),
              Set(natives.map(\.id)).count == natives.count,
              Set(natives.map(\.directory)).count == natives.count,
              Set(document.modules.map(\.id)) == Set(natives.map(\.id)),
              Set(document.modules.map(\.directory)) == Set(natives.map(\.directory)) else {
            return mismatch("Index does not contain exactly the reviewed catalog's native identities and directories.")
        }
        let records = Dictionary(uniqueKeysWithValues: document.modules.map { ($0.directory, $0) })
        let indexedRoot = index.deletingLastPathComponent()
        let modules = natives.map { native -> Module in
            let row = records[native.directory]!
            var issues: [String] = []
            // Only the reviewed association locates files; index fields are claims, not paths.
            let entryDylib = "lib\(native.directory).dylib"
            let package = indexedRoot.appendingPathComponent(native.directory, isDirectory: true)
            if row.id != native.id || row.entryDylib != entryDylib {
                issues.append("Identity or entryDylib differs from the catalog association.")
            }
            if native.verification?.binaryVerification != relativePath {
                issues.append("Catalog does not reference this index.")
            }
            if native.verification?.sourceVerified != true ||
                row.manifestSHA256 != native.verification?.manifestSHA256 {
                issues.append("Manifest hash lacks matching reviewed source evidence.")
            }
            if let pin = native.verification?.binarySHA256 {
                if row.binarySHA256 != pin { issues.append("Binary hash claim differs from the catalog.") }
            } else {
                issues.append("No current catalog binary hash to compare; historical evidence is not a substitute.")
            }
            let source = root.appendingPathComponent("Modules/\(native.directory)/module.json")
            for (label, url) in [("Source", source), ("Indexed package", package.appendingPathComponent("module.json"))] {
                do {
                    let bytes = try metadata(url, limit: 262_144)
                    let manifest = try decode(NativeCatalogPackage.Manifest.self, from: bytes)
                    let digest = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
                    guard digest == row.manifestSHA256, manifest.schemaVersion == 1, manifest.abiVersion == 1,
                          manifest.id == native.id, manifest.entryDylib == entryDylib,
                          manifest.license == "MPL-2.0", !manifest.version.isEmpty,
                          manifest.targets.map(\.bundleId) == row.targets else { throw InvalidMetadata() }
                } catch {
                    issues.append("\(label) module.json is missing, linked, invalid or differs from the index/catalog.")
                }
            }
            do {
                if try binaryDigest(package.appendingPathComponent(entryDylib)) != row.binarySHA256 {
                    issues.append("Indexed binary SHA-256 differs from the index.")
                }
            } catch {
                issues.append("Indexed binary is missing, empty, linked, unreadable or non-regular.")
            }
            return Module(id: native.id, directory: native.directory,
                          status: issues.isEmpty ? .digestsMatch : .mismatched,
                          detail: issues.isEmpty ? "Both manifests and the indexed binary match the catalog and index SHA-256 claims." :
                              issues.joined(separator: " "),
                          manifestSHA256: row.manifestSHA256, binarySHA256: row.binarySHA256)
        }
        let mismatches = modules.filter { $0.status == .mismatched }.count
        return Self(status: mismatches == 0 ? .digestsMatch : .mismatched,
                    detail: mismatches == 0 ? "\(modules.count) reviewed records match the local manifest and binary hashes." :
                        "\(mismatches) of \(modules.count) reviewed module records are inconsistent or lack comparison evidence.",
                    modules: modules)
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

    enum SourceStatus: String, Sendable {
        case unrecorded = "No recorded source-manifest evidence"
        case unavailable = "Local source manifest unavailable"
        case mismatched = "Source manifest differs from catalog"
        case matched = "Source manifest matches catalog · Not runtime verification"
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
    let sourceManifestSHA256: String?
    let historicalFixtureMatches: Bool
    private let directory: URL
    var id: String { manifest.id }

    var sourceStatus: SourceStatus {
        guard let proof = entry.native?.verification, proof.sourceVerified == true else { return .unrecorded }
        guard let sourceManifestSHA256 else { return .unavailable }
        return sourceManifestSHA256 == proof.manifestSHA256 ? .matched : .mismatched
    }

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
        let source = root.appendingPathComponent("Modules/\(native.directory)/module.json")
        let declaration = localData(source)
        let sourceManifestSHA256 = declaration.map(digest)
        let directory = root.appendingPathComponent("build/\(native.group)/\(native.directory)", isDirectory: true)
        // A frozen package may predate the working tree's targets or version.
        guard let built = localData(directory.appendingPathComponent("module.json")),
              let manifest = decodeManifest(built) else {
            guard let declaration, let manifest = decodeManifest(declaration) else { return nil }
            let status: Status = FileManager.default.fileExists(atPath: directory.path) ? .invalid : .sourceOnly
            return Self(entry: entry, manifest: manifest, status: status,
                        sourceManifestSHA256: sourceManifestSHA256, historicalFixtureMatches: false,
                        directory: directory)
        }
        func package(_ status: Status, historicalFixtureMatches: Bool = false) -> Self {
            Self(entry: entry, manifest: manifest, status: status,
                 sourceManifestSHA256: sourceManifestSHA256, historicalFixtureMatches: historicalFixtureMatches,
                 directory: directory)
        }
        guard let binary = localData(directory.appendingPathComponent(manifest.entryDylib)), !binary.isEmpty
        else { return package(.invalid) }
        guard let proof = native.verification else { return package(.untested) }
        let manifestSHA256 = digest(built)
        let currentManifest = manifestSHA256 == proof.manifestSHA256
        let historicalManifest = manifestSHA256 == proof.historicalFixture?.manifestSHA256
        guard (currentManifest && proof.binarySHA256 != nil) || historicalManifest
        else { return package(.untested) }
        let binarySHA256 = digest(binary)
        if currentManifest, let pin = proof.binarySHA256, binarySHA256 == pin { return package(.verified) }
        return package(.untested, historicalFixtureMatches:
                       historicalManifest && binarySHA256 == proof.historicalFixture?.binarySHA256)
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
