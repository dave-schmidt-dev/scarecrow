import ScarecrowShared
import SwiftUI

/// Visual status for an agenda item when live coverage is enabled.
enum ScarecrowAgendaVisualState: String, Equatable, Sendable {
    case notStarted
    case mentioned
    case discussed
    case checkedOff

    static func resolve(
        manual: ScarecrowAgendaManualMark?,
        state: ScarecrowAgendaItemState
    ) -> ScarecrowAgendaVisualState {
        if manual == .done { return .checkedOff }
        if manual == .open { return .notStarted }
        switch state {
        case .notStarted: return .notStarted
        case .mentioned: return .mentioned
        case .discussed: return .discussed
        }
    }

    var symbolName: String {
        switch self {
        case .notStarted: return "circle"
        case .mentioned: return "circle.lefthalf.filled"
        case .discussed: return "checkmark.circle"
        case .checkedOff: return "checkmark.circle.fill"
        }
    }

    var label: String {
        switch self {
        case .notStarted: return "Not started"
        case .mentioned: return "Mentioned"
        case .discussed: return "Discussed"
        case .checkedOff: return "Checked off"
        }
    }

    var tint: Color {
        switch self {
        case .notStarted: return Color.scarecrowTextMuted
        case .mentioned: return Color.scarecrowAccent
        case .discussed, .checkedOff: return Color.scarecrowSuccess
        }
    }
}

/// One resolved evidence citation row for an agenda item.
struct ScarecrowAgendaEvidenceLine: Identifiable, Equatable {
    let id: String
    let timestamp: String
    let transcriptText: String?
}

/// One agenda topic row with coverage state or checkbox, inline editing,
/// priority toggle, evidence disclosure, and context menu.
struct ScarecrowAgendaRow: View {
    let item: ScarecrowAgendaItem
    let coverageMode: ScarecrowAgendaCoverageMode
    let itemCoverage: ScarecrowAgendaItemCoverage
    let isCurrent: Bool
    let canEdit: Bool
    let canMoveUp: Bool
    let canMoveDown: Bool
    let isEditing: Bool
    let evidenceLines: [ScarecrowAgendaEvidenceLine]
    let onBeginEdit: () -> Void
    let onCommitEdit: (String) -> Void
    let onCancelEdit: () -> Void
    let onTogglePriority: () -> Void
    let onSetManual: (ScarecrowAgendaManualMark?) -> Void
    let onMoveUp: () -> Void
    let onMoveDown: () -> Void
    let onRemove: () -> Void

    @State private var editDraft = ""
    @State private var isEvidenceExpanded = false
    @FocusState private var isEditorFocused: Bool

    static func durationLabel(seconds: Double) -> String? {
        guard seconds.isFinite && seconds > 0 else { return nil }
        let minutes = max(1, Int((min(seconds, 359_999) / 60.0).rounded()))
        return "about \(minutes) min"
    }

    private var visualState: ScarecrowAgendaVisualState {
        ScarecrowAgendaVisualState.resolve(manual: item.manual, state: itemCoverage.state)
    }

    private var canReopen: Bool {
        item.manual == .done
            || (coverageMode == .on && item.manual != .open && itemCoverage.state != .notStarted)
    }

