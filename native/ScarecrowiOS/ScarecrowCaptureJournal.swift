import CryptoKit
import Foundation
import ScarecrowShared

/// An interval on the original 16 kHz mono WAV timeline.
struct ScarecrowCaptureSampleRange: Codable, Equatable, Sendable {
    let startFrame: Int64
    let endFrame: Int64

    init(startFrame: Int64, endFrame: Int64) {
        self.startFrame = startFrame
        self.endFrame = endFrame
    }

    var secondsRange: ScarecrowSpeechAudioRange {
        .init(startSeconds: Double(startFrame) / 16_000, endSeconds: Double(endFrame) / 16_000)
    }
}

struct ScarecrowManualCommitAnchor: Codable, Equatable, Sendable {
    let action: String
    let value: String
    let audioFrame: Int64
    let commitSequence: Int64
    let timestamp: Date
}

struct ScarecrowSpokenCommandEffect: Codable, Equatable, Sendable {
    let replayID: String
    let name: String
    let value: String
    let startFrame: Int64
    let endFrame: Int64
    let commitSequence: Int64
    let timestamp: Date
    let isCatchUp: Bool?
}

/// Capture facts needed to recover without changing or replacing the source WAV.
struct ScarecrowCaptureJournalState: Codable, Equatable, Sendable {
    let sessionID: String
    let createdAt: Date
    var acceptedEvents: [ScarecrowSessionEvent] = []
    var manualAnchors: [ScarecrowManualCommitAnchor] = []
    var executedCommands: [ScarecrowSpokenCommandEffect] = []
    var executedCommandReplayIDs: Set<String> = []
    var acceptedTitle: String?
    var acceptedDetails: String?
    var acceptedAnnotationValues: [String: String] = [:]
    var legacyBaseTitle: String?
    var legacyBaseDetails: String?
    var legacyBaseAnnotationValues: [String: String]?
    var nextCommitSequence: Int64 = 0
    var capturedSampleFrameCount: Int64?
    var uncoveredSampleRanges: [ScarecrowCaptureSampleRange] = []
    var isAudioClosed = false
    var isLegacyProvenance = false
    var replayTranscriptURL: URL?
    var replayTranscriptSessionID: String?
    var replayTranscriptDigest: String?
    var replayTranscriptCount: Int?

    var events: [ScarecrowSessionEvent] { acceptedEvents }
}

/// Atomically journals accepted capture events and replay identity beside their WAV.
@MainActor
final class ScarecrowCaptureJournal {
    let audioURL: URL
    let sessionID: String
    let journalURL: URL
    let durability: ScarecrowRecordingDurability
    internal(set) var state: ScarecrowCaptureJournalState

    init(audioURL: URL, sessionID: String, createdAt: Date, durability: ScarecrowRecordingDurability = .init()) {
        self.audioURL = audioURL
        self.sessionID = sessionID
        self.journalURL = Self.journalURL(for: audioURL)
        self.durability = durability
        self.state = .init(sessionID: sessionID, createdAt: createdAt)
    }

    static func journalURL(for audioURL: URL) -> URL {
        audioURL.deletingPathExtension().appendingPathExtension("journal")
    }

    static func load(from audioURL: URL) throws -> ScarecrowCaptureJournalState? {
        let url = journalURL(for: audioURL)
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        return try JSONDecoder().decode(ScarecrowCaptureJournalState.self, from: Data(contentsOf: url))
    }

    func restore() throws {
        if let loaded = try Self.load(from: audioURL) {
            guard loaded.sessionID == sessionID else {
                throw ScarecrowRecordingLibraryError.storage("capture journal session does not match the WAV")
            }
            if loaded.replayTranscriptURL != nil,
               loaded.replayTranscriptSessionID != sessionID {
                throw ScarecrowRecordingLibraryError.storage("catch-up generation belongs to a different recording")
            }
            state = loaded
        }
        try removeUnreferencedReplayStages()
    }

