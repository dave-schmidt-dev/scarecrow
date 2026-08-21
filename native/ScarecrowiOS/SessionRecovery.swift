import Foundation

/// A session directory found holding an `.active` marker at launch.
public struct InterruptedSession: Equatable, Sendable {
    public let directory: URL
    public let sessionID: String
    /// The phase the previous owner had stamped when it died — the closest thing
    /// to a cause of death this leaves behind.
    public let lastPhase: String?
    /// True when at least one `*.incomplete` marker survives, i.e. a writer never
    /// proved its close.
    public let hasIncompleteFiles: Bool
    /// True when the transcript ends in a terminal `session_metrics`, meaning the
    /// process died after finishing the session but before clearing the marker.
    public let hasTerminalMetrics: Bool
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
/// The sweep is deliberately minimal: it removes the marker and reports what it
/// found. It does not append a terminal event, clear an `*.incomplete` marker,
/// re-header a WAV, or otherwise tidy the session, because an interrupted
/// session is evidence and "losing the fact that a file was truncated is worse
/// than the truncation."
public enum SessionRecovery {
    /// Removes stale `.active` markers under `recordingsRoot` and returns what
    /// was reclaimed, newest first, so the caller can surface it.
    @discardableResult
    public static func sweep(recordingsRoot: URL) -> [InterruptedSession] {
        let manager = FileManager.default
        guard let entries = try? manager.contentsOfDirectory(
            at: recordingsRoot,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }

        var reclaimed: [InterruptedSession] = []
        for directory in entries.sorted(by: { $0.lastPathComponent > $1.lastPathComponent }) {
            var isDirectory: ObjCBool = false
            guard manager.fileExists(atPath: directory.path, isDirectory: &isDirectory), isDirectory.boolValue else {
                continue
            }
            let marker = directory.appendingPathComponent(".active")
            guard manager.fileExists(atPath: marker.path) else { continue }

            let phase = (try? Data(contentsOf: marker))
                .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                .flatMap { $0?["phase"] as? String }

            let contents = (try? manager.contentsOfDirectory(atPath: directory.path)) ?? []
            let incomplete = contents.contains { $0.hasSuffix(".\(WAVWriter.incompleteSuffix)") }

            reclaimed.append(
                InterruptedSession(
                    directory: directory,
                    sessionID: directory.lastPathComponent,
                    lastPhase: phase,
                    hasIncompleteFiles: incomplete,
                    hasTerminalMetrics: transcriptEndsTerminally(in: directory)
                )
            )
            // Removing the marker is the whole mutation. Without it the session
            // stays "live" forever and INV-5 protects a directory whose owner
            // died, which reads to the user as cleanup being broken.
            try? manager.removeItem(at: marker)
        }
        return reclaimed
    }

    private static func transcriptEndsTerminally(in directory: URL) -> Bool {
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        guard let text = try? String(contentsOf: transcript, encoding: .utf8) else { return false }
        guard let last = text.split(separator: "\n").last,
              let event = try? JSONSerialization.jsonObject(with: Data(last.utf8)) as? [String: Any]
        else { return false }
        return event["type"] as? String == "session_metrics" && event["terminal"] as? Bool == true
    }
}
