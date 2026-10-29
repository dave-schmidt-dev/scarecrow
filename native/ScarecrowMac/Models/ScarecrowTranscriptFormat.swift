import CoreFoundation
import Foundation

/// Display-only punctuation with exact raw/entry/speaker/split bindings.
public struct ScarecrowTranscriptFormat: Equatable, Sendable {
    public struct Member: Equatable, Sendable, Codable {
        let entryID: String
        let parentID: String
        let source: String
        let speakerID: String
        let raw: String
    }
    public struct Window: Equatable, Sendable, Codable {
        let id: String
        let members: [Member]
        let texts: [String]
    }
    let sessionID: String
    let sequence: Int
    let snapshot: Bool
    let windows: [Window]
    let removed: [String]
    let warnings: [String]

    public static func decode(_ payload: [String: Any]) throws -> Self {
        func invalid() -> ScarecrowBridgeClientError { .invalidFrame }
        guard let session = payload["session_id"] as? String, !session.isEmpty,
              let sequence = payload["sequence"] as? NSNumber, CFGetTypeID(sequence) != CFBooleanGetTypeID(),
              sequence.doubleValue.isFinite, sequence.doubleValue >= 0, sequence.doubleValue.rounded(.down) == sequence.doubleValue,
              sequence.doubleValue < 9_007_199_254_740_992, let snapshotNumber = payload["snapshot"] as? NSNumber,
              CFGetTypeID(snapshotNumber) == CFBooleanGetTypeID(),
              let rawWindows = payload["windows"] as? [[String: Any]], rawWindows.count <= 128,
              let removed = payload["removed"] as? [String], removed.count <= 128,
              let encoded = try? JSONSerialization.data(withJSONObject: payload), encoded.count <= 144 * 1024 else { throw invalid() }
        var ids = Set<String>()
        var entryIDs = Set<String>()
        var windows: [Window] = []
        for raw in rawWindows {
            guard let id = raw["window_id"] as? String, id.count == 64, ids.insert(id).inserted,
                  let members = raw["members"] as? [[String: Any]], !members.isEmpty, members.count <= 16,
                  let texts = raw["texts"] as? [String], texts.count == members.count else { throw invalid() }
            var decoded: [Member] = []
            for (index, member) in members.enumerated() {
                guard let entry = member["entry_id"] as? String, !entry.isEmpty, entry.utf8.count <= 512,
                      entryIDs.insert(entry).inserted, let parent = member["parent_id"] as? String, parent.utf8.count <= 512,
                      let source = member["source"] as? String, source.utf8.count <= 128,
                      let speaker = member["speaker_id"] as? String, speaker.utf8.count <= 512,
                      let raw = member["raw"] as? String, raw.utf8.count <= 4096,
                      texts[index].utf8.count <= 12288, Self.validates(raw: raw, formatted: texts[index]) else { throw invalid() }
                decoded.append(Member(entryID: entry, parentID: parent, source: source, speakerID: speaker, raw: raw))
            }
            windows.append(Window(id: id, members: decoded, texts: texts))
        }
        guard removed.allSatisfy({ $0.count == 64 }) else { throw invalid() }
        return Self(sessionID: session, sequence: sequence.intValue, snapshot: snapshotNumber.boolValue, windows: windows,
                    removed: removed, warnings: (payload["warnings"] as? [String] ?? []).filter { $0 == "transcript_format_unavailable" })
    }

    /// Independent lexical validation mirrors numeric/apostrophe boundaries.
    public static func validates(raw: String, formatted: String) -> Bool {
        let before = raw.split(whereSeparator: \.isWhitespace), after = formatted.split(whereSeparator: \.isWhitespace)
        func asciiCase(_ value: String) -> String {
            String(String.UnicodeScalarView(value.unicodeScalars.map { scalar in
                (65...90).contains(scalar.value) ? UnicodeScalar(scalar.value + 32)! : scalar
            }))
        }
        func core(_ token: Substring) -> String {
            let edge = CharacterSet(charactersIn: ".,!?;:()[]\"")
            let numericEdge = CharacterSet(charactersIn: "!?;:()[]\"")
            let string = String(token)
            let scalars = Array(string.unicodeScalars)
            let leading = string.rangeOfCharacter(from: .decimalDigits) != nil ? numericEdge : edge
            var start = 0, end = scalars.count
            while start < end, leading.contains(scalars[start]) { start += 1 }
            while end > start, edge.contains(scalars[end - 1]) { end -= 1 }
            return asciiCase(String(String.UnicodeScalarView(scalars[start..<end])))
        }
        return !before.isEmpty && before.count == after.count && zip(before, after).allSatisfy { pair in core(pair.0).utf8.elementsEqual(core(pair.1).utf8) && !core(pair.0).isEmpty }
    }

