import AVFoundation
import CloudKit
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI

public enum ScarecrowiOSAccountState: Equatable, Sendable {
    case checking
    case available
    case unavailable
}

public enum ScarecrowiOSMicrophoneState: Equatable, Sendable {
    case unknown
    case authorized
    case denied
}

public enum ScarecrowiOSCaptureState: Equatable, Sendable {
    case idle
    case recording
    case uploading
    case success(sessionID: String)
    case failure(message: String)
}

@MainActor
public protocol ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState
}

@MainActor
public protocol ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState
    func requestAccess() async -> ScarecrowiOSMicrophoneState
}

@MainActor
public protocol ScarecrowiOSAudioRecording: AnyObject {
    var isRecording: Bool { get }
    func start() throws
    func stop()
}

@MainActor
public protocol ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording
}

@MainActor
public protocol ScarecrowiOSUploadProviding: AnyObject, Sendable {
    @MainActor
    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult
}

@MainActor
public final class ScarecrowiOSViewModel: ObservableObject {
    public static let maximumRecordingSeconds: TimeInterval = 30

    @Published public private(set) var accountState: ScarecrowiOSAccountState = .checking
    @Published public private(set) var microphoneState: ScarecrowiOSMicrophoneState = .unknown
    @Published public private(set) var captureState: ScarecrowiOSCaptureState = .idle
    @Published public private(set) var progress: ScarecrowProgress?
    @Published public private(set) var elapsedSeconds: TimeInterval = 0
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var canRetry = false

    private let account: any ScarecrowiOSAccountProviding
    private let microphone: any ScarecrowiOSMicrophoneProviding
    private let recorderFactory: any ScarecrowiOSAudioRecorderProviding
    private let uploader: any ScarecrowiOSUploadProviding
    private let fileDirectory: URL
    private let sessionIDProvider: () -> String
    private let dateProvider: () -> Date
    private var recorder: (any ScarecrowiOSAudioRecording)?
    private var recordingURL: URL?
    private var pendingUpload: PendingUpload?
    private var hardStopTask: Task<Void, Never>?
    private var recordingStartedAt: Date?

    private struct PendingUpload {
        let sessionID: String
        let createdAt: Date
        let audioURL: URL
        let manifestURL: URL
        let byteCount: Int64
        let audioSHA256: String
    }

    public init(
        account: any ScarecrowiOSAccountProviding,
        microphone: any ScarecrowiOSMicrophoneProviding,
        recorderFactory: any ScarecrowiOSAudioRecorderProviding,
        uploader: any ScarecrowiOSUploadProviding,
        fileDirectory: URL = FileManager.default.temporaryDirectory,
        sessionIDProvider: @escaping () -> String = { UUID().uuidString.lowercased() },
        dateProvider: @escaping () -> Date = Date.init
    ) {
        self.account = account
        self.microphone = microphone
        self.recorderFactory = recorderFactory
        self.uploader = uploader
        self.fileDirectory = fileDirectory
        self.sessionIDProvider = sessionIDProvider
        self.dateProvider = dateProvider
    }

    public var isReadyToRecord: Bool {
        accountState == .available && microphoneState == .authorized && captureState == .idle
    }

    public func refreshPreflight() async {
        accountState = .checking
        accountState = await account.accountState()
        microphoneState = microphone.currentState()
        if captureState == .failure(message: errorMessage ?? "") {
            captureState = .idle
        }
    }

    public func requestMicrophoneAccess() async {
        microphoneState = await microphone.requestAccess()
        if microphoneState == .denied {
            showFailure("Microphone access is denied. Enable it in Settings, then try again.", retry: false)
        } else if captureState == .failure(message: errorMessage ?? "") {
            clearFailure()
        }
    }

    public func startRecording() {
        guard accountState == .available else {
            showFailure("Sign in to iCloud before recording.", retry: false)
            return
        }
        guard microphoneState == .authorized else {
            showFailure("Microphone access is required. Use Allow Microphone, then try again.", retry: false)
            return
        }
        guard captureState == .idle else { return }

        do {
            try FileManager.default.createDirectory(at: fileDirectory, withIntermediateDirectories: true)
            let sessionID = sessionIDProvider()
            let url = fileDirectory.appendingPathComponent("scarecrow-\(sessionID).wav")
            let newRecorder = try recorderFactory.makeRecorder(at: url)
            try newRecorder.start()
            recorder = newRecorder
            recordingURL = url
            recordingStartedAt = dateProvider()
            elapsedSeconds = 0
            errorMessage = nil
            canRetry = false
            captureState = .recording
            scheduleHardStop()
        } catch {
            showFailure("Could not start recording: \(error.localizedDescription)", retry: false)
        }
    }

