// This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import Foundation

@main
struct CatalogIndexEvidenceCheck {
    static func code(_ status: CatalogIndexEvidence.Status) -> String {
        switch status {
        case .notProvided: return "missing"
        case .mismatched: return "mismatch"
        case .digestsMatch: return "match"
        }
    }

    static func display(root: URL) throws -> [String: Any] {
        guard let bundle = Bundle(url: root.appendingPathComponent("Catalog.bundle")) else {
            throw CocoaError(.fileNoSuchFile)
        }
        let strict = (try? EcosystemCatalog.load(bundle: bundle)) != nil
        let catalog: EcosystemCatalog
        do {
            catalog = try EcosystemCatalog.load(bundle: bundle, mode: .display)
        } catch {
            return ["strict": strict, "error": error.localizedDescription]
        }
        let display = EcosystemCatalog.Display(catalog: catalog, repoRoot: root)
        var result: [String: Any] = [
            "strict": strict, "complete": display.isComplete, "warning": display.warning ?? "",
            "skipped": catalog.skippedCount, "incomplete": catalog.incompleteCount,
            "entries": display.entries.map(\.id), "visible": display.entries.filter(CatalogFilter().matches).map(\.id),
            "packages": display.packages.map(\.id),
            "verified": display.packages.filter { $0.status == .verified }.map(\.id),
            "index": display.indexEvidence.map { code($0.status) } ?? "disabled"
        ]
        if !display.isComplete {
            result["resolved"] = catalog.entries.compactMap { NativeCatalogPackage.resolve($0, repoRoot: root)?.id }
            result["comparison"] = code(CatalogIndexEvidence.load(repoRoot: root, catalog: catalog).status)
        }
        return result
    }

    static func main() throws {
        let argument = CommandLine.arguments[1]
        let root: URL?
        switch argument {
        case "--display":
            let result = try display(root: URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true))
            FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: result))
            return
        case "--no-repository": root = nil
        case "--non-file-repository": root = URL(string: "https://example.invalid/repository")
        default: root = URL(fileURLWithPath: argument, isDirectory: true)
        }
        let catalog = try JSONDecoder().decode(EcosystemCatalog.self,
            from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[2])))
        let evidence = CatalogIndexEvidence.load(repoRoot: root, catalog: catalog)
        let packages = root.flatMap { $0.isFileURL ? $0 : nil }.map { root in
            catalog.entries.compactMap { NativeCatalogPackage.resolve($0, repoRoot: root) }
        } ?? []
        let result: [String: Any] = [
            "status": code(evidence.status), "detail": evidence.detail,
            "modules": evidence.modules.map { module in
                ["id": module.id, "status": code(module.status), "detail": module.detail,
                 "manifestSHA256": module.manifestSHA256, "binarySHA256": module.binarySHA256]
            },
            "packages": packages.map { package in
                ["id": package.id, "verified": package.status == .verified,
                 "sourceOnly": package.status == .sourceOnly, "directSDKHosts": package.directSDKHosts.count] as [String: Any]
            }
        ]
        FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]))
    }
}
