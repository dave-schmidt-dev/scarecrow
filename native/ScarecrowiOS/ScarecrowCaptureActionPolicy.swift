import Foundation

/// The event-driven lifecycle for the Capture screen's Start control.
///
/// SwiftUI owns visual rendering and the recorder owns audio capture. This
/// policy owns the interval between a Start tap and recorder handoff so stale
/// animation callbacks or watchdogs cannot start a later attempt.
public struct ScarecrowCaptureActionPolicy {
    public enum Event: Equatable {
        case startTapped(reduceMotion: Bool, watchdogDeadline: Date)
        case animationCompleted(attempt: Int)
        case recorderHandoff(attempt: Int, captureIsIdle: Bool)
        case watchdogExpired(attempt: Int, now: Date)
    }

    public enum Effect: Equatable {
        case collapseImmediately
        case beginCollapseAnimation(attempt: Int)
        case scheduleWatchdog(attempt: Int)
        case requestRecorderHandoff(attempt: Int)
        case startRecorder
    }

    private enum Phase: Equatable {
        case idle
        case pending(attempt: Int, watchdogDeadline: Date)
        case awaitingRecorderHandoff(attempt: Int)
    }

    private var phase: Phase = .idle
    private var nextAttempt = 0

    public init() {}

    public var isPending: Bool {
        if case .idle = phase { return false }
        return true
    }

    public var currentAttempt: Int? {
        switch phase {
        case .idle:
            nil
        case let .pending(attempt, _), let .awaitingRecorderHandoff(attempt):
            attempt
        }
    }

    /// Reduces one Start-control event into effects for the view to perform.
    public mutating func handle(_ event: Event) -> [Effect] {
        switch event {
        case let .startTapped(reduceMotion, watchdogDeadline):
            guard case .idle = phase else { return [] }
            nextAttempt &+= 1
            let attempt = nextAttempt
            phase = .pending(attempt: attempt, watchdogDeadline: watchdogDeadline)
            if reduceMotion {
                return [.collapseImmediately] + beginRecorderHandoff(for: attempt)
            }
            return [
                .beginCollapseAnimation(attempt: attempt),
                .scheduleWatchdog(attempt: attempt),
            ]

        case let .animationCompleted(attempt):
            return beginRecorderHandoff(for: attempt)

        case let .recorderHandoff(attempt, captureIsIdle):
            guard case let .awaitingRecorderHandoff(activeAttempt) = phase,
                  activeAttempt == attempt else { return [] }
            phase = .idle
            return captureIsIdle ? [.startRecorder] : []

        case let .watchdogExpired(attempt, now):
            guard case let .pending(activeAttempt, deadline) = phase,
                  activeAttempt == attempt else { return [] }
            guard now < deadline else {
                phase = .idle
                return []
            }
            return beginRecorderHandoff(for: attempt)
        }
    }

    private mutating func beginRecorderHandoff(for attempt: Int) -> [Effect] {
        guard case let .pending(activeAttempt, _) = phase,
              activeAttempt == attempt else { return [] }
        phase = .awaitingRecorderHandoff(attempt: attempt)
        return [.requestRecorderHandoff(attempt: attempt)]
    }
}
