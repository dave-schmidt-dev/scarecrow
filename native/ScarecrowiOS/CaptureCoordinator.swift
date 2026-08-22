import Foundation

/// What the coordinator wants the app layer to do.  Returning commands instead
/// of performing them keeps every policy decision — including the ones that only
/// happen during a phone call, a Bluetooth disconnect, or an audio-daemon crash —
/// reachable in a headless test.  The AVFoundation wiring stays a thin executor
/// with no branching of its own.
public enum CaptureCommand: Equatable, Sendable {
    case requestPermission
    case startSession
    case stopSession
    case startEngine
    case stopEngine
    case restartEngine
    case markDiscontinuity(DiscontinuityReason)
    case surface(CaptureNotice)
}

public struct CaptureNotice: Equatable, Sendable {
    public let code: String
    public let text: String
    public let severity: StatusSeverity

    public init(code: String, text: String, severity: StatusSeverity) {
        self.code = code
        self.text = text
        self.severity = severity
    }
}

public enum CaptureEvent: Equatable, Sendable {
    case startRequested
    case permissionResolved(granted: Bool)
    case engineStarted
    case engineFailed(code: String)
    case interruptionBegan
    case interruptionEnded(shouldResume: Bool)
    /// `inputChanged` distinguishes a new microphone from headphones being
    /// unplugged.  Only the former breaks capture continuity; treating every
    /// route change as a discontinuity would litter a normal session with gaps
    /// that never happened.
    case routeChanged(inputChanged: Bool)
    case mediaServicesWereReset
    case stopRequested
    /// T8: the phone declined to open a session because local storage cannot
    /// hold one.  Not an `engineFailed` code, because nothing failed and the
    /// two want opposite states — see the transition.
    case startRefused(remainingSeconds: Int)
    /// Enough room to record, little enough to say so now.  Accepted in any
    /// state: today it arrives just after a start, but the periodic check that
    /// makes "early enough to act on" actually true will raise it mid-session,
    /// and that consumer should not need a new arm here.
    case storageLow(remainingSeconds: Int)
    /// A reserve that has fallen past the line a *start* would have refused,
    /// mid-session.  Distinct from `storageLow` because the sentence is
    /// different — this one ends with the recording stopping — and the severity
    /// is different, and neither is derivable from the number alone without
    /// putting a copy of the floor in the coordinator.
    ///
    /// It carries no `.stopSession`. Refusing belongs at the start, where it
    /// costs nothing already captured; here the audio exists, and stopping to
    /// protect a disk would destroy exactly what the disk is holding.  When the
    /// space really does run out the writer fails on a write, loudly, which is
    /// the failure being discovered at the moment it happens rather than
    /// pre-empted by a timer's guess.
    case storageCritical(remainingSeconds: Int)
    /// The free-space measurement did not come back.  Surfaced, never acted on:
    /// a broken ruler is not a full disk.
    case storageUnmeasurable(reason: String)
}

public enum CaptureState: Equatable, Sendable {
    case idle
    case awaitingPermission
    case starting
    case recording
    case interrupted(DiscontinuityReason)
    case degraded(String)
    case finished
}

/// The capture policy, as a pure reducer over events.
///
/// The single rule everything else follows from: **an interruption never ends
/// the session.**  A phone call, a Siri invocation, another app taking the input,
/// or the audio daemon restarting all break the *audio*, and each is recorded as
/// a declared gap — but the session directory stays open and owned, because on a
/// phone the alternative is a meeting split into six unrelated recordings.  Only
/// an explicit stop, or a failure that makes further capture impossible, closes
/// it.
public struct CaptureCoordinator {
    public private(set) var state: CaptureState = .idle

    public init() {}

    /// True when audio buffers should be written.  Buffers that arrive while this
    /// is false are stale — they were captured before the engine was told to stop
    /// — and the caller counts them rather than writing them into a gap the
    /// transcript has already declared.
    public var isAcceptingAudio: Bool { state == .recording }

    public var isSessionOpen: Bool {
        switch state {
        case .starting, .recording, .interrupted: true
        case .idle, .awaitingPermission, .degraded, .finished: false
        }
    }

