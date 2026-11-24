import Foundation
import ScarecrowShared

/// Persistent record of an interruption or route transition during active capture.
public struct ScarecrowCaptureTransitionRecord: Codable, Equatable, Sendable {
    public enum Phase: String, Codable, Sendable {
        case began
        case ended
        case routeChanged = "route_changed"
    }

    public enum Kind: String, Codable, Sendable {
        case interruption
        case routeChange = "route_change"
    }

    public let id: String
    public let kind: Kind
    public let sampleFrame: Int64
    public let sampleRate: Double
    public let elapsedGapSeconds: Double
    public let timestamp: Date
    public let details: String?
    public let phase: Phase

    public init(
        id: String = UUID().uuidString.lowercased(),
        kind: Kind,
        sampleFrame: Int64,
        sampleRate: Double = 16_000,
        elapsedGapSeconds: Double,
        timestamp: Date = Date(),
        details: String? = nil,
        phase: Phase = .ended
    ) {
        self.id = id
        self.kind = kind
        self.sampleFrame = sampleFrame
        self.sampleRate = sampleRate
        self.elapsedGapSeconds = elapsedGapSeconds
        self.timestamp = timestamp
        self.details = details
        self.phase = phase
    }

    public func asSessionEvent() -> ScarecrowSessionEvent {
        var meta: [String: String] = [
            "sample_frame": String(sampleFrame),
            "sample_rate": String(Int(sampleRate)),
            "elapsed_gap": String(format: "%.3f", elapsedGapSeconds),
            "transition_kind": kind.rawValue,
            "phase": phase.rawValue
        ]
        if let details {
            meta["details"] = details
        }
        return .lifecycle(
            event: "capture_transition",
            metadata: meta,
            timestamp: timestamp,
            id: id
        )
    }
}

struct ScarecrowCaptureTransitionSummary: Identifiable, Equatable {
    let id: String
    let kind: ScarecrowCaptureTransitionRecord.Kind
    let sampleFrame: Int64
    let startedAt: Date
    let elapsedGapSeconds: TimeInterval
    let routeDetails: String?

    var title: String {
        kind == .routeChange ? "Audio route changed" : "Microphone interruption"
    }

    var detail: String {
        let time = startedAt.formatted(date: .omitted, time: .shortened)
        let duration = String(format: "%.1f seconds", elapsedGapSeconds)
        let position = "Started at \(time) · WAV frame \(sampleFrame.formatted()) · elapsed \(duration)"
        guard kind == .routeChange, let routeDetails, !routeDetails.isEmpty else {
            return "Gap \(position)."
        }
        return "\(routeDetails) · \(position)."
    }

    static func completed(from records: [ScarecrowCaptureTransitionRecord]) -> [Self] {
        let ordered = records.sorted {
            if $0.timestamp != $1.timestamp { return $0.timestamp < $1.timestamp }
            return $0.id < $1.id
        }
        var starts: [ScarecrowCaptureTransitionRecord] = []
        var summaries: [Self] = []
        for record in ordered {
            switch record.phase {
            case .began, .routeChanged:
                starts.append(record)
            case .ended:
                let matchingStart: ScarecrowCaptureTransitionRecord?
                if record.elapsedGapSeconds > 0 {
                    matchingStart = starts.firstIndex {
                        $0.kind == record.kind
                            && $0.sampleFrame == record.sampleFrame
                            && $0.timestamp <= record.timestamp
                    }.map { starts.remove(at: $0) }
                } else {
                    matchingStart = nil
                }
                let startedAt = matchingStart?.timestamp
                    ?? record.timestamp.addingTimeInterval(-record.elapsedGapSeconds)
                summaries.append(Self(
                    id: record.id,
                    kind: record.kind,
                    sampleFrame: record.sampleFrame,
                    startedAt: startedAt,
                    elapsedGapSeconds: max(0, record.elapsedGapSeconds),
                    routeDetails: record.kind == .routeChange
                        ? record.details ?? matchingStart?.details
                        : nil))
            }
        }
        return summaries.sorted {
            if $0.startedAt != $1.startedAt { return $0.startedAt < $1.startedAt }
            return $0.id < $1.id
        }
    }
}

/// Atomically stores capture transitions before the app reports them to the UI.
final class ScarecrowCaptureTransitionJournal: @unchecked Sendable {
    private let lock = NSLock()
    private let url: URL
    private let durability = ScarecrowRecordingDurability()
    private let encoder = JSONEncoder()
    private let decoder = JSONDecoder()

    init(url: URL) {
        self.url = url
    }

    func append(_ record: ScarecrowCaptureTransitionRecord) throws {
        try lock.withLock {
            var records = try loadUnlocked()
            guard !records.contains(where: { $0.id == record.id }) else { return }
            records.append(record)
            try durability.write(try encoder.encode(records), to: url)
        }
    }

    func load() throws -> [ScarecrowCaptureTransitionRecord] {
        try lock.withLock { try loadUnlocked() }
    }

    func clear() throws {
        try lock.withLock { try durability.remove(url) }
    }

    private func loadUnlocked() throws -> [ScarecrowCaptureTransitionRecord] {
        guard FileManager.default.fileExists(atPath: url.path) else { return [] }
        return try decoder.decode([ScarecrowCaptureTransitionRecord].self, from: Data(contentsOf: url))
    }
}

