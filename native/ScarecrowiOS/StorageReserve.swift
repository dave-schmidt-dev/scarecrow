import Foundation

/// T8's hard case: what an always-on recorder does when the phone fills up.
///
/// The contract's answer is that the phone **refuses to start a new session and
/// says why** — it does not overwrite the oldest recording, does not drop the
/// unacknowledged one, and does not quietly record into a space that cannot
/// hold the result.  Stated as a trade rather than a limitation: a full device
/// costs the user *the ability to record*, and never a recording they already
/// made.  The first is visible the moment it happens and recoverable by acting;
/// the second is discovered later, if ever, and is not recoverable at all.
///
/// Everything here is expressed in **seconds of recording**, not bytes, and
/// that is the design rather than a presentation nicety.  "412 MB free" is a
/// number a user cannot act on and that means different things at different
/// sample rates; "about twenty minutes left" is the same fact in the unit the
/// decision is actually made in.  The floors are declared in that unit too, so
/// changing the sample rate moves the byte threshold automatically instead of
/// silently invalidating a constant somebody tuned once.
public enum StorageReserve {
    /// What the reserve can say.  Four answers, not three, for the reason that
    /// keeps recurring in this client: *"I could not tell"* must not be spelled
    /// the same as any verdict, or the answer it gets absorbed into is decided
    /// by whatever the reader happened to be expecting.
    public enum Verdict: Equatable, Sendable {
        /// Room to record.  The payload is what is left, not what exists.
        case sufficient(remainingSeconds: Int)
        /// Room to record, and little enough that the user should be told now
        /// rather than at exhaustion.  T8: a warning at exhaustion is not a
        /// warning, it is a notification of something that has already happened.
        case low(remainingSeconds: Int)
        /// Not enough room to start.  This is the refusal.
        case exhausted(remainingSeconds: Int)
        /// The reserve could not be computed.  Deliberately **not** a refusal:
        /// a failed measurement is not evidence of a full disk, and refusing on
        /// one would stop an always-on recorder over an instrument fault.  It is
        /// surfaced instead, and the write path still fails loudly if the space
        /// really is gone — which is a recoverable order of discovery, where
        /// "never started because the ruler broke" is not.
        case unmeasurable(String)

        /// The only question `start()` needs answered.
        public var refusesToStart: Bool {
            if case .exhausted = self { return true }
            return false
        }

        public var remainingSeconds: Int? {
            switch self {
            case let .sufficient(seconds), let .low(seconds), let .exhausted(seconds): seconds
            case .unmeasurable: nil
            }
        }
    }

    /// Where the two lines sit, and how much room the *transfer* needs on top of
    /// the recording itself.
    public struct Floor: Equatable, Sendable {
        public let refuseBelowSeconds: Int
        public let warnBelowSeconds: Int
        /// Sealing does not duplicate the session: `materialiseChunk` writes one
        /// chunk and the uploader calls `discardChunk` before asking for the
        /// next, which bounds the extra footprint at exactly one chunk.  So the
        /// headroom is one chunk and not a second copy of the audio — but it is
        /// not zero either, and a reserve computed from the WAV bitrate alone
        /// would let the phone record a session it could then never seal.
        public let transferHeadroomBytes: Int

        public init(
            refuseBelowSeconds: Int = 300,
            warnBelowSeconds: Int = 3_600,
            transferHeadroomBytes: Int = SessionManifest.defaultChunkBytes
        ) {
            self.refuseBelowSeconds = refuseBelowSeconds
            self.warnBelowSeconds = warnBelowSeconds
            self.transferHeadroomBytes = transferHeadroomBytes
        }
    }

    /// Bytes one second of the declared audio costs on disk.
    ///
    /// The transcript is excluded.  It is a few hundred bytes a minute against
    /// 32 kB a second of PCM, and the five-minute refusal floor absorbs orders
    /// of magnitude more than it can ever reach.  Said out loud because "we
    /// forgot the transcript" and "we decided the transcript is noise" look
    /// identical in a formula.
    public static func bytesPerSecond(sampleRate: Int, bytesPerSample: Int = 2, channels: Int = 1) -> Int {
        sampleRate * bytesPerSample * channels
    }

