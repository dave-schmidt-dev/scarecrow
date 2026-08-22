import Foundation

/// What the sweep did about the session's missing terminal record.
public enum SweepDisposition: Equatable, Sendable {
    /// The sweep appended a `session_abandoned` record.  The session now ends
    /// terminally and is eligible to transfer.
    case abandonmentRecorded
    /// The transcript already ended terminally — the process died after finishing
    /// the session but before clearing the marker.  Nothing to add.
    ///
    /// Carries the type that was found, because *which* terminal record it is
    /// changes what the session is.  A `session_metrics` means it closed; a
    /// `session_abandoned` means a previous sweep already gave up on it and
    /// died before removing the marker.  Collapsing the two would let a caller
    /// report a truncated recording as a complete one.
    case alreadyTerminal(String)
    /// There is no `transcript.jsonl`.  A start that never got that far is a
    /// failed start, not a session, and inventing a transcript whose only event
    /// is terminal would produce a shape no reader should have to accept.
    case noTranscript
    /// The record could not be written.  The marker is left standing, because a
    /// session that is both unprotected and has no terminal record is the one
    /// state nobody downstream can tell apart from a truncated transfer.
    case recordFailed(String)
    /// `transcript.jsonl` exists but could not be read, so whether it already
    /// ends terminally is unknown.  Nothing is appended and the marker stays:
    /// appending to a transcript you cannot read is the one move that can
    /// destroy evidence rather than merely fail to add to it.
    case transcriptUnreadable(String)
    /// The phone could not read the session *yet*, so nothing about it was
    /// decided.  Distinct from `transcriptUnreadable`, which is a claim about
    /// this transcript: this one is a claim about the phone, it is true of
    /// every session on it at that moment, and it resolves on the next unlock
    /// with nobody doing anything.  Reported so the UI can say "not readable
    /// yet" instead of raising the INV-6 alarm that `transcriptUnreadable`
    /// deserves — an alarm that fires for a healthy session spends the signal.
    case deferredUntilUnlock
}

/// The phase the previous owner had stamped — and the answer `String?` reports
/// as an absence.  This app always writes a `phase` into the marker, so a
/// missing one never means "none was recorded"; it means the marker could not
/// be read or did not parse.  That distinction is the sweep's only diagnostic
/// about *why*, it is the signal that would tell someone their storage is
/// failing, and `session_abandoned` carries it to another machine permanently.
public enum LastPhase: Equatable, Sendable {
    case stamped(String)
    /// The marker was present and did not yield a phase.  Carries which.
    case unavailable(String)
}

/// Whether the transcript already ends terminally — and the third answer, which
/// `String?` cannot carry.  "Could not read it" is not "has none", and
/// collapsing the two makes the sweep append a second terminal record to a
/// session it never actually looked at.
enum TerminalRecord: Equatable {
    case present(String)
    case absent
    case unreadable(String)
    /// The read failed and the phone could not have served it.  A fourth
    /// answer, for the same reason there is a third: "could not read it yet"
    /// is not "could not read it", and the two want opposite responses —
    /// suspend versus report.
    case deviceLocked
}

/// A session directory found holding an `.active` marker at launch.
public struct InterruptedSession: Equatable, Sendable {
    public let directory: URL
    public let sessionID: String
    /// The phase the previous owner had stamped when it died — the closest thing
    /// to a cause of death this leaves behind.
    public let lastPhase: LastPhase
    /// True when at least one `*.incomplete` marker survives, i.e. a writer never
    /// proved its close.
    public let hasIncompleteFiles: Bool
    /// What the sweep wrote, or why it did not.
    public let disposition: SweepDisposition
}

