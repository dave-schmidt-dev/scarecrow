import SwiftUI
import ScarecrowShared

private extension EnvironmentValues {
    @Entry var transcriptRowHighlighted = false
}

struct ScarecrowRecordingTranscriptSection: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let audioPlayback: ScarecrowRecordingPlayback?
    let libraryRoot: URL?
    let selectedAudioChannel: String?
    let selectAudioChannel: ((String) -> Void)?
    var highlightsLinkedRows = false

    init(detail: ScarecrowRecordingDetailViewModel,
         audioPlayback: ScarecrowRecordingPlayback? = nil, libraryRoot: URL? = nil,
         selectedAudioChannel: String? = nil, selectAudioChannel: ((String) -> Void)? = nil,
         highlightsLinkedRows: Bool = false) {
        self.detail = detail
        self.audioPlayback = audioPlayback
        self.libraryRoot = libraryRoot
        self.selectedAudioChannel = selectedAudioChannel
        self.selectAudioChannel = selectAudioChannel
        self.highlightsLinkedRows = highlightsLinkedRows
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if let intervals = detail.document?.recoveredIntervals, !intervals.isEmpty {
                HStack {
                    Label("Recovered after Stop", systemImage: "waveform.badge.mic")
                        .scarecrowFont(.headline)
                    Spacer()
                    Text("\(intervals.count) recovered")
                        .scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
                ForEach(timelineItems) { item in
                    switch item {
                    case .entry(let entry):
                        transcriptRow(entry)
                    case .recovered(let interval):
                        ScarecrowRecoveredIntervalsView(interval: interval)
                    }
                }
            } else {
                if detail.entries.isEmpty { Text("No transcript entries.") }
                ForEach(detail.entries) { entry in transcriptRow(entry) }
            }
            annotations
            Text("Legacy HTML, PDF and reports remain original-source snapshots. Selected summary freshness follows its verified input digest.")
                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
        }
    }

    private var timelineItems: [ScarecrowTranscriptTimelineItem] {
        ScarecrowTranscriptTimelineItem.merge(
            entries: detail.entries,
            recovered: detail.document?.recoveredIntervals ?? []
        )
    }

    private func transcriptRow(_ entry: ScarecrowRecordingEntry) -> some View {
        ScarecrowRecordingTranscriptRow(detail: detail, entry: entry,
            audioPlayback: audioPlayback, libraryRoot: libraryRoot,
            selectedAudioChannel: selectedAudioChannel,
            selectAudioChannel: selectAudioChannel)
            .environment(\.transcriptRowHighlighted, highlightsLinkedRows && detail.richTranscript.highlightedEntry == entry.id)
    }

    private var annotations: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Notes & Tasks").scarecrowFont(.headline)
            ForEach(detail.notes) { note in
                HStack(alignment: .top) {
                    Text(detail.document?.correctionStateAvailable == false ? "Annotation" : note.tag == "TASK" ? "Task" : "Note")
                        .scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowAccent)
                    ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: note.text, entry: note)
                }
            }
            if let pending = detail.inlineDraft?.entry, pending.entryType == "note",
               !detail.notes.contains(where: { $0.id == pending.id }) {
                ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: "", entry: pending)
            }
            HStack {
                Button("Add note", systemImage: "plus") { detail.beginInlineNote() }
                Menu("Annotation type") {
                    Button("Add note") { detail.beginInlineNote() }
                    Button("Add archived task") { detail.beginInlineNote(tag: "TASK") }
                }.labelsHidden()
            }.buttonStyle(ScarecrowMacActionButtonStyle()).disabled(!detail.canEdit)
            ScarecrowRecordingTaskRowsEditor(detail: detail)
        }
    }
}

