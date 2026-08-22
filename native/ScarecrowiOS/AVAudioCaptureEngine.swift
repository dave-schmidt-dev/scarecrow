import AVFoundation
import Foundation

/// The AVFoundation half of capture, and the only part of the iOS client that a
/// simulator cannot honestly exercise.
///
/// It is deliberately thin and branch-free: it configures the session, forwards
/// notifications as `CaptureEvent`s, and converts buffers. Every decision about
/// what those events *mean* lives in `CaptureCoordinator`, which is testable.
/// If logic accumulates here, it accumulates in the one place no test can reach.
///
/// That was more true than intended: until `AVAudioCaptureEngineTests`, this
/// file was not compiled into the test target at all, so "cannot be honestly
/// exercised" covered the whole file rather than the part that needs a
/// microphone. Two decisions -- what an interruption notification means, and
/// whether a route change is a discontinuity -- had settled here despite being
/// functions of a dictionary and of two strings. They are now `static` and
/// tested; `start`, `stop` and `deliver` are the part that genuinely needs a
/// device, and they are what is left.
public final class AVAudioCaptureEngine: NSObject, CaptureEngine {
    public var onSamples: (([Int16], UInt64) -> Void)?
    public var onEvent: ((CaptureEvent) -> Void)?

    private let engine = AVAudioEngine()
    private var converter: PCMConverter?
    private var currentInputUID: String?
    private var isTapped = false
    private let notificationCenter: NotificationCenter

    /// The centre is a parameter only so a test can post to one nothing else in
    /// the process is listening to.  Production never passes it, and the one
    /// test that does not pass it is the only one that can catch this default
    /// being wrong.
    public init(notificationCenter: NotificationCenter = .default) {
        self.notificationCenter = notificationCenter
        super.init()
        observeSessionNotifications()
    }

    /// Asks for the microphone. iOS 17 moved this from `AVAudioSession` to
    /// `AVAudioApplication`; the old spelling still compiles but is deprecated.
    public static func requestPermission(_ completion: @escaping (Bool) -> Void) {
        AVAudioApplication.requestRecordPermission { granted in
            completion(granted)
        }
    }

    public func start() throws {
        let session = AVAudioSession.sharedInstance()
        // `.record` rather than `.playAndRecord`: this app never plays audio, and
        // asking for playback would make it duck or interrupt whatever the user
        // is listening to during their own meeting.
        //
        // `.measurement` disables the system's automatic gain control and EQ. For
        // a transcription source that is the right trade: the speech stack does
        // its own conditioning, and AGC pumping on a quiet room is a distortion
        // the model then has to see through. It also costs some perceived
        // loudness, which is why it is stated here rather than assumed.
        try session.setCategory(.record, mode: .measurement, options: [])
        try session.setActive(true, options: .notifyOthersOnDeactivation)

        let input = engine.inputNode
        let inputFormat = input.outputFormat(forBus: 0)
        guard inputFormat.sampleRate > 0, let converter = PCMConverter(inputFormat: inputFormat) else {
            throw SessionWriterError.startFailed(code: "capture_format_unavailable", detail: "input")
        }
        self.converter = converter
        currentInputUID = session.currentRoute.inputs.first?.uid

        if isTapped {
            input.removeTap(onBus: 0)
            isTapped = false
        }
        input.installTap(onBus: 0, bufferSize: 1_024, format: inputFormat) { [weak self] buffer, time in
            self?.deliver(buffer: buffer, at: time)
        }
        isTapped = true

        engine.prepare()
        try engine.start()
    }

