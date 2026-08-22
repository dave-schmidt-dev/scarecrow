import Foundation

/// Stable, machine-readable failure codes.  The contract forbids raw secrets or
/// third-party responses in an `error` event, so the payload is a code plus a
/// short detail that is always a filename or a phase name, never content.
public enum SessionWriterError: Error, Equatable {
    case startFailed(code: String, detail: String)
    case writeFailed(code: String, detail: String)
    case closeFailed(code: String, detail: String)
    /// T8's refusal.  A case of its own rather than a `startFailed` code,
    /// because it is the one start-time outcome that is not a failure: nothing
    /// broke, the phone declined, and it will decline again until the user acts.
    /// The remaining time rides on the case because the caller has to say *how
    /// full* — `detail` is contractually a filename or a phase name, and a
    /// number smuggled through it would be the first exception to that.
    case storageRefused(remainingSeconds: Int)

    public var code: String {
        switch self {
        case let .startFailed(code, _), let .writeFailed(code, _), let .closeFailed(code, _): code
        case .storageRefused: "storage_exhausted"
        }
    }
}

/// `producer` from the contract's R2.  `deviceID` is a stable opaque id scoped
/// to this app and this device — deliberately not IDFV, not a serial, not an
/// account id — and it never leaves the session directory.
///
/// It is **optional**, and nil is not a degenerate case to paper over.  R4.1:
/// an id that was correct when written but cannot be reproduced on a later read
/// is worse than a missing one, because INV-5's protect-when-unsure bias turns
/// it into permanent invisibility rather than a loud failure.  So if the id did
/// not persist, the field is omitted everywhere it would have appeared, and the
/// session degrades to the legacy shape — evaluated locally, which is the
/// correct reading for a session that really is local.
public struct ProducerIdentity: Equatable, Sendable {
    public let kind: String
    public let deviceID: String?
    public let platform: String
    public let appVersion: String

    public init(kind: String = "ios", deviceID: String?, platform: String, appVersion: String) {
        self.kind = kind
        self.deviceID = deviceID
        self.platform = platform
        self.appVersion = appVersion
    }
}

public struct SessionCloseReport: Equatable, Sendable {
    public let sessionDirectory: URL
    public let nearSamples: Int
    public let droppedFrames: Int
    public let discontinuities: Int
    public let cleanClose: Bool
    public let errors: [String]

    /// R5: a session is transferable only when it closed cleanly, the marker is
    /// gone, and no incomplete file remains.  Anything else still transfers, but
    /// as evidence of a failure rather than as a finished recording.
    public var isTransferable: Bool { cleanClose && errors.isEmpty }
}

/// The single owner of one on-device session directory.
///
/// Threading, which is the whole design:
/// - `enqueue` is the only method an audio callback may call.  It takes a lock,
///   appends to a bounded buffer, and returns.  No file I/O, no allocation of
///   writers, no logging, no unbounded growth.
/// - a private serial queue owns every file handle and performs every write.
/// - `stop()` blocks its caller until the ordered shutdown completes, so it must
///   be called from a worker.  The UI thread calling it directly is the INV-3
///   violation, one device inward.
public final class IOSSessionWriter {
    private let recordingsRoot: URL
    private let producer: ProducerIdentity
    /// Readable so the periodic reserve check measures against the rate this
    /// writer is *actually* using rather than a constant beside it.  A sample
    /// rate changed in one place and not the other is the failure the reserve's
    /// seconds-not-bytes shape already refuses; a copy here would reintroduce it.
    public var bytesPerSecond: Int {
        StorageReserve.bytesPerSecond(sampleRate: configuration.sampleRate)
    }

