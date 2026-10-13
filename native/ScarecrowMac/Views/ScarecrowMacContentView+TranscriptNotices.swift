import SwiftUI
import ScarecrowShared

/// The one-line notices above the live transcript's scroll area.
extension ScarecrowMacContentView {
    /// Status line shown while the live transcript resynchronizes.
    @ViewBuilder var liveSyncNoticeView: some View {
        if let notice = model.liveSyncNotice {
            Text(notice)
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityLabel(notice)
                .accessibilityIdentifier("scarecrow.mac.liveTranscript.syncNotice")
        }
    }

    /// Confirms a removed line and offers to bring it back. Sits above the scroll area so it stays
    /// visible wherever the removed line was.
    @ViewBuilder var removedLineNoticeView: some View {
        if !model.removedLines.isEmpty {
            let count = model.removedLines.count
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text(count == 1 ? "Line removed" : "\(count) lines removed")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Button("Undo") { Task { await model.undoRemovedLine() } }
                    .buttonStyle(ScarecrowMacArtifactChipStyle())
                    .disabled(model.speakerEditsUnavailableReason != nil)
                    .help(model.speakerEditsUnavailableReason ?? "Bring back the last removed line")
                    .accessibilityIdentifier("scarecrow.mac.liveTranscript.undoRemoveLine")
                Button { model.dismissRemovedLines() } label: { Image(systemName: "xmark") }
                    .buttonStyle(.plain)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .help("Dismiss")
                    .accessibilityLabel("Dismiss")
                    .accessibilityIdentifier("scarecrow.mac.liveTranscript.dismissRemoveLine")
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.mac.liveTranscript.removedLineNotice")
        }
    }

    /// Why speaker names, line removal and Undo are off: the runtime refuses those edits
    /// while the recording processes, so the controls say so instead of failing.
    @ViewBuilder var speakerEditsLockedView: some View {
        if let reason = model.speakerEditsUnavailableReason {
            Label(reason, systemImage: "lock")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("scarecrow.mac.liveTranscript.speakerEditsLocked")
        }
    }

    /// Read-only note that voice suggestions exist; nothing is named or hidden.
    @ViewBuilder var liveSuggestionNoticeView: some View {
        if model.liveSuggestionCount > 0 {
            Text("\(model.liveSuggestionCount) voice suggestions — \(ScarecrowShadowSuggestion.notApplied)")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityIdentifier("scarecrow.mac.liveTranscript.suggestionNotice")
        }
    }
}