    /// Imports pre-journal local events without executing their spoken commands.
    func seedExistingEvents(_ events: [ScarecrowSessionEvent], title: String?, details: String?) throws {
        var next = state
        let importableEvents = events.filter { event in
            next.isLegacyProvenance ||
                !(event.kind == .lifecycle && ["recording_started", "recording_stopped"].contains(event.lifecycleEvent ?? ""))
        }
        var knownIDs = Set(next.acceptedEvents.map(\.id))
        for event in importableEvents where knownIDs.insert(event.id).inserted {
            next.acceptedEvents.append(event)
        }
        if next.isLegacyProvenance, next.legacyBaseAnnotationValues == nil {
            next.legacyBaseTitle = title
            next.legacyBaseDetails = details
            next.legacyBaseAnnotationValues = details.map { [ScarecrowAnnotationAction.note.rawValue: $0] } ?? [:]
        }
        if next.acceptedTitle == nil { next.acceptedTitle = title }
        if next.acceptedDetails == nil { next.acceptedDetails = details }
        if next.acceptedAnnotationValues[ScarecrowAnnotationAction.note.rawValue] == nil, let details {
            next.acceptedAnnotationValues[ScarecrowAnnotationAction.note.rawValue] = details
        }
        next.nextCommitSequence = max(next.nextCommitSequence, next.acceptedEvents.map(commitSequence(of:)).max() ?? 0)
        try commit(next)
    }

    func persist() throws { try commit(state) }

    func markLegacyProvenance() throws {
        guard !state.isLegacyProvenance else { return }
        var next = state
        next.isLegacyProvenance = true
        try commit(next)
    }

    func commit(_ candidate: ScarecrowCaptureJournalState) throws {
        guard candidate.sessionID == sessionID, candidate.createdAt == state.createdAt else {
            throw ScarecrowRecordingLibraryError.storage("capture journal identity changed")
        }
        let data = try JSONEncoder().encode(candidate)
        try durability.write(data, to: journalURL)
        state = candidate
    }

    func recordEvent(_ event: ScarecrowSessionEvent) throws {
        guard !state.events.contains(where: { $0.id == event.id }) else { return }
        var next = state
        next.nextCommitSequence += 1
        next.acceptedEvents.append(event)
        try commit(next)
    }

