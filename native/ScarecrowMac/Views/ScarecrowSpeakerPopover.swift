import AppKit
import Foundation
import SwiftUI
import ScarecrowShared

/// View model driving the speaker popover's rename, merge, split, and undo actions.
@MainActor
public final class ScarecrowSpeakerPopoverViewModel: ObservableObject {
    public let turn: ScarecrowSpeakerTurn
    @Published public var nameText: String
    public let otherSpeakers: [ScarecrowLiveSpeaker]
    public let lastHumanOpID: String?
    public let newSpeakerID: String?
    public var onOp: ((ScarecrowLiveSpeakerOp) -> Void)?
    public var onDismiss: (() -> Void)?

    /// Rename and merge need the speaker's journal id, present once a snapshot arrived.
    public var isAddressable: Bool { turn.speakerID != nil }

    public var canUndo: Bool {
        guard let id = lastHumanOpID else { return false }
        return !id.isEmpty
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ((ScarecrowLiveSpeakerOp) -> Void)? = nil,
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

    public func saveRename() {
        let trimmed = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
        // Without a journal id the speaker is not addressable yet; wait for the first snapshot.
        guard !trimmed.isEmpty, let speakerID = turn.speakerID else { return }
        onOp?(.label(speakerID: speakerID, name: trimmed))
        onDismiss?()
    }

    public func merge(into targetSpeakerID: String) {
        guard let speakerID = turn.speakerID else { return }
        onOp?(.merge(fromSpeakerID: speakerID, intoSpeakerID: targetSpeakerID))
        onDismiss?()
    }

    public func splitTurn() {
        guard let newSpeakerID else { return }
        onOp?(.assign(entryID: turn.id, speakerID: newSpeakerID, scope: .turn))
        onDismiss?()
    }

    public func splitFollowing() {
        guard let newSpeakerID else { return }
        onOp?(.assign(entryID: turn.id, speakerID: newSpeakerID, scope: .following))
        onDismiss?()
    }

    public func undo() {
        guard let opID = lastHumanOpID, !opID.isEmpty else { return }
        onOp?(.undo(targetOpID: opID))
        onDismiss?()
    }
}

/// Popover anchored to the speaker turn chip offering rename, merge, split, and undo operations.
public struct ScarecrowSpeakerPopover: View {
    @ObservedObject public var viewModel: ScarecrowSpeakerPopoverViewModel

    public init(viewModel: ScarecrowSpeakerPopoverViewModel) {
        self.viewModel = viewModel
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ((ScarecrowLiveSpeakerOp) -> Void)? = nil,
        onDismiss: (() -> Void)? = nil
    ) {
        self.viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: otherSpeakers,
            lastHumanOpID: lastHumanOpID,
            newSpeakerID: newSpeakerID,
            onOp: onOp,
            onDismiss: onDismiss
        )
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            // Rename
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("SPEAKER NAME")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                TextField("Speaker name", text: $viewModel.nameText)
                    .textFieldStyle(.roundedBorder)
                    .scarecrowFont(ScarecrowFont.body)
                    .onSubmit {
                        viewModel.saveRename()
                    }
                    .disabled(!viewModel.isAddressable)
                    .accessibilityIdentifier("scarecrow.speakerPopover.rename")
            }

            Divider()

            // Merge
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Menu {
                    ForEach(viewModel.otherSpeakers) { speaker in
                        Button(speaker.name) {
                            viewModel.merge(into: speaker.id)
                        }
                    }
                } label: {
                    Text("Merge into…")
                        .scarecrowFont(ScarecrowFont.label)
                }
                .disabled(viewModel.otherSpeakers.isEmpty || !viewModel.isAddressable)
                .accessibilityIdentifier("scarecrow.speakerPopover.merge")
            }

            Divider()

            // Split
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("SPLIT")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("This turn") {
                        viewModel.splitTurn()
                    }
                    .scarecrowFont(ScarecrowFont.label)
                    .accessibilityIdentifier("scarecrow.speakerPopover.splitTurn")

                    Button("This and following") {
                        viewModel.splitFollowing()
                    }
                    .scarecrowFont(ScarecrowFont.label)
                    .accessibilityIdentifier("scarecrow.speakerPopover.splitFollowing")
                }
                .disabled(viewModel.newSpeakerID == nil)
            }

            Divider()

            // Undo
            Button("Undo last") {
                viewModel.undo()
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canUndo)
            .accessibilityIdentifier("scarecrow.speakerPopover.undo")
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(minWidth: 220)
    }
}
