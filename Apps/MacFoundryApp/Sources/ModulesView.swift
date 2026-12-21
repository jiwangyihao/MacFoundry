import AppKit
import SwiftUI

private let moduleCommandsUnavailable = "This CLI cannot approve or revoke targets or toggle individual modules. / 当前 CLI 不支持目标批准、撤销或单项开关。"

struct ModulesPage<Actions: View, Cards: View>: View {
    let rows: [ModuleApprovalCoverage]?
    @ViewBuilder let actions: () -> Actions
    @ViewBuilder let cards: () -> Cards

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 3) {
                    if let rows {
                        Text("Installed Modules / 已安装模块 · \(rows.count)")
                            .font(.headline)
                        Text(ModuleApprovalCoverage.summary(rows))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        Text("Installed Modules / 已安装模块")
                            .font(.headline)
                        Text("Not checked / 未检查")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                actions()
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.secondary.opacity(0.2), lineWidth: 1))

            if let rows, !rows.isEmpty {
                cards()
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    if rows == nil {
                        Text("Module inventory not checked / 未检查模块清单")
                            .font(.headline)
                        Text("Target approvals and running instances were not checked. / 未检查目标批准情况和运行实例。")
                    } else {
                        Text("No modules discovered yet / 暂未发现已安装模块")
                            .font(.headline)
                        Text("Import a built module directory, then review its digest and approve each intended target. Enabling intent is separate from live execution.")
                    }
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
            }
        }
        .padding(16)
    }
}

extension ModulesPage where Actions == EmptyView, Cards == EmptyView {
    static var unchecked: Self {
        Self(rows: nil, actions: { EmptyView() }, cards: { EmptyView() })
    }
}

struct ModulesView: View {
    @ObservedObject var store: WorkbenchStore
    @State private var copiedShaId: String? = nil

    private func chooseModuleDirectory() {
        let panel = NSOpenPanel()
        panel.title = "Import a Built MacFoundry Module"
        panel.message = "Choose a directory containing module.json and its signed dylib. Import leaves it disabled."
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.directoryURL = store.bridge.repoRoot
        panel.begin { response in
            guard response == .OK, let directory = panel.url else { return }
            Task { @MainActor in await store.importModule(directory: directory) }
        }
    }

