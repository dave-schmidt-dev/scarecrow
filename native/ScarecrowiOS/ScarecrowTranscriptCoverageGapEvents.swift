import Foundation
import ScarecrowShared

/// Builds exact current-format evidence for audio not covered by transcription.
enum ScarecrowTranscriptCoverageGapEvents {
    static func make(
        _ outcome: ScarecrowSpeechCloseOutcome,
        timestamp: Date
    ) -> [ScarecrowSessionEvent] {
        guard let coverage = outcome.audioCoverage else { return [] }
        let base = max(0, outcome.preResumeCaptureOffsetSeconds ?? 0)
        let covered = coverage.coveredAudioRange
        let totalEnd = max(base, covered?.endSeconds ?? 0, coverage.uncoveredAudioRange?.endSeconds ?? 0)
        guard totalEnd > 0 else { return [] }
        let coveredStart = max(0, covered?.startSeconds ?? totalEnd)
        let coveredEnd = min(totalEnd, max(coveredStart, covered?.endSeconds ?? coveredStart))
        let gaps: [ScarecrowSpeechAudioRange]
        if covered != nil {
            gaps = [
                coveredStart > 0 ? .init(startSeconds: 0, endSeconds: coveredStart) : nil,
                coveredEnd < totalEnd ? .init(startSeconds: coveredEnd, endSeconds: totalEnd) : nil,
            ].compactMap { $0 }
        } else {
            gaps = [.init(startSeconds: 0, endSeconds: totalEnd)]
        }
        return gaps.filter { $0.endSeconds > $0.startSeconds }.map { gap in
            .lifecycle(
                event: "transcript_coverage_gap",
                metadata: [
                    ScarecrowEventMetadataKey.rangeStartMilliseconds: String(Int64((gap.startSeconds * 1_000).rounded())),
                    ScarecrowEventMetadataKey.rangeEndMilliseconds: String(Int64((gap.endSeconds * 1_000).rounded())),
                    ScarecrowEventMetadataKey.wavFrameTimelineVersion: "1",
                ],
                timestamp: timestamp)
        }
    }
}
