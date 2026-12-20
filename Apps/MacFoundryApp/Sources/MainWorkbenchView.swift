import SwiftUI

struct MainWorkbenchView: View {
    @ObservedObject var store: WorkbenchStore

    var body: some View {
        VStack(spacing: 0) {
            topBar
            Divider()
            if let banner = store.banner {
                bannerStrip(banner)
                Divider()
            }
            Self.tabNavigationBar($store.selectedTab)
            Divider()
            Group {
                switch store.selectedTab {
                case .environment:
                    EnvironmentView(store: store)
                case .modules:
                    ModulesView(store: store)
                case .ecosystem:
                    EcosystemCatalogView(nativeModules: store.modules, repoRoot: store.bridge.repoRoot,
                        canInstall: store.supportsModuleSubcommands && !store.isPerformingAction,
                        onInstall: { directory in await store.importModule(directory: directory) })
                case .activity:
                    ActivityLogsView(store: store)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            footerBar
        }
        .frame(minWidth: 820, minHeight: 560)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("ew.mainWindow")
        .confirmationDialog(
            "MacFoundry Safe Mode & Emergency Rollback / 一键安全模式与应急回滚",
            isPresented: $store.showRollbackConfirm,
            titleVisibility: .visible
        ) {
            Button("Run MacFoundry Emergency Rollback", role: .destructive) {
                Task { await store.executeEmergencyRollback() }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This requests Gate 1 disablement, LaunchAgent shutdown, plist removal and a Dock health check. Review the result to confirm what succeeded.")
        }
        .sheet(isPresented: $store.showRollbackResult) {
            if let report = store.lastRollbackReport, let notice = store.rollbackNotice {
                RollbackAuditSheet(report: report, notice: notice)
            }
        }
        .sheet(item: $store.pendingApprovalModule) { mod in
            ModuleApprovalSheet(store: store, module: mod, initialTarget: store.pendingApprovalTarget)
        }
        .sheet(item: $store.pendingManualSessionModule) { mod in
            ManualSessionSheet(store: store, module: mod)
        }
        .sheet(item: $store.pendingConfigModule) { mod in
            ModuleConfigSheet(store: store, module: mod)
        }
    }

    private var topBar: some View {
        HStack(spacing: 12) {
            HStack(spacing: 10) {
                ZStack {
                    RoundedRectangle(cornerRadius: 8)
                        .fill(badgeColor.opacity(0.16))
                        .frame(width: 34, height: 34)
                    Image(systemName: store.badgeState.symbolName)
                        .font(.system(size: 18, weight: .semibold))
                        .foregroundStyle(badgeColor)
                }
                VStack(alignment: .leading, spacing: 2) {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text("MacFoundry")
                            .font(.title3.weight(.semibold))
                        if let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String {
                            Text("v\(version)")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                    HStack(spacing: 6) {
                        Circle()
                            .fill(badgeColor)
                            .frame(width: 8, height: 8)
                        Text("\(store.badgeState.shortLabel) · \(store.badgeState.zhLabel) · Modern MacForge Successor")
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                    }
                }
            }

            Spacer()

            let isResident = store.status?.serviceResident == true
            let serviceUnknown = store.status?.launchctl.isUnknown == true
            Button {
                Task { await store.toggleService(enable: !isResident) }
            } label: {
                if serviceUnknown {
                    Label("Unknown", systemImage: "questionmark.circle")
                } else {
                    Label(isResident ? "Disable" : "Enable", systemImage: isResident ? "pause.circle" : "play.circle")
                }
            }
            .buttonStyle(.bordered)
            .disabled(serviceUnknown || store.isPerformingAction || store.isRefreshing)
            .accessibilityIdentifier("ew.topbar.quickToggle")

            Button {
                Task { await store.refreshAll() }
            } label: {
                if store.isRefreshing {
                    ProgressView().controlSize(.small)
                } else {
                    Label("Refresh", systemImage: "arrow.clockwise")
                }
            }
            .buttonStyle(.bordered)
            .disabled(store.isRefreshing)
            .accessibilityIdentifier("ew.topbar.refresh")

            Button {
                store.showRollbackConfirm = true
            } label: {
                Label("Safe Mode & Rollback", systemImage: "shield.lefthalf.filled")
            }
            .buttonStyle(.borderedProminent)
            .tint(.red)
            .disabled(store.isPerformingAction)
            .accessibilityIdentifier("ew.topbar.rollback")
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    static func uncheckedView(tab: WorkbenchTab) -> some View {
        return VStack(spacing: 0) {
            HStack {
                Label("MacFoundry Manager", systemImage: "questionmark.circle")
                    .font(.title3.weight(.semibold))
                Spacer()
                Text("UI only · Not checked / 仅界面 · 未检查").font(.headline)
            }.padding()
            Divider()
            tabNavigationBar(.constant(tab))
            Divider()
            switch tab {
            case .environment:
                // ImageRenderer needs the page content, not a native scroll container.
                Color.clear.overlay(alignment: .top) {
                    EnvironmentPage(live: nil).fixedSize(horizontal: false, vertical: true)
                }.clipped()
            case .modules:
                ModulesPage.unchecked
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            case .ecosystem:
                uncheckedSummary(tab, checks: ["Historical index", "Native remakes", "Local packages"])
            case .activity:
                uncheckedSummary(tab, checks: ["Service activity", "Resource usage", "Log files"])
            }
            Divider()
            Text("CLI not run · Services, permissions and system effects not checked / 未检查服务、权限或实际系统效果")
                .font(.caption).padding()
        }
        .frame(width: 980, height: 680)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private static func uncheckedSummary(_ tab: WorkbenchTab, checks: [String]) -> some View {
        VStack(spacing: 12) {
            Image(systemName: tab.symbolName).font(.largeTitle)
            Text(tab.rawValue).font(.title2)
            Text(tab.subtitle).foregroundStyle(.secondary)
            ForEach(checks, id: \.self) { name in
                HStack {
                    Text(name)
                    Spacer()
                    Label("Not checked / 未检查", systemImage: "questionmark.circle")
                        .foregroundStyle(.secondary)
                }
                .padding().frame(width: 520)
                .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private static func tabNavigationBar(_ selection: Binding<WorkbenchTab>) -> some View {
        HStack(spacing: 8) {
            ForEach(WorkbenchTab.allCases) { tab in
                let selected = (selection.wrappedValue == tab)
                Button {
                    selection.wrappedValue = tab
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: tab.symbolName)
                        VStack(alignment: .leading, spacing: 0) {
                            Text(tab.rawValue)
                                .font(.callout.weight(selected ? .semibold : .regular))
                            Text(tab.subtitle)
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 6)
                    .background(RoundedRectangle(cornerRadius: 8).fill(selected ? Color.accentColor.opacity(0.16) : Color.clear))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(selected ? Color.accentColor.opacity(0.5) : Color.clear, lineWidth: 1))
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("ew.nav.\(tab.rawValue)")
            }
            Spacer()
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .background(Color(nsColor: .controlBackgroundColor).opacity(0.5))
    }

    private func bannerStrip(_ banner: BannerNotice) -> some View {
        let color: Color = {
            switch banner.severity {
            case .success: return .green
            case .warning: return .orange
            case .error: return .red
            case .info: return .blue
            }
        }()
        return HStack(spacing: 10) {
            Image(systemName: banner.severity == .error ? "xmark.octagon.fill" : (banner.severity == .warning ? "exclamationmark.triangle.fill" : "checkmark.circle.fill"))
                .foregroundStyle(color)
            VStack(alignment: .leading, spacing: 1) {
                Text(banner.title).font(.caption.weight(.semibold))
                Text(banner.detail).font(.caption).foregroundStyle(.secondary).lineLimit(2)
            }
            Spacer()
            Button {
                store.banner = nil
            } label: {
                Image(systemName: "xmark")
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .background(color.opacity(0.1))
    }

    private var footerBar: some View {
        HStack(spacing: 12) {
            Text(store.bridge.cliPath != nil ? "CLI: \(store.bridge.cliPath!.lastPathComponent)" : "CLI: not found")
                .font(.caption2.monospaced())
                .foregroundStyle(.secondary)
            if store.bridge.isIsolatedStateMode {
                Text("Isolated State Mode")
                    .font(.caption2.weight(.semibold))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1)
                    .background(Capsule().fill(Color.blue.opacity(0.14)))
                    .foregroundStyle(.blue)
            }
            Spacer()
            if let ts = store.lastUpdated {
                Text("\(store.isStale ? "Stale · last success" : "Updated") \(ts.formatted(date: .omitted, time: .standard))")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
            if store.isStale && store.lastUpdated == nil {
                Text("Stale · no successful refresh").font(.caption2).foregroundStyle(.orange)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 6)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private var badgeColor: Color {
        switch store.badgeState {
        case .active: return .green
        case .resident: return .orange
        case .stale: return .orange
        case .disabled: return .secondary
        case .safeMode: return .orange
        case .envWarning: return .yellow
        }
    }
}

struct RollbackAuditSheet: View {
    let report: RollbackReport
    let notice: BannerNotice
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Image(systemName: notice.severity == .success ? "checkmark.shield.fill" : "exclamationmark.triangle.fill")
                    .font(.system(size: 26))
                    .foregroundStyle(notice.severity == .success ? Color.green : Color.red)
                VStack(alignment: .leading, spacing: 2) {
                    Text(notice.title)
                        .font(.headline)
                    Text(notice.detail).font(.caption).textSelection(.enabled)
                    Text("Receipt: \(report.auditSummary)")
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                }
            }

            VStack(alignment: .leading, spacing: 6) {
                ForEach(report.steps.indices, id: \.self) { index in
                    let step = report.steps[index]
                    let succeeded = step.failure == nil
                    HStack {
                        Image(systemName: succeeded ? "checkmark.circle.fill" : "xmark.circle.fill")
                            .foregroundStyle(succeeded ? Color.green : Color.red)
                        Text(step.step)
                            .font(.system(.caption, design: .monospaced, weight: .semibold))
                        Spacer()
                        if let pid = step.dockPid {
                            Text("Dock PID \(pid)").font(.caption2.monospaced()).foregroundStyle(.secondary)
                        }
                        if let err = step.error, !err.isEmpty {
                            Text(err).font(.caption2).foregroundStyle(.red)
                        }
                    }
                }
            }
            .padding(10)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))

            HStack {
                Spacer()
                Button("Done") { dismiss() }
                    .buttonStyle(.borderedProminent)
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(18)
        .frame(width: 480)
    }
}
