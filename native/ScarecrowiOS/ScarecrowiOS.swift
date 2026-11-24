import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

@main
struct ScarecrowiOSApp: App {
    @StateObject private var model: ScarecrowiOSViewModel
    @Environment(\.scenePhase) private var scenePhase

    init() {
        ScarecrowLog.bootstrapForApp("ios")
        let captureDirectory = ScarecrowiOSViewModel.activeCaptureDirectory
        let viewModel: ScarecrowiOSViewModel
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil {
            viewModel = ScarecrowiOSViewModel(
                account: ScarecrowiOSTestHostAccount(),
                microphone: ScarecrowiOSTestHostMicrophone(),
                recorderFactory: ScarecrowiOSTestHostRecorderFactory(),
                uploader: ScarecrowiOSTestHostUploader(),
                fileDirectory: captureDirectory)
        } else {
            viewModel = ScarecrowiOSViewModel(
                account: LiveScarecrowiOSAccountProvider(),
                microphone: LiveScarecrowiOSMicrophoneProvider(),
                recorderFactory: LiveScarecrowiOSAudioRecorderProvider(),
                uploader: LiveScarecrowiOSUploader(),
                backgroundTasks: LiveScarecrowBackgroundTasks(),
                fileDirectory: captureDirectory)
        }
        viewModel.discoverIncompleteCaptureAtLaunch()
        _model = StateObject(wrappedValue: viewModel)
    }

    var body: some Scene {
        WindowGroup {
            ScarecrowiOSContentView(model: model)
                .task { await model.refreshPreflight() }
        }
        .onChange(of: scenePhase) { _, phase in
            // Launch is covered after prepare() in refreshPreflight; the
            // single-flight guard drops a second trigger while one runs.
            if phase == .active {
                model.handleSceneBecameActive()
                model.schedulePendingSaveRecovery()
            } else if phase == .background {
                model.handleSceneDidEnterBackground()
            }
        }
    }
}

@MainActor
private struct ScarecrowiOSTestHostAccount: ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState { .unavailable }
}

@MainActor
private struct ScarecrowiOSTestHostMicrophone: ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState { .unknown }
    func requestAccess() async -> ScarecrowiOSMicrophoneState { .denied }
}

@MainActor
private struct ScarecrowiOSTestHostRecorderFactory: ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        throw ScarecrowCloudError.transport("Test host has no audio recorder")
    }
}

@MainActor
private final class ScarecrowiOSTestHostUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        throw ScarecrowCloudError.transport("Test host cannot upload recordings")
    }
}