    var body: some View {
        let rows = store.moduleRows
        ScrollView {
            ModulesPage(rows: rows) {
                headerActions
            } cards: {
                if !store.supportsModuleSubcommands {
                    Text(moduleCommandsUnavailable)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                ForEach(rows) { row in
                    moduleCard(row)
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("ew.tab.modules")
    }

    private var headerActions: some View {
        Group {
            Text(store.supportsModuleSubcommands ? "MacFoundry Module API" : "Compatibility Mode (ewctl)")
                .font(.caption2.weight(.semibold))
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(Capsule().fill((store.supportsModuleSubcommands ? Color.blue : Color.secondary).opacity(0.15)))
                .foregroundStyle(store.supportsModuleSubcommands ? Color.blue : Color.secondary)
            Button("Import Module…", systemImage: "square.and.arrow.down") {
                chooseModuleDirectory()
            }
            .disabled(store.moduleCommandsDisabled)
            .accessibilityIdentifier("ew.modules.importButton")
            if let first = store.modules.first(where: { $0.isDockModule }) {
                Button {
                    store.pendingConfigModule = first
                } label: {
                    Label("Zero-Slot Policy", systemImage: "slider.horizontal.3")
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("ew.modules.globalPolicyButton")
            }
        }
    }

    private func moduleCard(_ approval: ModuleApprovalCoverage) -> some View {
        let mod = approval.module
        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 10) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 8) {
                        Text(mod.name)
                            .font(.headline)
                        Text("v\(mod.version)")
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                        if let lic = mod.license, !lic.isEmpty {
                            Text(lic)
                                .font(.caption2)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background(Capsule().fill(Color.secondary.opacity(0.14)))
                        }
                    }
                    Text(mod.id)
                        .font(.system(.caption, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                ApprovalBadge(approval: approval)
                Toggle("Requested", isOn: Binding(
                    get: { mod.enabled },
                    set: { next in Task { await store.toggleModule(mod, enabled: next) } }
                ))
                .toggleStyle(.switch)
                .accessibilityLabel("Requested state for \(mod.name)")
                .help(store.supportsModuleSubcommands ? "The switch shows the requested state, not host execution. Refresh to check the latest report." : moduleCommandsUnavailable)
                .disabled(store.moduleCommandsDisabled || (!mod.enabled && !mod.approved))
                .accessibilityIdentifier("ew.module.toggle.\(mod.id)")
            }

            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text("Targets:")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                if approval.targets.isEmpty {
                    Text("None declared")
                        .font(.caption)
                        .foregroundStyle(.orange)
                } else {
                    let labels = ForEach(approval.targets, id: \.self) { target in
                        Text(approval.targetLabel(target))
                            .font(.caption.monospaced())
                            .foregroundStyle(approval.approvedTargets.contains(target) ? Color.green : Color.secondary)
                    }
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 8) { labels }.fixedSize()
                        VStack(alignment: .leading, spacing: 4) { labels }
                    }
                }
            }
            if !mod.isDockModule || !mod.instances.isEmpty {
                ModuleInstancesView(approval: approval, snapshotStale: store.isStale, onApproveTarget: { target in
                    store.pendingApprovalTarget = target
                    store.pendingApprovalModule = mod
                })
                .disabled(store.moduleCommandsDisabled)
            } else if store.supportsModuleSubcommands {
                let active = !store.isStale && mod.runtimeState == "active" &&
                    mod.runtimeDetails["runtimeSource"]?.stringValue == "daemon_status" &&
                    mod.runtimeDetails["unloadPending"]?.boolValue != true
                Text(active ? "Last Dock report: active" : "Dock execution not confirmed")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            if !mod.capabilities.isEmpty {
                HStack(spacing: 6) {
                    Text("Capabilities:")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    ForEach(mod.capabilities, id: \.self) { cap in
                        Text(cap)
                            .font(.caption2.monospaced())
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(Capsule().fill(Color.purple.opacity(0.14)))
                            .foregroundStyle(Color.purple)
                    }
                }
            }

            HStack(spacing: 8) {
                Text("SHA-256:")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Text(mod.shortSha256)
                    .font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                if let fullSha = mod.dylibSha256, !fullSha.isEmpty {
                    Button(copiedShaId == mod.id ? "Copied" : "Copy SHA") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(fullSha, forType: .string)
                        copiedShaId = mod.id
                    }
                    .buttonStyle(.borderless)
                    .font(.caption)
                }
                Spacer()
                if let rt = approval.aggregateState, rt != "enabled" {
                    Text("Last reported state: \(rt)")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
            }
            if let reason = mod.runtimeReason {
                Text(reason).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
            }
            if mod.instances.isEmpty, let pid = mod.runtimeDetails["hostPid"]?.intValue,
               let target = mod.runtimeDetails["targetBundleId"]?.stringValue {
                Text("Host: \(target) · PID \(pid)").font(.caption.monospaced())
            }

            Divider()

            HStack(spacing: 10) {
                Button {
                    store.pendingApprovalTarget = nil
                    store.pendingApprovalModule = mod
                } label: {
                    Label("Target Approvals…", systemImage: "checkmark.shield")
                }
                .buttonStyle(.bordered)
                .disabled(store.moduleCommandsDisabled)
                .accessibilityIdentifier("ew.module.approvalButton.\(mod.id)")

                Button {
                    store.pendingConfigModule = mod
                } label: {
                    Label("Configure...", systemImage: "gearshape")
                }
                .buttonStyle(.bordered)
                .disabled(store.isPerformingAction || (!store.supportsModuleSubcommands && !mod.isDockModule))
                .accessibilityIdentifier("ew.module.configButton.\(mod.id)")

                if mod.enabled && mod.needsManualSession && store.supportsModuleSubcommands {
                    Button("Start Manual Session…") { store.pendingManualSessionModule = mod }
                        .disabled(store.isPerformingAction)
                        .accessibilityIdentifier("ew.module.manualSessionButton.\(mod.id)")
                }

                Spacer()
                if let path = mod.installedPath, !path.isEmpty {
                    Text(path)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
            }
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.secondary.opacity(0.22), lineWidth: 1))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("ew.module.card.\(mod.id)")
    }
}

private struct ApprovalBadge: View {
    let approval: ModuleApprovalCoverage

