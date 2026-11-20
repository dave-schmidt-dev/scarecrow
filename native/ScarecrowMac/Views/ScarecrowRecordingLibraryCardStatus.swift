import Foundation

extension ScarecrowMacRecordingRow {
    /// Parallel channels cover the same recording, so the longest sets its length.
    public var recordedDuration: Double? {
        audioInventory.channels.compactMap(\.duration).filter { $0.isFinite && $0 > 0 }.max()
    }

    public var lengthLabel: String? {
        guard let seconds = recordedDuration?.rounded() else { return nil }
        let remainder = Int(seconds.truncatingRemainder(dividingBy: 3600))
        let minutes = remainder / 60
        let tail = String(format: "%02d", remainder % 60)
        guard seconds >= 3600 else { return "\(minutes):\(tail)" }
        return String(format: "%.0f:%02d:", floor(seconds / 3600), minutes) + tail
    }

    public var libraryStatusLine: String {
        [lengthLabel, processingState.libraryLabel].compactMap { $0 }.joined(separator: " · ")
    }
}
