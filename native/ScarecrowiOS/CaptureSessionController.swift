import Foundation

/// The hardware seam.  Everything above this protocol is testable without a
/// microphone; everything below it is AVFoundation and needs a real phone.
public protocol CaptureEngine: AnyObject {
    /// Converted, contract-format samples plus the host time of sample zero.
    var onSamples: (([Int16], UInt64) -> Void)? { get set }
    /// Interruptions, route changes, media-services resets, engine failures.
    var onEvent: ((CaptureEvent) -> Void)? { get set }
    func start() throws
    func stop()
}

/// Owns a capture session end to end: policy (`CaptureCoordinator`), framing
/// (`FrameProducer`), and durability (`IOSSessionWriter`).
///
/// It exists so that no single one of those three has to know about the other
/// two — the coordinator decides, the producer shapes, the writer persists, and
/// this type is the only place they meet.
public final class CaptureSessionController {
    private let recordingsRoot: URL
    private let producerIdentity: ProducerIdentity
    private let engine: CaptureEngine
    private let requestPermission: (@escaping (Bool) -> Void) -> Void
    private let onStatus: (CaptureNotice) -> Void
    private let now: () -> Date
    private let storageFloor: StorageReserve.Floor
    private let availableBytes: (URL) -> Int64?

    private let lock = NSLock()
    private var coordinator = CaptureCoordinator()
    private var frames = FrameProducer()
    private var writer: IOSSessionWriter?
    private var closeReport: SessionCloseReport?
    /// Buffers that arrived after a gap was declared.  They belong to no epoch,
    /// so they are counted rather than written — and counted rather than
    /// forgotten, which is the INV-6 half of the same decision.
    private(set) public var staleSamplesDiscarded = 0
    /// Gates the audio path independently of the policy state.
    ///
    /// It is deliberately *not* `coordinator.state == .recording`: the coordinator
    /// leaves `.recording` the instant an interruption is delivered, but the gap
    /// is not declared until `markDiscontinuity` runs a step later.  Buffers that
    /// arrive in between were captured before the gap and belong in the epoch
    /// before it, so the gate closes when the gap is declared, not when the
    /// notification lands.
    private var acceptingSamples = false
    /// A `.low` or `.unmeasurable` reserve, held from the moment the writer
    /// reports it until the engine is actually running.
    ///
    /// Not dispatched where it is discovered, which is the middle of
    /// `session.start()`: the coordinator surfaces "Recording" on
    /// `.engineStarted` a few milliseconds later, and a storage warning raised
    /// first is a warning the user never sees.  T8 asks for a warning early
    /// enough to act on, and one that is overwritten before it renders is not
    /// early, it is absent.
    private var pendingStorageEvent: CaptureEvent?

    public init(
        recordingsRoot: URL,
        producer: ProducerIdentity,
        engine: CaptureEngine,
        requestPermission: @escaping (@escaping (Bool) -> Void) -> Void,
        onStatus: @escaping (CaptureNotice) -> Void,
        now: @escaping () -> Date = Date.init,
        storageFloor: StorageReserve.Floor = StorageReserve.Floor(),
        availableBytes: @escaping (URL) -> Int64? = { StorageReserve.availableBytes(onVolumeContaining: $0) }
    ) {
        self.recordingsRoot = recordingsRoot
        self.producerIdentity = producer
        self.engine = engine
        self.requestPermission = requestPermission
        self.onStatus = onStatus
        self.now = now
        self.storageFloor = storageFloor
        self.availableBytes = availableBytes

        engine.onSamples = { [weak self] samples, hostTimestampNS in
            self?.ingest(samples: samples, hostTimestampNS: hostTimestampNS)
        }
        engine.onEvent = { [weak self] event in
            self?.dispatch(event)
        }
    }

    public var state: CaptureState {
        lock.lock(); defer { lock.unlock() }
        return coordinator.state
    }

    public var sessionDirectory: URL? {
        lock.lock(); defer { lock.unlock() }
        return closeReport?.sessionDirectory
    }

    public func start() {
        dispatch(.startRequested)
    }

    public func stop() -> SessionCloseReport? {
        dispatch(.stopRequested)
        lock.lock(); defer { lock.unlock() }
        return closeReport
    }

    /// Feed one event through the policy and carry out what it asks for.
    public func dispatch(_ event: CaptureEvent) {
        lock.lock()
        let commands = coordinator.handle(event)
        lock.unlock()
        for command in commands {
            execute(command)
        }
    }