/// Launch-time reclamation of sessions a previous run left marked live.
///
/// The reasoning is platform-specific and worth stating, because it removes the
/// PID from the question entirely on iOS: **iOS runs one instance of an app.**
/// A marker this app finds in its own container *before it has written one* was
/// therefore written by a process that no longer exists — there is no second
/// instance it could belong to. That is a fact about the platform, not a
/// heuristic about liveness, so no `kill(pid, 0)` is needed and the recycled-PID
/// collision that makes a foreign marker not-evaluable cannot arise here.
///
/// The sweep **records; it never repairs.** It removes the marker and appends an
/// honest account of what it found. It does not clear an `*.incomplete` marker,
/// re-header a WAV, or otherwise tidy the session, because an interrupted
/// session is evidence and "losing the fact that a file was truncated is worse
/// than the truncation."
///
/// The terminal record exists because of a gap the contract had: a session may
/// only transfer once it ends terminally, and a process killed mid-recording
/// never appends anything. Without this the sessions the sweep exists to rescue
/// would be stranded on the phone permanently. It is deliberately a *distinct*
/// event type rather than a softened `session_metrics`: `clean_close: false`
/// would still assert that a close happened, and nothing here closed. A reader
/// that does not know the type sees a session with no terminal record, which is
/// conservative and true — the same retain-but-do-not-interpret rule that makes
/// an invented type wrong for a warning makes it safe for a terminal record.
public enum SessionRecovery {
    /// Removes stale `.active` markers under `recordingsRoot` and returns what
    /// was reclaimed, newest first, so the caller can surface it.
    ///
    /// - Parameter protectedDataAvailable: consulted **only after a read has
    ///   already failed**, never as a precondition.  The distinction is the
    ///   whole of it: under `completeUntilFirstUserAuthentication` the
    ///   predicate is false on every ordinary lock while the files stay
    ///   perfectly readable, so a sweep that asked first would defer through
    ///   most of a phone's life.  Asked second, it separates "this transcript
    ///   is damaged" from "this phone cannot serve it yet", which are the two
    ///   readings of one failed `read()` and want opposite responses.  No
    ///   default, for `seal`'s reason: a default of "unlocked" makes every
    ///   read failure on a locked phone look like damage, which is the one
    ///   thing this parameter exists to prevent.
    @discardableResult
    /// The same sweep, for a caller that has to *obtain* the root first.
    ///
    /// This overload exists because the call site had a bare `return` in it: a
    /// root that could not be created ended the sweep and said nothing, in a
    /// codepath whose entire purpose is to not say nothing.  The equivalent
    /// failure at `start()` marks the session degraded; this one, three lines
    /// away, was silent — and it is silent about a strictly larger set, since a
    /// container the app cannot open holds every session it ever recorded.
    public static func sweep(
        resolveRoot: () throws -> URL,
        protectedDataAvailable: () -> Bool,
        now: () -> Date = Date.init
    ) -> SweepResult {
        guard let root = try? resolveRoot() else {
            // `.unreadable` and not a new case.  For the user the two are the
            // same sentence — this phone could not be checked and nothing was
            // changed — and a status the reader must distinguish from a
            // neighbouring one to act differently on is a status that earns its
            // separate case only when somebody acts differently.  Nobody does.
            return SweepResult(sessions: [], root: .unreadable("root_unavailable"))
        }
        return sweep(recordingsRoot: root, protectedDataAvailable: protectedDataAvailable, now: now)
    }

