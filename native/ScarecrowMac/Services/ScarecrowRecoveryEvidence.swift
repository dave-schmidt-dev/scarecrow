import Foundation

/// What the owner needs to decide about an interrupted recording, read-only.
public struct ScarecrowRecoveryEvidence: Equatable, Sendable {
    public struct Segment: Equatable, Sendable {
        public let url: URL
        public let info: ScarecrowRecoveryWAVInfo
        /// The writer's `.incomplete` sentinel sits beside it.
        public let unfinalized: Bool
    }

    public struct Source: Equatable, Identifiable, Sendable {
        /// `mic` or `sys`.
        public let channel: String
        public let segments: [Segment]
        public var id: String { channel }
        public var title: String { channel == "mic" ? "Mic" : "System" }
        public var duration: Double { segments.reduce(0) { $0 + $1.info.duration } }
    }

    public struct Transcript: Equatable, Sendable {
        /// Lines of recognised speech; placeholders, notes and warnings are not counted.
        public let speechLines: Int
        /// The last few speech lines, oldest first.
        public let lastLines: [String]
        /// The most recent warning the recorder logged, if any.
        public let lastWarning: String?
        public let isTruncated: Bool
    }

    public let sources: [Source]
    /// Audio files present that could not be read as WAV.
    public let unreadableAudioFiles: [String]
    public let transcript: Transcript?
    /// Nil unless the layout itself cannot be read (a mid-migration recording).
    public let unavailableReason: String?

    public init(sources: [Source], unreadableAudioFiles: [String], transcript: Transcript?,
                unavailableReason: String? = nil) {
        self.sources = sources
        self.unreadableAudioFiles = unreadableAudioFiles
        self.transcript = transcript
        self.unavailableReason = unavailableReason
    }

    public var hasPlayableAudio: Bool { !sources.isEmpty }

    static let lastLineCount = 3
    static let lineLimit = 200
    /// Reading stops here so a huge transcript cannot stall the window.
    static let transcriptByteLimit = 256 * 1024 * 1024

    /// Reads `session` without modifying it. Safe to call off the main actor.
    ///
    /// The scan covers the state directory as well as the recording root. A
    /// recording whose state directory is mid-migration is reported through
    /// `unavailableReason` rather than as an ordinary empty recording.
    public static func read(session: URL) -> ScarecrowRecoveryEvidence {
        let entries: (root: [String], state: [String])
        do {
            entries = try ScarecrowSessionLayout.entryNames(in: session)
        } catch ScarecrowSessionLayout.LayoutError.inTransition {
            return .init(sources: [], unreadableAudioFiles: [], transcript: nil,
                         unavailableReason: "This recording's state folder is being reorganized. Keep its files unchanged.")
        } catch {
            entries = (root: [], state: [])
        }
        let names = (entries.root + entries.state).sorted()
        let nameSet = Set(names)
        var sources: [Source] = []
        var unreadable: [String] = []
        for channel in ["mic", "sys"] {
            let base = channel == "mic" ? "audio" : "audio_sys"
            var numbered: [(Int, String)] = []
            for name in names {
                guard let number = segmentNumber(name, base: base) else { continue }
                numbered.append((number, name))
            }
            var segments: [Segment] = []
            for (_, name) in numbered.sorted(by: { $0.0 < $1.0 }) {
                let url = session.appendingPathComponent(name) // layout-ok: capture-audio name from the directory listing
                let unfinalized = nameSet.contains(name + ".incomplete")
                if let info = ScarecrowRecoveryWAV.inspect(url, unfinalized: unfinalized) {
                    segments.append(.init(url: url, info: info, unfinalized: unfinalized))
                } else {
                    unreadable.append(name)
                }
            }
            if !segments.isEmpty { sources.append(.init(channel: channel, segments: segments)) }
        }
        return .init(sources: sources, unreadableAudioFiles: unreadable,
                     transcript: readTranscript(session.appendingPathComponent("transcript.jsonl")))
    }

    /// `audio.wav` is segment 1; `audio_seg3.wav` is segment 3; anything else is not capture audio.
    static func segmentNumber(_ name: String, base: String) -> Int? {
        guard name.hasPrefix(base), name.hasSuffix(".wav") else { return nil }
        let middle = name.dropFirst(base.count).dropLast(".wav".count)
        if middle.isEmpty { return 1 }
        guard middle.hasPrefix("_seg"), let number = Int(middle.dropFirst(4)), number > 0,
              String(number) == middle.dropFirst(4) else { return nil }
        return number
    }

    static func readTranscript(_ url: URL) -> Transcript? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var speech = 0
        var last: [String] = []
        var warning: String?
        var truncated = false
        var carry = Data()
        var read = 0
        func consume(_ line: Data) {
            // Placeholders dominate big files and never carry text, so skip them unparsed.
            guard line.range(of: Data("\"text\"".utf8)) != nil,
                  let object = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
                  let type = object["type"] as? String,
                  let text = (object["text"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !text.isEmpty else { return }
            let shown = text.count > lineLimit ? String(text.prefix(lineLimit)) + "…" : text
            if type == "transcript" {
                speech += 1
                last.append(shown)
                if last.count > lastLineCount { last.removeFirst() }
            } else if type == "warning" {
                warning = shown
            }
        }
        while let chunk = try? handle.read(upToCount: 1 << 20), !chunk.isEmpty {
            read += chunk.count
            let buffer = carry + chunk
            var start = buffer.startIndex
            while let newline = buffer[start...].firstIndex(of: 0x0A) {
                consume(Data(buffer[start..<newline]))
                start = buffer.index(after: newline)
            }
            carry = Data(buffer[start...])
            if read >= transcriptByteLimit { truncated = true; carry.removeAll(); break }
        }
        if !carry.isEmpty { consume(carry) }
        return .init(speechLines: speech, lastLines: last, lastWarning: warning, isTruncated: truncated)
    }

    /// "0:34" or "1:02:05".
    public static func clock(_ seconds: Double) -> String {
        let total = max(0, Int(seconds.rounded()))
        let hours = total / 3600, minutes = total % 3600 / 60, secs = total % 60
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, secs)
            : String(format: "%d:%02d", minutes, secs)
    }
}
