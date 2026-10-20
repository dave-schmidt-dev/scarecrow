import SwiftUI
import ScarecrowShared

/// A task's owner chip and its picker: type a name, pick a participant, or clear it.
/// The after-Stop review rows and the Recording detail task rows share it.
struct ScarecrowTaskOwnerChip: View {
    @Binding var owner: String?
    let ownerNames: [String]
    let identifier: String
    /// Told when the picker opens and closes, so an edit made from it can finish on close.
    var onPicking: (Bool) -> Void = { _ in }
    @State private var isPickingOwner = false

    var body: some View {
        Button { isPickingOwner = true } label: {
            Label(owner ?? "No owner", systemImage: "person")
                .scarecrowFont(.caption)
                .lineLimit(1)
                .padding(.horizontal, ScarecrowDesign.Spacing.s)
                .padding(.vertical, ScarecrowDesign.Spacing.xs)
                .background(Capsule().fill(Color.scarecrowSurface))
                .overlay(Capsule().strokeBorder(Color.scarecrowBorder))
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .foregroundStyle(owner == nil ? Color.scarecrowTextSecondary : Color.scarecrowTextPrimary)
        .help("Change the owner")
        .accessibilityLabel(owner.map { "Owner: \($0)" } ?? "No owner")
        .accessibilityIdentifier(identifier)
        .popover(isPresented: $isPickingOwner, arrowEdge: .bottom) { ownerPicker }
        .onChange(of: isPickingOwner) { _, open in onPicking(open) }
    }

    private var ownerPicker: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            TextField("Owner", text: Binding(
                get: { owner ?? "" },
                set: { owner = $0.isEmpty ? nil : $0 }))
                .textFieldStyle(.roundedBorder)
                .frame(width: 220)
                .onSubmit { isPickingOwner = false }
            ForEach(ownerNames, id: \.self) { name in
                Button(name) { choose(name) }
                    .buttonStyle(.borderless)
            }
            Divider()
            Button("No owner") { choose(nil) }
                .buttonStyle(.borderless)
        }
        .padding(ScarecrowDesign.Spacing.m)
    }

    private func choose(_ name: String?) {
        owner = name
        isPickingOwner = false
    }
}

/// A borderless row icon (Remove, Add below) with a full-size hit target.
struct ScarecrowTaskRowIconButton: View {
    let systemImage: String
    let help: String
    let label: String
    let identifier: String
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .frame(
                    width: ScarecrowDesign.Metrics.minimumHitTarget,
                    height: ScarecrowDesign.Metrics.minimumHitTarget)
                .contentShape(Rectangle())
        }
        .buttonStyle(.borderless)
        .foregroundStyle(Color.scarecrowTextSecondary)
        .help(help)
        .accessibilityLabel(label)
        .accessibilityIdentifier(identifier)
    }
}