/// Tracks advancing audio frames, interruptions, route changes, and gap representation across scene changes.
public final class ScarecrowCaptureContinuityTracker: @unchecked Sendable {
    private let lock = NSLock()
    private var baselineSamples: Int64 = 0
    private var writtenSamples: Int64 = 0
    private var lastAudioProgressAt: Date?
    private var interruptionStartedAt: Date?
    private var interruptionStartFrame: Int64?
    private var routeStartedAt: Date?
    private var routeStartFrame: Int64?
    private var analysisInputWasDropped = false
    private var transitions: [ScarecrowCaptureTransitionRecord] = []

    public init(baselineSamples: Int64 = 0) {
        self.baselineSamples = baselineSamples
        self.writtenSamples = 0
    }

    public func reset(baselineSamples: Int64 = 0) {
        lock.withLock {
            self.baselineSamples = baselineSamples
            self.writtenSamples = 0
            self.lastAudioProgressAt = nil
            self.interruptionStartedAt = nil
            self.interruptionStartFrame = nil
            self.routeStartedAt = nil
            self.routeStartFrame = nil
            self.analysisInputWasDropped = false
            self.transitions.removeAll()
        }
    }

    public func recordAdvancingSamples(_ count: Int, at date: Date = Date()) {
        guard count > 0 else { return }
        lock.withLock {
            writtenSamples += Int64(count)
            lastAudioProgressAt = date
        }
    }

    public var currentSampleFrame: Int64 {
        lock.withLock {
            baselineSamples + writtenSamples
        }
    }

    public var totalRecordedSamples: Int64 {
        lock.withLock {
            baselineSamples + writtenSamples
        }
    }

    /// The time the worker last appended WAV samples, or nil before the first write.
    public var lastWriterProgressAt: Date? {
        lock.withLock { lastAudioProgressAt }
    }

    public func markAnalysisInputDropped() {
        lock.withLock { analysisInputWasDropped = true }
    }

    public var analysisInputIsReliable: Bool {
        lock.withLock { !analysisInputWasDropped }
    }

    public func markInterruptionBegan(
        at date: Date = Date(),
        details: String? = nil
    ) -> ScarecrowCaptureTransitionRecord {
        lock.withLock {
            interruptionStartedAt = date
            interruptionStartFrame = baselineSamples + writtenSamples
            let record = ScarecrowCaptureTransitionRecord(
                kind: .interruption,
                sampleFrame: baselineSamples + writtenSamples,
                elapsedGapSeconds: 0,
                timestamp: date,
                details: details,
                phase: .began
            )
            transitions.append(record)
            return record
        }
    }

    @discardableResult
    public func markInterruptionEnded(at date: Date = Date(), details: String? = nil) -> ScarecrowCaptureTransitionRecord? {
        lock.withLock {
            guard let startedAt = interruptionStartedAt, let startFrame = interruptionStartFrame else { return nil }
            let gap = max(0, date.timeIntervalSince(startedAt))
            let record = ScarecrowCaptureTransitionRecord(
                kind: .interruption,
                sampleFrame: startFrame,
                sampleRate: 16_000,
                elapsedGapSeconds: gap,
                timestamp: date,
                details: details,
                phase: .ended
            )
            transitions.append(record)
            interruptionStartedAt = nil
            interruptionStartFrame = nil
            return record
        }
    }

    @discardableResult
    public func markRouteChangeBegan(details: String? = nil, at date: Date = Date()) -> ScarecrowCaptureTransitionRecord {
        lock.withLock {
            let frame = baselineSamples + writtenSamples
            routeStartedAt = date
            routeStartFrame = frame
            let record = ScarecrowCaptureTransitionRecord(
                kind: .routeChange,
                sampleFrame: frame,
                sampleRate: 16_000,
                elapsedGapSeconds: 0,
                timestamp: date,
                details: details,
                phase: .routeChanged
            )
            transitions.append(record)
            return record
        }
    }

    /// Records an input-route change observed while capture is already paused.
    /// It does not begin a second gap or replace a transition already in flight.
    public func recordPausedRouteChange(
        details: String? = nil,
        at date: Date = Date()
    ) -> ScarecrowCaptureTransitionRecord {
        lock.withLock {
            let record = ScarecrowCaptureTransitionRecord(
                kind: .routeChange,
                sampleFrame: baselineSamples + writtenSamples,
                elapsedGapSeconds: 0,
                timestamp: date,
                details: details,
                phase: .ended
            )
            transitions.append(record)
            return record
        }
    }

    @discardableResult
    public func recordRouteChange(gap: Double, details: String? = nil, at date: Date = Date()) -> ScarecrowCaptureTransitionRecord {
        let began = markRouteChangeBegan(details: details, at: date.addingTimeInterval(-gap))
        return markRouteChangeEnded(at: date, details: details) ?? began
    }

    @discardableResult
    public func markRouteChangeEnded(at date: Date = Date(), details: String? = nil) -> ScarecrowCaptureTransitionRecord? {
        lock.withLock {
            guard let startedAt = routeStartedAt, let startFrame = routeStartFrame else { return nil }
            let record = ScarecrowCaptureTransitionRecord(
                kind: .routeChange,
                sampleFrame: startFrame,
                sampleRate: 16_000,
                elapsedGapSeconds: max(0, date.timeIntervalSince(startedAt)),
                timestamp: date,
                details: details,
                phase: .ended
            )
            transitions.append(record)
            routeStartedAt = nil
            routeStartFrame = nil
            return record
        }
    }

    public var hasUnresolvedInterruption: Bool {
        lock.withLock { interruptionStartedAt != nil }
    }

    public var hasUnresolvedRouteChange: Bool {
        lock.withLock { routeStartedAt != nil }
    }

    public var recordedTransitions: [ScarecrowCaptureTransitionRecord] {
        lock.withLock { transitions }
    }
}
