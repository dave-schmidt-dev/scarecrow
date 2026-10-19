import Foundation
import ScarecrowShared
import SwiftUI

/// A mid-recording problem the person recording must see while capture runs.
///
/// Close-time outcomes (zero samples, incomplete speech) are not issues: they
/// already arrive in `ScarecrowSpeechCloseOutcome` and the save path reports them.
public enum ScarecrowSpeechCaptureIssue: Equatable, Sendable {
    /// The microphone or WAV stopped taking audio. Stop still saves what was captured.
    case captureFailed(message: String)
    /// Live transcription is unavailable; audio keeps recording.
    case transcriptionUnavailable(message: String)
    /// The input tap rejected buffers that held audio (running total).
    case audioDropped(count: Int)
}

/// What the recording card says about a mid-recording problem. Capture keeps
/// running (or holds what it has) so Stop can still save the audio.
public struct ScarecrowCaptureNotice: Equatable, Sendable {
    public let title: String
    public let detail: String
    /// A stopped microphone outranks a transcript or dropped-audio notice.
    let rank: Int

    public init(_ issue: ScarecrowSpeechCaptureIssue) {
        switch issue {
        case let .captureFailed(message):
            title = "Audio stopped recording"
            detail = "\(Self.sentence(message)) Tap Stop to save what was captured."
            rank = 2
        case let .transcriptionUnavailable(message):
            title = "Live transcript unavailable"
            detail = "\(Self.sentence(message)) Audio is still recording."
            rank = 1
        case let .audioDropped(count):
            title = "Some audio was dropped"
            detail = count == 1
                ? "1 audio buffer was lost. The recording may have a short gap."
                : "\(count) audio buffers were lost. The recording may have short gaps."
            rank = 0
        }
    }

    /// Engine and system messages may or may not end in punctuation.
    private static func sentence(_ message: String) -> String {
        let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let last = trimmed.last, !".!?".contains(last) else { return trimmed }
        return trimmed + "."
    }
}

/// Inline, non-blocking: the recording keeps going and Stop stays reachable.
struct ScarecrowCaptureNoticeRow: View {
    let notice: ScarecrowCaptureNotice

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Label(notice.title, systemImage: "exclamationmark.triangle")
                .font(ScarecrowDesign.Typography.body.weight(.semibold))
                .foregroundStyle(Color.scarecrowTextPrimary)
            Text(notice.detail)
                .font(ScarecrowDesign.Typography.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("scarecrow.captureNotice")
    }
}