    private let configuration: FrameProducerConfiguration
    private let queueCapacity: Int
    private let now: () -> Date
    private let storageFloor: StorageReserve.Floor
    /// Injected so the refusal is reachable in a test without filling a phone.
    /// Takes the root rather than closing over it: a capacity query needs a path
    /// that exists, and the root is the one this writer has just guaranteed.
    private let availableBytes: (URL) -> Int64?
    /// Every start-time verdict, including the ones that do not refuse.  `.low`
    /// and `.unmeasurable` have nowhere else to go — `start()` returns a URL and
    /// throws an error, and neither shape carries a condition that did not stop
    /// anything.  T8 requires the warning to arrive early enough to act on, and
    /// a warning with no way out of this function arrives never.
    private let onStorage: (StorageReserve.Verdict) -> Void
    /// R2's declared source set. Held as data, not spelled inline, because the
    /// terminal metrics must report exactly this set and no other — the two must
    /// not be able to drift apart.
    private let declaredSources: [String] = ["near"]

    private let writerQueue = DispatchQueue(label: "dev.zdelta.scarecrow.ios.session-writer")
    private let bufferLock = NSLock()
    private var pendingFrames: [PCMFrame] = []
    private var droppedFrames = 0
    private var discontinuities = 0

    private var sessionDirectory: URL?
    private var sessionID: String?
    private var startedAt: Date?
    private var wav: WAVWriter?
    private var jsonl: FileHandle?
    private var jsonlURL: URL?
    private var stopped = false
    private var errors: [String] = []

    public init(
        recordingsRoot: URL,
        producer: ProducerIdentity,
        configuration: FrameProducerConfiguration = FrameProducerConfiguration(),
        queueCapacity: Int = 4_096,
        now: @escaping () -> Date = Date.init,
        storageFloor: StorageReserve.Floor = StorageReserve.Floor(),
        availableBytes: @escaping (URL) -> Int64? = { StorageReserve.availableBytes(onVolumeContaining: $0) },
        onStorage: @escaping (StorageReserve.Verdict) -> Void = { _ in }
    ) {
        self.recordingsRoot = recordingsRoot
        self.producer = producer
        self.configuration = configuration
        self.queueCapacity = queueCapacity
        self.now = now
        self.storageFloor = storageFloor
        self.availableBytes = availableBytes
        self.onStorage = onStorage
    }

    // MARK: - Start

    /// Transactional start (INV-4): directory, marker, WAV, JSONL, flushed
    /// `session_start` — and if any step fails, everything *this attempt*
    /// opened is released and nothing outside it is touched.
    @discardableResult
    public func start() throws -> URL {
        let started = now()
        // Before anything is created, and after the root exists — in that order,
        // because a capacity query needs a path that is there and `nil` from a
        // missing one would report every first launch as unmeasurable.  The root
        // is a directory, not a session: creating one and then refusing leaves
        // an empty folder the sweep enumerates and finds nothing in.
        try ensureRecordingsRoot()
        let verdict = StorageReserve.verdict(
            availableBytes: availableBytes(recordingsRoot),
            bytesPerSecond: StorageReserve.bytesPerSecond(sampleRate: configuration.sampleRate),
            floor: storageFloor
        )
        onStorage(verdict)
        if case let .exhausted(remaining) = verdict {
            // The refusal, and the reason it is here and not one layer out: this
            // is the only place that knows nothing has been opened yet.  Every
            // other refusal in this client costs something already recorded.
            throw SessionWriterError.storageRefused(remainingSeconds: remaining)
        }

        let directory = try makeSessionDirectory(at: started)
        let identifier = directory.lastPathComponent

        do {
            try writeActiveMarker(phase: "recording", in: directory, sessionID: identifier)

            let wavWriter = try WAVWriter(
                url: directory.appendingPathComponent("audio.wav"),
                sampleRate: configuration.sampleRate
            )
            self.wav = wavWriter

            let transcriptURL = directory.appendingPathComponent("transcript.jsonl")
            guard FileManager.default.createFile(
                atPath: transcriptURL.path,
                contents: nil,
                attributes: [.posixPermissions: 0o600]
            ) else {
                throw SessionWriterError.startFailed(code: "jsonl_create_failed", detail: "transcript.jsonl")
            }
            let handle = try FileHandle(forWritingTo: transcriptURL)
            self.jsonl = handle
            self.jsonlURL = transcriptURL

            self.sessionDirectory = directory
            self.sessionID = identifier
            self.startedAt = started

            try appendEvent([
                "type": "session_start",
                "schema_version": 1,
                "session_id": identifier,
                "timestamp": IOSSessionWriter.iso8601(started),
                "session_dir": directory.path,
                "owner": "ios.session.writer",
                "pcm": ["encoding": "s16le", "sample_rate": configuration.sampleRate, "channels": 1],
                "producer": producerPayload(),
                // R2: near-only is declared once, here.  A reader must never have
                // to infer "no audio_sys.wav, so presumably there wasn't one."
                "sources": declaredSources,
            ])
            try synchronizeTranscript()
        } catch {
            rollbackFailedStart(directory: directory)
            throw error as? SessionWriterError
                ?? SessionWriterError.startFailed(code: "start_failed", detail: identifier)
        }
        return directory
    }

