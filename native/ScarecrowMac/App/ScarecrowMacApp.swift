import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// Keeps recorder ownership independent from the lifetime of its SwiftUI window.
public enum ScarecrowMacQuitPolicy {
    public static func requiresConfirmation(state: ScarecrowBridgeRuntimeState) -> Bool {
        switch state {
        case .recording, .paused, .processing:
            return true
        case .idle, .stopped, .discarded, .error:
            return false
        }
    }
}

@MainActor
public final class ScarecrowMacApplicationDelegate: NSObject, NSApplicationDelegate {
    private weak var recorder: ScarecrowLocalRecorderViewModel?

    // NSApplicationDelegateAdaptor instantiates the delegate through init().
    override public init() {
        super.init()
    }

    public convenience init(recorder: ScarecrowLocalRecorderViewModel?) {
        self.init()
        self.recorder = recorder
    }

    public func configure(recorder: ScarecrowLocalRecorderViewModel) {
        self.recorder = recorder
    }

    public func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    public func applicationShouldHandleReopen(
        _ sender: NSApplication,
        hasVisibleWindows flag: Bool
    ) -> Bool {
        guard !flag else { return true }
        sender.activate(ignoringOtherApps: true)
        sender.windows.first?.makeKeyAndOrderFront(nil)
        return true
    }

    public func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let recorder,
              ScarecrowMacQuitPolicy.requiresConfirmation(state: recorder.runtimeState)
        else {
            return .terminateNow
        }

        let alert = NSAlert()
        alert.messageText = "Quit Scarecrow?"
        alert.informativeText = "Quitting now stops the recorder."
        alert.addButton(withTitle: "Cancel")
        alert.addButton(withTitle: "Quit")
        return alert.runModal() == .alertSecondButtonReturn ? .terminateNow : .terminateCancel
    }

    public func applicationWillTerminate(_ notification: Notification) {
        recorder?.disconnect()
        ScarecrowLog.shared.info(ScarecrowLogCategory.ui, "scarecrow mac terminating")
        // The last lines before quit are the ones a support question needs.
        ScarecrowLog.shared.flush()
    }
}

@main
struct ScarecrowMacApp: App {
    @StateObject private var recorder: ScarecrowLocalRecorderViewModel
    @NSApplicationDelegateAdaptor(ScarecrowMacApplicationDelegate.self)
    private var applicationDelegate

    init() {
        // INFO flushes at once on the Mac: a stuck Start or a crash must not
        // leave its lifecycle lines in an unwritten 8 KB buffer.
        ScarecrowLog.bootstrapForApp("mac", flushLevel: .info)
        let recordingsDirectory = ScarecrowMacLibraryLocation.resolve()
        let recorder = ScarecrowLocalRecorderViewModel(
            bridge: ScarecrowBridgeClient(
                socketPath: ScarecrowBridgeConfiguration.socketPath(),
                environment: ScarecrowBridgeConfiguration.environment(
                    byInjectingRecordingsDirectory: recordingsDirectory,
                    into: ProcessInfo.processInfo.environment)),
            recordingDefaults: .standard)
        _recorder = StateObject(wrappedValue: recorder)
    }

    var body: some Scene {
        Window("Scarecrow", id: "main") {
            if NSClassFromString("XCTestCase") != nil {
                Text("Scarecrow Mac test host")
                    .accessibilityIdentifier("mac-test-host")
            } else {
                ScarecrowMacContentView(model: recorder, loadsLibraryAtLaunch: true)
                    // The adaptor's delegate is only reliable once the scene
                    // is live; configure is idempotent across window reopens.
                    .onAppear { applicationDelegate.configure(recorder: recorder) }
            }
        }
        .windowStyle(.hiddenTitleBar)
        .commands {
            ScarecrowMacRecordingCommands(recorder: recorder)
            CommandGroup(replacing: .help) {
                Button("Show Logs in Finder") { ScarecrowMacDiagnostics.showLogsInFinder() }
                Button("Copy Diagnostics") {
                    ScarecrowMacDiagnostics.copy(
                        ScarecrowMacDiagnostics.report(ScarecrowMacDiagnostics.snapshot(of: recorder)))
                }
            }
        }
    }
}
