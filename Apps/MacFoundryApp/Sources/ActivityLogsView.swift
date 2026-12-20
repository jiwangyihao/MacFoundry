import SwiftUI

struct ActivityLogsView: View {
    @ObservedObject var store: WorkbenchStore

    var body: some View {
        ActivityPage(live: .init(status: store.status, policy: store.policy, daemonCpuPercent: store.daemonCpuPercent)) {
            if !store.availableLogFiles.isEmpty {
                Picker("Source", selection: Binding(
                    get: { store.selectedLogURL ?? store.availableLogFiles[0] },
                    set: { store.selectLogFile($0) }
                )) {
                    ForEach(store.availableLogFiles, id: \.self) { url in
                        Text(url.lastPathComponent).tag(url)
                    }
                }
                .pickerStyle(.menu)
                .frame(maxWidth: 260)
            }
            TextField("Filter logs...", text: $store.logSearchText)
                .textFieldStyle(.roundedBorder)
                .frame(width: 160)
            Toggle("Auto", isOn: $store.autoRefreshLogs)
                .toggleStyle(.checkbox)
            Button {
                store.reloadLogs()
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.bordered)
        } logs: {
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 4) {
                    if store.filteredLogEntries.isEmpty {
                        Text("No log entries found in \(store.bridge.logDirURL.lastPathComponent) or state events.jsonl yet.")
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                            .padding(10)
                    } else {
                        ForEach(store.filteredLogEntries) { entry in
                            HStack(alignment: .top, spacing: 8) {
                                Text(entry.level)
                                    .font(.caption2.weight(.bold).monospaced())
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1)
                                    .background(RoundedRectangle(cornerRadius: 4).fill(levelColor(entry.level).opacity(0.16)))
                                    .foregroundStyle(levelColor(entry.level))
                                if let ts = entry.timestamp {
                                    Text(ts)
                                        .font(.caption2.monospaced())
                                        .foregroundStyle(.secondary)
                                }
                                Text(entry.rawLine)
                                    .font(.system(.caption, design: .monospaced))
                                    .textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .padding(.vertical, 2)
                        }
                    }
                }
                .padding(8)
            }
        }
    }

    static var unchecked: some View {
        ActivityPage(live: nil) {
            EmptyView()
        } logs: {
            Label("Logs and events not checked / 未检查日志与事件", systemImage: "questionmark.circle")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity)
        }
    }

    private func levelColor(_ level: String) -> Color {
        switch level {
        case "ERROR": return .red
        case "WARN": return .orange
        default: return .blue
        }
    }
}

private struct ActivityPage<Controls: View, Logs: View>: View {
    struct Live {
        let status: ServiceStatusReport?
        let policy: PolicyReport?
        let daemonCpuPercent: Double?
    }

    let live: Live?
    @ViewBuilder let controls: () -> Controls
    @ViewBuilder let logs: () -> Logs

    private let unchecked = "Not checked / 未检查"

    private let columns = [
        GridItem(.flexible(), spacing: 10),
        GridItem(.flexible(), spacing: 10),
        GridItem(.flexible(), spacing: 10),
    ]

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            metricsGrid
            hiddenSlotsBar
            logViewerSection
        }
        .padding(16)
        .accessibilityIdentifier("ew.tab.activity")
    }

    private var metricsGrid: some View {
        let lc = live?.status?.launchctl
        let dm = live?.status?.daemon
        let rssText: String = {
            guard let kb = dm?.daemonRssKb else { return "—" }
            if kb >= 1024 {
                return String(format: "%.1f MB", Double(kb) / 1024.0)
            }
            return "\(kb) KB"
        }()
        let cpuText: String = {
            guard let cpu = live?.daemonCpuPercent else { return "—" }
            return String(format: "%.1f%%", cpu)
        }()

        return LazyVGrid(columns: columns, spacing: 10) {
            metricCard(
                title: "LaunchAgent",
                value: lc?.displayValue ?? "Unknown",
                detail: "state=\(lc?.state ?? "unknown") · plist=\(live?.status?.plistExists.map { $0 ? "present" : "absent" } ?? "unknown")",
                symbol: "bolt.shield",
                tint: (lc?.loaded == true) ? .green : .secondary
            )
            metricCard(
                title: "Target Host (Dock)",
                value: dm?.watchedDockPid.map { "PID \($0)" } ?? "Not Attached",
                detail: "moduleLoaded=\(dm?.loaded == true ? "true" : "false")",
                symbol: "dock.rectangle",
                tint: (dm?.loaded == true) ? .blue : .secondary
            )
            metricCard(
                title: "Hidden Dock Slots",
                value: "\(dm?.hiddenBundles.count ?? 0)",
                detail: "debounce=\(dm?.hideDebounceMs ?? live?.policy?.hideDebounceMs ?? 250)ms",
                symbol: "eye.slash",
                tint: (dm?.hiddenBundles.isEmpty == false) ? .purple : .secondary
            )
            metricCard(
                title: "Restart Readmissions",
                value: "\(dm?.restartReadmissionCount ?? 0)",
                detail: "Dock restart auto-reattach",
                symbol: "arrow.triangle.2.circlepath",
                tint: .blue
            )
            metricCard(
                title: "Observer Recoveries",
                value: "\(dm?.observerRestartCount ?? 0)",
                detail: "space-observer auto-restarts",
                symbol: "heart.text.square",
                tint: .teal
            )
            metricCard(
                title: "Memory / CPU",
                value: "\(rssText) · \(cpuText)",
                detail: "Ordinary-user daemon footprint",
                symbol: "cpu",
                tint: .indigo
            )
        }
    }

    private func metricCard(title: String, value: String, detail: String, symbol: String, tint: Color) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Image(systemName: symbol)
                    .foregroundStyle(live == nil ? Color.secondary : tint)
                Text(title)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
            }
            Text(live == nil ? unchecked : value)
                .font(.system(.title3, design: .rounded, weight: .semibold))
                .lineLimit(1)
            Text(live == nil ? "UI only / 仅界面" : detail)
                .font(.caption2.monospaced())
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.tail)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.2), lineWidth: 1))
    }

    private var hiddenSlotsBar: some View {
        let hidden = live?.status?.daemon.hiddenBundles ?? []
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text("Currently Hidden Bundles / 当前隐藏槽位:")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                if live == nil {
                    Text(unchecked)
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                } else if hidden.isEmpty {
                    Text("None")
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                } else {
                    Text(hidden.joined(separator: ", "))
                        .font(.caption.monospaced())
                        .textSelection(.enabled)
                }
                Spacer()
                if let lastAction = live?.status?.daemon.lastAction, !lastAction.isEmpty {
                    Text("lastAction=\(lastAction)")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
            }
            if let lastError = live?.status?.daemon.lastError, !lastError.isEmpty {
                Text("lastError: \(lastError)")
                    .font(.caption.monospaced())
                    .foregroundStyle(.orange)
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.2), lineWidth: 1))
    }

    private var logViewerSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Text("Live Logs & Events / 实时日志")
                    .font(.subheadline.weight(.semibold))
                Spacer()
                controls()
            }

            logs()
            .frame(minHeight: 190, maxHeight: .infinity)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .textBackgroundColor)))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.25), lineWidth: 1))
        }
    }
}