    public mutating func handle(_ event: CaptureEvent) -> [CaptureCommand] {
        switch (state, event) {
        case (.idle, .startRequested):
            state = .awaitingPermission
            return [.requestPermission]

        case (.awaitingPermission, .permissionResolved(false)):
            state = .degraded("microphone_denied")
            // Deliberately no `.startSession`: a denied permission must not leave
            // an empty session directory behind that looks like a failed
            // recording. Nothing was ever captured, so nothing is recorded.
            return [.surface(CaptureNotice(
                code: "microphone_denied",
                text: "Scarecrow needs microphone access to record. Enable it in Settings.",
                severity: .failure
            ))]

        case (.awaitingPermission, .permissionResolved(true)):
            state = .starting
            // Session first, engine second: the writer's transactional start is
            // the step allowed to fail cheaply. Starting the engine first would
            // mean capturing audio with nowhere to put it.
            return [.startSession, .startEngine]

        case (.starting, .engineStarted):
            state = .recording
            return [.surface(CaptureNotice(code: "recording", text: "Recording", severity: .success))]

        case (.interrupted, .engineStarted):
            state = .recording
            return [.surface(CaptureNotice(code: "resumed", text: "Recording", severity: .success))]

        case let (.starting, .startRefused(seconds)):
            // `.idle`, deliberately, and not `.degraded`.  Nothing is wrong with
            // the recorder; the phone is full, and that is a condition the user
            // can clear and then try again.  `.degraded` accepts no
            // `.startRequested` — it falls through to the default arm — so
            // parking here would mean the user frees space, taps record, and
            // nothing happens for the rest of the process's life.
            state = .idle
            // No `.stopSession` either, unlike the `engineFailed` arm below it:
            // that one closes a session that *was* opened a moment ago, and the
            // whole point of refusing at start is that this one never was.
            return [.surface(CaptureNotice(
                code: "storage_exhausted",
                text: "Not enough space to start recording. Room for "
                    + "\(StorageReserve.describe(remainingSeconds: seconds)) more. "
                    + "Free up space on this phone, then start again.",
                severity: .failure
            ))]

        case let (_, .storageLow(seconds)):
            // Surface only.  A low reserve does not change what the recorder is
            // doing, and a warning that also stopped the recording would be the
            // thing T8 spends its whole clause refusing to do.
            return [.surface(CaptureNotice(
                code: "storage_low",
                text: "Storage is running low. Room for "
                    + "\(StorageReserve.describe(remainingSeconds: seconds)) of recording.",
                severity: .warning
            ))]

        case let (_, .storageCritical(seconds)):
            return [.surface(CaptureNotice(
                code: "storage_critical",
                text: "This phone is nearly full. Room for "
                    + "\(StorageReserve.describe(remainingSeconds: seconds)) of recording. "
                    + "Recording stops when it runs out. Free up space now.",
                severity: .failure
            ))]

        case (_, .storageUnmeasurable):
            return [.surface(CaptureNotice(
                code: "storage_unmeasurable",
                text: "Could not check free space on this phone. Recording anyway.",
                severity: .warning
            ))]

        case let (.starting, .engineFailed(code)):
            state = .degraded(code)
            // The session was opened a moment ago and holds no audio, but it is
            // opened, so it is closed properly rather than abandoned open.
            return [
                .stopSession,
                .surface(CaptureNotice(code: code, text: "Could not start recording.", severity: .failure)),
            ]

        case let (.recording, .engineFailed(code)), let (.interrupted, .engineFailed(code)):
            state = .degraded(code)
            // Capture is over, but whatever was already captured is real. Close
            // it durably instead of losing it to the failure that ended it.
            return [
                .stopEngine,
                .stopSession,
                .surface(CaptureNotice(
                    code: code,
                    text: "Recording stopped after an audio failure. The session so far has been saved.",
                    severity: .failure
                )),
            ]

        case (.recording, .interruptionBegan):
            state = .interrupted(.interruptionBegan)
            return [
                .stopEngine,
                .markDiscontinuity(.interruptionBegan),
                .surface(CaptureNotice(
                    code: "interrupted",
                    text: "Recording paused by another app or a call. The session is still open.",
                    severity: .warning
                )),
            ]

        case (.interrupted, .interruptionEnded(true)):
            return [.markDiscontinuity(.interruptionEnded), .startEngine]

        case (.interrupted, .interruptionEnded(false)):
            // The system declined to hand the input back. Say so plainly rather
            // than retrying into a failure the user cannot see.
            return [.surface(CaptureNotice(
                code: "interruption_not_resumable",
                text: "Audio was not returned after the interruption. Tap resume to continue recording.",
                severity: .warning
            ))]

        case (.recording, .routeChanged(true)):
            // The input device itself changed: the audio before and after is from
            // different microphones, which is a real seam in the recording.
            return [.markDiscontinuity(.routeChange), .restartEngine, .surface(CaptureNotice(
                code: "input_changed",
                text: "The microphone changed. Recording continues.",
                severity: .warning
            ))]

        case (_, .routeChanged(false)):
            // Headphones unplugged, speaker to receiver, and so on. Capture is
            // untouched, so declaring a gap here would be a lie.
            return []

        case (.recording, .mediaServicesWereReset), (.interrupted, .mediaServicesWereReset):
            // Every audio object the process holds is invalid after this. The
            // session file is not, so the session survives and the engine is
            // rebuilt from nothing.
            state = .interrupted(.mediaServicesReset)
            return [
                .markDiscontinuity(.mediaServicesReset),
                .restartEngine,
                .surface(CaptureNotice(
                    code: "media_services_reset",
                    text: "The system audio service restarted. Rebuilding capture; the session is still open.",
                    severity: .warning
                )),
            ]

        case (.starting, .stopRequested), (.recording, .stopRequested), (.interrupted, .stopRequested):
            state = .finished
            return [.stopEngine, .stopSession]

        case (.awaitingPermission, .stopRequested), (.degraded, .stopRequested):
            state = .finished
            return []

        default:
            // Every other pairing is a duplicate or out-of-order delivery — a
            // second interruption notice, a route change while degraded. Ignoring
            // it is correct; the alternative is a state machine that can be
            // driven into nonsense by notification ordering it does not control.
            return []
        }
    }
}