    public static func sweep(
        recordingsRoot: URL,
        protectedDataAvailable: () -> Bool,
        now: () -> Date = Date.init
    ) -> SweepResult {
        let manager = FileManager.default
        guard let entries = try? manager.contentsOfDirectory(
            at: recordingsRoot,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            // Not an empty list.  A phone with nothing to recover and a root
            // that nothing could read produce the same sessions, and a caller
            // that cannot tell them apart reports "nothing pending" for a phone
            // whose entire backlog is invisible — the silent half of exactly the
            // defect the fourth `TerminalRecord` case exists to prevent, one
            // level up, where it applies to every session at once.
            // The predicate first among the three, because a phone that could
            // not have served the listing could not corroborate the existence
            // check below it either — the same reason the `noTranscript` branch
            // defers rather than stripping a marker.
            guard protectedDataAvailable() else {
                return SweepResult(sessions: [], root: .deferredUntilUnlock)
            }
            // A root that was never created is not a root that could not be
            // read.  An app that has never recorded has nothing to sweep, and
            // reporting that as a condition would put a notice on every first
            // launch — which is how a real one stops being read.
            guard manager.fileExists(atPath: recordingsRoot.path) else {
                return SweepResult(sessions: [], root: .listed)
            }
            return SweepResult(sessions: [], root: .unreadable("root_list_failed"))
        }

        var reclaimed: [InterruptedSession] = []
        for directory in entries.sorted(by: { $0.lastPathComponent > $1.lastPathComponent }) {
            var isDirectory: ObjCBool = false
            guard manager.fileExists(atPath: directory.path, isDirectory: &isDirectory), isDirectory.boolValue else {
                continue
            }
            let marker = directory.appendingPathComponent(".active")
            guard manager.fileExists(atPath: marker.path) else { continue }

            let phase = lastPhase(from: marker)

            let contents = (try? manager.contentsOfDirectory(atPath: directory.path)) ?? []
            let incomplete = contents
                .filter { $0.hasSuffix(".\(WAVWriter.incompleteSuffix)") }
                .map { String($0.dropLast(WAVWriter.incompleteSuffix.count + 1)) }
                .sorted()
            let terminal = terminalRecord(in: directory, protectedDataAvailable: protectedDataAvailable)

            let disposition = record(
                in: directory,
                terminal: terminal,
                protectedDataAvailable: protectedDataAvailable,
                lastPhase: phase,
                contents: contents,
                incompleteFiles: incomplete,
                at: now()
            )

            reclaimed.append(
                InterruptedSession(
                    directory: directory,
                    sessionID: directory.lastPathComponent,
                    lastPhase: phase,
                    hasIncompleteFiles: !incomplete.isEmpty,
                    disposition: disposition
                )
            )

            // The marker goes last, and only once the session ends terminally.
            // Reversed, a crash in between leaves a session that is neither
            // protected nor closed — strictly the worst of the two states, and
            // the one a receiver cannot tell from a truncated transfer.
            if case .recordFailed = disposition { continue }
            if case .transcriptUnreadable = disposition { continue }
            // The third arm, and the one with the sharpest edge: removing the
            // marker here would make the session eligible, and `eligibility`
            // would then accept a transcript nothing could read.  That
            // coupling is the one named in `SessionArchive.eligibility`'s
            // documentation as invisible, so it is spelled out at both ends.
            if case .deferredUntilUnlock = disposition { continue }
            try? manager.removeItem(at: marker)
        }
        return SweepResult(sessions: reclaimed, root: .listed)
    }

