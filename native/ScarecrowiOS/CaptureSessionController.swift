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
    /// Which rungs of the reserve the user has already been told about.
    ///
    /// Held here rather than in the coordinator because it is not policy about
    /// *capture* — the coordinator's answer to every storage event is the same
    /// whether it is the first or the fiftieth, and that is correct.  What must
    /// not repeat is the telling.
    private var storageWatch: StorageWatch
    private let storageCheckInterval: TimeInterval
    private let scheduleStorageChecks: (TimeInterval, @escaping () -> Void) -> () -> Void
    /// Non-nil exactly while a session is open.
    private var cancelStorageChecks: (() -> Void)?

    public init(
        recordingsRoot: URL,
        producer: ProducerIdentity,
        engine: CaptureEngine,
        requestPermission: @escaping (@escaping (Bool) -> Void) -> Void,
        onStatus: @escaping (CaptureNotice) -> Void,
        now: @escaping () -> Date = Date.init,
        storageFloor: StorageReserve.Floor = StorageReserve.Floor(),
        availableBytes: @escaping (URL) -> Int64? = { StorageReserve.availableBytes(onVolumeContaining: $0) },
        storageRungs: StorageWatch.Rungs = .default,
        // A minute.  The narrowest gap in the default ladder is fifteen minutes
        // of recording, so this reports a crossing well inside the band it
        // belongs to, and the phone is already writing audio continuously — a
        // `statfs` a minute is not what wakes it up.
        storageCheckInterval: TimeInterval = 60,
        scheduleStorageChecks: @escaping (TimeInterval, @escaping () -> Void) -> () -> Void
            = CaptureSessionController.defaultStorageScheduler
    ) {
        self.recordingsRoot = recordingsRoot
        self.producerIdentity = producer
        self.engine = engine
        self.requestPermission = requestPermission
        self.onStatus = onStatus
        self.now = now
        self.storageFloor = storageFloor
        self.availableBytes = availableBytes
        self.storageWatch = StorageWatch(rungs: storageRungs)
        self.storageCheckInterval = storageCheckInterval
        self.scheduleStorageChecks = scheduleStorageChecks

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
                // Through the watch, not around it.  The start-time reading and
                // the periodic one are the same question asked twice, and a
                // second answer that has not changed is not news: routing both
                // through one piece of state is what stops the timer repeating,
                // sixty seconds later, whatever the start just said.
                //
                // The watch is not reset here, and that is not an oversight.
                // `.finished` is terminal, so a controller is one session and the
                // ladder cannot outlive it.  A reset would be unreachable code
                // that reads like a safety net; the guard is a test that fails
                // the day a controller can start twice.
                pendingStorageEvent = StorageWatch.event(for: storageWatch.observe(reserve))
                lock.unlock()
                armStorageChecks()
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
            // The disarm sits after the guard, not before it.  The timer is
            // armed only by a `.startSession` that produced a writer, so a
            // `.stopSession` finding none never had one running — moving it
            // above the guard protects against nothing and reads like it
            // protects against something.  `ANoTimerIsArmed...` below fails the
            // day that stops being true.
            guard let session else { return }
            if !tail.isEmpty {
                session.enqueue(FrameProduction(frames: tail, discontinuity: nil))
            }
            let report = session.stop()
            lock.lock()
            closeReport = report
            lock.unlock()
            disarmStorageChecks()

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

    // MARK: - The periodic reserve check

    /// Re-read the reserve and say something if the user has not been told yet.
    ///
    /// Public because it is the whole of the periodic check: the timer is a way
    /// of calling this, not a thing with behaviour of its own, and a test that
    /// drives it directly is testing the same code the phone runs.
    public func checkStorage() {
        lock.lock()
        let bytesPerSecond = writer?.bytesPerSecond
        lock.unlock()
        // A session that has closed still has a timer in flight for as long as
        // the last tick takes to unwind.  Nothing about free space is worth
        // saying to somebody who is no longer recording.
        guard let bytesPerSecond else { return }

        // Off the lock: this is a filesystem call, and it is the reason this
        // whole path runs on a queue of its own rather than the main one.
        let verdict = StorageReserve.verdict(
            availableBytes: availableBytes(recordingsRoot),
            bytesPerSecond: bytesPerSecond,
            floor: storageFloor
        )
        lock.lock()
        // Asked a second time, on purpose.  `DispatchSourceTimer.cancel()` does
        // not wait for a handler already running, so a tick that read the rate
        // above can have been overtaken by `stop()` during the filesystem call
        // between — and the coordinator accepts a storage event in every state,
        // including `.finished`.  Without this the user gets a warning about
        // how much room is left for a recording that has already ended, which
        // is the same defect `takePendingStorageEvent` drops the pending event
        // to avoid, arriving from the other side.
        let stillOpen = writer != nil
        let event = StorageWatch.event(for: storageWatch.observe(verdict))
        lock.unlock()
        guard stillOpen, let event else { return }
        dispatch(event)
    }

    private func armStorageChecks() {
        let cancel = scheduleStorageChecks(storageCheckInterval) { [weak self] in
            self?.checkStorage()
        }
        lock.lock()
        let previous = cancelStorageChecks
        cancelStorageChecks = cancel
        lock.unlock()
        // Belt and braces for a start that somehow followed a start: two live
        // timers would double every announcement the watch does allow through.
        previous?()
    }

    private func disarmStorageChecks() {
        lock.lock()
        let cancel = cancelStorageChecks
        cancelStorageChecks = nil
        lock.unlock()
        cancel?()
    }

    /// A repeating timer on its own queue, with generous leeway so the system
    /// can coalesce the wake-up with work it was going to do anyway.
    public static func defaultStorageScheduler(
        _ interval: TimeInterval,
        _ body: @escaping () -> Void
    ) -> () -> Void {
        let queue = DispatchQueue(label: "dev.zdelta.scarecrow.ios.storage", qos: .utility)
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + interval, repeating: interval, leeway: .seconds(15))
        timer.setEventHandler(handler: body)
        timer.resume()
        return { timer.cancel() }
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
