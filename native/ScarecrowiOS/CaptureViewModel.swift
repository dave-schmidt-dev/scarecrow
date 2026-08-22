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
            guard let root = try? RecordingsLocation.root() else { return }
            let reclaimed = SessionRecovery.sweep(
                recordingsRoot: root,
                protectedDataAvailable: { protectedDataAvailable }
            )
            Task { @MainActor in self?.publish(reclaimed) }
        }
    }

    /// Merges a sweep's findings into what is already on screen.
    ///
    /// Merged rather than replaced because a sweep that runs again after unlock
    /// finds *only* what was deferred — everything else had its marker removed
    /// the first time and is no longer discoverable. Replacing would erase the
    /// earlier findings the second the phone unlocked. Deferred entries are
    /// dropped from the carried set first, so a session that has since resolved
    /// appears once, under its real disposition.
    private func publish(_ reclaimed: [InterruptedSession]) {
        let carried = interruptedSessions.filter { $0.disposition != .deferredUntilUnlock }
        let merged = (carried + reclaimed).sorted { $0.sessionID > $1.sessionID }
        interruptedSessions = merged
        guard !merged.isEmpty else { return }

        let deferred = merged.filter { $0.disposition == .deferredUntilUnlock }.count
        // Nothing here is wrong, so nothing here is a warning. The status line
        // is the only channel this app has for a condition the user must act
        // on, and spending it on a phone that has simply not been unlocked
        // teaches people to read past it.
        if deferred == merged.count {
            model?.updateStatus(
                "\(merged.count) earlier session\(merged.count == 1 ? "" : "s") "
                    + "cannot be read until this phone is unlocked. Nothing was changed.",
                severity: .neutral
            )
            return
        }
        let closed = merged.count - deferred
        var text = "\(closed) earlier session\(closed == 1 ? "" : "s") "
            + "ended without closing and \(closed == 1 ? "is" : "are") kept as incomplete."
        if deferred > 0 {
            text += " \(deferred) more cannot be read until this phone is unlocked."
        }
        model?.updateStatus(text, severity: .warning)
    }
}

extension Bundle {
    var shortVersionAndBuild: String {
        let short = infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
        let build = infoDictionary?["CFBundleVersion"] as? String ?? "0"
        return "\(short) (\(build))"
    }
}
