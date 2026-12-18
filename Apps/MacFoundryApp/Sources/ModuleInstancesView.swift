// This Source Code Form is subject to the terms of the Mozilla Public License, v. 2.0.
import SwiftUI

struct ModuleInstancesView: View {
    let approval: ModuleApprovalCoverage
    let onApproveTarget: (String) async -> Void

    var body: some View {
        let instances = approval.module.instances
        let grouped = Dictionary(grouping: instances, by: \.bundleId)
        VStack(alignment: .leading, spacing: 8) {
            if instances.isEmpty {
                Text("No instance report · Runtime unknown").foregroundStyle(.secondary)
            }
            ForEach(grouped.keys.sorted(), id: \.self) { target in
                let rows = grouped[target] ?? []
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text(target).font(.callout.monospaced()).textSelection(.enabled)
                        Spacer()
                        if approval.approvedTargets.contains(target) {
                            Label("Approved", systemImage: "checkmark.shield").foregroundStyle(.secondary)
                        } else if approval.targets.contains(target) {
                            Button("Review approval…") { Task { await onApproveTarget(target) } }
                                .accessibilityIdentifier("catalog.approve.\(target)")
                                .help("Review this target only: \(target)")
                        } else {
                            Text("Not declared").foregroundStyle(.secondary)
                        }
                    }
                    ForEach(rows) { instance in
                        instanceRow(instance)
                    }
                }
                .padding(9)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))
            }
        }
        .font(.caption)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("catalog.instances")
    }

    private func instanceRow(_ instance: ModuleInstanceStatus) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if let pid = instance.pid, instance.state != "host_absent" {
                Text("PID \(String(pid)) · Started \(instance.processStart ?? "unknown")")
                    .monospacedDigit()
            } else {
                Text(instance.state == "host_absent" ? "Host not running" : "No process identity")
            }
            Text("\(instance.state) · Reported: \(instance.approved ? "approved" : "not approved") · Hooks \(instance.activeHooks) · Config \(instance.configVersion.map(String.init) ?? "—")")
                .foregroundStyle(.secondary)
            if let message = instance.lastError, !message.isEmpty {
                Text(message).foregroundStyle(.red).textSelection(.enabled)
            }
        }
        .accessibilityElement(children: .combine)
    }
}