private struct ScarecrowRecordingTranscriptRow: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let entry: ScarecrowRecordingEntry
    let audioPlayback: ScarecrowRecordingPlayback?
    let libraryRoot: URL?
    let selectedAudioChannel: String?
    let selectAudioChannel: ((String) -> Void)?
    @Environment(\.transcriptRowHighlighted) private var highlighted
    @State private var isHovering = false
    @State private var editingSpeakers = false
    @FocusState private var removeFocused: Bool

    private var showsRemoveLine: Bool { isHovering || removeFocused }

    var body: some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                let parts = detail.document?.speakerSplitParts(for: entry) ?? []
                let effectiveParts = entry.effectiveSpeakerParts
                let hasSpeakerParts = !parts.isEmpty || !effectiveParts.isEmpty
                HStack {
                    if canReplayEntry {
                        Button(action: replayEntryAudio) {
                            Text(timestampLabel).scarecrowFont(.caption.monospaced())
                        }
                        .buttonStyle(.plain)
                        .help(entry.audioSeek?.isApproximate == true
                            ? "Play from the approximate start of this transcription chunk."
                            : "Play from this verified transcript position.")
                        .accessibilityHint(entry.audioSeek?.isApproximate == true
                            ? "Approximate start of transcription chunk"
                            : "Verified audio position")
                        .accessibilityIdentifier(highlighted ? "scarecrow.rich.entry.highlighted" : "scarecrow.recording.seek.\(entry.id)")
                    } else {
                        Text(timestampLabel).scarecrowFont(.caption.monospaced())
                            .accessibilityIdentifier(highlighted ? "scarecrow.rich.entry.highlighted" : "")
                    }
                    if !hasSpeakerParts, let speaker = entry.displaySpeaker {
                        Text(speaker).scarecrowFont(.caption.weight(.medium))
                            .foregroundStyle(Color.scarecrowSpeakerColor(forName: speaker))
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Color.scarecrowSpeakerColor(forName: speaker).opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
                    }
                    Text(sourceLabel).scarecrowFont(.caption.monospaced())
                        .foregroundStyle(ScarecrowSpeakerTurnRow.sourceColor(entry.source))
                    ScarecrowRichReverseMarks(detail: detail, references: detail.references, entry: entry)
                    if entry.isModified { Text("Corrected").scarecrowFont(.caption) }
                }
                if parts.isEmpty {
                    ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: entry.text,
                        entry: entry, effectiveSpeakerParts: effectiveParts)
                } else {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        ForEach(Array(parts.enumerated()), id: \.offset) { _, part in
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                Text(part.speaker).scarecrowFont(.caption.weight(.medium))
                                    .foregroundStyle(Color.scarecrowSpeakerColor(forName: part.speaker))
                                Text(part.text).textSelection(.enabled)
                            }
                            .padding(.leading, ScarecrowDesign.Spacing.s)
                            .accessibilityIdentifier("scarecrow.recording.splitPart.\(entry.id).\(part.start)")
                        }
                    }
                }
                if detail.canCorrectSpeakers(entry) {
                    Button(parts.isEmpty ? "Correct speakers" : "Edit speaker parts") {
                        editingSpeakers.toggle()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(detail.isSaving || detail.isLoading)
                    .accessibilityIdentifier("scarecrow.recording.correctSpeakers.\(entry.id)")
                }
                if editingSpeakers {
                    ScarecrowSavedSpeakerSplitEditor(detail: detail, entry: entry) {
                        editingSpeakers = false
                    }
                }
            }
        }
        .overlay {
            if highlighted { RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius))
                    .fill(Color.scarecrowAccent.opacity(0.12)).allowsHitTesting(false).accessibilityHidden(true) }
        }
        .overlay(alignment: .topTrailing) { removeLineButton }
        .contentShape(Rectangle())
        .onHover { isHovering = $0 }
        .onAppear { editingSpeakers = detail.draft.speakerSplits[entry.id] != nil }
        .contextMenu {
            Button { removeLine() } label: { Label("Remove line", systemImage: "minus.circle") }
                .disabled(!detail.canRemoveTranscriptLine(entry))
        }
        .id(entry.id)
    }

    @ViewBuilder private var removeLineButton: some View {
        Button(action: removeLine) {
            Image(systemName: "minus.circle")
                .foregroundStyle(showsRemoveLine ? Color.scarecrowTextSecondary : Color.clear)
                .padding(ScarecrowDesign.Spacing.xs)
                .background(showsRemoveLine ? Color.scarecrowBackground.opacity(0.9) : Color.clear, in: Circle())
        }
        .buttonStyle(.plain)
        .focused($removeFocused)
        .allowsHitTesting(showsRemoveLine)
        .disabled(!detail.canRemoveTranscriptLine(entry))
        .help("Remove line")
        .accessibilityLabel("Remove line")
        .accessibilityIdentifier("scarecrow.recording.removeLine.\(entry.id)")
    }

    private func removeLine() {
        Task { await detail.removeTranscriptLine(entry) }
    }

    private var canReplayEntry: Bool {
        guard entry.entryType == "transcript", !entry.isModified, !entry.isDeleted,
              !entry.isSidecarAddition, let seek = entry.audioSeek else { return false }
        return seek.status == .seekable || seek.status == .quoteOnly
    }

    private var sourceLabel: String {
        if entry.source == "sys", let row = detail.row,
           (row.source == .imported || row.audioInventory.channels.contains(where: { $0.name == "imported" })) {
            return "Imported"
        }
        return ScarecrowSpeakerTurnRow.sourceLabel(entry.source)
    }

    private var timestampLabel: String {
        let fallback = ScarecrowSpeakerTurnRow.elapsedLabel(entry.elapsed)
        guard let seek = entry.audioSeek, seek.status == .seekable,
              let row = detail.row, let range = seek.ranges.first,
              let target = matchingTarget(range, source: seek.source, row: row) else {
            return (entry.audioSeek?.isApproximate == true ? "≈" : "") + fallback
        }
        let seconds: Double
        if selectedAudioChannel == ScarecrowRecordingMixedAlignment.channelName,
           let mix = row.audioInventory.mixed?.mix {
            seconds = (seek.source == "mic" ? mix.micStart : mix.systemStart) + range.startSeconds
        } else {
            guard let prefixes = target.channel.prefixDurations, prefixes.indices.contains(target.index) else {
                return (seek.isApproximate ? "≈" : "") + fallback
            }
            seconds = prefixes[target.index] + range.startSeconds
        }
        let label = ScarecrowSpeakerTurnRow.elapsedLabel(seconds)
        return (seek.isApproximate ? "≈" : "") + label
    }

    private func replayEntryAudio() {
        guard canReplayEntry, let seek = entry.audioSeek, let row = detail.row,
              let audioPlayback, let libraryRoot else { return }
        if seek.status == .quoteOnly {
            selectAudioChannel?("mic")
            let sample = ScarecrowSpeakerAudioSample(
                isExactQuote: true, ranges: seek.ranges.map(ScarecrowSpeakerAudioRange.fromSeekRange))
            audioPlayback.playSpeakerSample(sample, recordingID: row.canonicalDirectoryName,
                                            libraryRoot: libraryRoot)
            return
        }
        guard let range = seek.ranges.first,
              let target = matchingTarget(range, source: seek.source, row: row),
              let verification = ScarecrowMacRecordingAudioInventory.verification(
                for: range, segment: target.channel.segments[target.index]) else {
            audioPlayback.reportUnavailable("This transcript position no longer matches verified audio.",
                                            recordingID: row.canonicalDirectoryName)
            return
        }
        if selectedAudioChannel == ScarecrowRecordingMixedAlignment.channelName,
           let mix = row.audioInventory.mixed?.mix {
            selectAudioChannel?(ScarecrowRecordingMixedAlignment.channelName)
            let sourceStart = seek.source == "mic" ? mix.micStart : mix.systemStart
            audioPlayback.playVerifiedMix(mix, recordingID: row.canonicalDirectoryName,
                startingAt: sourceStart + range.startSeconds, verification: verification,
                libraryRoot: libraryRoot)
        } else {
            guard let prefixes = target.channel.prefixDurations, prefixes.indices.contains(target.index) else {
                audioPlayback.reportUnavailable("This transcript position has no verified segment timing.",
                                                recordingID: row.canonicalDirectoryName)
                return
            }
            selectAudioChannel?(target.channel.name)
            audioPlayback.playVerifiedChannel(target.channel, recordingID: row.canonicalDirectoryName,
                startingAt: prefixes[target.index] + range.startSeconds, verification: verification,
                libraryRoot: libraryRoot)
        }
    }

    private func matchingTarget(
        _ range: ScarecrowRecordingAudioSeekRange,
        source: String,
        row: ScarecrowMacRecordingRow
    ) -> (channel: ScarecrowRecordingAudioChannel, index: Int)? {
        let allowedNames = source == "mic" ? ["mic"] : ["sys", "imported"]
        for channel in row.audioInventory.channels where allowedNames.contains(channel.name) {
            if let index = channel.segments.firstIndex(where: {
                $0.url.lastPathComponent == range.file
                    && $0.url.deletingPathExtension().lastPathComponent == range.audioAssetID
            }) { return (channel, index) }
        }
        return nil
    }
}

