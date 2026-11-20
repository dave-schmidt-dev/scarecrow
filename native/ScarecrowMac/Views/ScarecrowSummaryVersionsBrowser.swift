import SwiftUI
import ScarecrowShared

struct ScarecrowSummaryVersionsBrowser: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel

    var body: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                if detail.isLoadingSummaryVersions {
                    ProgressView("Loading retained summaries…")
                }
                if detail.isLoadingSummaryPreview {
                    ProgressView("Verifying preview…")
                }
                if detail.isSelectingSummaryVersion {
                    ProgressView("Selecting summary and reloading recording…")
                }
                if let error = detail.summaryVersionError {
                    recordingDetailNotice(error)
                    if detail.needsSummarySelectionReload, let row = detail.row {
                        Button("Reload recording") { Task { await detail.select(row) } }
                            .disabled(detail.isLoading || detail.isSaving)
                        if detail.hasPendingSummarySelection {
                            Text("Discarding abandons the local retry only. Reload to confirm the saved selection.")
                                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                            Button("Discard pending selection") {
                                detail.discardPendingSummarySelection()
                            }
                            .disabled(detail.isLoading || detail.isSaving || detail.isSelectingSummaryVersion)
                        }
                    } else if detail.summaryVersionList == nil
                                && !detail.isLoadingSummaryVersions && !detail.isSelectingSummaryVersion {
                        Button("Retry loading versions") { Task { await detail.reloadSummaryVersions() } }
                            .disabled(detail.document == nil)
                    }
                }
                if detail.hasPendingSummarySelection, !detail.needsSummarySelectionReload,
                   !detail.isSelectingSummaryVersion {
                    Text("Retrying reuses the original selection request.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                if detail.summaryVersionList?.legacyProvenanceUnknown == true {
                    Text("Legacy summary · provenance unknown")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                if !detail.isLoadingSummaryVersions, detail.summaryVersions.isEmpty,
                   detail.summaryVersionError == nil {
                    Text("No retained summary versions.")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                ForEach(detail.summaryVersions) { version in
                    summaryVersionRow(version)
                }
                if let preview = detail.summaryPreview {
                    ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            HStack {
                                Text("Preview · \(preview.version.versionID)")
                                    .scarecrowFont(.caption.monospaced())
                                Spacer()
                                Text(preview.version.stale ? "Stale input" : "Current input")
                                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                            }
                            ScarecrowSummaryMarkdownView(markdown: preview.text)
                        }
                    }
                    .accessibilityIdentifier("scarecrow.summaryVersion.preview.content")
                }
            }
            .padding(.top, ScarecrowDesign.Spacing.s)
        } label: {
            HStack {
                Text("Summary versions")
                Spacer()
                if let list = detail.summaryVersionList {
                    Text("\(list.versions.count)").scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
            }
        }
        .accessibilityIdentifier("scarecrow.summaryVersion.browser")
    }

    private func summaryVersionRow(_ version: ScarecrowSummaryVersion) -> some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack(alignment: .firstTextBaseline) {
                    Text(version.origin.capitalized).scarecrowFont(.caption.weight(.medium))
                    Spacer()
                    if version.selected {
                        Text("Selected").scarecrowFont(.caption).foregroundStyle(Color.scarecrowAccent)
                    }
                }
                Text(version.versionID).scarecrowFont(.caption.monospaced()).textSelection(.enabled)
                Text(version.stale ? "Out of date after transcript changes" : "Matches current input")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                if let parent = version.parent {
                    Text(parent.versionID.map { "Based on \(parent.origin): \($0)" }
                         ?? "Based on \(parent.origin) summary")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                }
                Text(Self.qualificationLabel(version.qualification))
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                let available = version.derivatives.filter(\.available).map(\.name)
                if !available.isEmpty {
                    Text("Available files: \(available.joined(separator: ", "))")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Preview") { Task { await detail.previewSummaryVersion(version.versionID) } }
                    .disabled(detail.isLoadingSummaryVersions || detail.isLoadingSummaryPreview
                                  || detail.isSelectingSummaryVersion || detail.needsSummarySelectionReload)
                        .accessibilityIdentifier("scarecrow.summaryVersion.preview.\(version.versionID)")
                    let canRetry = detail.canRetrySummarySelection(version.versionID)
                    Button(canRetry ? "Retry selection" : version.selected ? "Selected" : "Select version") {
                        Task { await detail.selectSummaryVersion(version.versionID) }
                    }
                    .disabled(canRetry ? false : !detail.canSelectSummaryVersion(version.versionID))
                    .accessibilityIdentifier("scarecrow.summaryVersion.select.\(version.versionID)")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                ScarecrowSummaryRequestView(detail: detail, version: version)
            }
        }
    }

    private static func qualificationLabel(_ value: ScarecrowSummaryVersionQualification) -> String {
        let receipt = value.loaded ? "Runtime receipt loaded" : "Runtime receipt absent"
        let synthetic = value.synthetic.map { $0 ? "Synthetic: yes" : "Synthetic: no" }
            ?? "Synthetic evidence: not recorded"
        return "\(receipt) · \(synthetic)"
    }
}