    public func stopRecordingAndUpload() async {
        guard captureState == .recording, let recorder, let recordingURL, let startedAt = recordingStartedAt else {
            return
        }
        hardStopTask?.cancel()
        hardStopTask = nil

        // stop() is intentionally followed by releasing the recorder before any
        // read/hash or CloudKit asset construction. This closes the WAV first.
        recorder.stop()
        self.recorder = nil
        recordingStartedAt = nil
        elapsedSeconds = min(dateProvider().timeIntervalSince(startedAt), Self.maximumRecordingSeconds)

        do {
            let audioData = try Data(contentsOf: recordingURL, options: .mappedIfSafe)
            guard !audioData.isEmpty else {
                throw ScarecrowCloudError.invalidRecord("recording produced no bytes")
            }
            let byteCount = Int64(audioData.count)
            let digest = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()
            let sessionID = recordingURL.deletingPathExtension().lastPathComponent.replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
            let pending = PendingUpload(
                sessionID: sessionID,
                createdAt: startedAt,
                audioURL: recordingURL,
                manifestURL: recordingURL.deletingPathExtension().appendingPathExtension("json"),
                byteCount: byteCount,
                audioSHA256: digest)
            pendingUpload = pending
            await upload(pending)
        } catch {
            showFailure("Recording could not be closed and prepared: \(error.localizedDescription)", retry: false)
        }
    }

    public func retryUpload() async {
        guard let pendingUpload else { return }
        guard accountState == .available else {
            await refreshPreflight()
            guard accountState == .available else {
                showFailure("Sign in to iCloud before retrying this upload.", retry: true)
                return
            }
            return await retryUpload()
        }
        await upload(pendingUpload)
    }

    /// Test seam for the fixed 30-second limit; the production timer calls the same path.
    public func hardStopNowForTesting() async {
        guard captureState == .recording else { return }
        await stopRecordingAndUpload()
    }

    private func scheduleHardStop() {
        hardStopTask?.cancel()
        hardStopTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .seconds(Self.maximumRecordingSeconds))
                guard !Task.isCancelled else { return }
                await self?.hardStopNowForTesting()
            } catch {
                return
            }
        }
    }

    private func upload(_ pending: PendingUpload) async {
        captureState = .uploading
        errorMessage = nil
        canRetry = false
        do {
            let result = try await uploader.upload(
                sessionID: pending.sessionID,
                createdAt: pending.createdAt,
                audioURL: pending.audioURL,
                manifestURL: pending.manifestURL,
                byteCount: pending.byteCount,
                audioSHA256: pending.audioSHA256,
                onProgress: { [weak self] update in
                    MainActor.assumeIsolated {
                        self?.progress = update
                    }
                })
            progress = .init(phase: .complete, message: "Upload complete", fraction: 1)
            captureState = .success(sessionID: result.sessionID)
            pendingUpload = nil
        } catch {
            showFailure("Upload failed: \(error.localizedDescription)", retry: true)
        }
    }

    private func showFailure(_ message: String, retry: Bool) {
        errorMessage = message
        canRetry = retry
        captureState = .failure(message: message)
    }

    private func clearFailure() {
        errorMessage = nil
        canRetry = false
        captureState = .idle
    }
}

@MainActor
public final class LiveScarecrowiOSAccountProvider: ScarecrowiOSAccountProviding {
    private let container: CKContainer

    public init(container: CKContainer = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios")) {
        self.container = container
    }

    public func accountState() async -> ScarecrowiOSAccountState {
        do {
            return try await container.accountStatus() == .available ? .available : .unavailable
        } catch {
            return .unavailable
        }
    }
}

@MainActor
public final class LiveScarecrowiOSMicrophoneProvider: ScarecrowiOSMicrophoneProviding {
    public init() {}

    public func currentState() -> ScarecrowiOSMicrophoneState {
        AVAudioApplication.shared.recordPermission == .granted ? .authorized :
            AVAudioApplication.shared.recordPermission == .denied ? .denied : .unknown
    }

    public func requestAccess() async -> ScarecrowiOSMicrophoneState {
        let granted = await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { allowed in
                continuation.resume(returning: allowed)
            }
        }
        return granted ? .authorized : .denied
    }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorder: ScarecrowiOSAudioRecording {
    private let recorder: AVAudioRecorder

    public init(url: URL) throws {
        let settings: [String: Any] = [
            AVFormatIDKey: Int(kAudioFormatLinearPCM),
            AVSampleRateKey: 16_000,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsNonInterleaved: false
        ]
        recorder = try AVAudioRecorder(url: url, settings: settings)
        recorder.prepareToRecord()
    }

    public var isRecording: Bool { recorder.isRecording }

    public func start() throws {
        guard recorder.record() else {
            throw ScarecrowCloudError.transport("AVAudioRecorder refused to start")
        }
    }

    public func stop() {
        recorder.stop()
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorderProvider: ScarecrowiOSAudioRecorderProviding {
    public init() {}

    public func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.record, mode: .measurement, options: [])
        try session.setActive(true)
        return try LiveScarecrowiOSAudioRecorder(url: url)
    }
}

