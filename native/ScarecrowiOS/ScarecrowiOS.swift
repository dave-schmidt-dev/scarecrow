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
public protocol ScarecrowiOSLiveAudioRecording: ScarecrowiOSAudioRecording {
    var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? { get set }
    var onPeak: (@Sendable (Double) -> Void)? { get set }
    func pause()
    func resume() throws
}

@MainActor
public protocol ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording
}

@MainActor
public protocol ScarecrowiOSUploadProviding: AnyObject, Sendable {
    @MainActor
    func prepare() async throws

    @MainActor
    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        eventsAsset: ScarecrowEventsAsset?,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult
}

public extension ScarecrowiOSUploadProviding {
    @MainActor
    func prepare() async throws {}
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
    @Published public private(set) var liveTranscripts: [ScarecrowSpeechTranscript] = []
    @Published public private(set) var audioLevelMeter: Double = 0.0
    @Published public private(set) var isRecordingPaused = false
    @Published public var annotationNotes: String = ""
    @Published public var annotationContext: String = ""
    @Published public var annotationTasks: String = ""
    @Published public var annotationSpeakerHints: String = ""
    @Published public var recordingName: String = ""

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
        let eventsAsset: ScarecrowEventsAsset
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
        if accountState == .available {
            do {
                try await uploader.prepare()
            } catch {
                showFailure("Pending uploads could not be restored: \(error.localizedDescription)", retry: true)
                return
            }
        }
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
            isRecordingPaused = false
            liveTranscripts = []
            annotationNotes = ""
            annotationContext = ""
            annotationTasks = ""
            annotationSpeakerHints = ""
            recordingName = ""
            captureState = .recording
            scheduleElapsedTicker()
            scheduleHardStop()
            if let castRecorder = newRecorder as? any ScarecrowiOSLiveAudioRecording {
                observeSpeechEngine(castRecorder)
            }
        } catch {
            showFailure("Could not start recording: \(error.localizedDescription)", retry: false)
        }
    }

    public func pauseRecording() {
        guard captureState == .recording,
              !isRecordingPaused,
              let recorder = recorder as? any ScarecrowiOSLiveAudioRecording else { return }
        recorder.pause()
        isRecordingPaused = true
        hardStopTask?.cancel()
        elapsedTickerTask?.cancel()
    }

    public func resumeRecording() {
        guard captureState == .recording,
              isRecordingPaused,
              let recorder = recorder as? any ScarecrowiOSLiveAudioRecording else { return }
        do {
            try recorder.resume()
            isRecordingPaused = false
            scheduleElapsedTicker()
            scheduleHardStop()
        } catch {
            showFailure("Could not resume recording: \(error.localizedDescription)", retry: false)
        }
    }

    private func observeSpeechEngine(_ recorder: any ScarecrowiOSLiveAudioRecording) {
        recorder.onTranscripts = { [weak self] transcripts in
            DispatchQueue.main.async {
                self?.liveTranscripts = transcripts
            }
        }
        recorder.onPeak = { [weak self] peak in
            DispatchQueue.main.async {
                self?.audioLevelMeter = peak
            }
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
        isRecordingPaused = false
        let stoppedAt = dateProvider()
        elapsedSeconds = min(stoppedAt.timeIntervalSince(startedAt), Self.maximumRecordingSeconds)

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
                audioSHA256: digest,
                eventsAsset: makeEventsAsset(startedAt: startedAt, stoppedAt: stoppedAt))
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
                eventsAsset: pending.eventsAsset,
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

    private func makeEventsAsset(startedAt: Date, stoppedAt: Date) -> ScarecrowEventsAsset {
        var events: [ScarecrowSessionEvent] = [
            .lifecycle(event: "recording_started", timestamp: startedAt),
        ]
        let name = recordingName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty {
            events.append(.context(text: name, key: "recording_name", timestamp: stoppedAt))
        }
        let notes = annotationNotes.trimmingCharacters(in: .whitespacesAndNewlines)
        if !notes.isEmpty { events.append(.note(text: notes, timestamp: stoppedAt)) }
        let context = annotationContext.trimmingCharacters(in: .whitespacesAndNewlines)
        if !context.isEmpty { events.append(.context(text: context, timestamp: stoppedAt)) }
        for task in nonemptyLines(annotationTasks) {
            events.append(.task(text: task, timestamp: stoppedAt))
        }
        for (index, name) in nonemptyLines(annotationSpeakerHints).enumerated() {
            events.append(.speakerHint(label: "SPEAKER_\(String(format: "%02d", index))", name: name, timestamp: stoppedAt))
        }
        events.append(.lifecycle(event: "recording_stopped", timestamp: stoppedAt))
        return ScarecrowEventsAsset(events: events)
    }

    private func nonemptyLines(_ value: String) -> [String] {
        value.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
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
public final class LiveScarecrowiOSAudioRecorder: ScarecrowiOSLiveAudioRecording {
    private let speechEngine: ScarecrowSpeechEngine

    public var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? {
        get { speechEngine.onTranscripts }
        set { speechEngine.onTranscripts = newValue }
    }

    public var onPeak: (@Sendable (Double) -> Void)? {
        get { speechEngine.onPeak }
        set { speechEngine.onPeak = newValue }
    }

    public init(url: URL) throws {
        speechEngine = ScarecrowSpeechEngine(url: url)
    }

    public var isRecording: Bool { speechEngine.isRecording }

    public func start() throws { try speechEngine.start() }

    public func pause() { speechEngine.pause() }

    public func resume() throws { try speechEngine.resume() }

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
    private let outbox: ScarecrowOutbox
    private var isPrepared = false

    public init(
        container: CKContainer = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios"),
        outboxDirectory: URL? = nil
    ) {
        let applicationSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory ?? applicationSupport
                .appendingPathComponent("Scarecrow", isDirectory: true)
                .appendingPathComponent("Outbox", isDirectory: true),
            transport: ScarecrowCloudKitDatabase(database: container.privateCloudDatabase),
            connectivity: ScarecrowNetworkConnectivityProvider())
    }

    public func prepare() async throws {
        guard !isPrepared else { return }
        try await outbox.start()
        isPrepared = true
    }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        eventsAsset: ScarecrowEventsAsset?,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        try await prepare()
        _ = try await outbox.journalPackage(
            sessionID: sessionID,
            createdAt: createdAt,
            audioSourceURL: audioURL,
            eventsAsset: eventsAsset)
        return try await outbox.publish(sessionID: sessionID, onProgress: onProgress)
    }
}

