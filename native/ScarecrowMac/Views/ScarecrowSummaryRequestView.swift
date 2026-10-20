import SwiftUI
import ScarecrowShared

/// Exact stored model requests for one retained summary version. Secondary
/// content: collapsed by default, verified lazily, and never regenerated.
struct ScarecrowSummaryRequestView: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let version: ScarecrowSummaryVersion
    @State private var expanded = false

    private var inspection: ScarecrowSummaryRequestInspection? {
        detail.summaryRequestInspection.flatMap { $0.versionID == version.versionID ? $0 : nil }
    }

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                if detail.isLoadingSummaryRequests {
                    Label {
                        Text("Verifying stored requests…")
                    } icon: {
                        ScarecrowMotifView(motif: .waitVerify, size: 20, isDecorative: true)
                    }
                } else if let inspection {
                    if inspection.entries.isEmpty {
                        Text("No model requests were recorded for this version.")
                            .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    }
                    ForEach(inspection.entries) { entry in
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            Text("\(entry.index + 1) · \(entry.phase)")
                                .scarecrowFont(.caption.weight(.medium))
                            ScrollView {
                                Text(entry.text)
                                    .scarecrowFont(.caption.monospaced())
                                    .textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .frame(maxHeight: 220)
                        }
                        .accessibilityIdentifier("scarecrow.summaryVersion.request.\(version.versionID).\(entry.index)")
                    }
                }
            }
        } label: {
            Text("Exact requests").scarecrowFont(.caption)
        }
        .onChange(of: expanded) { _, open in
            if open, inspection == nil { Task { await detail.inspectSummaryRequests(version.versionID) } }
        }
        .accessibilityIdentifier("scarecrow.summaryVersion.requests.\(version.versionID)")
    }
}
