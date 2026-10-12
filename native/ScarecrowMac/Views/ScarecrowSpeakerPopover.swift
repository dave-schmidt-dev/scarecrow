import AppKit
import Foundation
import SwiftUI
import ScarecrowShared

/// Sends one live speaker op; throwing keeps the popover open with the error.
public typealias ScarecrowSpeakerOpHandler = @MainActor (ScarecrowLiveSpeakerOp) async throws -> Void

/// View model driving the speaker popover's rename, merge, split, and undo actions.
///
/// The popover owns this as a `@StateObject`, so typed text survives the row re-rendering on
/// every live line; source/targets remain frozen while handlers and Undo can refresh.
@MainActor
public final class ScarecrowSpeakerPopoverViewModel: ObservableObject, Identifiable {
    public let id = UUID()
    public let originalTurns: [ScarecrowSpeakerTurn]
    @Published public private(set) var turn: ScarecrowSpeakerTurn
    @Published public var nameText: String
    @Published public private(set) var otherSpeakers: [ScarecrowLiveSpeaker]
    @Published public private(set) var lastHumanOpID: String?
    @Published public private(set) var newSpeakerID: String?
    /// Inline error from the last failed op; the popover stays open while it shows.
    @Published public private(set) var errorText: String?
    @Published public private(set) var isSending = false
    public var onOp: ScarecrowSpeakerOpHandler?
    public var onDismiss: (() -> Void)?

    /// The journal id, or the runtime's sticky per-source default (`ls:<source>`) before a
    /// snapshot names the turn. Transcript entries without a source are `mic` in the runtime.
    public var speakerID: String {
        if let id = turn.speakerID, !id.isEmpty { return id }
        let source = turn.source.flatMap { $0.isEmpty ? nil : $0 } ?? "mic"
        return "ls:\(source)"
    }

    /// Kept for callers; every turn is addressable through its journal or default id.
    public var isAddressable: Bool { !speakerID.isEmpty }

    /// True while the owner's declared participants close the set: only they can be picked, and
    /// the open-set tools (rename, merge, new speaker, split) do not apply.
    public var isRosterMode: Bool { otherSpeakers.contains(where: \.isRoster) }

    /// The declared participants in roster order, the turn's current speaker included.
    public var rosterMembers: [ScarecrowLiveSpeaker] { otherSpeakers.filter(\.isRoster) }

    /// A known source default or confirmed numbered voice may be renamed globally.
    public var canRenameSpeakerGlobally: Bool {
        guard !isRosterMode, let current = otherSpeakers.first(where: { $0.id == speakerID }) else { return false }
        guard !current.isProvisional else { return false }
        return Self.isNumberedVoice(current) || Self.isSourceDefault(current)
    }

    /// Only confirmed numbered voices may be merged globally.
    public var canMergeSpeakerGlobally: Bool {
        guard !isRosterMode, let current = otherSpeakers.first(where: { $0.id == speakerID }) else { return false }
        return Self.isNumberedVoice(current) && !current.isProvisional
    }

    /// Merge targets exclude the turn's own speaker and every provisional candidate.
    public var mergeTargets: [ScarecrowLiveSpeaker] {
        guard canMergeSpeakerGlobally else { return [] }
        return otherSpeakers.filter { $0.id != speakerID && Self.isNumberedVoice($0) && !$0.isProvisional }
    }

    /// A concrete turn can be corrected to any known numbered voice, including a pending candidate.
    public var assignableSpeakers: [ScarecrowLiveSpeaker] {
        guard !turn.id.isEmpty else { return [] }
        if isRosterMode { return rosterMembers.filter { $0.id != turn.speakerID } }
        return otherSpeakers.filter { $0.id != speakerID && Self.isNumberedVoice($0) }
    }

    public var canUndo: Bool {
        guard let id = lastHumanOpID else { return false }
        return !id.isEmpty
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ScarecrowSpeakerOpHandler? = nil,
        onDismiss: (() -> Void)? = nil,
        originalTurns: [ScarecrowSpeakerTurn] = []
    ) {
        self.originalTurns = originalTurns.isEmpty ? [turn] : originalTurns
        self.turn = turn
        self.nameText = turn.speakerName
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onOp = onOp
        self.onDismiss = onDismiss
    }

