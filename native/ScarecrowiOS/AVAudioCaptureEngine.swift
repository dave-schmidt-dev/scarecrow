import AVFoundation
import Foundation

/// The AVFoundation half of capture, and the only part of the iOS client that a
/// simulator cannot honestly exercise.
///
/// It is deliberately thin and branch-free: it configures the session, forwards
/// notifications as `CaptureEvent`s, and converts buffers. Every decision about
/// what those events *mean* lives in `CaptureCoordinator`, which is testable.
/// If logic accumulates here, it accumulates in the one place no test can reach.
public final class AVAudioCaptureEngine: NSObject, CaptureEngine {
    public var onSamples: (([Int16], UInt64) -> Void)?
    public var onEvent: ((CaptureEvent) -> Void)?

    private let engine = AVAudioEngine()
    private var converter: PCMConverter?
    private var currentInputUID: String?
    private var isTapped = false

    public override init() {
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
        let center = NotificationCenter.default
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

    @objc private func handleInterruption(_ notification: Notification) {
        guard let raw = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: raw)
        else { return }
        switch type {
        case .began:
            onEvent?(.interruptionBegan)
        case .ended:
            let options = (notification.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt)
                .map(AVAudioSession.InterruptionOptions.init(rawValue:)) ?? []
            // The system tells us whether it is safe to take the input back. It
            // is not a suggestion; resuming without it fails silently.
            onEvent?(.interruptionEnded(shouldResume: options.contains(.shouldResume)))
        @unknown default:
            break
        }
    }

    @objc private func handleRouteChange(_ notification: Notification) {
        let uid = AVAudioSession.sharedInstance().currentRoute.inputs.first?.uid
        let inputChanged = uid != currentInputUID
        currentInputUID = uid
        onEvent?(.routeChanged(inputChanged: inputChanged))
    }

    @objc private func handleMediaServicesReset() {
        // Every audio object this process holds is now invalid, including the
        // engine and the session configuration. Nothing here is salvageable.
        isTapped = false
        converter = nil
        onEvent?(.mediaServicesWereReset)
    }
}
