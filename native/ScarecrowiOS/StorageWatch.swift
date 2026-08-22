import Foundation

/// When a shrinking reserve is worth saying something about.
///
/// T8 asks for a warning "early enough to act on it", and the check that runs
/// once at `SessionWriter.start()` is not that: a session on this client is
/// open-ended — nothing rotates it — so a phone that begins with fifty-nine
/// minutes of room crosses every threshold below that without another look.
/// This type is the other half. `StorageReserve` decides *what the reserve is*;
/// this decides *whether the user has already been told*.
///
/// It cannot stop anything, and that is deliberate rather than incidental. A
/// background timer able to end a recording is a way for an always-on recorder
/// to silently switch itself off, and the damage is discovered long after the
/// audio is gone. Refusing stays where it costs nothing already captured, which
/// is the start. Everything here is a sentence on a screen.
public struct StorageWatch: Equatable, Sendable {
    /// The thresholds an announcement is pinned to, in seconds of remaining
    /// recording, descending.
    ///
    /// Rungs rather than "announce whenever the band changes", because
    /// `StorageReserve`'s bands are two — `low` spans five minutes to an hour —
    /// and one notice at fifty-nine minutes followed by silence until five is
    /// barely better than the start-time check it replaces.
    public struct Rungs: Equatable, Sendable {
        public let seconds: [Int]

        /// The default ladder. The last rung sits exactly on `Floor`'s refusal
        /// line, so the crossing into territory that *would* have been refused
        /// at start gets an announcement of its own rather than falling off the
        /// bottom of the ladder.
        public static let `default` = Rungs(seconds: [3_600, 1_800, 900, 300])

        /// Normalising, not validating: duplicates collapse, order is imposed,
        /// non-positive rungs are dropped.
        ///
        /// A list that empties itself under that treatment falls back to the
        /// default instead of being honoured, because an empty ladder is a
        /// configuration that turns off every storage announcement and says
        /// nothing about having done so. Getting announcements nobody asked for
        /// is a mistake somebody notices; getting silence is the mistake this
        /// whole file exists to stop shipping.
        public init(seconds: [Int]) {
            let cleaned = Array(Set(seconds.filter { $0 > 0 })).sorted(by: >)
            self.seconds = cleaned.isEmpty ? [3_600, 1_800, 900, 300] : cleaned
        }
    }

    public enum Announcement: Equatable, Sendable {
        case none
        case low(remainingSeconds: Int)
        case critical(remainingSeconds: Int)
        case unmeasurable(String)
    }

    private let rungs: Rungs
    /// The lowest rung already announced, or nil while the reserve is healthy.
    private var announced: Int?
    /// The reason last announced for an unmeasurable reserve.
    private var unmeasurableReason: String?

    public init(rungs: Rungs = .default) {
        self.rungs = rungs
    }

    /// Fold one verdict in, and say what — if anything — the user should be told.
    public mutating func observe(_ verdict: StorageReserve.Verdict?) -> Announcement {
        guard let verdict else { return .none }

        if case let .unmeasurable(reason) = verdict {
            // The rung state is left exactly as it was. A failed measurement is
            // not a changed reserve, and forgetting what was already announced
            // would make the next successful reading repeat it.
            guard unmeasurableReason != reason else { return .none }
            unmeasurableReason = reason
            return .unmeasurable(reason)
        }
        // A reading that came back re-arms the failure notice: measurement
        // breaking, recovering, and breaking again is twice the news.
        unmeasurableReason = nil

        let remaining = switch verdict {
        case let .sufficient(seconds), let .low(seconds), let .exhausted(seconds): seconds
        case .unmeasurable: 0   // unreachable; handled above
        }

        // The deepest rung the reserve has fallen past: the smallest one still
        // above it.
        guard let deepest = rungs.seconds.last(where: { $0 > remaining }) else {
            // Above the whole ladder. Re-arm everything — and *only* here.
            //
            // A reserve near a rung does not sit still: recording pushes it down
            // while the uploader deleting a transferred chunk pushes it back up,
            // so re-arming the moment it climbs above the rung it just crossed
            // would announce, un-announce and announce again for as long as the
            // two stayed in balance. Requiring a return to full health makes the
            // hysteresis a whole band wide instead of a tuned epsilon.
            announced = nil
            return .none
        }
        guard announced == nil || deepest < announced! else { return .none }
        announced = deepest

        // The verdict picks the words, the ladder picks the moment. `.sufficient`
        // can reach here only if the rungs were configured below the floor's warn
        // line — in which case announcing is the discoverable wrong answer and
        // staying quiet is the invisible one.
        if case .exhausted = verdict { return .critical(remainingSeconds: remaining) }
        return .low(remainingSeconds: remaining)
    }

    /// The verdict as the coordinator's event, or nil for nothing to say.
    public static func event(for announcement: Announcement) -> CaptureEvent? {
        switch announcement {
        case .none: nil
        case let .low(seconds): .storageLow(remainingSeconds: seconds)
        case let .critical(seconds): .storageCritical(remainingSeconds: seconds)
        case let .unmeasurable(reason): .storageUnmeasurable(reason: reason)
        }
    }
}
