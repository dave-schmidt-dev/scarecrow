import SwiftUI
import UIKit

/// The iPhone capture client.  Under the settled v1 boundary the phone is its
/// own producer: it records a complete, conforming session directory on-device
/// and transfers it to the Mac only after a durable close.  It carries no
/// transcription stack, no Process Tap, and no system-audio source.
@main
struct ScarecrowiOSApp: App {
    @StateObject private var sessionModel = SessionModel()
    @StateObject private var capture = CaptureViewModel()
    /// Built against `NoTransportConfigured` when this build carries no CloudKit
    /// container.  That is not a placeholder for this screen — it is its primary
    /// case.  A phone that has never transferred anything is a phone where every
    /// session is waiting, which is the one that fills up.
    @StateObject private var backlog = BacklogViewModel(source: ScarecrowiOSApp.catalogSource())

    /// Created here rather than by either end, because neither end can create
    /// it: the queue and the uploader are built inside a stored-property
    /// initialiser, before any view model exists, and the view model is built
    /// from the queue.  One `static let` above both is the only point they can
    /// share, and it has to be a `let` on the type so `catalogSource()` — a
    /// static, called during initialisation — can reach it.
    static let activity = TransferActivity()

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
            uploader: uploader(staging: staging),
            recordingsRoot: root,
            staging: staging,
            onStatus: { activity.record($0) }
        )
    }

    /// The real transport when this build has a container, and the honest
    /// refusal when it does not.
    ///
    /// The branch is on the *identifier*, never on a try: there is no failing
    /// gracefully out of `CKContainer(identifier:)` with an id the entitlements
    /// do not carry, because it crashes rather than returning nil.  So the only
    /// safe shape is to not call it — which means the decision has to happen
    /// here, above the facade, and not inside it.
    private static func uploader(staging: URL) -> any SessionUploading {
        guard let container = CloudKitAvailability.containerIdentifier() else {
            return NoTransportConfigured()
        }
        // T9's manifest carries `device_id`.  An empty one would be a field that
        // reads like a fact, so a phone that could not persist an identity does
        // not transfer -- and says which of the two reasons it is, because
        // "finish setting up iCloud" is not advice that fixes this one.
        guard let deviceID = DeviceIdentity.stableID() else {
            return NoTransportConfigured(
                reason: "This phone could not save a stable identity, so transfers are paused."
            )
        }
        NetworkCost.shared.start()
        return SessionUploader(
            transport: CloudKitChunkTransport(
                database: CKDatabaseFacade(containerIdentifier: container),
                deviceID: deviceID,
                scratch: staging
            ),
            staging: staging,
            isExpensivePath: { NetworkCost.shared.isExpensive },
            protectedDataAvailable: { UIApplication.shared.isProtectedDataAvailable },
            onStatus: { activity.record($0) }
        )
    }

    var body: some Scene {
        WindowGroup {
            NavigationStack {
                CaptureView(model: sessionModel, capture: capture, backlog: backlog)
            }
            .task {
                capture.bind(to: sessionModel)
                backlog.observe(ScarecrowiOSApp.activity)
                await backlog.refresh()
            }
        }
    }
}