private enum ScarecrowiOSRoot: Hashable {
    case capture
    case recordings
    case more
}

public struct ScarecrowiOSContentView: View {
    @ObservedObject private var model: ScarecrowiOSViewModel
    @State private var selection: ScarecrowiOSRoot = .capture

    public init(model: ScarecrowiOSViewModel) { self.model = model }

    public var body: some View {
        TabView(selection: $selection) {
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
                .navigationTitle("Capture")
                .navigationBarTitleDisplayMode(.inline)
                .safeAreaInset(edge: .bottom, spacing: 0) { recordingRail }
            }
            .accessibilityIdentifier(ScarecrowDesign.Destination.capture.pageIdentifier)
            .tag(ScarecrowiOSRoot.capture)
            .tabItem {
                Label("Capture", systemImage: ScarecrowDesign.Destination.capture.symbolName)
                    .accessibilityIdentifier(ScarecrowDesign.Destination.capture.navigationIdentifier)
            }

            recordingsScreen
                .tag(ScarecrowiOSRoot.recordings)
                .tabItem {
                    Label("Recordings", systemImage: ScarecrowDesign.Destination.recordings.symbolName)
                        .accessibilityIdentifier(ScarecrowDesign.Destination.recordings.navigationIdentifier)
                }
            moreScreen
                .tag(ScarecrowiOSRoot.more)
                .tabItem {
                    Label("More", systemImage: "ellipsis.circle")
                        .accessibilityIdentifier("scarecrow.nav.more")
                }
        }
        .tint(Color.scarecrowSharedAccent)
        .preferredColorScheme(.dark)
    }

    private var recordingRail: some View {
        ScarecrowRecordingRail(
            isRecording: model.captureState == .recording,
            isEnabled: model.captureState == .recording || model.isReadyToRecord || isSuccessful,
            elapsed: timerText,
            accessibilityIdentifier: "scarecrow.captureRing",
            action: primaryCaptureAction
        ) {
            if model.captureState == .recording {
                Button(model.isRecordingPaused ? "Resume" : "Pause") {
                    model.isRecordingPaused ? model.resumeRecording() : model.pauseRecording()
                }
                .buttonStyle(.bordered)
                .tint(Color.scarecrowSharedAccent)
                .frame(minHeight: 44)
                .accessibilityIdentifier(model.isRecordingPaused
                    ? "scarecrow.resumeRecording"
                    : "scarecrow.pauseRecording")
            } else {
                Text("30 SEC MAX")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.55))
            }
        } trailing: {
            Text(timerText)
                .font(.body.monospacedDigit())
                .foregroundStyle(Color.scarecrowSharedText)
        }
        .background(Color.scarecrowSharedBackground)
        .accessibilityIdentifier("scarecrow.recordingRail")
    }

    private func primaryCaptureAction() {
        if model.captureState == .recording {
            Task { await model.stopRecordingAndUpload() }
        } else {
            if isSuccessful { model.refreshForNewCapture() }
            model.startRecording()
        }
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
                audioMeterDisplay
                if model.isRecordingPaused {
                    liveTranscriptDisplay
                    annotationsSection
                    Text("Recording is paused.")
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                } else if model.captureState == .recording {
                    liveTranscriptDisplay
                    annotationsSection
                    Text("Stopping automatically sends this recording to iCloud.")
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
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
                } else {
                    Text(model.isReadyToRecord ? "Use the center control to start." : "Resolve capture conditions in Inputs or Connections.")
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                }
            }
        }
    }

    private var audioMeterDisplay: some View {
        if model.captureState == .recording || model.isRecordingPaused {
            return AnyView(
                VStack(alignment: .leading, spacing: 6) {
                    Text("AUDIO LEVEL")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .tracking(1.1)
                        .foregroundStyle(Color.scarecrowSharedText.opacity(0.62))
                    GeometryReader { geometry in
                        ZStack(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowSharedBorder.opacity(0.3))
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowSharedAccent)
                                .frame(width: geometry.size.width * min(max(model.audioLevelMeter, 0), 1))
                        }
                    }
                    .frame(height: 8)
                }
            )
        }
        return AnyView(EmptyView())
    }

    private var liveTranscriptDisplay: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("LIVE TRANSCRIPT")
                .font(ScarecrowDesign.Typography.eyebrow)
                .tracking(1.1)
                .foregroundStyle(Color.scarecrowSharedText.opacity(0.62))
            let displayText = model.liveTranscripts
                .map { $0.text }
                .joined(separator: " ")
            Text(displayText.isEmpty ? "Listening..." : displayText)
                .font(ScarecrowDesign.Typography.body)
                .foregroundStyle(Color.scarecrowSharedText)
                .lineLimit(5)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(8)
                .background(Color.scarecrowSharedBackground.opacity(0.5))
                .cornerRadius(6)
                .accessibilityIdentifier("scarecrow.liveTranscript")
        }
    }

    private var annotationsSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("ANNOTATIONS")
                .font(ScarecrowDesign.Typography.eyebrow)
                .tracking(1.1)
                .foregroundStyle(Color.scarecrowSharedText.opacity(0.62))

            VStack(alignment: .leading, spacing: 6) {
                Text("Recording name (optional)")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                TextField("e.g., Meeting with Alice", text: $model.recordingName)
                    .foregroundColor(Color.scarecrowSharedText)
                    .padding(8)
                    .background(Color.scarecrowSharedBackground.opacity(0.5))
                    .cornerRadius(6)
                    .accessibilityIdentifier("scarecrow.recordingName")
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("Notes (optional)")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                TextEditor(text: $model.annotationNotes)
                    .frame(height: 60)
                    .foregroundColor(Color.scarecrowSharedText)
                    .background(Color.scarecrowSharedBackground.opacity(0.5))
                    .cornerRadius(6)
                    .accessibilityIdentifier("scarecrow.annotationNotes")
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("Context (optional)")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                TextEditor(text: $model.annotationContext)
                    .frame(height: 60)
                    .foregroundColor(Color.scarecrowSharedText)
                    .background(Color.scarecrowSharedBackground.opacity(0.5))
                    .cornerRadius(6)
                    .accessibilityIdentifier("scarecrow.annotationContext")
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("Tasks (optional)")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                TextEditor(text: $model.annotationTasks)
                    .frame(height: 60)
                    .foregroundColor(Color.scarecrowSharedText)
                    .background(Color.scarecrowSharedBackground.opacity(0.5))
                    .cornerRadius(6)
                    .accessibilityIdentifier("scarecrow.annotationTasks")
            }

            VStack(alignment: .leading, spacing: 6) {
                Text("Speaker hints (optional)")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.7))
                TextEditor(text: $model.annotationSpeakerHints)
                    .frame(height: 60)
                    .foregroundColor(Color.scarecrowSharedText)
                    .background(Color.scarecrowSharedBackground.opacity(0.5))
                    .cornerRadius(6)
                    .accessibilityIdentifier("scarecrow.annotationSpeakerHints")
            }
        }
    }

    private var fieldSignalState: ScarecrowDesign.FieldSignalState {
        switch model.captureState {
        case .idle:
            if model.accountState == .checking || model.microphoneState == .unknown { return .pending }
            if model.accountState == .unavailable || model.microphoneState == .denied { return .degraded }
            return .idle
        case .recording: return model.isRecordingPaused ? .paused : .recording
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
        case .recording: return model.isRecordingPaused ? "Recording is paused" : "Microphone is live"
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

    private var isSuccessful: Bool {
        if case .success = model.captureState { return true }
        return false
    }

    private var recordingsScreen: some View {
        NavigationStack {
            destinationPage(.recordings, detail: "Sent recordings and transfers appear here after capture.")
        }
    }

    private var moreScreen: some View {
        NavigationStack {
            List {
                NavigationLink {
                    inputsScreen
                } label: {
                    Label("Inputs", systemImage: ScarecrowDesign.Destination.inputs.symbolName)
                        .accessibilityIdentifier(ScarecrowDesign.Destination.inputs.navigationIdentifier)
                }
                NavigationLink {
                    connectionsScreen
                } label: {
                    Label("Connections", systemImage: ScarecrowDesign.Destination.connections.symbolName)
                        .accessibilityIdentifier(ScarecrowDesign.Destination.connections.navigationIdentifier)
                }
                NavigationLink {
                    settingsScreen
                } label: {
                    Label("Settings", systemImage: ScarecrowDesign.Destination.settings.symbolName)
                        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.navigationIdentifier)
                }
            }
            .scrollContentBackground(.hidden)
            .background(Color.scarecrowSharedBackground.ignoresSafeArea())
            .navigationTitle("More")
        }
        .accessibilityIdentifier("scarecrow.page.more")
    }

    private var inputsScreen: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                destinationHeader(.inputs, detail: "Microphone permission and capture readiness.")
                accessCard
            }
            .padding()
        }
        .background(Color.scarecrowSharedBackground.ignoresSafeArea())
        .navigationTitle("Inputs")
        .accessibilityIdentifier(ScarecrowDesign.Destination.inputs.pageIdentifier)
    }

    private var connectionsScreen: some View {
        destinationPage(
            .connections,
            detail: model.accountState == .available
                ? "iCloud Development is available on this iPhone."
                : "iCloud needs attention before recordings can sync.")
    }

    private var settingsScreen: some View {
        destinationPage(.settings, detail: "Recordings stop automatically at 30 seconds. Audio stays local until upload begins.")
    }

    private func destinationPage(_ destination: ScarecrowDesign.Destination, detail: String) -> some View {
        VStack(alignment: .leading, spacing: 18) {
            destinationHeader(destination, detail: detail)
            Spacer()
        }
        .padding()
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(Color.scarecrowSharedBackground.ignoresSafeArea())
        .navigationTitle(destination.title)
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    private func destinationHeader(_ destination: ScarecrowDesign.Destination, detail: String) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 8) {
                Label(destination.title, systemImage: destination.symbolName)
                    .font(ScarecrowDesign.Typography.section)
                    .foregroundStyle(Color.scarecrowSharedAccent)
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.76))
            }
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
        ScarecrowLog.bootstrapForApp("ios")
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
        eventsAsset: ScarecrowEventsAsset?,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        throw ScarecrowCloudError.accountUnavailable
    }
}