    /// Appends the terminal record, unless the session already has one.
    private static func record(
        in directory: URL,
        terminal: TerminalRecord,
        protectedDataAvailable: () -> Bool,
        lastPhase: LastPhase,
        contents: [String],
        incompleteFiles: [String],
        at moment: Date
    ) -> SweepDisposition {
        // Idempotence, and the died-between-metrics-and-marker case in one
        // check: a sweep that ran, wrote, and crashed before removing the marker
        // must not write a second terminal record when it runs again.
        switch terminal {
        case let .present(type): return .alreadyTerminal(type)
        case let .unreadable(reason): return .transcriptUnreadable(reason)
        case .deviceLocked: return .deferredUntilUnlock
        case .absent: break
        }
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        guard FileManager.default.fileExists(atPath: transcript.path) else {
            // `noTranscript` takes the marker off, which makes this the only
            // branch here whose wrong answer destroys something rather than
            // merely failing to add to it.  Existence is metadata and ought to
            // survive a lock — but "ought to" is not a thing to stake a
            // session's protection on, so an existence check that cannot be
            // corroborated defers.  The cost is one launch for a directory
            // that was never a session; the alternative cost is the session.
            return protectedDataAvailable() ? .noTranscript : .deferredUntilUnlock
        }

        var observed: [String: Int] = [:]
        for name in contents where name.hasSuffix(".wav") {
            let path = directory.appendingPathComponent(name).path
            let attributes = try? FileManager.default.attributesOfItem(atPath: path)
            observed[name] = (attributes?[.size] as? NSNumber)?.intValue ?? 0
        }

        // Only what was observed by looking. No `audio_closed`, no
        // `clean_close`, and no sample counts: a sample count would be
        // arithmetic over a RIFF header that was never patched, which is exactly
        // the kind of claim this record exists to avoid making.
        let phaseValue: Any
        var unavailableReason: String?
        switch lastPhase {
        case let .stamped(phase): phaseValue = phase
        case let .unavailable(reason):
            phaseValue = NSNull()
            unavailableReason = reason
        }

        var event: [String: Any] = [
            "type": "session_abandoned",
            "schema_version": 1,
            "session_id": directory.lastPathComponent,
            // Discovery time, *not* the end of the recording — the phone may
            // have been off for a week in between.
            "timestamp": iso8601(moment),
            "terminal": true,
            // `last_phase` stays null when it is unavailable, so a reader that
            // predates the distinction is unchanged and still conservative.  The
            // reason arrives in its own key, present only when there is one:
            // absent means "the phase is here", never "the reason is missing".
            "last_phase": phaseValue,
            "observed_bytes": observed,
            "incomplete_files": incompleteFiles,
            "swept_by": "ios.launch.sweep",
        ]
        if let unavailableReason {
            event["last_phase_unavailable"] = unavailableReason
        }

        guard let data = try? JSONSerialization.data(withJSONObject: event, options: [.sortedKeys, .withoutEscapingSlashes]),
              let handle = try? FileHandle(forUpdating: transcript)
        else {
            return .recordFailed("abandon_record_open_failed")
        }
        defer { try? handle.close() }
        do {
            let end = try handle.seekToEnd()
            // A crash mid-append leaves a line with no terminator. Appending
            // straight onto it would merge our record into the fragment and
            // destroy both. A separator keeps the fragment a fragment — visible
            // damage beats invisible damage.
            if end > 0, try lastByte(of: handle, endingAt: end) != 0x0A {
                try handle.write(contentsOf: Data([0x0A]))
            }
            try handle.write(contentsOf: data)
            try handle.write(contentsOf: Data([0x0A]))
            try handle.synchronize()
            if fcntl(handle.fileDescriptor, F_FULLFSYNC) == -1 && fsync(handle.fileDescriptor) == -1 {
                return .recordFailed("abandon_record_fsync_failed")
            }
        } catch {
            return .recordFailed("abandon_record_write_failed")
        }
        return .abandonmentRecorded
    }

    /// Reads the stamped phase, keeping "could not read it" out of "had none".
    ///
    /// No writer in this app can produce a marker without a `phase`, so this
    /// branch is not reachable through one.  It is reachable through a
    /// truncated or corrupt marker, a partially restored container, or a
    /// version skew — and it is worth separating despite that, because unlike
    /// most unreachable branches this one does not fail.  It records something
    /// untrue, into a file that then travels to another machine and stays.
    private static func lastPhase(from marker: URL) -> LastPhase {
        guard let data = try? Data(contentsOf: marker) else {
            return .unavailable("marker_read_failed")
        }
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let phase = object["phase"] as? String
        else {
            return .unavailable("marker_unparsable")
        }
        return .stamped(phase)
    }

    private static func lastByte(of handle: FileHandle, endingAt end: UInt64) throws -> UInt8? {
        try handle.seek(toOffset: end - 1)
        let byte = try handle.read(upToCount: 1)?.first
        try handle.seekToEnd()
        return byte
    }

    /// Whether the transcript already ends terminally.
    ///
    /// R5.1's guard is "append only if no terminal record is already present",
    /// and reading only the final line answers a narrower question: whether the
    /// *last* line is terminal.  The two differ whenever anything follows the
    /// terminal record — a torn append, or any writer added later — and they
    /// differ in the damaging direction, because the sweep would then append a
    /// second terminal record to a session that closed cleanly, break R5
    /// clause 2, and report a complete session as abandoned.  Scanned backward
    /// because the terminal record is the last line in every case that is not a
    /// defect.
    ///
    /// Read as bytes and parsed per line, never decoded as one string.
    /// `String(contentsOf:encoding:.utf8)` fails on *any* invalid UTF-8 in the
    /// file, so a single torn append inside a multi-byte character would make
    /// the whole transcript read as empty — and empty reads as "no terminal
    /// record", which is the one wrong answer with a write attached to it.  The
    /// blast radius of a torn line has to be that line.  (No iOS writer emits
    /// non-ASCII into the transcript today; every one of them will the moment
    /// transcript text lands, and the failure would arrive with it.)
    ///
    /// `JSONSerialization` is given the raw bytes rather than a decoded string
    /// so that "not valid UTF-8" and "not valid JSON" reach the same place: a
    /// line that is neither is skipped, not promoted into a verdict.
    static func terminalRecord(
        in directory: URL,
        protectedDataAvailable: () -> Bool
    ) -> TerminalRecord {
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        guard FileManager.default.fileExists(atPath: transcript.path) else { return .absent }
        guard let data = try? Data(contentsOf: transcript) else {
            // After the failure, never before it.  See `sweep`.
            guard protectedDataAvailable() else { return .deviceLocked }
            return .unreadable("transcript_read_failed")
        }
        for line in data.split(separator: 0x0A).reversed() {
            // An unrecognised terminal type still counts as a terminal record
            // present.  The sweep is not entitled to adjudicate a type it does
            // not know, and adding a second one is the only move that makes an
            // already-odd transcript worse.
            guard let event = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any],
                  event["terminal"] as? Bool == true,
                  let type = event["type"] as? String
            else { continue }
            return .present(type)
        }
        return .absent
    }

    private static func iso8601(_ date: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.string(from: date)
    }
}