@MainActor
public final class LiveScarecrowiOSUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    nonisolated(unsafe) private let uploader: ScarecrowSessionUploader

    public init(container: CKContainer = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios")) {
        uploader = ScarecrowSessionUploader(
            database: ScarecrowCloudKitDatabase(database: container.privateCloudDatabase))
    }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        try await uploader.upload(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            manifestURL: manifestURL,
            byteCount: byteCount,
            audioSHA256: audioSHA256,
            onProgress: onProgress)
    }
}

public struct ScarecrowiOSContentView: View {
    @ObservedObject private var model: ScarecrowiOSViewModel

    public init(model: ScarecrowiOSViewModel) { self.model = model }

    public var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    Text("Scarecrow")
                        .font(.largeTitle.bold())
                    Text("Record a short clip and upload it to your private iCloud database.")
                        .foregroundStyle(.secondary)

                    accessCard
                    captureCard
                    if let errorMessage = model.errorMessage {
                        VStack(alignment: .leading, spacing: 10) {
                            Label(errorMessage, systemImage: "exclamationmark.triangle")
                                .foregroundStyle(.red)
                            if model.canRetry {
                                Button("Retry upload") {
                                    Task { await model.retryUpload() }
                                }
                                .buttonStyle(.borderedProminent)
                            }
                        }
                    }
                }
                .padding()
            }
            .navigationTitle("MVP")
        }
    }

    private var accessCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Access").font(.headline)
            Label(
                model.accountState == .available ? "iCloud account available" : "iCloud account unavailable",
                systemImage: model.accountState == .available ? "checkmark.circle" : "icloud.slash")
            Label(
                model.microphoneState == .authorized ? "Microphone ready" : "Microphone permission needed",
                systemImage: model.microphoneState == .authorized ? "checkmark.circle" : "mic.slash")
            if model.microphoneState != .authorized {
                Button("Allow Microphone") {
                    Task { await model.requestMicrophoneAccess() }
                }
                .buttonStyle(.bordered)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding()
        .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 14))
    }

    private var captureCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Capture").font(.headline)
            if model.captureState == .recording {
                Text("Recording \(Int(model.elapsedSeconds)) / 30 seconds")
                Button("Stop and upload") {
                    Task { await model.stopRecordingAndUpload() }
                }
                .buttonStyle(.borderedProminent)
            } else if case .success(let sessionID) = model.captureState {
                Label("Uploaded session \(sessionID)", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                Button("Record another") { model.refreshForNewCapture() }
                    .buttonStyle(.bordered)
            } else {
                Button("Start recording") { model.startRecording() }
                    .buttonStyle(.borderedProminent)
                    .disabled(!model.isReadyToRecord)
            }
            if let progress = model.progress, model.captureState == .uploading {
                ProgressView(value: progress.fraction)
                Text(progress.message).font(.caption).foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding()
        .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 14))
    }
}

extension ScarecrowiOSViewModel {
    fileprivate func refreshForNewCapture() {
        captureState = .idle
        progress = nil
        errorMessage = nil
        canRetry = false
    }
}

@main
struct ScarecrowiOSApp: App {
    @StateObject private var model: ScarecrowiOSViewModel

    init() {
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil {
            _model = StateObject(wrappedValue: ScarecrowiOSViewModel(
                account: ScarecrowiOSTestHostAccount(),
                microphone: ScarecrowiOSTestHostMicrophone(),
                recorderFactory: ScarecrowiOSTestHostRecorderFactory(),
                uploader: ScarecrowiOSTestHostUploader()))
        } else {
            _model = StateObject(wrappedValue: ScarecrowiOSViewModel(
                account: LiveScarecrowiOSAccountProvider(),
                microphone: LiveScarecrowiOSMicrophoneProvider(),
                recorderFactory: LiveScarecrowiOSAudioRecorderProvider(),
                uploader: LiveScarecrowiOSUploader()))
        }
    }

    var body: some Scene {
        WindowGroup {
            ScarecrowiOSContentView(model: model)
                .task { await model.refreshPreflight() }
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
        throw ScarecrowCloudError.accountUnavailable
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
        throw ScarecrowCloudError.accountUnavailable
    }
}
