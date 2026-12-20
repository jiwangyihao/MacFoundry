// This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import SwiftUI

struct EcosystemCatalogView: View {
    let nativeModules: [ModuleDescriptor]
    let repoRoot: URL?
    var canInstall = true
    let onInstall: (URL) async -> Void

    @State private var catalog: EcosystemCatalog.Display?
    @State private var filter = CatalogFilter()
    @State private var errorMessage: String?
    @State private var pending: NativeCatalogPackage?
    @State private var importing = false

    var body: some View {
        VStack(spacing: 10) {
            filters
            if let warning = catalog?.warning {
                Label(warning, systemImage: "exclamationmark.triangle").foregroundStyle(.orange)
            } else if let evidence = catalog?.indexEvidence {
                localIndexEvidence(evidence)
            }
            if let errorMessage {
                Label(errorMessage, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
            }
            if let catalog {
                EcosystemCatalogColumns(results: CatalogResults(
                    historical: catalog.entries.filter(filter.matches),
                    native: catalog.isComplete ? catalog.packages.filter { filter.matches($0.entry) } : nil,
                    repositoryAvailable: repoRoot != nil,
                    nativeCard: nativeCard
                ))
            } else {
                Spacer()
            }
        }
        .padding(14)
        .task(id: repoRoot) { refresh() }
        .alert(item: $pending) { package in
            Alert(title: Text("Install \(package.manifest.name)?"),
                  message: Text("\(package.id) · \(package.manifest.version)\nThis imports the local package disabled. Approval is separate."),
                  primaryButton: .default(Text("Install")) { Task { await install(package) } },
                  secondaryButton: .cancel())
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("catalog.browser")
    }

    private var filters: some View {
        VStack(spacing: 8) {
            HStack {
                TextField("Search name, alias, ID, feature or version", text: $filter.query)
                    .accessibilityIdentifier("catalog.search")
                Toggle("Include excluded", isOn: $filter.showExcluded)
                Button("Reset") { filter = CatalogFilter() }.disabled(filter == CatalogFilter())
                Button { refresh() } label: { Label("Refresh local packages", systemImage: "arrow.clockwise") }
                    .labelStyle(.iconOnly).disabled(importing)
            }
            HStack {
                TextField("Host or target ID", text: $filter.host).accessibilityIdentifier("catalog.host")
                TextField("Source repository", text: $filter.source).accessibilityIdentifier("catalog.source")
                Picker("Priority", selection: $filter.priority) {
                    Text("All priorities").tag("")
                    ForEach(["P0", "P1", "P2"], id: \.self) { Text($0).tag($0) }
                }.labelsHidden().frame(width: 124).accessibilityIdentifier("catalog.priority")
                Picker("Upstream license", selection: $filter.license) {
                    Text("All licenses").tag("")
                    ForEach(catalog?.licenses ?? [], id: \.self) { Text($0).tag($0) }
                }.labelsHidden().frame(width: 156).accessibilityIdentifier("catalog.license")
            }
        }
        .textFieldStyle(.roundedBorder)
    }

    private func nativeCard(_ package: NativeCatalogPackage) -> some View {
        let installed = nativeModules.first { $0.id == package.id && $0.installedPath != nil }
        let hosts = package.directSDKHosts
        return GroupBox {
            VStack(alignment: .leading, spacing: 7) {
                Text(package.manifest.name).font(.headline)
                Text(package.id).font(.caption.monospaced()).textSelection(.enabled)
                Text("\(package.manifest.version) · MPL-2.0 · Based on \(package.entry.name)")
                if let description = package.manifest.description, !description.isEmpty {
                    Text(description)
                }
                Label(package.historicalFixtureMatches ? "Historical fixture hashes match · Not current verification" :
                      package.status.rawValue,
                      systemImage: package.status == .verified ? "checkmark.seal" : "info.circle")
                    .fontWeight(.medium)
                Text(package.sourceStatus.rawValue).font(.caption).foregroundStyle(.secondary)
                if !hosts.isEmpty {
                    ForEach(hosts, id: \.bundleId) { host in
                        Text("\(host.bundleId) · \(host.steps) steps" +
                             (host.proxyHiddenAtBaseline ? " · Icon already hidden at baseline" : ""))
                    }
                    Text("Bounded SDK checks only, not one-click Manager verification.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if package.status == .verified {
                    Text("Catalog manifest and binary SHA-256 both match · Fixture scope only")
                        .font(.caption).foregroundStyle(.secondary)
                }
                sourceEvidence(package)
                Text("Declared, not verified for every target: " + package.manifest.targets.map(\.bundleId).joined(separator: ", "))
                    .foregroundStyle(.secondary).textSelection(.enabled)
                if let installed {
                    Label("Installed · \(installed.version)", systemImage: "shippingbox")
                } else if package.status == .verified {
                    Button("Install local package…") { pending = package }
                        .buttonStyle(.borderedProminent).disabled(!canInstall || importing)
                        .accessibilityIdentifier("catalog.install.\(package.id)")
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(4)
        }.font(.callout)
    }

    private func sourceEvidence(_ package: NativeCatalogPackage) -> some View {
        DisclosureGroup("Source manifest & catalog evidence") {
            VStack(alignment: .leading, spacing: 5) {
                if let digest = package.sourceManifestSHA256 {
                    Text("Local source SHA-256: \(digest)")
                }
                if let proof = package.entry.native?.verification {
                    Text("Catalog manifest SHA-256: \(proof.manifestSHA256)")
                    if let test = proof.sourceTest { Text("Recorded source test: \(test)") }
                    if let host = proof.host { Text("Recorded test host: \(host)") }
                    if let path = proof.binaryVerification {
                        Text("Binary evidence reference only: \(path)")
                    }
                    if let digest = proof.binarySHA256 { Text("Catalog binary SHA-256: \(digest)") }
                    if let historical = proof.historicalFixture {
                        Text("Historical fixture only · Not current-package verification")
                        Text("Historical manifest SHA-256: \(historical.manifestSHA256)")
                        Text("Historical binary SHA-256: \(historical.binarySHA256)")
                    }
                }
                Text("Source matching and test references do not verify a binary or a running host.")
            }.font(.caption).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func localIndexEvidence(_ indexEvidence: CatalogIndexEvidence) -> some View {
        DisclosureGroup {
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    Text(CatalogIndexEvidence.relativePath).font(.caption.monospaced())
                    Text(indexEvidence.detail)
                    Text("Read-only file hash comparison, not a trust root. It does not verify signatures, runtime status or installation eligibility. Verification, approval and enablement are unchanged.")
                    ForEach(indexEvidence.modules) { module in
                        Divider()
                        Text("\(module.id) · \(module.status.rawValue)").fontWeight(.medium)
                        Text("Reviewed catalog directory: \(module.directory)")
                        Text(module.detail)
                        Text("Index manifest SHA-256 claim: \(module.manifestSHA256)")
                        Text("Index binary SHA-256 claim: \(module.binarySHA256)")
                    }
                }.font(.caption).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 180)
        } label: {
            Label(indexEvidence.status.rawValue, systemImage: "doc.text.magnifyingglass")
                .font(.callout)
        }
        .accessibilityIdentifier("catalog.local-index-evidence")
    }

    private func refresh() {
        pending = nil
        do {
            let loaded = try EcosystemCatalog.load(mode: .display)
            catalog = EcosystemCatalog.Display(catalog: loaded, repoRoot: repoRoot)
            errorMessage = nil
        } catch {
            catalog = nil
            errorMessage = "Cannot load the historical index: \(error.localizedDescription)"
        }
    }

    @MainActor private func install(_ package: NativeCatalogPackage) async {
        guard catalog?.isComplete == true, canInstall, !importing, let repoRoot else { return }
        importing = true
        defer { importing = false }
        if !(await package.install(repoRoot: repoRoot, onInstall: onInstall)) {
            refresh()
            if errorMessage == nil {
                errorMessage = "The local package changed. Review the refreshed catalog before installing."
            }
        }
    }
}

struct CatalogResults<NativeCard: View> {
    let historical: [CatalogEntry]
    let native: [NativeCatalogPackage]?
    let repositoryAvailable: Bool
    let nativeCard: (NativeCatalogPackage) -> NativeCard
}

struct EcosystemCatalogColumns<NativeCard: View>: View {
    let results: CatalogResults<NativeCard>?

    var body: some View {
        HStack(alignment: .top, spacing: 16) {
            column("Historical index", symbol: "books.vertical", count: results?.historical.count,
                   note: "Research records only · No legacy downloads") {
                if let results {
                    ForEach(results.historical) { entry in HistoricalEntryCard(entry: entry) }
                }
            }
            if results == nil || results?.native != nil {
                Divider()
                column("Native remakes", symbol: "shippingbox", count: results?.native?.count,
                       note: nativeNote) {
                    if let results, let native = results.native {
                        ForEach(native, content: results.nativeCard)
                    }
                }
            }
        }
    }

    private var nativeNote: String {
        guard let results else { return "Local packages · Not checked / 未检查" }
        return results.repositoryAvailable ? "Local MPL-2.0 · Installed does not mean running" : "Repository unavailable"
    }

    private func column<Content: View>(_ title: String, symbol: String, count: Int?,
                                       note: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Label(title, systemImage: symbol).font(.headline)
                Spacer()
                if let count {
                    Text(String(count)).monospacedDigit().foregroundStyle(.secondary)
                } else {
                    Label("Not checked / 未检查", systemImage: "questionmark.circle").foregroundStyle(.secondary)
                }
            }
            Text(note).font(.caption).foregroundStyle(.secondary)
            if let count {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 10) {
                        if count == 0 {
                            Text("No matching records").foregroundStyle(.secondary).padding(.top)
                        }
                        content()
                    }.padding(.trailing, 4)
                }
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

private struct HistoricalEntryCard: View {
    let entry: CatalogEntry

    var body: some View {
        GroupBox {
            VStack(alignment: .leading, spacing: 5) {
                HStack(alignment: .firstTextBaseline) {
                    Text(entry.name).font(.headline)
                    Spacer()
                    Text(entry.kind == .excluded ? "Excluded" : entry.priority ?? "Unranked")
                        .font(.caption.bold()).foregroundStyle(.secondary)
                }
                if !entry.feature.isEmpty { Text(entry.feature) }
                Label(entry.host, systemImage: "macwindow").foregroundStyle(.secondary)
                Text("Upstream: \(entry.upstreamLicense)").font(.caption)
                if let url = entry.sourceURLs.first {
                    Link(entry.repositories.first ?? url.absoluteString, destination: url)
                }
                DisclosureGroup("History & evidence") {
                    VStack(alignment: .leading, spacing: 5) {
                        if !entry.aliases.isEmpty { Text("Aliases: " + entry.aliases.joined(separator: ", ")) }
                        if entry.packages.isEmpty { Text(entry.bundleIds.first ?? "Unknown bundle ID") }
                        ForEach(entry.packages, id: \.bundleId) { record in
                            Text(record.bundleId + (record.historicalOnly ? " · Historical only" : ""))
                            Text("Versions: " + (record.versions.isEmpty ? "Unknown" : record.versions.joined(separator: ", ")))
                        }
                        if !entry.reason.isEmpty { Text(entry.reason) }
                        ForEach(entry.evidenceGaps, id: \.self) { Text($0).foregroundStyle(.secondary) }
                        ForEach(Array(entry.sourceURLs.dropFirst()), id: \.self) { url in
                            Link(url.absoluteString, destination: url).lineLimit(1).truncationMode(.middle)
                        }
                    }.font(.caption).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(4)
        }.font(.callout)
    }
}