    public func stop() {
        if isTapped {
            engine.inputNode.removeTap(onBus: 0)
            isTapped = false
        }
        if engine.isRunning {
            engine.stop()
        }
        // The resampler is still holding the last fraction of a second. Ask for
        // it before the converter is discarded, or the tail of every session
        // quietly disappears.
        if let converter, let tail = try? converter.drain(), !tail.isEmpty {
            onSamples?(tail, 0)
        }
        converter = nil
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func deliver(buffer: AVAudioPCMBuffer, at time: AVAudioTime) {
        guard let converter else { return }
        // This runs on a real-time audio thread. Conversion and the writer's
        // bounded enqueue are all it does; no file I/O, no logging, no waiting.
        guard let samples = try? converter.convert(buffer), !samples.isEmpty else { return }
        let seconds = AVAudioTime.seconds(forHostTime: time.hostTime)
        onSamples?(samples, UInt64(max(0, seconds) * 1_000_000_000))
    }

    // MARK: - Notifications

    private func observeSessionNotifications() {
        let center = notificationCenter
        center.addObserver(
            self,
            selector: #selector(handleInterruption(_:)),
            name: AVAudioSession.interruptionNotification,
            object: nil
        )
        center.addObserver(
            self,
            selector: #selector(handleRouteChange(_:)),
            name: AVAudioSession.routeChangeNotification,
            object: nil
        )
        center.addObserver(
            self,
            selector: #selector(handleMediaServicesReset),
            name: AVAudioSession.mediaServicesWereResetNotification,
            object: nil
        )
    }

    /// What an interruption notification means, as a function of its `userInfo`.
    ///
    /// Lifted out of the handler because it is a decision, and this class's own
    /// premise is that decisions do not live here — it is the one place no test
    /// can reach, and a decision about a dictionary never needed a microphone.
    ///
    /// `nil` is "this notification says nothing we can act on", which is
    /// deliberately not an event: inventing `.began` for an unreadable
    /// notification would stop a capture that may be fine, and inventing
    /// `.ended` would resume one that is not.
    static func interruptionEvent(from userInfo: [AnyHashable: Any]?) -> CaptureEvent? {
        guard let raw = userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw)
        else { return nil }
        switch type {
        case .began:
            return .interruptionBegan
        case .ended:
            let options = (userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt)
                .map(AVAudioSession.InterruptionOptions.init(rawValue:)) ?? []
            // The system tells us whether it is safe to take the input back. It
            // is not a suggestion; resuming without it fails silently, so absent
            // options must read as "no" rather than as "probably".
            return .interruptionEnded(shouldResume: options.contains(.shouldResume))
        @unknown default:
            return nil
        }
    }

    /// Whether a route change is a break in capture continuity, which is the
    /// only thing `.routeChanged` claims.
    ///
    /// `isCapturing` is the part that was missing.  `start()` sets the category
    /// and activates the session, and both of those post a route change before
    /// any tap exists; `stop()` deactivates and posts another after the tap is
    /// gone.  The event those produce claims capture continuity broke, and when
    /// nothing is being captured that claim is not false, it is meaningless --
    /// so the honest answer is no event, not `inputChanged: false`.
    ///
    /// `CaptureCoordinator` happens to absorb these today: its `default` arm
    /// returns no actions for a route change outside `.recording`, and the
    /// controller releases its lock across `engine.start()`, so a notification
    /// posted during `setActive(true)` reaches the coordinator before
    /// `.engineStarted` moves it there.  That is a property of two types this
    /// one does not own and of a delivery order nothing guarantees.  The reason
    /// to answer correctly here is that this is where the question is asked.
    static func routeChangeEvent(previousInputUID: String?,
                                 currentInputUID: String?,
                                 isCapturing: Bool) -> CaptureEvent? {
        guard isCapturing else { return nil }
        return .routeChanged(inputChanged: currentInputUID != previousInputUID)
    }

    @objc private func handleInterruption(_ notification: Notification) {
        guard let event = Self.interruptionEvent(from: notification.userInfo) else { return }
        onEvent?(event)
    }

    @objc private func handleRouteChange(_ notification: Notification) {
        let uid = AVAudioSession.sharedInstance().currentRoute.inputs.first?.uid
        let event = Self.routeChangeEvent(previousInputUID: currentInputUID,
                                          currentInputUID: uid,
                                          isCapturing: isTapped)
        // Updated whether or not it is reported: the baseline has to track the
        // real route even across the stretches we stay quiet about, or the first
        // change after capture starts is measured against a stale one.
        currentInputUID = uid
        guard let event else { return }
        onEvent?(event)
    }

    @objc private func handleMediaServicesReset() {
        // Every audio object this process holds is now invalid, including the
        // engine and the session configuration. Nothing here is salvageable.
        isTapped = false
        converter = nil
        onEvent?(.mediaServicesWereReset)
    }
}