    func recordTranscriptSegment(
        text: String,
        rangeStartMs: Int64,
        rangeEndMs: Int64,
        captureOffsetMs: Int64,
        timestamp: Date
    ) throws {
        guard rangeStartMs >= 0, rangeEndMs >= rangeStartMs else { return }
        let duplicate = state.acceptedEvents.contains {
            $0.kind == .transcriptSegment &&
                $0.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds] == String(rangeStartMs) &&
                $0.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds] == String(rangeEndMs) &&
                $0.text == text
        }
        guard !duplicate else { return }
        var next = state
        next.nextCommitSequence += 1
        next.acceptedEvents.append(.transcriptSegment(
            text: text, rangeStartMilliseconds: rangeStartMs, rangeEndMilliseconds: rangeEndMs,
            captureOffsetMilliseconds: captureOffsetMs, commitSequence: next.nextCommitSequence,
            wavFrameTimelineVersion: 1,
            timestamp: timestamp))
        try commit(next)
    }

    /// Persists a manual edit before the view model confirms it.
    func recordManualChange(action: ScarecrowAnnotationAction, value: String, audioFrame: Int64, timestamp: Date) throws {
        let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard state.acceptedAnnotationValues[action.rawValue] != normalized else { return }
        var next = state
        next.nextCommitSequence += 1
        next.acceptedAnnotationValues[action.rawValue] = normalized
        next.manualAnchors.append(.init(action: action.rawValue, value: normalized, audioFrame: audioFrame,
                                        commitSequence: next.nextCommitSequence, timestamp: timestamp))
        if !normalized.isEmpty {
            appendManualEvents(action: action, value: normalized, timestamp: timestamp,
                               commitSequence: next.nextCommitSequence, to: &next.acceptedEvents)
        }
        try commit(next)
    }

    func recordTitleChange(_ title: String, audioFrame: Int64, timestamp: Date) throws {
        let normalized = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !normalized.isEmpty, state.acceptedTitle != normalized else { return }
        var next = state
        next.nextCommitSequence += 1
        next.acceptedTitle = normalized
        next.manualAnchors.append(.init(action: "title", value: normalized, audioFrame: audioFrame,
                                        commitSequence: next.nextCommitSequence, timestamp: timestamp))
        next.acceptedEvents.append(.init(
            kind: .context, timestamp: timestamp, text: normalized,
            metadata: ["key": "recording_name", ScarecrowEventMetadataKey.commitSequence: String(next.nextCommitSequence)]))
        try commit(next)
    }

    /// Applies each command once and keeps a later manual edit authoritative.
    @discardableResult
    func recordSpokenCommand(
        command: ScarecrowSpokenAnnotationCommand,
        replayID: String,
        startFrame: Int64,
        endFrame: Int64,
        timestamp: Date,
        isLegacy: Bool = false
    ) throws -> Bool {
        guard !isLegacy else { return false }
        var next = state
        let applied = applySpokenCommand(command, replayID: replayID, startFrame: startFrame,
                                         endFrame: endFrame, timestamp: timestamp, to: &next)
        guard next != state else { return false }
        try commit(next)
        return applied
    }

    func recordAudioClosed(frameCount: Int64, uncovered: [ScarecrowSpeechAudioRange]) throws {
        var next = state
        next.isAudioClosed = true
        next.capturedSampleFrameCount = max(0, frameCount)
        next.uncoveredSampleRanges = uncovered.compactMap { range in
            let start = Int64((range.startSeconds * 16_000).rounded())
            let end = Int64((range.endSeconds * 16_000).rounded())
            guard start >= 0, end >= start else { return nil }
            return .init(startFrame: start, endFrame: end)
        }
        try commit(next)
    }

    func cleanup() throws {
        if let transcriptURL = state.replayTranscriptURL,
           FileManager.default.fileExists(atPath: transcriptURL.path) {
            guard transcriptURL.standardizedFileURL.deletingLastPathComponent() == audioURL.deletingLastPathComponent().standardizedFileURL,
                  transcriptURL.lastPathComponent.hasPrefix(".\(audioURL.lastPathComponent).catch-up."),
                  transcriptURL.pathExtension == "jsonl" else {
                throw ScarecrowRecordingLibraryError.storage("invalid catch-up cleanup path")
            }
            try durability.remove(transcriptURL)
        }
        try durability.remove(journalURL)
    }

    /// Removes only this WAV's unreferenced streamed replay generations.
    func removeUnreferencedReplayStages() throws {
        let directory = audioURL.deletingLastPathComponent().standardizedFileURL
        guard FileManager.default.fileExists(atPath: directory.path) else { return }
        let prefix = ".\(audioURL.lastPathComponent).catch-up."
        let referenced = state.replayTranscriptURL?.standardizedFileURL
        for url in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            where url.lastPathComponent.hasPrefix(prefix) && url.pathExtension == "jsonl" {
            guard url.standardizedFileURL != referenced else { continue }
            try durability.remove(url)
        }
    }

    /// Deletes a failed analysis stage only when no durable journal points to it.
    func discardIfUnreferenced(_ generation: ScarecrowTranscriptReplayGeneration) throws {
        guard generation.audioURL.standardizedFileURL == audioURL.standardizedFileURL,
              state.replayTranscriptURL?.standardizedFileURL != generation.transcriptURL.standardizedFileURL else { return }
        try generation.discard()
    }

    private func appendManualEvents(action: ScarecrowAnnotationAction, value: String, timestamp: Date,
                                    commitSequence: Int64? = nil, sourceID: String? = nil,
                                    to events: inout [ScarecrowSessionEvent]) {
        func metadata(_ index: Int) -> [String: String]? {
            var values: [String: String] = [:]
            if let sourceID { values[ScarecrowEventMetadataKey.annotationSourceID] = sourceID }
            if let commitSequence { values[ScarecrowEventMetadataKey.commitSequence] = String(commitSequence) }
            return values.isEmpty ? nil : values
        }
        func eventID(_ index: Int) -> String {
            sourceID.map { "\($0)-\(index)" } ?? UUID().uuidString.lowercased()
        }
        switch action {
        case .speaker:
            for (index, name) in value.components(separatedBy: .newlines).filter({ !$0.isEmpty }).enumerated() {
                events.append(.init(id: eventID(index), kind: .speakerHint, timestamp: timestamp,
                                    speakerLabel: "SPEAKER_\(String(format: "%02d", index))",
                                    speakerName: name, metadata: metadata(index)))
            }
        case .context:
            events.append(.init(id: eventID(0), kind: .context, timestamp: timestamp,
                                text: value, metadata: metadata(0)))
        case .task:
            for (index, task) in value.components(separatedBy: .newlines).filter({ !$0.isEmpty }).enumerated() {
                events.append(.init(id: eventID(index), kind: .task, timestamp: timestamp,
                                    text: task, metadata: metadata(index)))
            }
        case .note:
            events.append(.init(id: eventID(0), kind: .note, timestamp: timestamp,
                                text: value, metadata: metadata(0)))
        }
    }

    private func manualAction(for name: ScarecrowSpokenAnnotationName) -> String {
        switch name {
        case .speakers: ScarecrowAnnotationAction.speaker.rawValue
        case .context: ScarecrowAnnotationAction.context.rawValue
        case .task: ScarecrowAnnotationAction.task.rawValue
        case .note: ScarecrowAnnotationAction.note.rawValue
        case .title: "title"
        }
    }

    func apply(_ command: ScarecrowSpokenAnnotationCommand, timestamp: Date,
               sourceID: String? = nil, sequence: Int64? = nil,
               appendEvents: Bool = true, updateValues: Bool = true,
               to state: inout ScarecrowCaptureJournalState) {
        let action = manualAction(for: command.name)
        let existing = state.acceptedAnnotationValues[action] ?? ""
        switch command.name {
        case .speakers, .task:
            if updateValues {
                let updated = existing.isEmpty ? command.value : existing + "\n" + command.value
                state.acceptedAnnotationValues[action] = updated
            }
            if appendEvents {
                appendManualEvents(action: command.name == .speakers ? .speaker : .task, value: command.value,
                                   timestamp: timestamp, commitSequence: sequence, sourceID: sourceID,
                                   to: &state.acceptedEvents)
            }
        case .context:
            if updateValues { state.acceptedAnnotationValues[action] = command.value }
            if appendEvents {
                appendManualEvents(action: .context, value: command.value, timestamp: timestamp,
                                   commitSequence: sequence, sourceID: sourceID, to: &state.acceptedEvents)
            }
        case .note:
            if updateValues {
                state.acceptedAnnotationValues[action] = command.value
                state.acceptedDetails = command.value
            }
            if appendEvents {
                appendManualEvents(action: .note, value: command.value, timestamp: timestamp,
                                   commitSequence: sequence, sourceID: sourceID, to: &state.acceptedEvents)
            }
        case .title:
            if updateValues { state.acceptedTitle = command.value }
            if appendEvents {
                let id = sourceID.map { "\($0)-0" } ?? UUID().uuidString.lowercased()
                var metadata = ["key": "recording_name"]
                if let sourceID { metadata[ScarecrowEventMetadataKey.annotationSourceID] = sourceID }
                if let sequence { metadata[ScarecrowEventMetadataKey.commitSequence] = String(sequence) }
                state.acceptedEvents.append(.init(id: id, kind: .context, timestamp: timestamp,
                                                  text: command.value, metadata: metadata))
            }
        }
    }

    func applySpokenCommand(
        _ command: ScarecrowSpokenAnnotationCommand,
        replayID: String,
        startFrame: Int64,
        endFrame: Int64,
        timestamp: Date,
        isCatchUp: Bool = false,
        to state: inout ScarecrowCaptureJournalState
    ) -> Bool {
        guard !state.executedCommandReplayIDs.contains(replayID) else { return false }
        let proposedRange = startFrame..<max(startFrame + 1, endFrame)
        let duplicate = state.executedCommands.contains { effect in
            effect.name == command.name.rawValue && normalizedCommand(effect.value) == normalizedCommand(command.value)
                && rangesDescribeSameUtterance(
                    proposedRange,
                    effect.startFrame..<max(effect.startFrame + 1, effect.endFrame))
        }
        state.executedCommandReplayIDs.insert(replayID)
        guard !duplicate else { return false }
        let action = manualAction(for: command.name)
        guard !state.manualAnchors.contains(where: { $0.action == action && $0.audioFrame >= startFrame }) else { return false }
        state.nextCommitSequence += 1
        state.executedCommands.append(.init(replayID: replayID, name: command.name.rawValue, value: command.value,
                                            startFrame: startFrame, endFrame: endFrame,
                                            commitSequence: state.nextCommitSequence, timestamp: timestamp,
                                            isCatchUp: isCatchUp))
        let sourceID = isCatchUp ? "catchup-command-\(Self.stableDigest(replayID))"
            : "live-command-\(Self.stableDigest(replayID))"
        apply(command, timestamp: timestamp, sourceID: sourceID,
              sequence: state.nextCommitSequence, to: &state)
        return true
    }

    private func rangesDescribeSameUtterance(_ left: Range<Int64>, _ right: Range<Int64>) -> Bool {
        let overlap = max(0, min(left.upperBound, right.upperBound) - max(left.lowerBound, right.lowerBound))
        let shortest = max(1, min(left.upperBound - left.lowerBound, right.upperBound - right.lowerBound))
        return Double(overlap) / Double(shortest) >= 0.5
    }

    private func overlaps(_ left: Range<Int64>, _ right: Range<Int64>) -> Bool {
        max(left.lowerBound, right.lowerBound) < min(left.upperBound, right.upperBound)
    }

    func normalizedCommand(_ value: String) -> String {
        value.split(whereSeparator: \.isWhitespace).joined(separator: " ").lowercased()
    }

    private func commitSequence(of event: ScarecrowSessionEvent) -> Int64 {
        event.metadata?[ScarecrowEventMetadataKey.commitSequence].flatMap(Int64.init) ?? 0
    }

    static func stableDigest(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).prefix(12).map { String(format: "%02x", $0) }.joined()
    }
}
