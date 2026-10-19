import ScarecrowShared
import SwiftUI

/// Renders in-flight export progress and errors on the corresponding recording card.
struct ScarecrowRowAudioExportStatus: View {
    let row: ScarecrowMacRecordingRow
    @ObservedObject var model: ScarecrowRecordingExportViewModel

    var body: some View {
        if model.pendingRecordingID == row.id {
            HStack {
                ProgressView("Preparing audio…")
                    .controlSize(.small)
                Button("Cancel") { model.cancel() }
                    .accessibilityIdentifier("scarecrow.recordings.share.cancel")
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.recordings.share.pending")
        }
        if model.errorRecordingID == row.id, let error = model.errorMessage {
            Text(error)
                .foregroundStyle(Color.scarecrowError)
                .accessibilityIdentifier("scarecrow.recordings.share.error")
        }
    }
}

extension ScarecrowRecordingExportViewModel {
    /// A never-pending stand-in for library views mounted without an audio export owner.
    static let inert = ScarecrowRecordingExportViewModel(
        export: { _, _, _ in throw CancellationError() }, discard: { _ in })
}
