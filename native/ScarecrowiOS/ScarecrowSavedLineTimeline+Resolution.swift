import Foundation
import ScarecrowShared

extension ScarecrowSavedLineTimeline {
    /// Builds readable lines in sidecar order and seeks only with timeline proof.
    static func resolveLinesWithProof(
        events: [ScarecrowSessionEvent],
        wavFrameCount: Int64,
        allowSeek: Bool,
        sidecarVerified: Bool = false,
        audioSHA256: String? = nil,
        derivedEventsFileName: String? = nil
    ) -> [ScarecrowSavedTranscriptLine] {
        let discontinuities = discontinuityFrames(in: events, wavFrameCount: wavFrameCount)
        let gaps = coverageGaps(in: events, wavFrameCount: wavFrameCount)
        return events.compactMap { event in
            guard event.kind == .transcriptSegment,
                  let text = event.text?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !text.isEmpty else { return nil }
            let seekability: ScarecrowSavedLineSeekability
            if !allowSeek {
                seekability = .untimed
            } else if sidecarVerified,
               let range = provenRange(
                    for: event,
                    wavFrameCount: wavFrameCount,
                    discontinuities: discontinuities,
                    gaps: gaps,
                    audioSHA256: audioSHA256,
                    derivedEventsFileName: derivedEventsFileName) {
                seekability = .seekable(range)
            } else if hasFiniteOrderedMilliseconds(event) {
                seekability = .ambiguous
            } else {
                seekability = .untimed
            }
            return .init(id: event.id, text: text, seekability: seekability)
        }
    }

    private static func provenRange(
        for event: ScarecrowSessionEvent,
        wavFrameCount: Int64,
        discontinuities: [Int64],
        gaps: [Range<Int64>],
        audioSHA256: String?,
        derivedEventsFileName: String?
    ) -> ScarecrowSavedLineFrameRange? {
        guard hasWAVFrameTimelineProof(
                event,
                audioSHA256: audioSHA256,
                derivedEventsFileName: derivedEventsFileName),
              let metadata = event.metadata,
              let startMs = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
              let endMs = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
              startMs >= 0,
              endMs > startMs,
              startMs <= wavFrameCount / samplesPerMillisecond,
              endMs <= (wavFrameCount + samplesPerMillisecond - 1) / samplesPerMillisecond else { return nil }
        let start = frames(fromMilliseconds: startMs)
        let end = frames(fromMilliseconds: endMs)
        guard start >= 0, end > start, end <= wavFrameCount else { return nil }
        if discontinuities.contains(where: { start < $0 && $0 < end }) { return nil }
        if gaps.contains(where: { intersects($0, start..<end) }) { return nil }
        return ScarecrowSavedLineFrameRange(startFrame: start, endFrame: end)
    }

    private static func hasWAVFrameTimelineProof(
        _ event: ScarecrowSessionEvent,
        audioSHA256: String?,
        derivedEventsFileName: String?
    ) -> Bool {
        // Older live rows have milliseconds but no persisted producer mapping;
        // keep their text visible and decline to seek into the WAV.
        guard let metadata = event.metadata else { return false }
        if metadata[ScarecrowEventMetadataKey.wavFrameTimelineVersion] == "1" { return true }
        let sourceID = metadata[ScarecrowEventMetadataKey.annotationSourceID]
        if sourceID == "file-catch-up", event.id.hasPrefix("catchup-") { return true }
        guard sourceID == "legacy-file-catch-up",
              event.id.hasPrefix("legacy-catchup-"),
              let audioSHA256,
              derivedEventsFileName == "RecoveryRevisions/recovered-\(audioSHA256).jsonl" else {
            return false
        }
        return true
    }

    private static func hasFiniteOrderedMilliseconds(_ event: ScarecrowSessionEvent) -> Bool {
        guard let metadata = event.metadata,
              let startMs = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
              let endMs = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init) else {
            return false
        }
        return startMs >= 0 && endMs > startMs
    }

    private static func discontinuityFrames(
        in events: [ScarecrowSessionEvent],
        wavFrameCount: Int64
    ) -> [Int64] {
        events.compactMap { event in
            guard event.kind == .lifecycle,
                  event.lifecycleEvent == "capture_transition",
                  let metadata = event.metadata,
                  metadata["sample_rate"] == "16000",
                  let sampleFrame = metadata["sample_frame"].flatMap(Int64.init),
                  sampleFrame > 0,
                  sampleFrame < wavFrameCount else { return nil }
            return sampleFrame
        }.sorted()
    }

    private static func coverageGaps(
        in events: [ScarecrowSessionEvent],
        wavFrameCount: Int64
    ) -> [Range<Int64>] {
        events.compactMap { event in
            guard event.kind == .lifecycle,
                  event.lifecycleEvent == "transcript_coverage_gap",
                  let metadata = event.metadata,
                  let startMs = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
                  let endMs = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
                  startMs >= 0,
                  endMs > startMs,
                  startMs <= wavFrameCount / samplesPerMillisecond else { return nil }
            let start = frames(fromMilliseconds: startMs)
            let end = min(wavFrameCount, frames(fromMilliseconds: endMs))
            guard start < end else { return nil }
            return start..<end
        }
    }

    private static func intersects(_ left: Range<Int64>, _ right: Range<Int64>) -> Bool {
        left.lowerBound < right.upperBound && right.lowerBound < left.upperBound
    }
}
