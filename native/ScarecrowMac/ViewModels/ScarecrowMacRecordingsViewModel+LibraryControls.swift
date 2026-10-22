import Foundation

/// Row-level library controls: the filtered count and Move to Trash availability.
extension ScarecrowMacRecordingsViewModel {
    /// Recordings shown for the current filter and query, named by the filter ("Interrupted: 7").
    public var matchingCountLabel: String {
        let count = matchingCount
        guard filter != .all else { return "\(count) recording\(count == 1 ? "" : "s")" }
        return "\(filter.rawValue): \(count)"
    }

    /// Why a row cannot move to Trash, or nil when Move to Trash is available.
    ///
    /// The catalog grants `.trash` only to complete, verified rows, audio-less dead
    /// captures and dead interrupted captures that still have audio; the backend
    /// independently refuses any live owner (INV-5). This only explains the refusal
    /// so a disabled control is never silent.
    public static func trashUnavailableReason(_ row: ScarecrowMacRecordingRow) -> String? {
        if row.enabledActions.contains(.trash)
            && (row.processingState == .complete || row.recoveryDisposition.isNoRecoverableAudio
                || row.isInterruptedUnrecoveredCapture) { return nil }
        switch row.processingState {
        case .active:
            return "Recording is in progress. Stop it before moving it to Trash."
        case .processing, .awaitingDecision:
            return "Processing is still running. Move it to Trash after it finishes."
        case .interrupted, .interruptedRecording, .interruptedRecordingManual:
            return "Interrupted recordings stay protected until they are recovered."
        case .complete:
            return "This recording's files could not be verified, so it cannot move to Trash."
        }
    }

    /// The Move to Trash confirmation text; an unrecovered interrupted recording says so.
    public static func trashConfirmationMessage(for row: ScarecrowMacRecordingRow?) -> String {
        if let row, row.isInterruptedUnrecoveredCapture {
            return "This is an interrupted recording that was never recovered. Moving it to Trash "
                + "keeps its audio and files, and you can restore it from Trash in Finder. "
                + "Recordings still being captured cannot be moved."
        }
        return "The recording can be recovered from Trash. Recordings still being captured cannot be moved."
    }
}
