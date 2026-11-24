@preconcurrency import AVFoundation
import Foundation
import Speech

@MainActor
final class ScarecrowSystemAudioSession: ScarecrowAudioSession {
    private let session = AVAudioSession.sharedInstance()

    var sampleRate: Double { session.sampleRate }
    var inputNumberOfChannels: Int { session.inputNumberOfChannels }
    var ioBufferDuration: TimeInterval { session.ioBufferDuration }
    var currentInputPortTypes: [String] {
        session.currentRoute.inputs.map(\.portType.rawValue)
    }

    func activateForRecording() throws {
        try session.setCategory(.record, mode: .measurement, options: [])
        try? session.setPreferredIOBufferDuration(0.02)
        try session.setActive(true)
    }

    func deactivate() throws {
        try session.setActive(false, options: .notifyOthersOnDeactivation)
    }
}

@MainActor
final class ScarecrowSystemSpeechAnalyzer: ScarecrowSpeechAnalyzing {
    private let analyzer: SpeechAnalyzer

    init(modules: [any SpeechModule]) {
        analyzer = SpeechAnalyzer(modules: modules)
    }

    func prepareToAnalyze(in format: AVAudioFormat?) async throws {
        try await analyzer.prepareToAnalyze(in: format)
    }

    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {
        try await analyzer.start(inputSequence: inputSequence)
    }

    func finalizeAndFinishThroughEndOfInput() async throws {
        try await analyzer.finalizeAndFinishThroughEndOfInput()
    }
}

@MainActor
final class ScarecrowSpeechFinalizationRace {
    private var continuation: CheckedContinuation<ScarecrowSpeechCloseOutcome.SpeechAcknowledgement, Never>?
    private var finalizationTask: Task<Void, Never>?
    private var timeoutTask: Task<Void, Never>?

    func wait(
        for analyzer: any ScarecrowSpeechAnalyzing,
        resultTask: Task<Void, Never>?,
        timeoutNanoseconds: UInt64
    ) async -> ScarecrowSpeechCloseOutcome.SpeechAcknowledgement {
        await withCheckedContinuation { continuation in
            self.continuation = continuation
            finalizationTask = Task { @MainActor [weak self, analyzer, resultTask] in
                do {
                    try await analyzer.finalizeAndFinishThroughEndOfInput()
                    await resultTask?.value
                    self?.resolve(.finalized)
                } catch {
                    self?.resolve(.incomplete(reason: error.localizedDescription))
                }
            }
            timeoutTask = Task { @MainActor [weak self] in
                do {
                    try await Task.sleep(nanoseconds: timeoutNanoseconds)
                } catch {
                    return
                }
                self?.resolve(.incomplete(
                    reason: "Speech finalization did not finish before the close limit."))
            }
        }
    }

    private func resolve(_ acknowledgement: ScarecrowSpeechCloseOutcome.SpeechAcknowledgement) {
        guard let continuation else { return }
        self.continuation = nil
        timeoutTask?.cancel()
        timeoutTask = nil
        finalizationTask?.cancel()
        finalizationTask = nil
        continuation.resume(returning: acknowledgement)
    }
}

/// Rejects callbacks that were queued by an earlier microphone session.
///
/// Worker callbacks use the lock to validate and perform their small timeline
/// update as one operation, so a stale callback cannot advance a new capture.
final class ScarecrowSpeechGenerationGuard: @unchecked Sendable {
    private let lock = NSLock()
    private var current: UUID?

    func begin() -> UUID {
        lock.withLock {
            let generation = UUID()
            current = generation
            return generation
        }
    }

    func isCurrent(_ generation: UUID) -> Bool {
        lock.withLock { current == generation }
    }

    @discardableResult
    func performIfCurrent(_ generation: UUID, _ body: () -> Void) -> Bool {
        lock.withLock {
            guard current == generation else { return false }
            body()
            return true
        }
    }

    func valueIfCurrent<Value>(_ generation: UUID, _ body: () -> Value) -> Value? {
        lock.withLock {
            guard current == generation else { return nil }
            return body()
        }
    }

    func invalidate(_ generation: UUID) {
        lock.withLock {
            if current == generation { current = nil }
        }
    }
}

enum ScarecrowAudioRouteDetails {
    static func inputChange(from previousTypes: [String], to currentTypes: [String]) -> String {
        guard !previousTypes.isEmpty, !currentTypes.isEmpty else { return "Input route changed" }
        let previous = previousTypes.map(description(for:)).joined(separator: " + ")
        let current = currentTypes.map(description(for:)).joined(separator: " + ")
        guard previous != current else { return "Input route changed" }
        return "Input changed: \(previous) -> \(current)"
    }

    private static func description(for portType: String) -> String {
        switch portType {
        case "BuiltInMic": "Built-in microphone"
        case "BluetoothHFP": "Bluetooth microphone"
        case "HeadsetMic": "Headset microphone"
        case "USBAudio": "USB microphone"
        case "LineIn": "Line-in audio"
        case "CarAudio": "Car audio input"
        default: "Other audio input"
        }
    }
}
