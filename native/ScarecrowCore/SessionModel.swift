import Foundation
import Combine

/// The shell-level lifecycle. Capture and post-processing workers are added in
/// later milestones; this model only exposes their user-visible state.
/// `CaseIterable` so the view tests can assert *every* phase renders and has its
/// own label, and so a seventh phase fails those tests until someone gives it
/// one, rather than quietly rendering as whatever the switch falls through to.
/// The conformance is public whether or not that is wanted: Swift rejects
/// `internal extension SessionPhase: CaseIterable {}` outright. Nothing is
/// exported by it today — `ScarecrowCore` is a source folder compiled into the
/// app targets, not a framework, so there is no module boundary to cross.
public enum SessionPhase: Equatable, Sendable, CaseIterable {
    case ready
    case idle
    case recording
    case paused
    case degraded
    case postprocessing
}

public enum StatusSeverity: Equatable, Sendable {
    case neutral
    case success
    case warning
    case failure
}

/// A small, observable status channel for progress and recoverable failures.
public struct SessionStatus: Equatable, Sendable {
    public let message: String
    public let severity: StatusSeverity
    public let progress: Double?

    public init(
        message: String,
        severity: StatusSeverity = .neutral,
        progress: Double? = nil
    ) {
        self.message = message
        self.severity = severity
        self.progress = progress
    }
}

public enum SessionAccessibilityID {
    public static let start = "session-start-button"
    public static let pause = "session-pause-button"
    public static let resume = "session-resume-button"
    public static let stop = "session-stop-button"
    public static let recover = "session-recover-button"
    public static let recoveryMessage = "session-recovery-message"
    public static let phase = "session-phase"
    public static let status = "session-status"
    public static let progress = "session-progress"
    public static let menuStatus = "menu-status"
    public static let menuRecord = "menu-record-button"
    public static let menuPause = "menu-pause-button"
    public static let menuResume = "menu-resume-button"
    public static let menuStop = "menu-stop-button"
    public static let recordingsDirectory = "settings-recordings-directory"
}

/// Shared state for the Window, menu-bar extra, and Settings scenes.
@MainActor
public final class SessionModel: ObservableObject {
    @Published public private(set) var phase: SessionPhase
    @Published public private(set) var status: SessionStatus
    @Published public private(set) var recoveryMessage: String?
    @Published public var recordingsDirectory: String

    public init(recordingsDirectory: String = "~/recordings") {
        self.phase = .ready
        self.status = SessionStatus(message: "Ready to start a session")
        self.recoveryMessage = nil
        self.recordingsDirectory = recordingsDirectory
    }

    public var canStart: Bool { phase == .ready || phase == .idle }
    public var canPause: Bool { phase == .recording }
    public var canResume: Bool { phase == .paused }
    public var canStop: Bool { phase == .recording || phase == .paused || phase == .degraded }
    public var canRecover: Bool { phase == .degraded }

    /// Refuses while degraded, for the same reason `updateStatus` does: a
    /// routine transition must not paper over a failure the user has not
    /// acknowledged. `recover()` is the sanctioned exit from `.degraded`, and
    /// `finishPostProcessing()` is the one that reports the failure on the way
    /// out. This guard was missing while its twin on `updateStatus` was already
    /// written and commented — the rule existed, one door was left open.
    public func markIdle() {
        guard phase != .degraded else { return }
        phase = .idle
        recoveryMessage = nil
        status = SessionStatus(message: "Ready for a new session", severity: .success)
    }

    public func startRecording() {
        guard canStart else { return }
        phase = .recording
        recoveryMessage = nil
        status = SessionStatus(message: "Recording", severity: .success)
    }

    public func pauseRecording() {
        guard canPause else { return }
        phase = .paused
        status = SessionStatus(message: "Recording paused", severity: .warning)
    }

    public func resumeRecording() {
        guard canResume else { return }
        phase = .recording
        status = SessionStatus(message: "Recording", severity: .success)
    }

    public func stopRecording() {
        guard canStop else { return }
        phase = .postprocessing
        status = SessionStatus(message: "Preparing session", severity: .neutral, progress: 0)
    }

    /// A status update that is neither a phase change nor a failure — "the
    /// microphone changed, recording continues".  Added for the iOS client,
    /// which has route changes and interruptions the Mac shell does not, and
    /// which should not have to invent a sixth phase to describe them.
    /// Ignored while degraded so a routine notice cannot paper over a failure
    /// the user has not acknowledged.
    public func updateStatus(_ message: String, severity: StatusSeverity = .neutral) {
        guard phase != .degraded else { return }
        status = SessionStatus(message: message, severity: severity, progress: status.progress)
    }

    public func markDegraded(_ message: String) {
        phase = .degraded
        recoveryMessage = message
        status = SessionStatus(message: message, severity: .failure)
    }

    public func recover() {
        guard canRecover else { return }
        phase = .idle
        recoveryMessage = nil
        status = SessionStatus(message: "Recovered; ready for a new session", severity: .success)
    }

    public func beginPostProcessing() {
        phase = .postprocessing
        status = SessionStatus(message: "Post-processing session", severity: .neutral, progress: 0)
    }

    public func updatePostProcessing(progress: Double, message: String? = nil) {
        guard phase == .postprocessing else { return }
        let boundedProgress = min(max(progress, 0), 1)
        status = SessionStatus(
            message: message ?? "Post-processing session",
            severity: .neutral,
            progress: boundedProgress
        )
    }

    public func finishPostProcessing() {
        guard phase == .postprocessing else { return }
        phase = .idle
        // Every other door into `.idle` clears `recoveryMessage`; this one did
        // not, and a degraded session can legitimately be post-processed — the
        // audio is on disk whatever failed upstream. That left a yellow warning
        // label stranded in a finished, healthy shell with no reachable control
        // to dismiss it, because `recover()` guards on `canRecover` and that is
        // false outside `.degraded`.
        //
        // Clearing it must not also erase the degradation. A session that failed
        // and then finished post-processing is not an unqualified success, and
        // reporting one would trade a stale warning for a false reassurance.
        let failure = recoveryMessage
        recoveryMessage = nil
        status = SessionStatus(
            message: failure.map { "Session complete after a failure: \($0)" } ?? "Session complete",
            severity: failure == nil ? .success : .warning,
            progress: 1
        )
    }
}