/// The one sentence this session gets in the UI.
///
/// It lives on the model rather than inside the view because it is a claim
/// about what happened, not about layout — and a claim about a possibly
/// truncated recording is exactly the kind a test has to be able to reach.
extension InterruptedSession {
    var summary: String {
        let phase: String
        switch lastPhase {
        case let .stamped(stamped): phase = stamped
        // Not "unknown", which reads as a phase nobody wrote down.  Something
        // wrote one and it could not be recovered, and that is the part worth
        // telling someone.
        case .unavailable: phase = "unreadable marker"
        }
        switch disposition {
        case .recordFailed:
            // INV-6: the one outcome the user has to act on, because the
            // session stays protected until it can be written down.
            return "Could not be written down — still held. Last phase: \(phase)."
        case .transcriptUnreadable:
            // Also actionable, and for a worse reason than a failed write: the
            // session is held because nothing could tell whether it had already
            // finished.
            return "Its record could not be read — still held. Last phase: \(phase)."
        case .deferredUntilUnlock:
            // Deliberately no "Last phase" clause and deliberately not a
            // warning.  The marker could not be read either, so the phase
            // would come back `.unavailable` and the sentence would read
            // "Last phase: unreadable marker" — inventing a second symptom
            // out of the same one cause, and doing it in the voice the UI
            // reserves for damage.  Nothing is wrong with this session; the
            // phone simply has not been unlocked since it booted.
            return "Not readable until this phone is unlocked. Kept as-is."
        case .noTranscript:
            return "Never started recording. Nothing was captured."
        case let .alreadyTerminal(type):
            // *Which* terminal record it is decides what this sentence may
            // claim. `.alreadyTerminal` fires for any of them, including the
            // `session_abandoned` a previous sweep wrote before dying on the
            // marker removal — and that session never closed. One message for
            // both would tell the user a truncated recording
            // is complete, which is the failure INV-6 exists to prevent.
            switch type {
            case "session_metrics":
                return "Complete — closed before the app stopped."
            case "session_abandoned":
                return "Ended without closing; already recorded as abandoned. Last phase: \(phase)."
            default:
                return "Already ended, in a form this build does not recognise (\(type))."
            }
        case .abandonmentRecorded:
            if hasIncompleteFiles {
                return "Ended without closing; incomplete audio kept as-is. Last phase: \(phase)."
            }
            return "Ended without closing; recorded as abandoned. Last phase: \(phase)."
        }
    }
}


/// A sweep's findings, and whether the sweep could see anything at all.
///
/// The second field exists because `[]` answered both questions and the two
/// want opposite responses: an empty phone needs no words, and a root that
/// could not be listed is the one condition under which every other reassurance
/// this type produces is false.
public struct SweepResult: Equatable, Sendable {
    public enum RootStatus: Equatable, Sendable {
        case listed
        /// The listing failed and the phone could not have served it.  Resolves
        /// on the next unlock with nobody doing anything, exactly as
        /// `deferredUntilUnlock` does one level down.
        case deferredUntilUnlock
        /// The listing failed on a phone that could have served it.
        case unreadable(String)
    }

