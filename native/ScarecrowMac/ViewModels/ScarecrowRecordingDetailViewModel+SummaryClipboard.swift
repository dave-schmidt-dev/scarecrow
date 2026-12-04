import Foundation

extension ScarecrowRecordingDetailViewModel {
    /// The selected recording's summary Markdown, or nil when there is none to copy.
    var summaryClipboardText: String? {
        guard let summary = document?.summaryText,
              !summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return summary
    }

    var canCopySummary: Bool { summaryClipboardText != nil }

    /// Copies the currently selected recording's summary as Markdown.
    @discardableResult
    func copySummary(recordingID: String, write: @MainActor (String) -> Bool = { text in
        ScarecrowClipboardTextWriter.write(text, to: .general)
    }) -> Bool {
        guard row?.canonicalDirectoryName == recordingID, document?.sessionID == recordingID,
              let text = summaryClipboardText else { return false }
        let copied = write(text)
        copyStatusMessage = copied ? "Summary copied." : "Summary could not be copied. Try again."
        return copied
    }
}