    var body: some View {
        let color = approval.level == .full ? Color.green : Color.orange
        Text(approval.badgeTitle)
            .font(.caption.weight(.semibold))
            .fixedSize()
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(Capsule().fill(color.opacity(0.16)))
            .foregroundStyle(color)
    }
}

struct ModuleApprovalSheet: View {
    @ObservedObject var store: WorkbenchStore
    let module: ModuleDescriptor
    let initialTarget: String?
    @Environment(\.dismiss) private var dismiss
    @State private var selectedTarget: String = ""
    @State private var preparationError: String?

    var body: some View {
        let approval = ModuleApprovalCoverage(module, supportsModuleSubcommands: store.supportsModuleSubcommands)
        let targetIsDeclared = approval.targets.contains(selectedTarget)
        let targetApproved = approval.approvedTargets.contains(selectedTarget)
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: "checkmark.shield.fill")
                    .font(.system(size: 28))
                    .foregroundStyle(Color.blue)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Module Target Approvals / 逐目标准入")
                        .font(.headline)
                    Text("\(module.name) (\(module.id) · v\(module.version))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                ApprovalBadge(approval: approval)
            }

            VStack(alignment: .leading, spacing: 8) {
                Text("Explicit Target Host(s) (No Wildcards Permitted):")
                    .font(.caption.weight(.semibold))
                Picker("Target / 目标", selection: $selectedTarget) {
                    Text(approval.targets.isEmpty ? "None declared" : "Choose a target…").tag("")
                    ForEach(approval.targets, id: \.self) { target in
                        Text(approval.targetLabel(target)).tag(target)
                    }
                }
                .accessibilityIdentifier("ew.module.approvalTarget")
                .disabled(store.moduleCommandsDisabled || approval.targets.isEmpty)
                .onChange(of: selectedTarget) { _, _ in preparationError = nil }
                if targetIsDeclared {
                    Text(targetApproved ? "This target is approved for the installed SHA-256." : "This target is not approved.")
                        .font(.caption).foregroundStyle(.secondary)
                }

                Text("Full SHA-256 Digest / 完整代码哈希:")
                    .font(.caption.weight(.semibold))
                    .padding(.top, 4)
                ModuleDigestView(module: module)

                if !module.capabilities.isEmpty {
                    Text("Declared Capabilities: \(module.capabilities.joined(separator: ", "))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(10)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))

            Text(store.supportsModuleSubcommands
                 ? "Approval pins the reviewed digest to this target only. Binary changes require review again. Revocation disables the module; only live host status confirms teardown."
                 : moduleCommandsUnavailable)
                .font(.caption)
                .foregroundStyle(.secondary)

            if store.supportsModuleSubcommands && module.canStageTarget(selectedTarget) {
                HStack {
                    Button("Prepare Target Copy") {
                        Task { [selectedTarget] in
                            if await store.stageModule(module, target: selectedTarget) {
                                dismiss()
                            } else {
                                preparationError = store.banner?.detail
                            }
                        }
                    }
                    .disabled(store.isPerformingAction)
                    .accessibilityIdentifier("ew.module.prepareTargetCopy")
                    Text("Verify and copy the reviewed binary for this target. This does not load or enable the module.")
                        .font(.caption).foregroundStyle(.secondary)
                }
                if let preparationError {
                    Text(preparationError).foregroundStyle(.red).textSelection(.enabled)
                }
            }

            HStack {
                Spacer()
                Button("Cancel") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .disabled(store.isPerformingAction)
                Button("Revoke Target") {
                    Task { if await store.revokeModule(module, target: selectedTarget) { dismiss() } }
                }
                .disabled(store.moduleCommandsDisabled || !targetIsDeclared || !targetApproved)
                Button("Approve Target") {
                    Task { if await store.approveModule(module, target: selectedTarget) { dismiss() } }
                }
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("ew.module.approveTarget")
                .disabled(store.moduleCommandsDisabled || !targetIsDeclared || module.fullSHA256 == nil)
            }
        }
        .padding(18)
        .frame(width: 520)
        .interactiveDismissDisabled(store.isPerformingAction)
        .onAppear {
            if let initialTarget, approval.targets.contains(initialTarget) {
                selectedTarget = initialTarget
            } else if approval.targets.count == 1 && module.stagingTargets.isEmpty {
                selectedTarget = approval.targets[0]
            }
        }
    }
}

struct ManualSessionSheet: View {
    @ObservedObject var store: WorkbenchStore
    let module: ModuleDescriptor
    @Environment(\.dismiss) private var dismiss
    @State private var selectedTarget = ""
    @State private var pidText = ""
    @State private var failure: String?

