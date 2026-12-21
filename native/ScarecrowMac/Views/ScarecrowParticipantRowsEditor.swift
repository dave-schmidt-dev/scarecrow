import ScarecrowShared
import SwiftUI

/// The Participants editor: one row per person, with a name and the side they are heard on.
///
/// Return moves to the next row and never saves; Save (or Command-Return) does. The rows are
/// the pane's draft, so Close, Esc and a click outside keep them for the next open.
struct ScarecrowParticipantRowsEditor: View {
    @Binding var rows: ScarecrowParticipantRows
    let enabled: Bool
    var fixedSide: ScarecrowParticipantRow.Side?
    var organizationEnabled = false
    var metadataOnly = false
    @FocusState private var focusedRow: UUID?

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if fixedSide == nil {
                Text(ScarecrowParticipantRow.sidesHelp)
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.participants.sides")
            }
            ForEach(Array(rows.rows.enumerated()), id: \.element.id) { index, row in
                rowView(row, number: index + 1)
            }
            if !metadataOnly { Button {
                guard let added = rows.addRow() else { return }
                focus(added)
            } label: {
                Label("Add person", systemImage: "person.badge.plus")
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .disabled(!rows.canAddRow)
            .help(rows.canAddRow ? "Add person" : "Participants hold at most \(ScarecrowParticipantRows.maximumRows) people.")
            .accessibilityIdentifier(fixedSide == nil
                ? "scarecrow.participants.add"
                : "scarecrow.settings.recordingDefaults.addMic") }
        }
        .disabled(!enabled)
        .accessibilityElement(children: .contain)
        .accessibilityLabel(fixedSide == nil ? "Participants editor" : "Default mic speakers editor")
        .accessibilityIdentifier(fixedSide == nil
            ? "scarecrow.annotation-pane.editor"
            : "scarecrow.settings.recordingDefaults.micRows")
        .onAppear {
            // Only an empty row takes focus: focusing a named row selects its text, and the
            // next keystroke would replace the name.
            if let empty = rows.rows.first(where: { $0.name.isEmpty }) {
                focus(empty.id)
            }
        }
    }

    private func rowView(_ row: ScarecrowParticipantRow, number: Int) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            TextField(ScarecrowMacAnnotationCategory.speakers.prompt, text: nameBinding(row.id))
                .scarecrowFont(ScarecrowFont.body)
                .textFieldStyle(.roundedBorder)
                .disabled(metadataOnly)
                .focused($focusedRow, equals: row.id)
                .onSubmit {
                    guard enabled, let next = rows.returnPressed(in: row.id) else { return }
                    focus(next)
                }
                .accessibilityLabel(fixedSide == nil
                    ? "Participant \(number) name"
                    : "Default mic speaker \(number)")
                .accessibilityIdentifier(fixedSide == nil
                    ? "scarecrow.participants.name.\(number)"
                    : "scarecrow.settings.recordingDefaults.mic.\(number)")
            if fixedSide == nil {
                // A tokenized button pair, not a segmented Picker, which paints the system accent.
                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(ScarecrowParticipantRow.Side.allCases, id: \.self) { side in
                        Button(side.title) { rows.setSide(side, for: row.id) }
                            .disabled(metadataOnly)
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: row.side == side ? .prominent : .standard))
                            .accessibilityAddTraits(row.side == side ? [.isSelected] : [])
                            .accessibilityIdentifier("scarecrow.participants.side.\(number).\(side.rawValue)")
                    }
                }
                .fixedSize()
                .accessibilityElement(children: .contain)
                .accessibilityLabel("Participant \(number) side")
                .accessibilityIdentifier("scarecrow.participants.side.\(number)")
            }
            if !metadataOnly { Button {
                rows.removeRow(row.id)
            } label: {
                Image(systemName: "minus.circle")
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .frame(
                        width: ScarecrowDesign.Metrics.minimumHitTarget,
                        height: ScarecrowDesign.Metrics.minimumHitTarget)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(rows.rows.count == 1 && row.name.isEmpty)
            .help(fixedSide == nil ? "Remove" : "Remove name")
            .accessibilityLabel(fixedSide == nil
                ? "Remove participant \(number)"
                : "Remove default mic speaker \(number)")
            .accessibilityIdentifier(fixedSide == nil
                ? "scarecrow.participants.remove.\(number)"
                : "scarecrow.settings.recordingDefaults.removeMic.\(number)") }
        }
        if organizationEnabled && fixedSide == nil {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                TextField("Organization", text: Binding(get: { rows.rows.first { $0.id == row.id }?.organization ?? "" },
                                                      set: { rows.setOrganization($0, for: row.id) }))
                    .textFieldStyle(.roundedBorder).accessibilityLabel("Participant \(number) organization")
                Picker("Organization role", selection: Binding(get: { rows.rows.first { $0.id == row.id }?.organizationRole ?? .absent },
                                                                set: { rows.setOrganizationRole($0, for: row.id) })) {
                    ForEach(ScarecrowOrganizationRole.allCases, id: \.self) { Text($0.title).tag($0) }
                }
                // The visible label squeezed the menu until its value could not be read.
                .labelsHidden().pickerStyle(.menu).fixedSize().help("Organization role")
                .accessibilityLabel("Participant \(number) organization role")
                .accessibilityIdentifier("scarecrow.participants.role.\(number)")
            }
        }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.participants.row.\(number)")
    }

    /// A new row's field is mounted on the next layout pass, so focus moves after it.
    private func focus(_ id: UUID) {
        DispatchQueue.main.async { focusedRow = id }
    }

    private func nameBinding(_ id: UUID) -> Binding<String> {
        Binding(
            get: { rows.rows.first { $0.id == id }?.name ?? "" },
            set: { rows.setName($0, for: id) }
        )
    }
}

extension ScarecrowMacContentView {
    /// The plain Participants warnings, shared by the Participants pane and the Capture notices.
    @ViewBuilder
    var participantsWarningLabels: some View {
        if model.participantsOverLimit {
            participantsWarningLabel(
                ScarecrowLocalRecorderViewModel.participantsOverLimitCopy,
                identifier: "scarecrow.participants.overLimit"
            )
        }
        if model.participantsRosterUnavailable {
            participantsWarningLabel(
                ScarecrowLocalRecorderViewModel.participantsRosterUnavailableCopy,
                identifier: "scarecrow.participants.rosterUnavailable"
            )
        }
    }

    private func participantsWarningLabel(_ copy: String, identifier: String) -> some View {
        Label(copy, systemImage: "exclamationmark.triangle")
            .scarecrowFont(.callout)
            .foregroundStyle(Color.scarecrowWarning)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier(identifier)
    }
}