    // MARK: - Capture path

    /// Called from the audio callback.  Bounded, non-blocking, and lossy *only*
    /// with an audible count: a dropped frame is counted and lands in the
    /// terminal metrics, because a drop nobody can see is the exact failure
    /// INV-6 exists to prevent.
    public func enqueue(_ production: FrameProduction) {
        bufferLock.lock()
        if production.discontinuity != nil {
            discontinuities += 1
        }
        for frame in production.frames {
            if pendingFrames.count >= queueCapacity {
                // Drop the newest, never the oldest: already-captured audio is
                // not sacrificed to make room for audio we have not written yet.
                droppedFrames += 1
                continue
            }
            pendingFrames.append(frame)
        }
        let discontinuity = production.discontinuity
        bufferLock.unlock()

        writerQueue.async { [weak self] in
            guard let self else { return }
            self.drainPendingFrames()
            if let discontinuity {
                self.recordDiscontinuity(discontinuity)
            }
        }
    }

    // MARK: - Stop

    /// The contract's stop sequence, on one owner, in order.  Call from a worker.
    public func stop() -> SessionCloseReport {
        writerQueue.sync {
            guard !stopped, let directory = sessionDirectory, let identifier = sessionID else { return }
            stopped = true

            // 1–3: stop accepting, drain what was already captured.
            stampActive(phase: "draining", directory: directory, sessionID: identifier)
            drainPendingFrames()

            // 4: durable close of every declared source, before any reader exists.
            var nearSamples = 0
            var cleanClose = true
            if let wav {
                switch wav.closeDurably() {
                case let .success(samples):
                    nearSamples = samples
                case let .failure(error):
                    cleanClose = false
                    errors.append(error.code)
                    emitError(code: error.code, recoverable: false)
                }
            }
            self.wav = nil

            // 6: terminal metrics only after audio is durably closed.
            stampActive(phase: "closing", directory: directory, sessionID: identifier)
            let elapsed = Int((now().timeIntervalSince(startedAt ?? now())).rounded(.down))
            bufferLock.lock()
            let dropped = droppedFrames
            let breaks = discontinuities
            let undelivered = pendingFrames.count
            pendingFrames.removeAll(keepingCapacity: false)
            bufferLock.unlock()
            if undelivered > 0 {
                cleanClose = false
                errors.append("undelivered_frames")
            }
            var metrics: [String: Any] = [
                "type": "session_metrics",
                "schema_version": 1,
                "session_id": identifier,
                "timestamp": IOSSessionWriter.iso8601(now()),
                "elapsed": elapsed,
                "terminal": true,
                "audio_closed": true,
                "word_count": 0,
                "dropped_frames": dropped + undelivered,
                "discontinuities": breaks,
                "clean_close": cleanClose,
            ]
            // A sample count is reported for exactly the sources this session
            // declared. `far_samples: 0` would assert a far source that recorded
            // nothing — which is the absence-by-failure case, and the opposite of
            // what is true here. A producer with no far source has nothing to
            // count, so the field is absent rather than zero.
            let sampleCounts = ["near": nearSamples, "far": 0]
            for source in declaredSources {
                metrics["\(source)_samples"] = sampleCounts[source] ?? 0
            }
            try? appendEvent(metrics)
            try? synchronizeTranscript()
            try? jsonl?.close()
            jsonl = nil

            // 7: disposition, then the marker goes away — R5's precondition for
            // the session becoming eligible to transfer at all.
            stampActive(phase: "complete", directory: directory, sessionID: identifier)
            try? FileManager.default.removeItem(at: directory.appendingPathComponent(".active"))

            closeReport = SessionCloseReport(
                sessionDirectory: directory,
                nearSamples: nearSamples,
                droppedFrames: dropped + undelivered,
                discontinuities: breaks,
                cleanClose: cleanClose,
                errors: errors
            )
        }
        return closeReport ?? SessionCloseReport(
            sessionDirectory: sessionDirectory ?? recordingsRoot,
            nearSamples: 0,
            droppedFrames: 0,
            discontinuities: 0,
            cleanClose: false,
            errors: ["stop_without_start"]
        )
    }

