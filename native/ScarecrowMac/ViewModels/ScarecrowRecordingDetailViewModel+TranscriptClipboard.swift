import Foundation

extension ScarecrowRecordingDetailViewModel {
    var canCopyTranscript: Bool {
        guard canExport, !hasDraft, row?.processingState == .complete,
              document?.isReadOnly == false, let document else { return false }
        let hasEntryText = entries.contains { !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
        let hasRecoveredText = document.recoveredIntervals.contains {
            !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        guard hasEntryText || hasRecoveredText else { return false }
        return true
    }

    /// Copies only the currently selected recording's verified effective transcript.
    @discardableResult
    func copyTranscript(recordingID: String, write: @MainActor (String) -> Bool = { text in
        ScarecrowClipboardTextWriter.write(text, to: .general)
    }) -> Bool {
        guard canCopyTranscript, row?.canonicalDirectoryName == recordingID,
              document?.sessionID == recordingID, let text = transcriptClipboardText else { return false }
        let copied = write(text)
        transcriptCopyStatusMessage = copied ? "Transcript copied." : "Transcript could not be copied. Try again."
        return copied
    }

    private var transcriptClipboardText: String? {
        guard let document else { return nil }
        let timeline = ScarecrowTranscriptTimelineItem.merge(
            entries: entries, recovered: document.recoveredIntervals)
        let lines = timeline.flatMap { item -> [String] in
            switch item {
            case .entry(let entry):
                let parts = document.speakerSplitParts(for: entry)
                if !parts.isEmpty {
                    return parts.compactMap {
                        Self.transcriptClipboardLine(timestamp: entry.elapsed, speaker: $0.speaker, text: $0.text)
                    }
                }
                if !entry.effectiveSpeakerParts.isEmpty {
                    return entry.effectiveSpeakerParts.compactMap {
                        Self.transcriptClipboardLine(timestamp: entry.elapsed, speaker: $0.speaker, text: $0.text)
                    }
                }
                return [Self.transcriptClipboardLine(
                    timestamp: entry.elapsed, speaker: entry.displaySpeaker, text: entry.text)].compactMap { $0 }
            case .recovered(let interval):
                return [Self.transcriptClipboardLine(
                    timestamp: interval.startSeconds, speaker: nil, text: interval.text)].compactMap { $0 }
            }
        }
        guard !lines.isEmpty else { return nil }
        return lines.joined(separator: "\n")
    }

    private static func transcriptClipboardLine(timestamp: Double, speaker: String?, text: String) -> String? {
        let content = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !content.isEmpty else { return nil }
        let label = ScarecrowTranscriptBucket.elapsedLabel(timestamp)
        let name = speaker?.trimmingCharacters(in: .whitespacesAndNewlines)
        let attribution = name.flatMap { $0.isEmpty ? nil : "\($0): " } ?? ""
        return "[\(label)] \(attribution)\(content)"
    }
}
