import SwiftUI

/// The iPhone capture client.  Under the settled v1 boundary the phone is its
/// own producer: it records a complete, conforming session directory on-device
/// and transfers it to the Mac only after a durable close.  It carries no
/// transcription stack, no Process Tap, and no system-audio source.
@main
struct ScarecrowiOSApp: App {
    @StateObject private var sessionModel = SessionModel()
    @StateObject private var capture = CaptureViewModel()

    var body: some Scene {
        WindowGroup {
            CaptureView(model: sessionModel, capture: capture)
                .task { capture.bind(to: sessionModel) }
        }
    }
}