    // MARK: - Command execution

    private func execute(_ command: CaptureCommand) {
        switch command {
        case .requestPermission:
            requestPermission { [weak self] granted in
                self?.dispatch(.permissionResolved(granted: granted))
            }

        case .startSession:
            var reserve: StorageReserve.Verdict?
            let session = IOSSessionWriter(
                recordingsRoot: recordingsRoot,
                producer: producerIdentity,
                now: now,
                storageFloor: storageFloor,
                availableBytes: availableBytes,
                onStorage: { reserve = $0 }
            )
            do {
                _ = try session.start()
                lock.lock()
                writer = session
                frames = FrameProducer()
                staleSamplesDiscarded = 0
                closeReport = nil
                // Exhaustive on purpose.  A fifth verdict must not compile until
                // somebody has decided what the recorder does about it — the
                // silent arm is the one that loses a condition.
                switch reserve {
                case let .low(seconds):
                    pendingStorageEvent = .storageLow(remainingSeconds: seconds)
                case let .unmeasurable(reason):
                    pendingStorageEvent = .storageUnmeasurable(reason: reason)
                case .sufficient, .exhausted, nil:
                    // `.exhausted` cannot reach here — it threw — and if it ever
                    // did, the throw is what carries both the number and the
                    // refusal.  Two notices for one condition is worse than one.
                    pendingStorageEvent = nil
                }
                lock.unlock()
            } catch let error as SessionWriterError {
                if case let .storageRefused(remaining) = error {
                    dispatch(.startRefused(remainingSeconds: remaining))
                } else {
                    dispatch(.engineFailed(code: error.code))
                }
            } catch {
                dispatch(.engineFailed(code: "session_start_failed"))
            }

        case .stopSession:
            lock.lock()
            acceptingSamples = false
            let session = writer
            // Whatever the framing core still holds is the tail of the
            // recording, not scratch: flush it before the writer closes.
            let tail = frames.finish()
            writer = nil
            lock.unlock()
            guard let session else { return }
            if !tail.isEmpty {
                session.enqueue(FrameProduction(frames: tail, discontinuity: nil))
            }
            let report = session.stop()
            lock.lock()
            closeReport = report
            lock.unlock()

        case .startEngine, .restartEngine:
            lock.lock()
            let sessionOpen = coordinator.isSessionOpen
            lock.unlock()
            // A `.startSession` that failed a moment ago already drove the policy
            // to `.degraded`; the `.startEngine` still queued behind it must not
            // resurrect capture into a session that no longer exists.
            guard sessionOpen else { return }
            if case .restartEngine = command { engine.stop() }
            do {
                try engine.start()
                lock.lock()
                acceptingSamples = true
                lock.unlock()
                dispatch(.engineStarted)
                // After "Recording", so a low reserve is the last thing on
                // screen rather than the first thing overwritten.
                if let pending = takePendingStorageEvent() { dispatch(pending) }
            } catch {
                // Dropped rather than dispatched: "could not start recording" is
                // the condition now, and following it with a note about free
                // space would describe a recording that is not happening.
                _ = takePendingStorageEvent()
                dispatch(.engineFailed(code: "engine_start_failed"))
            }

        case .stopEngine:
            engine.stop()

        case let .markDiscontinuity(reason):
            lock.lock()
            acceptingSamples = false
            let production = frames.markDiscontinuity(reason: reason)
            let session = writer
            lock.unlock()
            session?.enqueue(production)

        case let .surface(notice):
            onStatus(notice)
        }
    }

    private func takePendingStorageEvent() -> CaptureEvent? {
        lock.lock(); defer { lock.unlock() }
        let pending = pendingStorageEvent
        pendingStorageEvent = nil
        return pending
    }

    // MARK: - Audio path

    private func ingest(samples: [Int16], hostTimestampNS: UInt64) {
        lock.lock()
        guard acceptingSamples, let session = writer else {
            // Ordering matters here and is the coordinator's doing: it emits
            // `stopEngine` *before* `markDiscontinuity`, so buffers already in
            // flight when an interruption arrives are still written into the
            // epoch they were captured in. Only buffers that arrive after the
            // gap has been declared land here.
            staleSamplesDiscarded += samples.count
            lock.unlock()
            return
        }
        let production = frames.ingest(samples: samples, hostTimestampNS: hostTimestampNS)
        lock.unlock()
        session.enqueue(production)
    }
}
