import SwiftUI

@main
struct ScarecrowMacApp: App {
    @StateObject private var sessionModel = SessionModel()

    var body: some Scene {
        Window("Scarecrow Session", id: "session") {
            SessionView(model: sessionModel)
        }
        .defaultSize(width: 640, height: 420)

        MenuBarExtra("Scarecrow", systemImage: "waveform") {
            MenuBarStatusView(model: sessionModel)
        }

        Settings {
            SettingsView(model: sessionModel)
        }
    }
}