    private var closeReport: SessionCloseReport?

    // MARK: - Internals

    private func drainPendingFrames() {
        bufferLock.lock()
        let batch = pendingFrames
        pendingFrames.removeAll(keepingCapacity: true)
        bufferLock.unlock()
        guard !batch.isEmpty, let wav else { return }
        for frame in batch {
            do {
                try wav.append(frame.samples)
            } catch let error as SessionWriterError {
                errors.append(error.code)
                emitError(code: error.code, recoverable: false)
                return
            } catch {
                errors.append("wav_write_failed")
                return
            }
        }
    }

    private func recordDiscontinuity(_ discontinuity: Discontinuity) {
        guard let identifier = sessionID else { return }
        // Carried as a `warning`, a type the contract already declares, rather
        // than inventing an event name a reader would be required to ignore.
        try? appendEvent([
            "type": "warning",
            "schema_version": 1,
            "session_id": identifier,
            "timestamp": IOSSessionWriter.iso8601(now()),
            "elapsed": elapsedSeconds(),
            "code": "audio_discontinuity",
            "text": "Capture continuity broke (\(discontinuity.reason.rawValue)); audio after this point is a new epoch.",
            "epoch": discontinuity.epoch,
            "previous_epoch": discontinuity.previousEpoch,
            "reason": discontinuity.reason.rawValue,
            "estimated_lost_samples": discontinuity.estimatedLostSamples ?? NSNull(),
        ])
    }

    private func emitError(code: String, recoverable: Bool) {
        guard let identifier = sessionID else { return }
        try? appendEvent([
            "type": "error",
            "schema_version": 1,
            "session_id": identifier,
            "timestamp": IOSSessionWriter.iso8601(now()),
            "elapsed": elapsedSeconds(),
            "code": code,
            "text": "Session writer reported \(code).",
            "recoverable": recoverable,
        ])
    }

    private func elapsedSeconds() -> Int {
        guard let startedAt else { return 0 }
        return Int(now().timeIntervalSince(startedAt).rounded(.down))
    }

    private func appendEvent(_ event: [String: Any]) throws {
        guard let jsonl else {
            throw SessionWriterError.writeFailed(code: "jsonl_not_open", detail: "transcript.jsonl")
        }
        let data = try JSONSerialization.data(withJSONObject: event, options: [.sortedKeys, .withoutEscapingSlashes])
        do {
            try jsonl.write(contentsOf: data)
            try jsonl.write(contentsOf: Data([0x0A]))
        } catch {
            throw SessionWriterError.writeFailed(code: "jsonl_write_failed", detail: "transcript.jsonl")
        }
    }

    private func synchronizeTranscript() throws {
        guard let jsonl else { return }
        try jsonl.synchronize()
        if fcntl(jsonl.fileDescriptor, F_FULLFSYNC) == -1 && fsync(jsonl.fileDescriptor) == -1 {
            throw SessionWriterError.closeFailed(code: "jsonl_fsync_failed", detail: "transcript.jsonl")
        }
    }

