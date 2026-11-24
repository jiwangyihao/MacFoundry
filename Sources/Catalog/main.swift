import Foundation

private struct CatalogError: Error, CustomStringConvertible {
    let description: String

    init(_ description: String) {
        self.description = description
    }
}

private typealias Record = [String: Any]

private func importPackage(id: String, value: Any) throws -> Record {
    guard !id.isEmpty, let source = value as? Record else {
        throw CatalogError("expected a package dictionary under a nonempty catalog ID")
    }

    func requiredString(_ key: String) throws -> String {
        guard let string = source[key] as? String, !string.isEmpty else {
            throw CatalogError("\(id): \(key) must be a nonempty string")
        }
        return string
    }

    func optionalString(_ key: String) throws -> String? {
        guard let value = source[key] else { return nil }
        guard let string = value as? String else {
            throw CatalogError("\(id): \(key) must be a string")
        }
        return string
    }

    let targets: [Record]
    if let raw = source["targets"] {
        guard let entries = raw as? [Record] else {
            throw CatalogError("\(id): targets must be an array of dictionaries")
        }
        for (index, entry) in entries.enumerated() {
            guard let identifier = entry["BundleIdentifier"] as? String, !identifier.isEmpty else {
                throw CatalogError("\(id): targets[\(index)].BundleIdentifier must be a nonempty string")
            }
            // Keep version constraints and auxiliary metadata verbatim; never stringify or discard them.
            guard JSONSerialization.isValidJSONObject(entry) else {
                throw CatalogError("\(id): targets[\(index)] contains metadata that JSON cannot represent")
            }
        }
        targets = entries
    } else {
        targets = []
    }

    let type = try optionalString("type") ?? "unknown"
    let compatibility: Any = try optionalString("compat") as Any? ?? NSNull()
    let legacyTarget: Any = try optionalString("target") as Any? ?? NSNull()
    return [
        "id": id,
        "package": try requiredString("package"),
        "name": try requiredString("name"),
        "version": try requiredString("version"),
        "author": try requiredString("author"),
        "packageType": type == "Bundle" ? "bundle" : type,
        "compatibility": compatibility,
        "legacyTargets": targets,
        "legacyTarget": legacyTarget,
    ]
}

private func run(_ arguments: [String]) throws {
    guard arguments.count >= 3, arguments[1] == "import" else {
        throw CatalogError("usage: mf-catalog import <packages.plist> [package-id ...]")
    }
    let data = try Data(contentsOf: URL(fileURLWithPath: arguments[2]))
    let plist = try PropertyListSerialization.propertyList(from: data, options: [], format: nil)
    guard let catalog = plist as? Record else {
        throw CatalogError("expected a catalog dictionary keyed by package ID")
    }

    let requested = Set(arguments.dropFirst(3))
    for id in requested.sorted() where catalog[id] == nil {
        throw CatalogError("unknown catalog ID: \(id)")
    }

    var packages: [Record] = []
    packages.reserveCapacity(requested.isEmpty ? catalog.count : requested.count)
    for (id, value) in catalog.sorted(by: { $0.key < $1.key }) {
        // Validate unselected records too: filtering cannot turn a malformed catalog into a valid one.
        let package = try importPackage(id: id, value: value)
        if requested.isEmpty || requested.contains(id) {
            packages.append(package)
        }
    }
    let document: Record = ["schemaVersion": 1, "packages": packages]
    var output = try JSONSerialization.data(withJSONObject: document, options: [.sortedKeys])
    output.append(0x0a)
    try FileHandle.standardOutput.write(contentsOf: output)
}

do {
    try run(CommandLine.arguments)
} catch {
    FileHandle.standardError.write(Data("mf-catalog: \(error)\n".utf8))
    exit(1)
}
