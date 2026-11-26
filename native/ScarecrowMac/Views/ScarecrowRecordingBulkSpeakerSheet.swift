import SwiftUI
import ScarecrowShared

struct ScarecrowRecordingBulkSpeakerSheet: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            Text("Assign speaker")
                .scarecrowFont(.title3)

            Text("\(detail.bulkSpeakerSelectedEntryIDs.count) selected total · \(detail.bulkSpeakerVisiblePreviewEntries.count) shown on this page")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.status")

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text("Source on page")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextMuted)
                ForEach(ScarecrowRecordingDetailViewModel.BulkSpeakerSourceFilter.allCases) { filter in
                    Button(filter.title) {
                        detail.bulkSpeakerSourceFilter = filter
                    }
                    .buttonStyle(
                        ScarecrowMacActionButtonStyle(
                            emphasis: detail.bulkSpeakerSourceFilter == filter ? .prominent : .standard
                        )
                    )
                    .accessibilityAddTraits(
                        detail.bulkSpeakerSourceFilter == filter ? [.isSelected] : []
                    )
                    .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.source.\(filter.rawValue)")
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.source")

            HStack {
                TextField("Speaker name", text: $detail.bulkSpeakerTargetName)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.name")

                Button("Select visible") {
                    detail.selectAllVisibleBulkSpeakerEntries()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(detail.isSaving)
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.selectAll")

                Button("Deselect visible") {
                    detail.deselectVisibleBulkSpeakerEntries()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(detail.isSaving)
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.deselectAll")
            }

            ScrollView {
                LazyVStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(detail.bulkSpeakerVisiblePreviewEntries, id: \.previewID) { item in
                        let entryID = item["entry_id"] as? String ?? ""
                        let speaker = item["speaker"] as? String ?? "Unknown"
                        let source = item["source"] as? String == "mic" ? "Mic" : "System"
                        let timestamp = item["timestamp"] as? String ?? ""
                        let text = item["text"] as? String ?? ""
                        let isSelected = detail.bulkSpeakerSelectedEntryIDs.contains(entryID)

                        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
                            Toggle("", isOn: Binding(
                                get: { isSelected },
                                set: { selected in
                                    detail.setBulkSpeakerEntry(
                                        id: entryID,
                                        sourceDigest: item["source_digest"] as? String ?? "",
                                        selected: selected
                                    )
                                }
                            ))
                            .labelsHidden()
                            .disabled(detail.isSaving)
                            .accessibilityLabel("Select \(source) utterance currently labeled \(speaker)\(timestamp.isEmpty ? "" : " at \(timestamp)")")
                            .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.toggle.\(entryID)")

                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                HStack {
                                    Text(source)
                                        .scarecrowFont(.caption.weight(.medium))
                                        .foregroundStyle(Color.scarecrowTextSecondary)
                                    Text(speaker)
                                        .scarecrowFont(.caption.weight(.medium))
                                        .foregroundStyle(Color.scarecrowSpeakerColor(forName: speaker))
                                        .padding(.horizontal, 4).padding(.vertical, 1)
                                        .background(Color.scarecrowSpeakerColor(forName: speaker).opacity(0.12), in: RoundedRectangle(cornerRadius: 3))
                                    if !timestamp.isEmpty {
                                        Text(timestamp)
                                            .scarecrowFont(.caption.monospaced())
                                            .foregroundStyle(Color.scarecrowTextMuted)
                                    }
                                }
                                Text(text)
                                    .scarecrowFont(.body)
                                    .lineLimit(3)
                            }
                        }
                        .padding(.vertical, 4)
                        .padding(.horizontal, 8)
                        .background(isSelected ? Color.scarecrowAccent.opacity(0.06) : Color.clear, in: RoundedRectangle(cornerRadius: 4))
                    }
                }
                if detail.bulkSpeakerVisiblePreviewEntries.isEmpty {
                    Text(detail.bulkSpeakerPreviewEntries.isEmpty
                         ? "No assignable utterances are available."
                         : "No matching utterances are available for this source.")
                        .scarecrowFont(.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.vertical, ScarecrowDesign.Spacing.m)
                }
            }
            .frame(minHeight: 200, maxHeight: 400)

            HStack {
                Button("Previous page") {
                    Task { await detail.loadPreviousBulkSpeakerPage() }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(detail.isSaving || detail.bulkSpeakerPreviewCursor == 0)
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.previousPage")

                Spacer()

                Text(detail.bulkSpeakerPreviewRangeLabel)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                Spacer()

                Button("Next page") {
                    Task { await detail.loadNextBulkSpeakerPage() }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(detail.isSaving || detail.bulkSpeakerPreviewNextCursor == nil)
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.nextPage")
            }

            if detail.bulkSpeakerIneligibleIdentityCount > 0 {
                Text("\(detail.bulkSpeakerIneligibleIdentityCount) lines are omitted because Scarecrow cannot verify a unique, unchanged source line.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.ineligible")
            }

            if let error = detail.errorMessage {
                Text(error)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.error")
            }

            HStack {
                Spacer()
                Button("Cancel") {
                    detail.closeBulkSpeakerAssignment()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())

                Button("Assign Speaker") {
                    Task {
                        _ = await detail.commitBulkSpeakerAssignment()
                    }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(
                    detail.isSaving
                    || detail.bulkSpeakerSelectedEntryIDs.isEmpty
                    || detail.bulkSpeakerTargetName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                )
                .accessibilityIdentifier("scarecrow.recording.bulkSpeaker.commit")
            }
        }
        .padding(ScarecrowDesign.Spacing.l)
        .frame(minWidth: 480, idealWidth: 600, minHeight: 350, idealHeight: 500)
    }
}

private extension Dictionary where Key == String, Value == Any {
    var previewID: String {
        self["entry_id"] as? String ?? UUID().uuidString
    }
}