    /// Idempotent, and separate from `makeSessionDirectory` only so the storage
    /// check has somewhere that exists to measure.
    ///
    /// The mapping is the point.  This runs before `start()`'s `do` *and*
    /// before the storage check, so it is the earliest thing in the sequence
    /// that can fail — and an unguarded `try` here handed the caller a raw
    /// `NSCocoaErrorDomain` error (measured: 513, from a parent it could not
    /// write).  That is not a `SessionWriterError` at all, so
    /// `CaptureSessionController`'s catch-all relabelled it
    /// `session_start_failed`, a code `docs/native/session-contract.md` does
    /// not list and explicitly calls one a receiver cannot classify.
    ///
    /// `session_dir_create_failed` rather than a new code: the listed set is
    /// shared with the receiver, and a root that cannot be made is the reason
    /// a session directory cannot exist — the same refusal one level up, not
    /// a different kind of failure.  `detail` carries which directory, so the
    /// two depths stay distinguishable to a reader.
    private func ensureRecordingsRoot() throws {
        do {
            try FileManager.default.createDirectory(
                at: recordingsRoot,
                withIntermediateDirectories: true,
                attributes: RecordingsLocation.directoryAttributes
            )
        } catch {
            throw SessionWriterError.startFailed(
                code: "session_dir_create_failed",
                detail: recordingsRoot.lastPathComponent
            )
        }
    }

    private func makeSessionDirectory(at date: Date) throws -> URL {
        let manager = FileManager.default
        try ensureRecordingsRoot()
        let base = IOSSessionWriter.directoryFormatter.string(from: date)
        var candidate = base
        var suffix = 2
        while manager.fileExists(atPath: recordingsRoot.appendingPathComponent(candidate).path) {
            candidate = "\(base)-\(suffix)"
            suffix += 1
        }
        let directory = recordingsRoot.appendingPathComponent(candidate)
        do {
            // withIntermediateDirectories: false so creation is exclusive — two
            // starts racing must not silently share one directory.
            try manager.createDirectory(
                at: directory,
                withIntermediateDirectories: false,
                attributes: RecordingsLocation.directoryAttributes
            )
        } catch {
            throw SessionWriterError.startFailed(code: "session_dir_create_failed", detail: candidate)
        }
        return directory
    }

    /// R2's declared origin.  `device_id` is present only when it was actually
    /// persisted; see `ProducerIdentity`.
    private func producerPayload() -> [String: Any] {
        var payload: [String: Any] = [
            "kind": producer.kind,
            "platform": producer.platform,
            "app_version": producer.appVersion,
        ]
        if let deviceID = producer.deviceID {
            payload["device_id"] = deviceID
        }
        return payload
    }

    private func writeActiveMarker(phase: String, in directory: URL, sessionID: String) throws {
        var marker: [String: Any] = [
            "pid": ProcessInfo.processInfo.processIdentifier,
            "session_id": sessionID,
            "phase": phase,
        ]
        // R4: a PID is an identity only inside one kernel.  Naming the owner
        // device is what makes a foreign marker "not evaluable" rather than
        // silently answered by a colliding local PID.  R4.1: with no persisted
        // id there is nothing truthful to name, and an invented one would make
        // the marker unevaluable forever, so the key is left out entirely.
        if let deviceID = producer.deviceID {
            marker["owner_device"] = ["kind": producer.kind, "id": deviceID]
        }
        let data = try JSONSerialization.data(withJSONObject: marker, options: [.sortedKeys])
        try data.write(to: directory.appendingPathComponent(".active"), options: .atomic)
    }

    private func stampActive(phase: String, directory: URL, sessionID: String) {
        try? writeActiveMarker(phase: phase, in: directory, sessionID: sessionID)
    }

    private func rollbackFailedStart(directory: URL) {
        wav?.abandon()
        wav = nil
        try? jsonl?.close()
        jsonl = nil
        jsonlURL = nil
        sessionDirectory = nil
        sessionID = nil
        startedAt = nil
        // The directory and its incomplete markers stay: a failed start is
        // evidence, and INV-4 says clean up only what this attempt opened —
        // deleting the tree would also delete the proof of what went wrong.
        try? FileManager.default.removeItem(at: directory.appendingPathComponent(".active"))
    }

    private static let directoryFormatter: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        formatter.locale = Locale(identifier: "en_US_POSIX")
        return formatter
    }()

    private static func iso8601(_ date: Date) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.string(from: date)
    }
}