    public let sessions: [InterruptedSession]
    public let root: RootStatus

    public init(sessions: [InterruptedSession], root: RootStatus) {
        self.sessions = sessions
        self.root = root
    }
}

/// What the UI does with a sweep's findings.
///
/// Pure, and deliberately not a method on the view model. The two decisions in
/// here — which entries survive a second sweep, and whether the result is
/// something the user must act on — are claims about sessions, not about
/// SwiftUI, and while they lived inside a `private func` on a `@MainActor`
/// class nothing could reach them. A merge that silently kept a resolved
/// session on screen forever would have looked exactly like one that worked.
enum SweepPresentation {
    struct Result: Equatable {
        let sessions: [InterruptedSession]
        /// Absent when there is nothing to say. Not an empty string: the view
        /// model must be able to tell "say nothing" from "say nothing, loudly".
        let status: String?
        let severity: StatusSeverity
    }

    static func merge(
        existing: [InterruptedSession],
        reclaimed: [InterruptedSession],
        root: SweepResult.RootStatus = .listed
    ) -> Result {
        // A sweep that runs again after unlock finds *only* what was deferred,
        // because everything else had its marker removed the first time and is
        // no longer discoverable. Replacing would erase the earlier findings
        // the moment the phone unlocked. Dropping the carried deferrals first
        // keeps a session that has since resolved from appearing twice.
        // ...and only when the sweep actually listed the root, which is the one
        // case where "everything still deferred was re-found" is true.  A sweep
        // that could not list found nothing, so dropping the carried deferrals
        // against it would take every deferred session off the screen and leave
        // a one-line root condition in their place — the silent drop this whole
        // type exists to prevent, reintroduced by the field added to prevent it.
        let carried = root == .listed
            ? existing.filter { $0.disposition != .deferredUntilUnlock }
            : existing
        let merged = (carried + reclaimed).sorted { $0.sessionID > $1.sessionID }
        let found = describe(merged)

        // Composed with whatever the sessions themselves say, rather than
        // replacing it.  A root that could not be listed still leaves the
        // findings an earlier sweep carried in, and those are real; dropping
        // them to report the listing failure would trade one silence for
        // another.  The order puts the sessions first because they are the part
        // the user can act on.
        let rootCondition: (text: String, severity: StatusSeverity)? = switch root {
        case .listed:
            nil
        case .deferredUntilUnlock:
            ("This phone has not been unlocked, so it could not be checked for others. Nothing was changed.", .neutral)
        case .unreadable:
            ("Could not check this phone for other earlier sessions. Nothing was changed.", .warning)
        }

        guard let rootCondition else {
            return Result(sessions: merged, status: found?.text, severity: found?.severity ?? .neutral)
        }
        guard let found else {
            // The arm that was missing entirely before this existed: no
            // sessions *and* nothing could look for them, which used to render
            // as an untouched status line — the same output as a clean phone.
            return Result(sessions: merged, status: rootCondition.text, severity: rootCondition.severity)
        }
        return Result(
            sessions: merged,
            status: found.text + " " + rootCondition.text,
            severity: found.severity == .warning ? .warning : rootCondition.severity
        )
    }

    /// What the sessions themselves say, or nothing when there are none.
    private static func describe(_ merged: [InterruptedSession]) -> (text: String, severity: StatusSeverity)? {
        guard !merged.isEmpty else { return nil }

        let deferred = merged.filter { $0.disposition == .deferredUntilUnlock }.count
        // Nothing here is wrong, so nothing here is a warning. The status line
        // is the only channel this app has for a condition the user has to act
        // on, and spending it on a phone that has simply not been unlocked
        // teaches people to read past it.
        if deferred == merged.count {
            return (
                "\(merged.count) earlier session\(merged.count == 1 ? "" : "s") "
                    + "cannot be read until this phone is unlocked. Nothing was changed.",
                .neutral
            )
        }
        let closed = merged.count - deferred
        var text = "\(closed) earlier session\(closed == 1 ? "" : "s") "
            + "ended without closing and \(closed == 1 ? "is" : "are") kept as incomplete."
        if deferred > 0 {
            text += " \(deferred) more cannot be read until this phone is unlocked."
        }
        return (text, .warning)
    }
}