private struct ScarecrowSavedSpeakerSplitEditor: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let entry: ScarecrowRecordingEntry
    let onSaved: () -> Void
    @State private var splitIntoTwo: Bool
    @State private var boundary: Int
    @State private var firstSpeaker: String
    @State private var secondSpeaker: String

    private var words: [String] { ScarecrowSpeakerSplitCandidate.words(in: entry.originalText) }

    init(detail: ScarecrowRecordingDetailViewModel, entry: ScarecrowRecordingEntry, onSaved: @escaping () -> Void) {
        self.detail = detail; self.entry = entry; self.onSaved = onSaved
        let parts = detail.document?.speakerSplitParts(for: entry) ?? []
        let retained = detail.draft.speakerSplits[entry.id]
        let matchesSource = retained?.sourceDigest == entry.sourceDigest
            && retained?.sourceSHA256 == detail.document?.sourceSHA256
        let isSplit = matchesSource ? retained?.boundary != nil
            : parts.count == 2 && Self.wordsForSplit(entry.originalText).count > 1
        _splitIntoTwo = State(initialValue: isSplit)
        _boundary = State(initialValue: isSplit
            ? (matchesSource ? retained?.boundary : nil)
                ?? (parts.count == 2 ? Self.boundaryIndex(forScalarEnd: parts[0].end, in: entry.originalText) : nil)
                ?? max(1, Self.wordsForSplit(entry.originalText).count / 2)
            : max(1, Self.wordsForSplit(entry.originalText).count / 2))
        _firstSpeaker = State(initialValue: matchesSource ? retained?.speakers.first ?? "" : parts.first?.speaker ?? entry.speaker ?? "")
        _secondSpeaker = State(initialValue: matchesSource ? (retained?.speakers.dropFirst().first ?? "") : parts.count > 1 ? parts[1].speaker : "")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Toggle("Split this entry into two people", isOn: $splitIntoTwo)
                .disabled(words.count < 2 || detail.isSaving)
            if splitIntoTwo {
                if words.count > 1 {
                    Picker("Boundary", selection: $boundary) {
                        ForEach(1..<words.count, id: \.self) { index in
                            Text("After “\(words[index - 1])”").tag(index)
                        }
                    }
                    .accessibilityIdentifier("scarecrow.recording.splitBoundary.\(entry.id)")
                }
                TextField("First person", text: $firstSpeaker)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.recording.splitFirstSpeaker.\(entry.id)")
                TextField("Second person", text: $secondSpeaker)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.recording.splitSecondSpeaker.\(entry.id)")
            } else {
                TextField("Speaker name", text: $firstSpeaker)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.recording.speakerName.\(entry.id)")
            }
            HStack {
                Button("Save speaker correction") {
                    let names = splitIntoTwo ? [firstSpeaker, secondSpeaker] : [firstSpeaker]
                    Task {
                        if await detail.correctSpeakers(entry, atWordBoundary: splitIntoTwo ? boundary : nil, speakers: names) {
                            onSaved()
                        }
                    }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(!detail.canCorrectSpeakers(entry) || detail.isSaving || detail.isLoading || !validNames)
                .accessibilityIdentifier("scarecrow.recording.saveSpeakerCorrection.\(entry.id)")
                Button("Cancel") {
                    detail.discardSpeakerSplitDraft(entryID: entry.id)
                    onSaved()
                }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(detail.isSaving)
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowBackground,
                    in: RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
        .disabled(detail.isSaving)
    }

    private var validNames: Bool {
        let first = firstSpeaker.trimmingCharacters(in: .whitespacesAndNewlines)
        let second = secondSpeaker.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !first.isEmpty, first.unicodeScalars.count <= 80 else { return false }
        return !splitIntoTwo || (!second.isEmpty && second.unicodeScalars.count <= 80
            && first.caseInsensitiveCompare(second) != .orderedSame && words.count > 1)
    }

    private static func wordsForSplit(_ text: String) -> [String] {
        ScarecrowSpeakerSplitCandidate.words(in: text)
    }

    private static func boundaryIndex(forScalarEnd end: Int, in text: String) -> Int? {
        let scalars = Array(text.unicodeScalars)
        var index = 0, ends: [Int] = []
        while index < scalars.count {
            while index < scalars.count && scalars[index].properties.isWhitespace { index += 1 }
            let start = index
            while index < scalars.count && !scalars[index].properties.isWhitespace { index += 1 }
            if index > start { ends.append(index) }
        }
        return ends.firstIndex(of: end).map { $0 + 1 }
    }
}

struct ScarecrowRetainedSpeakerSplitDraftNotice: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel

    private var needsReload: Bool {
        guard !detail.isSaving, !detail.draft.speakerSplits.isEmpty else { return false }
        guard let document = detail.document else { return true }
        return detail.draft.speakerSplits.keys.contains { entryID in
            guard let entry = document.entries.first(where: { $0.id == entryID }) else { return true }
            return !detail.canCorrectSpeakers(entry)
        }
    }

    var body: some View {
        if needsReload {
            DisclosureGroup("Retained speaker correction") {
                Text("The correction is kept. Reload the recording to verify its source before continuing.")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                ForEach(detail.draft.speakerSplits.keys.sorted(), id: \.self) { entryID in
                    if let draft = detail.draft.speakerSplits[entryID] {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            Text(entryID).scarecrowFont(.caption.monospaced())
                            Text(draft.speakers.joined(separator: " · ")).scarecrowFont(.caption)
                            if let boundary = draft.boundary { Text("Boundary after word \(boundary)").scarecrowFont(.caption) }
                            Button("Discard retained correction") { detail.discardSpeakerSplitDraft(entryID: entryID) }
                                .buttonStyle(ScarecrowMacActionButtonStyle())
                        }
                    }
                }
            }
        }
    }
}

/// Shared label whose wrapping can be measured without seizing the screen.
struct ScarecrowRecordingHistoryHorizonView: View {
    let metadata: ScarecrowRecordingHistoryMetadata
    var body: some View {
        Text(metadata.statusText).scarecrowFont(.caption)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier("scarecrow.recording.history.horizon")
    }
}