    /// Refreshes handlers and Undo without changing the frozen edit addresses or draft.
    public func update(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker],
        lastHumanOpID: String?,
        newSpeakerID: String?,
        onOp: ScarecrowSpeakerOpHandler?,
        onDismiss: (() -> Void)?
    ) {
        // Source and merge target identities/names are frozen for this editor lifetime.
        if self.lastHumanOpID != lastHumanOpID { self.lastHumanOpID = lastHumanOpID }
        if self.newSpeakerID != newSpeakerID { self.newSpeakerID = newSpeakerID }
        self.onOp = onOp
        self.onDismiss = onDismiss
    }

    /// Enter and the Save button both land here; one in-flight save sends exactly one op.
    public func saveRename() async {
        let trimmed = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard canRenameSpeakerGlobally, !trimmed.isEmpty else { return }
        await perform(.label(speakerID: speakerID, name: trimmed))
    }

    public func merge(into targetSpeakerID: String) async {
        guard canMergeSpeakerGlobally, mergeTargets.contains(where: { $0.id == targetSpeakerID }) else { return }
        await perform(.merge(fromSpeakerID: speakerID, intoSpeakerID: targetSpeakerID))
    }

    /// Correct one transcript entry without changing the speaker identity globally.
    public func assignTurn(to targetSpeakerID: String) async {
        guard assignableSpeakers.contains(where: { $0.id == targetSpeakerID }) else { return }
        await perform(.assign(entryID: turn.id, speakerID: targetSpeakerID, scope: .turn))
    }

    public func splitTurn() async {
        guard !isRosterMode else { return }
        await perform(.createAssignment(entryID: turn.id, scope: .turn))
    }

    public func splitFollowing() async {
        guard !isRosterMode else { return }
        await perform(.createAssignment(entryID: turn.id, scope: .following))
    }

    /// Only an explicit owner selection can switch the frozen original edit address.
    public func selectTurn(_ entryID: String) {
        guard !isSending, let selected = originalTurns.first(where: { $0.id == entryID }), selected.id != turn.id else { return }
        turn = selected
        nameText = selected.speakerName
        errorText = nil
    }

    /// True for a split segment below the first, which can rejoin its parent line.
    public var canJoinWithLineAbove: Bool {
        guard !isRosterMode, let parentEntryID = turn.parentEntryID else { return false }
        return turn.id != "\(parentEntryID)~1"
    }

    public func joinWithLineAbove() async {
        guard !isRosterMode, let parentEntryID = turn.parentEntryID else { return }
        await perform(.unsplit(entryID: parentEntryID))
    }

    /// Any whole line, in either mode, can be removed from the transcript; Undo brings it back.
    /// A split part cannot: rejoin the line first (removing the whole line hides every part).
    public var canRemoveLine: Bool { turn.canRemoveLine }

    public func removeLine() async {
        guard canRemoveLine else { return }
        await perform(.exclude(entryID: turn.id))
    }

    public func undo() async {
        guard let opID = lastHumanOpID, !opID.isEmpty else { return }
        await perform(.undo(targetOpID: opID))
    }

    /// Dismisses only after the op succeeds; a failure stays open with the error inline.
    private func perform(_ op: ScarecrowLiveSpeakerOp) async {
        guard !isSending else { return }
        isSending = true
        errorText = nil
        defer { isSending = false }
        do {
            guard let onOp else { throw NSError(domain: "ScarecrowSpeakerEditor", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Speaker editing is unavailable. Your change has not been saved."]) }
            try await onOp(op)
            onDismiss?()
        } catch {
            errorText = error.localizedDescription
        }
    }

    private static func isNumberedVoice(_ speaker: ScarecrowLiveSpeaker) -> Bool {
        guard speaker.id.hasPrefix("ls:"), let number = Int(speaker.id.dropFirst(3)) else { return false }
        return number > 0
    }

    private static func isSourceDefault(_ speaker: ScarecrowLiveSpeaker) -> Bool {
        speaker.id == "ls:mic" || speaker.id == "ls:sys"
    }
}

/// Popover anchored to the speaker turn chip offering rename, merge, split, and undo operations.
public struct ScarecrowSpeakerPopover: View {
    @StateObject private var viewModel: ScarecrowSpeakerPopoverViewModel
    @Environment(\.scarecrowTextScale) private var textScale
    private let inputs: Inputs?

    /// Latest row inputs, re-applied to the retained view model on every render.
    private struct Inputs {
        let turn: ScarecrowSpeakerTurn
        let otherSpeakers: [ScarecrowLiveSpeaker]
        let lastHumanOpID: String?
        let newSpeakerID: String?
        let onOp: ScarecrowSpeakerOpHandler?
        let onDismiss: (() -> Void)?
    }

    public init(viewModel: ScarecrowSpeakerPopoverViewModel) {
        _viewModel = StateObject(wrappedValue: viewModel)
        inputs = nil
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ScarecrowSpeakerOpHandler? = nil,
        onDismiss: (() -> Void)? = nil
    ) {
        // StateObject evaluates this once per popover lifetime; later renders go through update.
        _viewModel = StateObject(wrappedValue: ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: otherSpeakers,
            lastHumanOpID: lastHumanOpID,
            newSpeakerID: newSpeakerID,
            onOp: onOp,
            onDismiss: onDismiss
        ))
        inputs = Inputs(
            turn: turn, otherSpeakers: otherSpeakers, lastHumanOpID: lastHumanOpID,
            newSpeakerID: newSpeakerID, onOp: onOp, onDismiss: onDismiss)
    }

    private func applyInputs() {
        guard let inputs else { return }
        viewModel.update(
            turn: inputs.turn, otherSpeakers: inputs.otherSpeakers,
            lastHumanOpID: inputs.lastHumanOpID, newSpeakerID: inputs.newSpeakerID,
            onOp: inputs.onOp, onDismiss: inputs.onDismiss)
    }

    private func save() {
        Task { await viewModel.saveRename() }
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if viewModel.originalTurns.count > 1 {
                Picker("Original turn", selection: Binding(get: { viewModel.turn.id }, set: { viewModel.selectTurn($0) })) {
                    ForEach(viewModel.originalTurns) { turn in
                        Text("\(ScarecrowLiveSummary.formatElapsed(turn.elapsed ?? 0)) · \(turn.text.prefix(60))").tag(turn.id)
                    }
                }
                .accessibilityIdentifier("scarecrow.speakerPopover.originalTurn")
            }
            if viewModel.isRosterMode {
                rosterSection
            } else {
                openSetSections
            }

            Divider()

            // Remove line
            Button {
                Task { await viewModel.removeLine() }
            } label: {
                Label("Remove line", systemImage: "minus.circle")
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canRemoveLine)
            .help(viewModel.canRemoveLine
                  ? "Remove this line from the transcript. Undo brings it back."
                  : ScarecrowSpeakerTurn.rejoinToRemoveHelp)
            .accessibilityIdentifier("scarecrow.speakerPopover.removeLine")

            // Undo
            Button("Undo last") {
                Task { await viewModel.undo() }
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canUndo)
            .accessibilityIdentifier("scarecrow.speakerPopover.undo")

            if let errorText = viewModel.errorText {
                Text(errorText)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.speakerPopover.error")
            }
        }
        .disabled(viewModel.isSending)
        .padding(ScarecrowDesign.Spacing.m)
        .frame(minWidth: 220)
        .onAppear(perform: applyInputs)
        .onChange(of: inputs?.turn) { _, _ in applyInputs() }
        .onChange(of: inputs?.otherSpeakers) { _, _ in applyInputs() }
        .onChange(of: inputs?.lastHumanOpID) { _, _ in applyInputs() }
        .onChange(of: inputs?.newSpeakerID) { _, _ in applyInputs() }
    }

    /// The widest the participants list may grow, at standard text size, before names end in an
    /// ellipsis. It scales with the text size setting so a name under 24 characters never does.
    static let rosterMaximumWidth: CGFloat = 360

    /// Every declared participant, the turn's current speaker checked; a pick assigns this turn only.
    private var rosterSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("PARTICIPANTS")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)
            ForEach(viewModel.rosterMembers) { member in
                let isCurrent = member.id == viewModel.turn.speakerID
                Button {
                    Task { await viewModel.assignTurn(to: member.id) }
                } label: {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Circle()
                            .fill(Color.scarecrowSpeakerColor(index: member.colorIndex))
                            .frame(width: 8, height: 8)
                        Text(member.name)
                            .scarecrowFont(ScarecrowFont.body)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                        Spacer(minLength: ScarecrowDesign.Spacing.m)
                        if isCurrent {
                            Image(systemName: "checkmark")
                                .foregroundStyle(Color.scarecrowAccent)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(member.name)
                .accessibilityLabel(member.name)
                .accessibilityValue(isCurrent ? "Selected" : "")
                .accessibilityIdentifier("scarecrow.speakerPopover.member.\(member.id)")
            }
        }
        // A long name truncates in its row rather than stretching the popover past the screen.
        .frame(maxWidth: Self.rosterMaximumWidth * textScale, alignment: .leading)
    }

    /// Rename, merge, assign, split and rejoin: the tools of an open set of speakers.
    @ViewBuilder private var openSetSections: some View {
        if viewModel.canRenameSpeakerGlobally {
            // Rename
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("SPEAKER NAME")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    TextField("Speaker name", text: $viewModel.nameText)
                        .textFieldStyle(.roundedBorder)
                        .scarecrowFont(ScarecrowFont.body)
                        .onSubmit(save)
                        .accessibilityIdentifier("scarecrow.speakerPopover.rename")

                    Button("Save", action: save)
                        .keyboardShortcut(.defaultAction)
                        .scarecrowFont(ScarecrowFont.label)
                        .accessibilityIdentifier("scarecrow.speakerPopover.save")
                }
            }
        }
        if viewModel.canMergeSpeakerGlobally {
            Divider()
            // Merge
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Menu {
                    ForEach(viewModel.mergeTargets) { speaker in
                        Button(speaker.name) {
                            Task { await viewModel.merge(into: speaker.id) }
                        }
                    }
                } label: {
                    Text("Merge into…")
                        .scarecrowFont(ScarecrowFont.label)
                }
                .disabled(viewModel.mergeTargets.isEmpty)
                .accessibilityIdentifier("scarecrow.speakerPopover.merge")
            }
        }
        if !viewModel.canMergeSpeakerGlobally {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("ASSIGN THIS TURN")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Menu {
                    ForEach(viewModel.assignableSpeakers) { speaker in
                        Button(speaker.isProvisional ? "\(speaker.name) (pending)" : speaker.name) {
                            Task { await viewModel.assignTurn(to: speaker.id) }
                        }
                    }
                } label: {
                    Text("Assign this turn to…")
                        .scarecrowFont(ScarecrowFont.label)
                }
                .disabled(viewModel.assignableSpeakers.isEmpty)
                .accessibilityIdentifier("scarecrow.speakerPopover.assign")
            }
        }

        Divider()

        // Split
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("WRONG SPEAKER? MOVE TO A NEW ONE")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("This line") {
                    Task { await viewModel.splitTurn() }
                }
                .scarecrowFont(ScarecrowFont.label)
                .help("Give only this line to a new speaker")
                .accessibilityIdentifier("scarecrow.speakerPopover.splitTurn")

                Button("This line onward") {
                    Task { await viewModel.splitFollowing() }
                }
                .scarecrowFont(ScarecrowFont.label)
                .help("Give this line and the lines after it to a new speaker")
                .accessibilityIdentifier("scarecrow.speakerPopover.splitFollowing")
            }
        }

        if viewModel.canJoinWithLineAbove {
            Divider()

            // Line structure
            Button("Rejoin original line") {
                Task { await viewModel.joinWithLineAbove() }
            }
            .scarecrowFont(ScarecrowFont.label)
            .help("Undo the automatic split and show all parts of this line as one line again")
            .accessibilityIdentifier("scarecrow.speakerPopover.joinLine")
        }
    }
}
