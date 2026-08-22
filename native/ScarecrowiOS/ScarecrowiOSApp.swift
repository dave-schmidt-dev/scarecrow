import SwiftUI

/// The iPhone capture client.  Under the settled v1 boundary the phone is its
/// own producer: it records a complete, conforming session directory on-device
/// and transfers it to the Mac only after a durable close.  It carries no
/// transcription stack, no Process Tap, and no system-audio source.
@main
struct ScarecrowiOSApp: App {
    @StateObject private var sessionModel = SessionModel()
    @StateObject private var capture = CaptureViewModel()
    /// Built against `NoTransportConfigured` because there is no CloudKit
    /// entitlement yet.  That is not a placeholder for this screen — it is its
    /// primary case.  A phone that has never transferred anything is a phone
    /// where every session is waiting, which is the one that fills up.
    @StateObject private var backlog = BacklogViewModel(source: ScarecrowiOSApp.catalogSource())

    /// `nil` rather than a working stand-in when the container cannot be opened.
    ///
    /// Substituting a temporary directory would make the listing *succeed* and
    /// the screen report an empty phone — and it would put `queue.json`, the
    /// stuck reasons and the orphan entries somewhere iOS may purge while the
    /// app is not running, which is the one property the orphan ledger depends
    /// on. Staging is outside the recordings root precisely so it outlives a
    /// session; a purgeable substitute gives that up silently.
    private static func catalogSource() -> (any SessionCatalogSource)? {
        guard let root = try? RecordingsLocation.root(),
              let staging = try? SessionArchive.stagingRoot()
        else { return nil }
        return UploadQueue(
            uploader: NoTransportConfigured(),
            recordingsRoot: root,
            staging: staging,
            onStatus: { _ in }
        )
    }

    var body: some Scene {
        WindowGroup {
            NavigationStack {
                CaptureView(model: sessionModel, capture: capture, backlog: backlog)
            }
            .task { capture.bind(to: sessionModel) }
        }
    }
}
