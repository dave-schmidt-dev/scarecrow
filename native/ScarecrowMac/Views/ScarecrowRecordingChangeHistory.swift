import SwiftUI
import ScarecrowShared

struct ScarecrowRecordingChangeHistory: View {
    let document: ScarecrowRecordingDocument

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if !document.historyComplete {
                Text("Only part of this recording’s history is available.")
            } else if !document.history.isEmpty, let metadata = document.historyMetadata {
                ScarecrowRecordingHistoryHorizonView(metadata: metadata)
            }
            if document.history.isEmpty {
                if document.historyComplete {
                    Text(document.historyMetadata?.olderHistoryCompacted == true
                         ? "No individual changes remain in history." : "No saved changes.")
                }
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        ForEach(document.history.reversed(), id: \.revision) { entry in
                            Text("Revision \(entry.revision) · \(entry.action) · \(entry.timestamp.formatted())")
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }.frame(idealHeight: 240, maxHeight: 360)
            }
        }
        .textSelection(.enabled)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.history.panel")
    }
}