    /// The whole decision, as a pure function of three numbers.
    ///
    /// Pure so that "the phone is full" is reachable in a unit test without
    /// filling a phone.  The one syscall this needs lives in `availableBytes`
    /// below and is injected at every call site, so the branch that refuses is
    /// testable and the branch that measures is pinned separately.
    public static func verdict(
        availableBytes: Int64?,
        bytesPerSecond: Int,
        floor: Floor = Floor()
    ) -> Verdict {
        // A bitrate of zero would divide by zero, and a negative one would make
        // the remaining time come out negative and then get clamped into
        // "plenty".  Both are the instrument being broken, not the disk being
        // full, so both take the answer that says so.
        guard bytesPerSecond > 0 else { return .unmeasurable("invalid_bitrate") }
        // A warn line at or below the refuse line makes `.low` unreachable: the
        // verdict would still be produced, every test above it would still pass,
        // and the early warning T8 requires would simply never fire.  A
        // misconfiguration that silently deletes a state is exactly what this
        // enum's fourth case exists to refuse to hide.
        guard floor.warnBelowSeconds > floor.refuseBelowSeconds else { return .unmeasurable("floor_misordered") }
        guard floor.refuseBelowSeconds >= 0, floor.transferHeadroomBytes >= 0 else {
            return .unmeasurable("floor_negative")
        }
        guard let availableBytes else { return .unmeasurable("capacity_unavailable") }
        // The API cannot contractually report a negative capacity.  If it does,
        // the reading is nonsense rather than dire, and calling nonsense
        // "exhausted" would refuse to record on a phone with a terabyte free.
        guard availableBytes >= 0 else { return .unmeasurable("negative_capacity") }

        let recordable = max(0, availableBytes - Int64(floor.transferHeadroomBytes))
        let seconds = Int(min(recordable / Int64(bytesPerSecond), Int64(Int.max)))

        if seconds < floor.refuseBelowSeconds { return .exhausted(remainingSeconds: seconds) }
        if seconds < floor.warnBelowSeconds { return .low(remainingSeconds: seconds) }
        return .sufficient(remainingSeconds: seconds)
    }

    /// The one syscall, isolated so everything above it stays pure.
    ///
    /// `volumeAvailableCapacityForImportantUsage` and not
    /// `volumeAvailableCapacity`: the former is what iOS will actually hand this
    /// app for data the user would lose if it were not written, which is the
    /// only definition of "free" that describes a recording.  The raw figure
    /// excludes space the system would purge to satisfy the request, so a phone
    /// with room would read as full.
    ///
    /// `url` must exist.  A capacity query against a path that is not there
    /// throws, and the resulting `nil` would report every first launch as
    /// unmeasurable — the caller is responsible for handing over a directory it
    /// has already created.
    public static func availableBytes(onVolumeContaining url: URL) -> Int64? {
        guard let values = try? url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
              let capacity = values.volumeAvailableCapacityForImportantUsage
        else { return nil }
        return capacity
    }

    /// "about 20 minutes", for a sentence a user reads once and acts on.
    ///
    /// Coarse on purpose: the underlying figure is an estimate of a volume's
    /// willingness to give up space, and rendering it as "18 minutes 42 seconds"
    /// would claim a precision the measurement does not have.
    public static func describe(remainingSeconds: Int) -> String {
        let seconds = max(0, remainingSeconds)
        if seconds < 60 { return "less than a minute" }
        if seconds < 3_600 {
            let minutes = seconds / 60
            return "about \(minutes) minute\(minutes == 1 ? "" : "s")"
        }
        let hours = seconds / 3_600
        return "about \(hours) hour\(hours == 1 ? "" : "s")"
    }
}
