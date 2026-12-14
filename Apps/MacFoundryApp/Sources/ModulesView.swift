import AppKit
import SwiftUI

struct ModulesView: View {
    @ObservedObject var store: WorkbenchStore
    @State private var copiedShaId: String? = nil

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                summaryHeader
                if store.modules.isEmpty {
                    emptyStateCard
                } else {
                    ForEach(store.modules) { module in
                        moduleCard(module)
                    }
                }
            }
            .padding(16)
        }
        .accessibilityIdentifier("ew.tab.modules")
    }

    private var summaryHeader: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Text("Installed Modules / 已安装模块")
                    .font(.headline)
                let approvedCount = store.modules.filter { $0.approved }.count
                let enabledCount = store.modules.filter { $0.enabled }.count
                Text("\(store.modules.count) module(s) · \(approvedCount) approved · \(enabledCount) enabled")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Text(store.supportsModuleSubcommands ? "MacFoundry Module API" : "Compatibility Mode (ewctl)")
                .font(.caption2.weight(.semibold))
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(Capsule().fill((store.supportsModuleSubcommands ? Color.blue : Color.secondary).opacity(0.15)))
                .foregroundStyle(store.supportsModuleSubcommands ? Color.blue : Color.secondary)
            if let first = store.modules.first {
                Button {
                    store.pendingConfigModule = first
                } label: {
                    Label("Zero-Slot Policy", systemImage: "slider.horizontal.3")
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("ew.modules.globalPolicyButton")
            }
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.secondary.opacity(0.2), lineWidth: 1))
    }

    private var emptyStateCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("No modules discovered yet / 暂未发现已安装模块")
                .font(.headline)
            Text("Run Scripts/macfoundry install (or Scripts/ewctl install) or install declarative modules into ~/.local/share/MacFoundry/modules/<module_id>/ (fail-closed by default).")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
    }

    private func moduleCard(_ mod: ModuleDescriptor) -> some View {
        VStack(alignment: .leading, spacing: 10) {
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
                approvalBadge(approved: mod.approved)
                Toggle("", isOn: Binding(
                    get: { mod.enabled },
                    set: { next in Task { await store.toggleModule(mod, enabled: next) } }
                ))
                .toggleStyle(.switch)
                .labelsHidden()
                .disabled(store.isPerformingAction || (!mod.approved && store.supportsModuleSubcommands))
                .accessibilityIdentifier("ew.module.toggle.\(mod.id)")
            }

            HStack(spacing: 8) {
                Text("Targets:")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                if mod.targets.isEmpty {
                    Text("None declared")
                        .font(.caption)
                        .foregroundStyle(.orange)
                } else {
                    ForEach(mod.targets, id: \.self) { t in
                        Text(t.minOsVersion != nil ? "\(t.bundleId) (macOS \(t.minOsVersion!)+)" : t.bundleId)
                            .font(.system(.caption, design: .monospaced))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(RoundedRectangle(cornerRadius: 5).fill(Color.blue.opacity(0.12)))
                            .foregroundStyle(Color.blue)
                    }
                }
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
                if let rt = mod.runtimeState, !rt.isEmpty {
                    Text("State: \(rt)")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
            }

            Divider()

            HStack(spacing: 10) {
                Button {
                    store.pendingApprovalModule = mod
                } label: {
                    Label(mod.approved ? "Revoke Approval..." : "Approve Module...", systemImage: mod.approved ? "hand.raised.fill" : "checkmark.shield")
                }
                .buttonStyle(.bordered)
                .tint(mod.approved ? .orange : .green)
                .disabled(store.isPerformingAction)
                .accessibilityIdentifier("ew.module.approvalButton.\(mod.id)")

                Button {
                    store.pendingConfigModule = mod
                } label: {
                    Label("Configure...", systemImage: "gearshape")
                }
                .buttonStyle(.bordered)
                .disabled(store.isPerformingAction)
                .accessibilityIdentifier("ew.module.configButton.\(mod.id)")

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
        .accessibilityIdentifier("ew.module.card.\(mod.id)")
    }

    private func approvalBadge(approved: Bool) -> some View {
        Text(approved ? "Approved" : "Unapproved")
            .font(.caption2.weight(.semibold))
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(Capsule().fill((approved ? Color.green : Color.orange).opacity(0.16)))
            .foregroundStyle(approved ? Color.green : Color.orange)
    }
}

struct ModuleApprovalSheet: View {
    @ObservedObject var store: WorkbenchStore
    let module: ModuleDescriptor
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: module.approved ? "hand.raised.circle.fill" : "checkmark.shield.fill")
                    .font(.system(size: 28))
                    .foregroundStyle(module.approved ? Color.orange : Color.green)
                VStack(alignment: .leading, spacing: 2) {
                    Text(module.approved ? "Revoke Module Approval / 撤销模块准入" : "Approve Module for Host / 显式批准模块准入")
                        .font(.headline)
                    Text("\(module.name) (\(module.id) · v\(module.version))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }

            VStack(alignment: .leading, spacing: 8) {
                Text("Explicit Target Host(s) (No Wildcards Permitted):")
                    .font(.caption.weight(.semibold))
                ForEach(module.targets, id: \.self) { target in
                    Text("• \(target.bundleId)")
                        .font(.system(.caption, design: .monospaced))
                }

                Text("Full SHA-256 Digest / 完整代码哈希:")
                    .font(.caption.weight(.semibold))
                    .padding(.top, 4)
                Text(module.dylibSha256 ?? "(digest unavailable — build module before approving)")
                    .font(.system(.caption, design: .monospaced))
                    .textSelection(.enabled)
                    .padding(8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.06)))

                if !module.capabilities.isEmpty {
                    Text("Declared Capabilities: \(module.capabilities.joined(separator: ", "))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(10)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))

            Text(module.approved
                 ? "Revoking immediately returns this module to fail-closed state so it will not load on next reconciliation or host restart."
                 : "Two-Gate Fail-Closed Admission: approving pins this exact SHA-256 to the explicit target bundle ID above. Any binary change requires re-approval.")
                .font(.caption)
                .foregroundStyle(.secondary)

            HStack {
                Spacer()
                Button("Cancel") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button(module.approved ? "Confirm Revoke" : "Confirm Approve") {
                    Task {
                        if module.approved {
                            await store.revokeModule(module)
                        } else {
                            await store.approveModule(module)
                        }
                        dismiss()
                    }
                }
                .buttonStyle(.borderedProminent)
                .tint(module.approved ? .orange : .green)
                .disabled(store.isPerformingAction)
            }
        }
        .padding(18)
        .frame(width: 520)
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

            Form {
                Picker("Zero-Slot Mode / 作用范围", selection: $mode) {
                    Text("All Non-Pinned Apps (all_non_pinned)").tag("all_non_pinned")
                    Text("Scoped Allowlist Only (scoped)").tag("scoped")
                }
                Toggle("Protect System & Critical Defaults (Finder, Dock, SystemUIServer, etc.)", isOn: $protectDefaults)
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

            if store.supportsModuleSubcommands && module.source != "legacy-fallback" {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Module JSON Config (macfoundry module-config --set-json):")
                        .font(.caption.weight(.semibold))
                    TextEditor(text: $rawConfigJSON)
                        .font(.system(.caption, design: .monospaced))
                        .frame(height: 80)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.25), lineWidth: 1))
                }
            }

            HStack {
                Spacer()
                Button("Cancel") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("Save Changes") {
                    let origExcludes = Set(store.policy?.excludeBundles ?? [])
                    let nextExcludes = Set(userExcludes)
                    let toAdd = Array(nextExcludes.subtracting(origExcludes)).sorted()
                    let toRemove = Array(origExcludes.subtracting(nextExcludes)).sorted()
                    Task {
                        await store.savePolicyConfig(
                            mode: mode,
                            protectDefaults: protectDefaults,
                            hideDebounceMs: Int(hideDebounceMs),
                            addExclude: toAdd,
                            removeExclude: toRemove
                        )
                        if store.supportsModuleSubcommands && module.source != "legacy-fallback" {
                            await store.saveModuleConfig(module, configJSON: rawConfigJSON)
                        }
                        dismiss()
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(store.isPerformingAction)
            }
        }
        .padding(18)
        .frame(width: 540)
        .onAppear {
            if let p = store.policy {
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