    /// A window is all-or-nothing, including every adjacent original member.
    static func display(_ turns: [ScarecrowSpeakerTurn], cache: [String: Window]) -> [ScarecrowSpeakerTurn] {
        guard !cache.isEmpty else { return turns } // Nothing formatted: skip the position pass.
        let positions = firstPositions(of: Set(cache.values.compactMap(\.members.first?.entryID)), in: turns)
        var textByPosition: [Int: String] = [:]
        for window in cache.values {
            guard let first = window.members.first, let start = positions[first.entryID], start + window.members.count <= turns.count else { continue }
            let valid = window.members.enumerated().allSatisfy { index, member in
                let turn = turns[start + index]
                return turn.id == member.entryID && (turn.parentEntryID ?? turn.id) == member.parentID &&
                    (turn.source ?? "mic") == member.source && (turn.speakerID ?? "ls:\(turn.source ?? "mic")") == member.speakerID &&
                    turn.text == member.raw && validates(raw: turn.text, formatted: window.texts[index])
            }
            if valid { for index in window.members.indices { textByPosition[start + index] = window.texts[index] } }
        }
        // Only formatted rows (and any arriving with stale formatting) are rebuilt.
        var shown = turns
        func show(_ offset: Int) {
            let turn = turns[offset]
            shown[offset] = ScarecrowSpeakerTurn(id: turn.id, elapsed: turn.elapsed, source: turn.source, text: turn.text,
                speakerID: turn.speakerID, speakerName: turn.speakerName, isHumanLabel: turn.isHumanLabel,
                parentEntryID: turn.parentEntryID, formattedText: textByPosition[offset], colorIndex: turn.colorIndex)
        }
        for offset in turns.indices where turns[offset].formattedText != nil && textByPosition[offset] == nil { show(offset) }
        for offset in textByPosition.keys { show(offset) }
        return shown
    }

    /// The position of each wanted ID, scanning back from the newest turn only
    /// until every one is found (windows cover recent text). Turn IDs are
    /// unique: they are entry and split-part IDs.
    private static func firstPositions(of wanted: Set<String>, in turns: [ScarecrowSpeakerTurn]) -> [String: Int] {
        var positions: [String: Int] = [:]
        for offset in turns.indices.reversed() where wanted.contains(turns[offset].id) {
            positions[turns[offset].id] = offset
            if positions.count == wanted.count { break }
        }
        return positions
    }
}

extension ScarecrowLocalRecorderViewModel {
    public var transcriptFormatWarning: String? {
        transcriptFormatHasGap && (transcriptFormatRecoveryAttempts < 3 || transcriptFormatRecoveryTask != nil)
            ? "Punctuation is refreshing; original text remains available." :
            (transcriptFormatHasGap || !transcriptFormatWarnings.isEmpty ? "Punctuation is unavailable for some text; original text remains available." : nil)
    }

    public func applyTranscriptFormat(_ incoming: ScarecrowTranscriptFormat) {
        guard incoming.sessionID == annotationSessionID else { return }
        if transcriptFormatSession != incoming.sessionID { resetTranscriptFormat(); transcriptFormatSession = incoming.sessionID }
        guard incoming.sequence >= transcriptFormatSequence else { return }
        if !incoming.snapshot {
            if incoming.sequence == transcriptFormatSequence { return }
            guard !transcriptFormatHasGap, incoming.sequence == transcriptFormatSequence + 1 else {
                transcriptFormatHasGap = true
                scheduleTranscriptFormatRecovery(session: incoming.sessionID)
                return
            }
        }
        var cache = incoming.snapshot ? [:] : transcriptFormatCache
        for id in incoming.removed { cache.removeValue(forKey: id) }
        for window in incoming.windows { cache[window.id] = window }
        guard cache.count <= 128, let bytes = try? JSONEncoder().encode(Array(cache.values)), bytes.count <= 136 * 1024 else {
            transcriptFormatWarnings = ["transcript_format_unavailable"]
            transcriptFormatHasGap = true
            scheduleTranscriptFormatRecovery(session: incoming.sessionID)
            return
        }
        transcriptFormatCache = cache
        transcriptFormatSequence = incoming.sequence
        transcriptFormatWarnings = incoming.warnings
        if incoming.snapshot {
            transcriptFormatHasGap = false
            transcriptFormatRecoveryTask?.cancel()
            transcriptFormatRecoveryTask = nil
            transcriptFormatRecoveryAttempts = 0
        }
    }

    func resetTranscriptFormat(clearCache: Bool = true) {
        transcriptFormatRecoveryTask?.cancel()
        transcriptFormatRecoveryTask = nil
        transcriptFormatRecoveryAttempts = 0
        if clearCache {
            transcriptFormatCache = [:]
            transcriptFormatSession = nil
            transcriptFormatSequence = 0
            transcriptFormatHasGap = false
            transcriptFormatWarnings = []
        }
    }

    /// Three delayed recoveries per unresolved gap; no event/request storm.
    func scheduleTranscriptFormatRecovery(session: String) {
        guard transcriptFormatRecoveryTask == nil, transcriptFormatRecoveryAttempts < 3, connectionState == .connected else { return }
        transcriptFormatRecoveryAttempts += 1
        let attempt = transcriptFormatRecoveryAttempts
        transcriptFormatRecoveryTask = Task { [weak self] in
            do { try await Task.sleep(nanoseconds: UInt64(attempt) * 250_000_000) } catch { return }
            guard let self, self.annotationSessionID == session, self.transcriptFormatHasGap else { return }
            _ = try? await self.bridge.sendDocumentCommand(
                name: "live_summary_snapshot", payload: ["session_id": session], requestID: UUID().uuidString)
            guard !Task.isCancelled, self.annotationSessionID == session, self.transcriptFormatHasGap else { return }
            self.transcriptFormatRecoveryTask = nil
            if attempt == 3 { self.transcriptFormatWarnings = ["transcript_format_unavailable"] }
            self.scheduleTranscriptFormatRecovery(session: session)
        }
    }
}