    var body: some View {
        let request = ManualSessionRequest(module: module, target: selectedTarget, pidText: pidText)
        VStack(alignment: .leading, spacing: 14) {
            Text("Start Manual Session / 手动启动会话").font(.headline)
            Text("\(module.name) (\(module.id) · v\(module.version))").font(.caption)
            VStack(alignment: .leading, spacing: 6) {
                Text("Full SHA-256 Digest / 完整代码哈希:").font(.caption.weight(.semibold))
                ModuleDigestView(module: module)
            }
            Picker("Approved target", selection: $selectedTarget) {
                Text("Choose a target…").tag("")
                ForEach(module.approvedManualSessionTargets, id: \.self) { target in
                    Text(target).tag(target)
                }
            }
            .accessibilityIdentifier("ew.module.manualTarget")
            HStack {
                Text("Process ID (PID)")
                TextField("Enter a positive numeric PID", text: $pidText)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityLabel("Process ID (PID)")
                    .accessibilityIdentifier("ew.module.manualPID")
            }
            Text("Confirm the full digest and the PID of the already running target. This starts one session only. MacFoundry will not launch the app, reconnect automatically or bypass security protections.")
                .font(.callout).fixedSize(horizontal: false, vertical: true)
            if let failure {
                Text(failure).foregroundStyle(.red).textSelection(.enabled)
                    .accessibilityIdentifier("ew.module.manualError")
            }
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Start Manual Session") {
                    guard let request else { return }
                    Task {
                        if await store.startManualSession(request) {
                            dismiss()
                        } else {
                            failure = store.banner?.detail
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(request == nil || !store.supportsModuleSubcommands)
                .accessibilityIdentifier("ew.module.startManualSession")
            }
        }
        .disabled(store.isPerformingAction)
        .interactiveDismissDisabled(store.isPerformingAction)
        .padding(18)
        .frame(width: 520)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("ew.module.manualSession")
    }
}

private struct ModuleDigestView: View {
    let module: ModuleDescriptor

    var body: some View {
        Text(module.fullSHA256 ?? "Full digest unavailable — review the installed module again.")
            .font(.system(.caption, design: .monospaced))
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
            .padding(8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.06)))
            .accessibilityIdentifier("ew.module.fullSHA256")
    }
}

struct ModuleConfigSheet: View {
    @ObservedObject var store: WorkbenchStore
    let module: ModuleDescriptor
    @Environment(\.dismiss) private var dismiss

    @State private var mode: String = "all_non_pinned"
    @State private var protectDefaults: Bool = true
    @State private var hideDebounceMs: Double = 250
    @State private var userExcludes: [String] = []
    @State private var newExcludeInput: String = ""
    @State private var rawConfigJSON: String = "{}"

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Configure \(module.name) / 参数与策略配置")
                .font(.headline)
            Text("Module ID: \(module.id)")
                .font(.caption.monospaced())
                .foregroundStyle(.secondary)

