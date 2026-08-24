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
    private var elapsedTickerTask: Task<Void, Never>?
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
            scheduleElapsedTicker()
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
        elapsedTickerTask?.cancel()
        elapsedTickerTask = nil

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

    private func scheduleElapsedTicker() {
        elapsedTickerTask?.cancel()
        elapsedTickerTask = Task { [weak self] in
            do {
                while !Task.isCancelled {
                    try await Task.sleep(for: .milliseconds(100))
                    guard !Task.isCancelled else { return }
                    await self?.updateElapsedTime()
                }
            } catch {
                return
            }
        }
    }

    private func updateElapsedTime() {
        guard captureState == .recording, let startedAt = recordingStartedAt else { return }
        elapsedSeconds = min(
            max(0, dateProvider().timeIntervalSince(startedAt)),
            Self.maximumRecordingSeconds)
    }

    private func upload(_ pending: PendingUpload) async {
        captureState = .uploading
        errorMessage = nil
        canRetry = false
        let progressStream = AsyncStream.makeStream(of: ScarecrowProgress.self)
        let progressConsumer = Task { @MainActor [weak self] in
            for await update in progressStream.stream {
                self?.progress = update
            }
        }
        do {
            let result = try await uploader.upload(
                sessionID: pending.sessionID,
                createdAt: pending.createdAt,
                audioURL: pending.audioURL,
                manifestURL: pending.manifestURL,
                byteCount: pending.byteCount,
                audioSHA256: pending.audioSHA256,
                onProgress: { update in
                    progressStream.continuation.yield(update)
                })
            progressStream.continuation.finish()
            await progressConsumer.value
            progress = .init(phase: .complete, message: "Upload complete", fraction: 1)
            captureState = .success(sessionID: result.sessionID)
            pendingUpload = nil
        } catch {
            progressStream.continuation.finish()
            await progressConsumer.value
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
    private let speechEngine: ScarecrowSpeechEngine

    public init(url: URL) throws {
        speechEngine = ScarecrowSpeechEngine(url: url)
    }

    public var isRecording: Bool { speechEngine.isRecording }

    public func start() throws { try speechEngine.start() }

    public func stop() { speechEngine.stop() }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorderProvider: ScarecrowiOSAudioRecorderProviding {
    public init() {}

    public func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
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
                    HStack(alignment: .top, spacing: 12) {
                        ScarecrowMark(size: 46)
                        VStack(alignment: .leading, spacing: 4) {
                            Text("FIELD SIGNAL")
                                .font(ScarecrowDesign.Typography.eyebrow)
                                .tracking(1.5)
                                .foregroundStyle(Color.scarecrowSharedAccent)
                            Text("Scarecrow")
                                .font(ScarecrowDesign.Typography.display)
                                .foregroundStyle(Color.scarecrowSharedText)
                            Text("A short recording, safely synced to your Mac.")
                                .font(ScarecrowDesign.Typography.body)
                                .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                        }
                    }

                    ScarecrowFieldSignalRail(
                        state: fieldSignalState,
                        detail: fieldSignalDetail,
                        accessibilityIdentifier: "scarecrow.signalStatus")
                    accessCard
                    captureCard
                    if let errorMessage = model.errorMessage {
                        ScarecrowSessionCard {
                            VStack(alignment: .leading, spacing: 10) {
                                ScarecrowFieldSignalRail(
                                    state: .error,
                                    detail: errorMessage,
                                    accessibilityIdentifier: "scarecrow.errorStatus")
                            if model.canRetry {
                                Button("Try again") {
                                    Task { await model.retryUpload() }
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(Color.scarecrowSharedAccent)
                                .accessibilityIdentifier("scarecrow.retry")
                            }
                            }
                        }
                    }
                }
                .padding()
            }
            .scrollIndicators(.hidden)
            .background(Color.scarecrowSharedBackground.ignoresSafeArea())
            .navigationTitle("Record")
            .navigationBarTitleDisplayMode(.inline)
        }
        .preferredColorScheme(.dark)
    }

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                Text("CAPTURE CONDITIONS")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.2)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.62))
                ScarecrowAccessRow(
                    label: model.accountState == .available ? "READY" : "NEEDS ACTION",
                    detail: model.accountState == .available ? "iCloud is ready" : "Sign in to iCloud to continue",
                    symbolName: model.accountState == .available ? "checkmark.circle" : "icloud.slash",
                    identifier: "scarecrow.icloudStatus")
                ScarecrowAccessRow(
                    label: model.microphoneState == .authorized ? "READY" : "NEEDS ACTION",
                    detail: model.microphoneState == .authorized ? "Microphone is ready" : "Microphone permission needed",
                    symbolName: model.microphoneState == .authorized ? "checkmark.circle" : "mic.slash",
                    identifier: "scarecrow.microphoneStatus")
                if model.microphoneState != .authorized {
                    Button("Allow Microphone") {
                        Task { await model.requestMicrophoneAccess() }
                    }
                    .buttonStyle(.bordered)
                    .tint(Color.scarecrowSharedAccent)
                    .accessibilityIdentifier("scarecrow.allowMicrophone")
                }
            }
        }
    }

    private var captureCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 14) {
                HStack {
                    Text("RECORDING RAIL")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .tracking(1.2)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.62))
                    Spacer()
                    Text("30 SEC MAX")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.45))
                }
                captureRing
                if model.captureState == .recording {
                    Text("Stopping automatically sends this recording to iCloud.")
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                    Button("Stop recording") {
                        Task { await model.stopRecordingAndUpload() }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(Color.scarecrowSharedAccent)
                    .accessibilityIdentifier("scarecrow.stopRecording")
                } else if model.captureState == .uploading {
                    Text(uploadStatus)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowSharedText)
                        .accessibilityIdentifier("scarecrow.processingStatus")
                    if let progress = model.progress {
                        ProgressView(value: progress.fraction)
                            .tint(Color.scarecrowSharedAccent)
                            .accessibilityIdentifier("scarecrow.uploadProgress")
                        Text("\(Int(progress.fraction * 100))%")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                    }
                } else if case .success = model.captureState {
                    ScarecrowFieldSignalRail(
                        state: .idle,
                        detail: "Sent to iCloud",
                        accessibilityIdentifier: "scarecrow.syncedStatus")
                    Button("Record another") { model.refreshForNewCapture() }
                        .buttonStyle(.bordered)
                        .tint(Color.scarecrowSharedAccent)
                        .accessibilityIdentifier("scarecrow.recordAnother")
                } else {
                    Button("Start recording") { model.startRecording() }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.scarecrowSharedAccent)
                        .disabled(!model.isReadyToRecord)
                        .accessibilityIdentifier("scarecrow.startRecording")
                }
            }
        }
    }

    private var captureRing: some View {
        let isRecording = model.captureState == .recording
        let fraction = isRecording
            ? min(max(model.elapsedSeconds / ScarecrowiOSViewModel.maximumRecordingSeconds, 0.0), 1.0)
            : 0.0
        return ZStack {
            Circle()
                .stroke(Color.scarecrowSharedBackground, lineWidth: CGFloat(ScarecrowDesign.Metrics.ringLineWidth))
            Circle()
                .trim(from: 0, to: max(fraction, isRecording ? 0.02 : 0))
                .stroke(Color.scarecrowSharedAccent, style: StrokeStyle(lineWidth: CGFloat(ScarecrowDesign.Metrics.ringLineWidth), lineCap: .round))
                .rotationEffect(.degrees(-90))
                .animation(.linear(duration: 0.1), value: fraction)
            VStack(spacing: 4) {
                Text(timerText)
                    .font(ScarecrowDesign.Typography.metric)
                    .foregroundStyle(Color.scarecrowSharedText)
                Text(isRecording ? ScarecrowDesign.FieldSignalState.recording.label : ScarecrowDesign.FieldSignalState.idle.label)
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.4)
                    .foregroundStyle(isRecording ? Color.scarecrowSharedAccent : Color.scarecrowSharedText.opacity(0.6))
            }
        }
        .frame(width: 220, height: 220)
        .frame(maxWidth: .infinity)
        .accessibilityElement(children: .ignore)
        .accessibilityIdentifier("scarecrow.captureRing")
        .accessibilityLabel(isRecording ? "Recording timer" : "Recording ready")
        .accessibilityValue(timerText)
    }

    private var fieldSignalState: ScarecrowDesign.FieldSignalState {
        switch model.captureState {
        case .idle:
            if model.accountState == .checking || model.microphoneState == .unknown { return .pending }
            if model.accountState == .unavailable || model.microphoneState == .denied { return .degraded }
            return .idle
        case .recording: return .recording
        case .uploading: return .processing
        case .success: return .idle
        case .failure: return .error
        }
    }

    private var fieldSignalDetail: String {
        switch model.captureState {
        case .idle where model.accountState == .checking: return "Checking iCloud access"
        case .idle where model.microphoneState == .unknown: return "Waiting for microphone access"
        case .idle where model.accountState == .unavailable: return "iCloud is unavailable"
        case .idle where model.microphoneState == .denied: return "Microphone access is denied"
        case .idle: return ScarecrowDesign.FieldSignalState.idle.defaultDetail
        case .recording: return "Microphone is live"
        case .uploading: return uploadStatus
        case .success: return "Recording is synced"
        case .failure(let message): return message
        }
    }

    private var timerText: String {
        let totalSeconds = max(0, Int(model.elapsedSeconds.rounded(.down)))
        return String(format: "%02d:%02d", totalSeconds / 60, totalSeconds % 60)
    }

    private var uploadStatus: String {
        guard let phase = model.progress?.phase.rawValue else { return "Sending to iCloud" }
        switch phase {
        case "validating", "stagingManifest": return "Preparing recording"
        case "savingChunk": return "Sending recording"
        case "savingManifest": return "Finishing up"
        case "complete": return "Sent to iCloud"
        default: return "Sending to iCloud"
    }
}
}

private struct ScarecrowAccessRow: View {
    let label: String
    let detail: String
    let symbolName: String
    let identifier: String

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbolName)
                .foregroundStyle(Color.scarecrowSharedAccent)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(label)
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowSharedText)
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(identifier)
        .accessibilityLabel(label)
        .accessibilityValue(detail)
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
