import Foundation
import SwiftUI

/// Binds the capture stack to SwiftUI.
///
/// The one rule this type exists to enforce: **no disk work and no shutdown wait
/// on the main thread.** `IOSSessionWriter.stop()` blocks its caller until the
/// queue drains and every handle is durably closed — that is correct for the
/// writer and fatal for the UI, which is INV-3 stated one device inward. So
/// start, stop and the launch sweep all run off the main queue and hop back only
/// to publish.
@MainActor
public final class CaptureViewModel: ObservableObject {
    /// Sessions a previous run left marked live.  Published rather than logged:
    /// on a phone the system can kill a background recorder without notice, so
    /// this is an ordinary outcome the user is entitled to see, not a rare
    /// diagnostic.
    @Published public private(set) var interruptedSessions: [InterruptedSession] = []
    @Published public private(set) var lastSessionPath: String?

    private var controller: CaptureSessionController?
    private weak var model: SessionModel?
    private let work = DispatchQueue(label: "dev.zdelta.scarecrow.ios.capture", qos: .userInitiated)

    public init() {}

    public func bind(to model: SessionModel) {
        guard self.model == nil else { return }
        self.model = model
        sweepPreviousSessions()
    }

    public func start() {
        guard controller == nil, let model else { return }
        let root: URL
        do {
            root = try RecordingsLocation.root()
        } catch {
            model.markDegraded("Could not open the recordings folder on this device.")
            return
        }
        let engine = AVAudioCaptureEngine()
        let controller = CaptureSessionController(
            recordingsRoot: root,
            producer: ProducerIdentity(
                deviceID: DeviceIdentity.stableID(),
                platform: "iOS \(ProcessInfo.processInfo.operatingSystemVersionString)",
                appVersion: Bundle.main.shortVersionAndBuild
            ),
            engine: engine,
            requestPermission: { completion in
                AVAudioCaptureEngine.requestPermission(completion)
            },
            onStatus: { [weak self] notice in
                Task { @MainActor in self?.apply(notice) }
            }
        )
        self.controller = controller
        model.startRecording()
        work.async { controller.start() }
    }

    public func stop() {
        guard let controller, let model else { return }
        self.controller = nil
        model.stopRecording()
        work.async { [weak self] in
            let report = controller.stop()
            Task { @MainActor in
                self?.finish(report)
            }
        }
    }

    private func finish(_ report: SessionCloseReport?) {
        guard let model else { return }
        guard let report else {
            model.markIdle()
            return
        }
        lastSessionPath = report.sessionDirectory.lastPathComponent
        if report.isTransferable {
            model.finishPostProcessing()
        } else {
            // An unclean close is not hidden behind a success state: the session
            // is on disk and readable, but it is incomplete and says so.
            model.markDegraded(
                "Session saved as incomplete (\(report.errors.joined(separator: ", "))). "
                    + "It will transfer as incomplete rather than be repaired."
            )
        }
    }

    private func apply(_ notice: CaptureNotice) {
        guard let model else { return }
        switch notice.severity {
        case .failure:
            model.markDegraded(notice.text)
        default:
            model.updateStatus(notice.text, severity: notice.severity)
        }
    }

    private func sweepPreviousSessions() {
        work.async { [weak self] in
            guard let root = try? RecordingsLocation.root() else { return }
            let reclaimed = SessionRecovery.sweep(recordingsRoot: root)
            guard !reclaimed.isEmpty else { return }
            Task { @MainActor in
                self?.interruptedSessions = reclaimed
                self?.model?.updateStatus(
                    "\(reclaimed.count) earlier session\(reclaimed.count == 1 ? "" : "s") "
                        + "ended without closing and are kept as incomplete.",
                    severity: .warning
                )
            }
        }
    }
}

extension Bundle {
    var shortVersionAndBuild: String {
        let short = infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
        let build = infoDictionary?["CFBundleVersion"] as? String ?? "0"
        return "\(short) (\(build))"
    }
}
