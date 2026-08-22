import Foundation
import SwiftUI
import UIKit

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
    private var unlockObserver: NSObjectProtocol?

    public init() {}

    deinit {
        if let unlockObserver { NotificationCenter.default.removeObserver(unlockObserver) }
    }

    public func bind(to model: SessionModel) {
        guard self.model == nil else { return }
        self.model = model
        sweepPreviousSessions()
        // A sweep that deferred has to have something that comes back for it.
        // Without this the deferral is resolved by the next cold launch — the
        // session stays held and mislabelled for however long the app happens
        // to keep running, and "it fixes itself eventually" is doing the work
        // that a stated trigger should.
        unlockObserver = NotificationCenter.default.addObserver(
            forName: UIApplication.protectedDataDidBecomeAvailableNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.sweepPreviousSessions() }
        }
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
        // Read here, on the main actor, because `isProtectedDataAvailable` is
        // isolated to it and the sweep itself must not run here (INV-3).  A
        // snapshot is honest for the one use it has: the predicate is only
        // consulted after a read has already failed, and under
        // `completeUntilFirstUserAuthentication` a lock arriving between this
        // line and that read cannot turn a readable file into an unreadable
        // one.  The transition this snapshot could miss runs the other way,
        // and the unlock notification is what covers it.
        let protectedDataAvailable = UIApplication.shared.isProtectedDataAvailable
        work.async { [weak self] in
            // Note the root is *resolved inside* the sweep rather than before
            // it.  Failing to open the container is a condition about every
            // session on the phone, and this codepath used to answer it with a
            // bare `return`.
            let swept = SessionRecovery.sweep(
                resolveRoot: { try RecordingsLocation.root() },
                protectedDataAvailable: { protectedDataAvailable }
            )
            Task { @MainActor in self?.publish(swept) }
        }
    }

    private func publish(_ swept: SweepResult) {
        let result = SweepPresentation.merge(
            existing: interruptedSessions,
            reclaimed: swept.sessions,
            root: swept.root
        )
        interruptedSessions = result.sessions
        guard let status = result.status else { return }
        model?.updateStatus(status, severity: result.severity)
    }

}

extension Bundle {
    var shortVersionAndBuild: String {
        let short = infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
        let build = infoDictionary?["CFBundleVersion"] as? String ?? "0"
        return "\(short) (\(build))"
    }
}