    var body: some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
            leadingControl
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                titleView
                if coverageMode == .on {
                    coverageMetadata
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            priorityButton
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.s)
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .background(
            RoundedRectangle(
                cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                style: .continuous
            )
            .fill(isCurrent ? Color.scarecrowAccent.opacity(0.14) : Color.clear)
            .overlay(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .strokeBorder(isCurrent ? Color.scarecrowAccent.opacity(0.45) : Color.clear)
            )
        )
        .contextMenu {
            Button("Mark done") { onSetManual(.done) }
                .disabled(!canEdit || item.manual == .done)
            Button("Reopen") { onSetManual(.open) }
                .disabled(!canEdit || !canReopen)
            Divider()
            Button("Move up", action: onMoveUp)
                .disabled(!canEdit || !canMoveUp)
            Button("Move down", action: onMoveDown)
                .disabled(!canEdit || !canMoveDown)
            Divider()
            Button("Remove", role: .destructive, action: onRemove)
                .disabled(!canEdit)
        }
        .accessibilityElement(children: .contain)
        .accessibilityValue(isCurrent ? "Current item" : "")
        .accessibilityIdentifier("scarecrow.agenda.row.\(item.id)")
    }

    @ViewBuilder
    private var leadingControl: some View {
        if coverageMode == .on {
            Button {
                onSetManual(item.manual == .done ? .open : .done)
            } label: {
                Image(systemName: visualState.symbolName)
                    .foregroundStyle(visualState.tint)
                    .frame(width: 28, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!canEdit)
            .help(item.manual == .done ? "Reopen" : "Mark done")
            .accessibilityLabel(visualState.label)
            .accessibilityValue(visualState.rawValue)
            .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).state")
        } else {
            Toggle(isOn: Binding(
                get: { item.manual == .done },
                set: { onSetManual($0 ? .done : .open) }
            )) {
                EmptyView()
            }
            .toggleStyle(.checkbox)
            .labelsHidden()
            .disabled(!canEdit)
            .frame(height: 28)
            .accessibilityLabel(item.text)
            .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).checkbox")
        }
    }

    @ViewBuilder
    private var titleView: some View {
        if isEditing {
            TextField("Agenda item", text: $editDraft)
                .scarecrowFont(ScarecrowFont.body)
                .textFieldStyle(.roundedBorder)
                .focused($isEditorFocused)
                .onAppear {
                    editDraft = item.text
                    DispatchQueue.main.async { isEditorFocused = true }
                }
                .onSubmit { onCommitEdit(editDraft) }
                .onExitCommand { onCancelEdit() }
                .onChange(of: isEditorFocused) { wasFocused, focused in
                    if wasFocused && !focused { onCommitEdit(editDraft) }
                }
                .accessibilityLabel("Edit agenda item")
                .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).editor")
        } else {
            Text(item.text)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(
                    item.manual == .done ? Color.scarecrowTextSecondary : Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.top, ScarecrowDesign.Spacing.xs)
                .contentShape(Rectangle())
                .onTapGesture(count: 2) { if canEdit { onBeginEdit() } }
                .focusable(canEdit)
                .onKeyPress(.return) {
                    guard canEdit else { return .ignored }
                    onBeginEdit()
                    return .handled
                }
                .accessibilityAction(named: Text("Edit")) { if canEdit { onBeginEdit() } }
                .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).text")
        }
    }

    @ViewBuilder
    private var coverageMetadata: some View {
        let duration = Self.durationLabel(seconds: itemCoverage.seconds)
        if duration != nil || !evidenceLines.isEmpty {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                if let duration {
                    Text(duration)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).time")
                }
                if !evidenceLines.isEmpty {
                    Button {
                        isEvidenceExpanded.toggle()
                    } label: {
                        Label(
                            "\(evidenceLines.count)",
                            systemImage: isEvidenceExpanded ? "chevron.up" : "chevron.down"
                        )
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    .buttonStyle(.plain)
                    .help(isEvidenceExpanded ? "Hide evidence" : "Show evidence")
                    .accessibilityLabel(
                        isEvidenceExpanded
                            ? "Hide evidence (\(evidenceLines.count))"
                            : "Show evidence (\(evidenceLines.count))"
                    )
                    .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).evidenceToggle")
                }
            }
        }
        if isEvidenceExpanded && !evidenceLines.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(evidenceLines) { line in
                    HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.xs) {
                        Text(line.timestamp)
                            .scarecrowFont(.caption.monospacedDigit())
                            .foregroundStyle(Color.scarecrowTextMuted)
                        if let text = line.transcriptText, !text.isEmpty {
                            Text(text)
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).evidence")
                }
            }
        }
    }

    private var priorityButton: some View {
        Button(action: onTogglePriority) {
            Image(systemName: item.priority ? "star.fill" : "star")
                .foregroundStyle(item.priority ? Color.scarecrowAccent : Color.scarecrowTextMuted)
                .frame(width: 28, height: 28)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!canEdit)
        .help(item.priority ? "Remove priority" : "Mark as priority")
        .accessibilityLabel("Priority")
        .accessibilityValue(item.priority ? "On" : "Off")
        .accessibilityAddTraits(item.priority ? [.isSelected] : [])
        .accessibilityIdentifier("scarecrow.agenda.row.\(item.id).priority")
    }
}
