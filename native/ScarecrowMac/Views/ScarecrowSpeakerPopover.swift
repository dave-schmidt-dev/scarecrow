import AppKit
import Foundation
import SwiftUI
import ScarecrowShared

/// Sends one live speaker op; throwing keeps the popover open with the error.
public typealias ScarecrowSpeakerOpHandler = @MainActor (ScarecrowLiveSpeakerOp) async throws -> Void

/// View model driving the speaker popover's rename, merge, split, and undo actions.
///
/// The popover owns this as a `@StateObject`, so typed text survives the row re-rendering on
/// every live line; `update(...)` refreshes everything except `nameText`.
@MainActor
public final class ScarecrowSpeakerPopoverViewModel: ObservableObject {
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

    /// Merge targets exclude the turn's own speaker.
    public var mergeTargets: [ScarecrowLiveSpeaker] { otherSpeakers.filter { $0.id != speakerID } }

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
        onDismiss: (() -> Void)? = nil
    ) {
        self.turn = turn
        self.nameText = turn.speakerName
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onOp = onOp
        self.onDismiss = onDismiss
    }

    /// Adopts the row's latest inputs without touching the text the user is typing.
    public func update(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker],
        lastHumanOpID: String?,
        newSpeakerID: String?,
        onOp: ScarecrowSpeakerOpHandler?,
        onDismiss: (() -> Void)?
    ) {
        if self.turn != turn { self.turn = turn }
        if self.otherSpeakers != otherSpeakers { self.otherSpeakers = otherSpeakers }
        if self.lastHumanOpID != lastHumanOpID { self.lastHumanOpID = lastHumanOpID }
        if self.newSpeakerID != newSpeakerID { self.newSpeakerID = newSpeakerID }
        self.onOp = onOp
        self.onDismiss = onDismiss
    }

    /// Enter and the Save button both land here; one in-flight save sends exactly one op.
    public func saveRename() async {
        let trimmed = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        await perform(.label(speakerID: speakerID, name: trimmed))
    }

    public func merge(into targetSpeakerID: String) async {
        guard targetSpeakerID != speakerID else { return }
        await perform(.merge(fromSpeakerID: speakerID, intoSpeakerID: targetSpeakerID))
    }

    public func splitTurn() async {
        guard let newSpeakerID else { return }
        await perform(.assign(entryID: turn.id, speakerID: newSpeakerID, scope: .turn))
    }

    public func splitFollowing() async {
        guard let newSpeakerID else { return }
        await perform(.assign(entryID: turn.id, speakerID: newSpeakerID, scope: .following))
    }

    /// True for a split segment below the first, which can rejoin its parent line.
    public var canJoinWithLineAbove: Bool {
        guard let parentEntryID = turn.parentEntryID else { return false }
        return turn.id != "\(parentEntryID)~1"
    }

    public func joinWithLineAbove() async {
        guard let parentEntryID = turn.parentEntryID else { return }
        await perform(.unsplit(entryID: parentEntryID))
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
            try await onOp?(op)
            onDismiss?()
        } catch {
            errorText = error.localizedDescription
        }
    }
}

/// Popover anchored to the speaker turn chip offering rename, merge, split, and undo operations.
public struct ScarecrowSpeakerPopover: View {
    @StateObject private var viewModel: ScarecrowSpeakerPopoverViewModel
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

                if let errorText = viewModel.errorText {
                    Text(errorText)
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowError)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.speakerPopover.error")
                }
            }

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
                .disabled(viewModel.newSpeakerID == nil)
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

            Divider()

            // Undo
            Button("Undo last") {
                Task { await viewModel.undo() }
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canUndo)
            .accessibilityIdentifier("scarecrow.speakerPopover.undo")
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
}