            if module.isDockModule {
                Form {
                    Picker("Zero-Slot Mode / 作用范围", selection: $mode) {
                        Text("All Non-Pinned Apps (all_non_pinned)").tag("all_non_pinned")
                        Text("All Running Apps, Including Pinned (all_running)").tag("all_running")
                        Text("Scoped Allowlist Only (scoped)").tag("scoped")
                    }
                    Toggle("Protect defaults (WeChat, Edge, TeRN, Terminal and system apps)", isOn: $protectDefaults)
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text("Hide Debounce / 隐藏防抖延迟")
                            Spacer()
                            Text("\(Int(hideDebounceMs)) ms")
                                .font(.system(.caption, design: .monospaced))
                                .foregroundStyle(.secondary)
                        }
                        Slider(value: $hideDebounceMs, in: 0...5000, step: 50)
                    }
                }
                .formStyle(.grouped)
                Text("Pinned apps are covered by All Running or an explicit scoped allowlist. Protected and excluded apps stay visible; Finder and Dock are always protected. Real minimized windows retain their verified desktop ownership.")
                    .font(.caption)
                    .foregroundStyle(.secondary)

                VStack(alignment: .leading, spacing: 6) {
                    Text("Protected Exclusion List / 受保护排除名单")
                        .font(.caption.weight(.semibold))
                    HStack {
                        TextField("com.example.AppBundleId", text: $newExcludeInput)
                            .textFieldStyle(.roundedBorder)
                        Button("Add") {
                            let trimmed = newExcludeInput.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !trimmed.isEmpty && !userExcludes.contains(trimmed) {
                                userExcludes.append(trimmed)
                                userExcludes.sort()
                                newExcludeInput = ""
                            }
                        }
                        .buttonStyle(.bordered)
                    }
                    ScrollView {
                        VStack(alignment: .leading, spacing: 4) {
                            if userExcludes.isEmpty {
                                Text("No custom user exclusions (default system protections remain active when enabled).")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            } else {
                                ForEach(userExcludes, id: \.self) { bid in
                                    HStack {
                                        Text(bid).font(.system(.caption, design: .monospaced))
                                        Spacer()
                                        Button {
                                            userExcludes.removeAll { $0 == bid }
                                        } label: {
                                            Image(systemName: "minus.circle.fill").foregroundStyle(.red)
                                        }
                                        .buttonStyle(.plain)
                                    }
                                }
                            }
                        }
                    }
                    .frame(maxHeight: 110)
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.04)))
                }
            } else if store.supportsModuleSubcommands {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Module JSON Config (macfoundry module-config --set-json):")
                        .font(.caption.weight(.semibold))
                    TextEditor(text: $rawConfigJSON)
                        .font(.system(.caption, design: .monospaced))
                        .frame(height: 80)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.25), lineWidth: 1))
                        .accessibilityIdentifier("ew.module.configJSON")
                }
            }

            HStack {
                Spacer()
                Button("Cancel") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("Save Changes") {
                    Task {
                        if module.isDockModule {
                            let origExcludes = Set(store.policy?.excludeBundles ?? [])
                            let nextExcludes = Set(userExcludes)
                            await store.savePolicyConfig(
                                mode: mode, protectDefaults: protectDefaults,
                                hideDebounceMs: Int(hideDebounceMs),
                                addExclude: Array(nextExcludes.subtracting(origExcludes)).sorted(),
                                removeExclude: Array(origExcludes.subtracting(nextExcludes)).sorted()
                            )
                            dismiss()
                        } else if await store.saveModuleConfig(module, configJSON: rawConfigJSON) {
                            dismiss()
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .accessibilityIdentifier("ew.module.saveConfig")
                .disabled(store.isPerformingAction)
            }
        }
        .padding(18)
        .frame(width: 540)
        .onAppear {
            if module.isDockModule, let p = store.policy {
                mode = p.mode
                protectDefaults = p.protectDefaults
                hideDebounceMs = Double(p.hideDebounceMs)
                userExcludes = p.excludeBundles
            }
            if let data = try? JSONEncoder().encode(module.config),
               let str = String(data: data, encoding: .utf8) {
                rawConfigJSON = str
            }
        }
    }
}
