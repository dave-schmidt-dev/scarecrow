import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public enum ScarecrowTranscriptLane: Equatable {
    case microphone
    case system
    case event

    init(source: String?) {
        switch source?.lowercased() {
        case "mic", "microphone": self = .microphone
        case "sys", "system": self = .system
        default: self = .event
        }
    }

    var label: String {
        switch self {
        case .microphone: "MIC"
        case .system: "SYSTEM"
        case .event: "EVENT"
        }
    }
}

public struct ScarecrowTranscriptLine: Equatable {
    public let lane: ScarecrowTranscriptLane
    public let text: String
    /// Recording position, in seconds, when this line arrived. Drives the shared
    /// time column: the two speech lanes drain on different schedules, so
    /// arrival order alone cannot align them against a clock.
    public let elapsed: Double

    public var displayText: String { "[\(lane.label)] \(text)" }

    public init(lane: ScarecrowTranscriptLane, text: String, elapsed: Double = 0) {
        self.lane = lane
        self.text = text
        self.elapsed = elapsed
    }
}

/// One row of the transcript table: every line that landed in the same slice of
/// the recording, split into the three content columns.
///
/// Rows are keyed by slice index rather than by arrival order. The microphone
/// and system-audio lanes drain on different schedules, so a system line for an
/// earlier slice routinely arrives after a later microphone line; merging by
/// index keeps each line in the row it belongs to. This mirrors the TUI's
/// two-column view, which buckets for the same reason.
public struct ScarecrowTranscriptBucket: Equatable, Identifiable {
    /// Width of one row, in seconds of recording time.
    public static let span: Double = 5
    /// Rows retained. Matches the TUI's cap; `Grid` is not lazy, so an
    /// unbounded row count would make a long session's view grow without limit.
    public static let retainedRows = 125

    public let index: Int
    public var microphone: [String]
    public var events: [String]
    public var system: [String]

    public var id: Int { index }
    public var startElapsed: Double { Double(index) * Self.span }

    public init(
        index: Int,
        microphone: [String] = [],
        events: [String] = [],
        system: [String] = []
    ) {
        self.index = index
        self.microphone = microphone
        self.events = events
        self.system = system
    }

    /// Files one line into this row's lane.
    public mutating func append(_ line: ScarecrowTranscriptLine) {
        switch line.lane {
        case .microphone: microphone.append(line.text)
        case .event: events.append(line.text)
        case .system: system.append(line.text)
        }
    }

    /// Groups transcript lines into fixed time slices, keeping the newest rows.
    public static func rows(
        from lines: [ScarecrowTranscriptLine],
        retaining limit: Int = ScarecrowTranscriptBucket.retainedRows
    ) -> [ScarecrowTranscriptBucket] {
        var byIndex: [Int: ScarecrowTranscriptBucket] = [:]
        for line in lines {
            let index = max(0, Int((line.elapsed / span).rounded(.down)))
            var row = byIndex[index] ?? ScarecrowTranscriptBucket(index: index)
            row.append(line)
            byIndex[index] = row
        }
        let ordered = byIndex.keys.sorted().compactMap { byIndex[$0] }
        return ordered.count > limit ? Array(ordered.suffix(limit)) : ordered
    }

    /// Elapsed recording time as `MM:SS`, or `H:MM:SS` past an hour.
    public static func elapsedLabel(_ seconds: Double) -> String {
        let total = seconds.isFinite ? Int(max(0, min(seconds, 359_999))) : 0
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        let secs = total % 60
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, secs)
            : String(format: "%02d:%02d", minutes, secs)
    }

    private static let clockFormatter: DateFormatter = {
        let formatter = DateFormatter()
        // Fixed 24h format: this is a log timestamp, not a localized time.
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    /// Wall-clock time as `HH:MM`, 24-hour, in the recorder's local zone.
    public static func clockLabel(_ date: Date) -> String {
        clockFormatter.string(from: date)
    }
}

@MainActor
public final class ScarecrowMacCaptureTelemetry: ObservableObject {
    @Published public private(set) var micLevel: Double = 0.0
    @Published public private(set) var systemLevel: Double = 0.0
    @Published public private(set) var elapsed: Double = 0.0
    @Published public private(set) var wordCount: Int = 0

    public init(
        micLevel: Double = 0.0,
        systemLevel: Double = 0.0,
        elapsed: Double = 0.0,
        wordCount: Int = 0
    ) {
        self.micLevel = micLevel
        self.systemLevel = systemLevel
        self.elapsed = elapsed
        self.wordCount = wordCount
    }

    public func update(
        micLevel: Double? = nil,
        systemLevel: Double? = nil,
        elapsed: Double? = nil,
        wordCount: Int? = nil
    ) {
        if let micLevel, self.micLevel != micLevel {
            self.micLevel = micLevel
        }
        if let systemLevel, self.systemLevel != systemLevel {
            self.systemLevel = systemLevel
        }
        if let elapsed, elapsed >= self.elapsed, self.elapsed != elapsed {
            self.elapsed = elapsed
        }
        if let wordCount, self.wordCount != wordCount {
            self.wordCount = wordCount
        }
    }

    public func reset() {
        if micLevel != 0.0 { micLevel = 0.0 }
        if systemLevel != 0.0 { systemLevel = 0.0 }
        if elapsed != 0.0 { elapsed = 0.0 }
        if wordCount != 0 { wordCount = 0 }
    }
}
