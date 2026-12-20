import AppKit
import SwiftUI

struct EnvironmentView: View {
    @ObservedObject var store: WorkbenchStore

    var body: some View {
        ScrollView {
            EnvironmentPage(live: .init(
                doctor: store.doctor,
                serviceUnknown: store.status?.launchctl.isUnknown == true,
                isRefreshing: store.isRefreshing,
                refresh: { Task { await store.refreshEnvironment() } }
            ))
        }
        .accessibilityIdentifier("ew.tab.environment")
    }
}

struct EnvironmentPage: View {
    struct Live {
        let doctor: DoctorReport?
        let serviceUnknown: Bool
        let isRefreshing: Bool
        let refresh: () -> Void
    }

    let live: Live?
    @State private var copiedCommand: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            readinessBanner
            checksSection
            recoveryGuideSection
        }
        .padding(16)
    }

    @ViewBuilder
    private var readinessBanner: some View {
        let serviceUnknown = live?.serviceUnknown == true
        let envReady = !serviceUnknown && live?.doctor?.environmentReady == true
        let allReady = !serviceUnknown && live?.doctor?.ready == true
        let symbol = allReady ? "checkmark.seal.fill" : (envReady ? "checkmark.shield.fill" : "exclamationmark.triangle.fill")
        let color = allReady ? Color.green : (envReady ? Color.blue : Color.orange)
        HStack(spacing: 12) {
            Image(systemName: live == nil ? "questionmark.circle" : symbol)
                .font(.system(size: 26))
                .foregroundStyle(live == nil ? Color.secondary : color)
            VStack(alignment: .leading, spacing: 3) {
                Text(live == nil ? "Environment Not Checked / 环境未检查" : serviceUnknown ? "Service Status Unknown / 服务状态未知" :
                    (allReady ? "Environment & Admission Ready / 环境与准入已就绪" : (envReady ? "Host Environment Ready (Service Disabled) / 环境已就绪（待启用）" : "Environment Setup Required / 环境尚未就绪")))
                    .font(.headline)
                if let doc = live?.doctor {
                    let passCount = doc.checks.filter { $0.ok }.count
                    Text("\(passCount)/\(doc.checks.count) checks passed · Checked \(doc.checkedAtUTC ?? "just now")")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else if live != nil {
                    Text("Click Refresh to run read-only MacFoundry (Scripts/macfoundry / ewctl) doctor diagnostics.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Spacer()
            if let live {
                Button(action: live.refresh) {
                    Label("Refresh", systemImage: "arrow.clockwise")
                }
                .disabled(live.isRefreshing)
                .accessibilityIdentifier("ew.env.refreshButton")
            }
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.secondary.opacity(0.2), lineWidth: 1))
    }

    @ViewBuilder
    private var checksSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Diagnostic Checklist / 环境诊断清单")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)

            if let checks = live?.doctor?.checks, !checks.isEmpty {
                ForEach(checks) { check in
                    checkRow(check)
                }
            } else {
                Text(live == nil ? "Diagnostics, service and permissions not checked / 诊断、服务和权限均未检查" : "No diagnostic data loaded yet.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))
            }
        }
    }

    private func checkRow(_ check: DoctorCheck) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: check.ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
                    .foregroundStyle(check.ok ? Color.green : Color.orange)
                    .font(.system(size: 16))
                    .padding(.top, 1)
                VStack(alignment: .leading, spacing: 2) {
                    HStack {
                        Text(displayTitle(for: check.name))
                            .font(.system(.body, weight: .medium))
                        Spacer()
                        Text(check.ok ? "OK" : "ACTION NEEDED")
                            .font(.caption2.weight(.semibold))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(Capsule().fill((check.ok ? Color.green : Color.orange).opacity(0.16)))
                            .foregroundStyle(check.ok ? Color.green : Color.orange)
                    }
                    Text(check.summary)
                        .font(.system(.caption, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                    if !check.ok, let fix = check.remediation, !fix.isEmpty {
                        Text("Remediation: \(fix)")
                            .font(.caption)
                            .foregroundStyle(.primary)
                            .padding(.top, 2)
                    }
                }
            }
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color(nsColor: .controlBackgroundColor)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke((check.ok ? Color.secondary : Color.orange).opacity(0.25), lineWidth: 1))
        .accessibilityIdentifier("ew.env.check.\(check.name)")
    }

    private var recoveryGuideSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Recovery Mode & Host Preparation Guide / 恢复模式与宿主准备引导")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(.secondary)

            VStack(alignment: .leading, spacing: 8) {
                Text("MacFoundry (Modern Successor to MacForge / 现代 MacForge 继任者) never modifies system security settings automatically and strictly keeps Authenticated Root, Kext Signing, and Kernel Integrity enabled. / 本工具绝不自动改动系统安全策略，且始终保留 Authenticated Root、Kext Signing 与内核完整性开启。")
                    .font(.caption)
                    .foregroundStyle(.secondary)

                guideStep(
                    step: "1",
                    title: "SIP Debugging Restrictions (macOS Recovery Mode Terminal / 恢复模式终端)",
                    detail: "Hold Power on Apple Silicon -> Options -> Utilities -> Terminal, then unlock only Debugging/FS/NVRAM restrictions while keeping Authenticated Root enabled:",
                    command: "csrutil enable --without debug --without fs --without nvram"
                )
                guideStep(
                    step: "2",
                    title: "Verify Authenticated Root Stays Enabled / 确认已签名系统卷保持开启",
                    detail: "Confirm Sealed System Volume (SSV) remains enabled so normal macOS updates stay intact:",
                    command: "csrutil authenticated-root status"
                )
                guideStep(
                    step: "3",
                    title: "arm64e Preview ABI Boot Arg (Recovery Mode Terminal + Reboot / 恢复模式写入后重启)",
                    detail: "Required on Apple Silicon to load arm64e modules into Apple system processes:",
                    command: "nvram boot-args=\"-arm64e_preview_abi\""
                )
                guideStep(
                    step: "4",
                    title: "Build Core Binaries & Fail-Closed Install / 编译并安全安装（默认不注入）",
                    detail: "Run as ordinary user inside the MacFoundry repository (falls back to Scripts/ewctl install if needed):",
                    command: "Scripts/macfoundry install"
                )
            }
            .padding(12)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.secondary.opacity(0.2), lineWidth: 1))
        }
    }

    private func guideStep(step: String, title: String, detail: String, command: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("\(step). \(title)")
                .font(.caption.weight(.semibold))
            Text(detail)
                .font(.caption)
                .foregroundStyle(.secondary)
            HStack {
                Text(command)
                    .font(.system(.caption, design: .monospaced))
                    .textSelection(.enabled)
                Spacer()
                Button(copiedCommand == command ? "Copied" : "Copy") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(command, forType: .string)
                    copiedCommand = command
                }
                .buttonStyle(.bordered)
                .controlSize(.mini)
                .disabled(live == nil)
            }
            .padding(6)
            .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.05)))
        }
    }

    private func displayTitle(for checkName: String) -> String {
        switch checkName {
        case "platform": return "Platform & Architecture / 平台与架构"
        case "sip_debugging": return "SIP Debugging Restrictions / SIP 调试限制"
        case "authenticated_root": return "Authenticated Root (SSV) / 签名系统卷"
        case "boot_args": return "kern.bootargs (-arm64e_preview_abi) / 启动参数"
        case "clang": return "Clang Toolchain / 编译工具链"
        case "frida_venv": return "Pinned Runtime Venv / 固定版本运行环境"
        case "core_binaries": return "Core Compiled Binaries / 核心编译产物"
        case "dock_identity": return "Native Apple Dock Identity / 原版 Dock 身份"
        case "admission": return "Two-Gate Admission Store / 双门槛准入存储"
        case "policy": return "Zero-Slot Policy Store / 零槽位策略存储"
        default: return checkName
        }
    }
}
