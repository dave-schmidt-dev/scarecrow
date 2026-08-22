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
    @StateObject private var backlog = BacklogViewModel(
        source: UploadQueue(
            uploader: NoTransportConfigured(),
            recordingsRoot: (try? RecordingsLocation.root())
                ?? URL(fileURLWithPath: NSTemporaryDirectory()),
            staging: (try? SessionArchive.stagingRoot())
                ?? URL(fileURLWithPath: NSTemporaryDirectory()),
            onStatus: { _ in }
        )
    )

    var body: some Scene {
        WindowGroup {
            NavigationStack {
                CaptureView(model: sessionModel, capture: capture, backlog: backlog)
            }
            .task { capture.bind(to: sessionModel) }
        }
    }
}
