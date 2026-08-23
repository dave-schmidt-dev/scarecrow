import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public enum ScarecrowMacAccountState: Equatable, Sendable {
    case checking
    case available
    case unavailable
}

@MainActor
public protocol ScarecrowMacAccountProviding {
    func accountState() async -> ScarecrowMacAccountState
}

public enum ScarecrowMacError: Error, Equatable, LocalizedError, Sendable {
    case invalidSessionID
    case accountUnavailable
    case permissionDenied
    case recordNotFound(String)
    case invalidRecord(String)
    case stagingFailed(String)
    case invalidWAV(String)
    case sizeMismatch(expected: Int64, actual: Int64)
    case digestMismatch(expected: String, actual: String)
    case vadRejected(String)
    case busy
    case timeout(String)
    case speechStack(String)

    public var errorDescription: String? {
        switch self {
        case .invalidSessionID: return "Enter a session ID using letters, numbers, ., _, or - only."
        case .accountUnavailable: return "iCloud is unavailable for this Mac."
        case .permissionDenied: return "CloudKit permission was denied."
        case .recordNotFound(let name): return "CloudKit record was not found: \(name)"
        case .invalidRecord(let message): return "Invalid CloudKit record: \(message)"
        case .stagingFailed(let message): return "Could not stage CloudKit asset: \(message)"
        case .invalidWAV(let message): return "The staged audio is not a supported WAV: \(message)"
        case .sizeMismatch(let expected, let actual): return "Audio size mismatch (expected \(expected), got \(actual) bytes)."
        case .digestMismatch(let expected, let actual): return "Audio digest mismatch (expected \(expected), got \(actual))."
        case .vadRejected(let message): return "Audio was not admitted by the voice-activity check: \(message)"
        case .busy: return "The speech stack is busy; try again when it is ready."
        case .timeout(let operation): return "\(operation) timed out."
        case .speechStack(let message): return "Speech stack failed: \(message)"
        }
    }
}

public struct ScarecrowMacProgress: Equatable, Sendable {
    public enum Phase: String, Sendable {
        case validating
        case fetchingManifest
        case stagingManifest
        case fetchingChunk
        case stagingChunk
        case admittingAudio
        case requestingSpeech
        case complete
    }

    public let phase: Phase
    public let message: String
    public let fraction: Double

    public init(phase: Phase, message: String, fraction: Double) {
        self.phase = phase
        self.message = message
        self.fraction = min(max(fraction, 0), 1)
    }
}

public struct ScarecrowWAVInfo: Equatable, Sendable {
    public let dataOffset: Int
    public let dataLength: Int
    public let sampleRate: Int
    public let channelCount: Int
    public let bitsPerSample: Int

    public var durationSeconds: Double {
        Double(dataLength) / Double(sampleRate * channelCount * bitsPerSample / 8)
    }
}

public struct ScarecrowVADPolicy: Equatable, Sendable {
    public var maximumDurationSeconds: Double
    public var minimumRMS: Double
    public var maximumWAVBytes: Int

    public init(maximumDurationSeconds: Double = 30, minimumRMS: Double = 0.005, maximumWAVBytes: Int = 1_000_000) {
        self.maximumDurationSeconds = maximumDurationSeconds
        self.minimumRMS = minimumRMS
        self.maximumWAVBytes = maximumWAVBytes
    }
}

public protocol ScarecrowSpeechStack: Sendable {
    func transcribe(wavURL: URL, timeout: TimeInterval) async throws -> String
}

public struct ScarecrowMacRunResult: Equatable, Sendable {
    public let sessionID: String
    public let transcript: String
    public let manifestRecordName: String
    public let chunkRecordName: String
}

private struct ManifestRecordValues {
    let record: CKRecord
    let asset: CKAsset
    let digest: String
    let totalBytes: Int64
}

private struct ChunkRecordValues {
    let record: CKRecord
    let asset: CKAsset
    let digest: String
}

/// The Mac lane consumes one immutable CloudKit manifest and its one chunk.
/// It deliberately has no capture, polling, background, or account-discovery API.
public struct ScarecrowMacCoordinator: @unchecked Sendable {
    private let database: any ScarecrowCloudDatabase
    private let stagingDirectory: URL
    private let speechStack: any ScarecrowSpeechStack
    private let vadPolicy: ScarecrowVADPolicy
    private let fetchTimeout: TimeInterval
    private let speechTimeout: TimeInterval

    public init(
        database: any ScarecrowCloudDatabase,
        stagingDirectory: URL,
        speechStack: any ScarecrowSpeechStack,
        vadPolicy: ScarecrowVADPolicy = .init(),
        fetchTimeout: TimeInterval = 10,
        speechTimeout: TimeInterval = 20
    ) {
        self.database = database
        self.stagingDirectory = stagingDirectory
        self.speechStack = speechStack
        self.vadPolicy = vadPolicy
        self.fetchTimeout = fetchTimeout
        self.speechTimeout = speechTimeout
    }

    public func run(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowMacProgress) -> Void,
        onTranscript: @Sendable @escaping (String) -> Void
    ) async throws -> ScarecrowMacRunResult {
        guard Self.isValidSessionID(sessionID) else { throw ScarecrowMacError.invalidSessionID }
        onProgress(.init(phase: .validating, message: "Checking session ID", fraction: 0.02))

        let manifestName = ScarecrowRecordNames.manifest(sessionID: sessionID)
        onProgress(.init(phase: .fetchingManifest, message: "Fetching \(manifestName)", fraction: 0.1))
        let manifestRecord = try await fetch(recordName: manifestName)
        let manifestValues = try validateManifest(manifestRecord, sessionID: sessionID)

        onProgress(.init(phase: .stagingManifest, message: "Copying manifest to Application Support", fraction: 0.25))
        let manifestURL = try stage(asset: manifestValues.asset, label: "manifest")
        let manifestData = try readClosedFile(manifestURL)
        let document: SessionManifestDocument
        do {
            document = try SessionManifestDocument.decodeCanonical(manifestData)
        } catch {
            throw ScarecrowMacError.invalidRecord("manifest asset is not canonical: \(error.localizedDescription)")
        }
        guard document.sessionID == sessionID,
              try document.validatedManifestDigest() == manifestValues.digest,
              document.chunkBytes == manifestValues.totalBytes else {
            throw ScarecrowMacError.invalidRecord("manifest fields do not match SessionManifest")
        }

        onProgress(.init(phase: .fetchingChunk, message: "Fetching \(document.chunkRecordName)", fraction: 0.38))
        let chunkRecord = try await fetch(recordName: document.chunkRecordName)
        let chunkValues = try validateChunk(chunkRecord, sessionID: sessionID, manifestDigest: manifestValues.digest)
        guard chunkValues.digest == document.chunkSHA256 else {
            throw ScarecrowMacError.invalidRecord("chunk digest does not match manifest")
        }

        onProgress(.init(phase: .stagingChunk, message: "Copying audio to Application Support", fraction: 0.5))
        let audioURL = try stage(asset: chunkValues.asset, label: "chunk")
        let audioData = try readClosedFile(audioURL)
        guard Int64(audioData.count) == manifestValues.totalBytes else {
            throw ScarecrowMacError.sizeMismatch(expected: manifestValues.totalBytes, actual: Int64(audioData.count))
        }
        let actualDigest = Self.sha256(audioData)
        guard actualDigest == chunkValues.digest else {
            throw ScarecrowMacError.digestMismatch(expected: chunkValues.digest, actual: actualDigest)
        }

        let wav = try ScarecrowWAVValidator.validate(audioData)
        onProgress(.init(phase: .admittingAudio, message: "Checking bounded voice activity", fraction: 0.65))
        try ScarecrowVoiceActivityAdmission.admit(audioData: audioData, wav: wav, policy: vadPolicy)

        onProgress(.init(phase: .requestingSpeech, message: "Sending one bounded speech request", fraction: 0.78))
        let transcript: String
        do {
            transcript = try await withTimeout(seconds: speechTimeout, operation: "speech request") {
                try await speechStack.transcribe(wavURL: audioURL, timeout: speechTimeout)
            }
        } catch let error as ScarecrowMacError {
            throw error
        } catch is TimeoutError {
            throw ScarecrowMacError.timeout("speech request")
        } catch {
            throw ScarecrowMacError.speechStack(error.localizedDescription)
        }
        onTranscript(transcript)
        onProgress(.init(phase: .complete, message: "Transcript ready", fraction: 1))
        return .init(sessionID: sessionID, transcript: transcript, manifestRecordName: manifestName, chunkRecordName: document.chunkRecordName)
    }

    public static func isValidSessionID(_ value: String) -> Bool {
        !value.isEmpty && value.count <= 128 && value.unicodeScalars.allSatisfy {
            ($0.value >= 48 && $0.value <= 57) || ($0.value >= 65 && $0.value <= 90) ||
            ($0.value >= 97 && $0.value <= 122) || $0 == "." || $0 == "_" || $0 == "-"
        }
    }

    private func fetch(recordName: String) async throws -> CKRecord {
        do {
            return try await withTimeout(seconds: fetchTimeout, operation: "CloudKit fetch") {
                try await database.record(for: CKRecord.ID(recordName: recordName))
            }
        } catch let error as ScarecrowCloudError {
            switch error {
            case .accountUnavailable: throw ScarecrowMacError.accountUnavailable
            case .permissionDenied: throw ScarecrowMacError.permissionDenied
            case .recordNotFound: throw ScarecrowMacError.recordNotFound(recordName)
            default: throw ScarecrowMacError.invalidRecord(error.localizedDescription)
            }
        } catch is TimeoutError {
            throw ScarecrowMacError.timeout("CloudKit fetch")
        } catch {
            throw ScarecrowMacError.invalidRecord(error.localizedDescription)
        }
    }

    private func validateManifest(_ record: CKRecord, sessionID: String) throws -> ManifestRecordValues {
        guard record.recordType == ScarecrowRecordType.sessionManifest.rawValue,
              record.recordID.recordName == ScarecrowRecordNames.manifest(sessionID: sessionID) else {
            throw ScarecrowMacError.invalidRecord("unexpected SessionManifest identity")
        }
        guard let storedSession = record["session_id"] as? String, storedSession == sessionID,
              let digest = record["manifest_digest"] as? String,
              let asset = record["manifest"] as? CKAsset,
              let count = (record["chunk_count"] as? NSNumber)?.int64Value, count == 1,
              let total = (record["total_bytes"] as? NSNumber)?.int64Value, total > 0,
              let version = (record["v"] as? NSNumber)?.int64Value, version == 1 else {
            throw ScarecrowMacError.invalidRecord("SessionManifest fields are incomplete")
        }
        return .init(record: record, asset: asset, digest: digest, totalBytes: total)
    }

    private func validateChunk(_ record: CKRecord, sessionID: String, manifestDigest: String) throws -> ChunkRecordValues {
        guard record.recordType == ScarecrowRecordType.sessionChunk.rawValue,
              let digest = record["sha256"] as? String,
              let storedSession = record["session_id"] as? String, storedSession == sessionID,
              let n = (record["n"] as? NSNumber)?.int64Value, n == 0,
              let storedManifest = record["manifest_digest"] as? String, storedManifest == manifestDigest,
              let asset = record["bytes"] as? CKAsset else {
            throw ScarecrowMacError.invalidRecord("SessionChunk fields are incomplete")
        }
        guard record.recordID.recordName == ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: manifestDigest) else {
            throw ScarecrowMacError.invalidRecord("unexpected SessionChunk identity")
        }
        return .init(record: record, asset: asset, digest: digest)
    }

    private func stage(asset: CKAsset, label: String) throws -> URL {
        let fm = FileManager.default
        do {
            guard let sourceURL = asset.fileURL else {
                throw ScarecrowMacError.stagingFailed("\(label) has no file URL")
            }
            try fm.createDirectory(at: stagingDirectory, withIntermediateDirectories: true)
            let target = stagingDirectory.appendingPathComponent("\(label)-\(UUID().uuidString).asset")
            try fm.copyItem(at: sourceURL, to: target)
            return target
        } catch {
            throw ScarecrowMacError.stagingFailed("\(label): \(error.localizedDescription)")
        }
    }

    private func readClosedFile(_ url: URL) throws -> Data {
        guard FileManager.default.fileExists(atPath: url.path) else {
            throw ScarecrowMacError.stagingFailed("staged file disappeared")
        }
        do { return try Data(contentsOf: url, options: .mappedIfSafe) }
        catch { throw ScarecrowMacError.stagingFailed(error.localizedDescription) }
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

public enum ScarecrowWAVValidator {
    public static func validate(_ data: Data) throws -> ScarecrowWAVInfo {
        guard data.count >= 44, data[0..<4] == Data("RIFF".utf8), data[8..<12] == Data("WAVE".utf8) else {
            throw ScarecrowMacError.invalidWAV("missing RIFF/WAVE header")
        }
        var offset = 12
        var sampleRate: Int?
        var channels: Int?
        var bits: Int?
        var dataOffset: Int?
        var dataLength: Int?
        while offset + 8 <= data.count {
            let id = String(decoding: data[offset..<(offset + 4)], as: UTF8.self)
            let length = Int(readUInt32LE(data, offset + 4))
            let body = offset + 8
            guard body <= data.count, length <= data.count - body else { throw ScarecrowMacError.invalidWAV("truncated chunk") }
            if id == "fmt " {
                guard length >= 16 else { throw ScarecrowMacError.invalidWAV("truncated fmt chunk") }
                let audioFormat = readUInt16LE(data, body)
                channels = Int(readUInt16LE(data, body + 2))
                sampleRate = Int(readUInt32LE(data, body + 4))
                let blockAlign = readUInt16LE(data, body + 12)
                bits = Int(readUInt16LE(data, body + 14))
                guard audioFormat == 1, channels == 1, sampleRate == 16_000, bits == 16, blockAlign == 2 else {
                    throw ScarecrowMacError.invalidWAV("expected 16 kHz mono PCM16")
                }
            } else if id == "data" {
                dataOffset = body
                dataLength = length
                break
            }
            offset = body + length + (length % 2)
        }
        guard let dataOffset, let dataLength, sampleRate != nil, channels != nil, bits != nil, dataLength > 0 else {
            throw ScarecrowMacError.invalidWAV("missing audio data")
        }
        return .init(dataOffset: dataOffset, dataLength: dataLength, sampleRate: sampleRate!, channelCount: channels!, bitsPerSample: bits!)
    }

    private static func readUInt16LE(_ data: Data, _ offset: Int) -> UInt16 {
        UInt16(data[offset]) | UInt16(data[offset + 1]) << 8
    }

    private static func readUInt32LE(_ data: Data, _ offset: Int) -> UInt32 {
        UInt32(data[offset]) | UInt32(data[offset + 1]) << 8 | UInt32(data[offset + 2]) << 16 | UInt32(data[offset + 3]) << 24
    }
}

public enum ScarecrowVoiceActivityAdmission {
    public static func admit(audioData: Data, wav: ScarecrowWAVInfo, policy: ScarecrowVADPolicy) throws {
        guard audioData.count <= policy.maximumWAVBytes else { throw ScarecrowMacError.vadRejected("audio exceeds bounded size") }
        guard wav.durationSeconds <= policy.maximumDurationSeconds else { throw ScarecrowMacError.vadRejected("audio exceeds bounded duration") }
        let end = wav.dataOffset + wav.dataLength
        var sumSquares = 0.0
        var samples = 0
        var index = wav.dataOffset
        while index + 1 < end {
            let raw = Int16(bitPattern: UInt16(audioData[index]) | UInt16(audioData[index + 1]) << 8)
            let value = Double(raw) / 32768.0
            sumSquares += value * value
            samples += 1
            index += 2
        }
        guard samples > 0 else { throw ScarecrowMacError.vadRejected("audio contains no samples") }
        let rms = (sumSquares / Double(samples)).squareRoot()
        guard rms >= policy.minimumRMS else { throw ScarecrowMacError.vadRejected("audio energy is below threshold") }
    }
}

private struct TimeoutError: Error {}

private func withTimeout<T: Sendable>(seconds: TimeInterval, operation: String, body: @escaping @Sendable () async throws -> T) async throws -> T {
    let nanoseconds = UInt64(max(0.001, seconds) * 1_000_000_000)
    return try await withThrowingTaskGroup(of: T.self) { group in
        group.addTask { try await body() }
        group.addTask {
            try await Task.sleep(nanoseconds: nanoseconds)
            throw TimeoutError()
        }
        guard let result = try await group.next() else { throw TimeoutError() }
        group.cancelAll()
        return result
    }
}

/// A single request/response over a Unix-domain socket. The request is bounded
/// to a staged file path and the response is bounded to one newline-delimited JSON object.
public struct ScarecrowUnixSpeechStack: ScarecrowSpeechStack {
    public let socketPath: String
    public let maximumResponseBytes: Int

    public init(socketPath: String, maximumResponseBytes: Int = 64 * 1024) {
        self.socketPath = socketPath
        self.maximumResponseBytes = maximumResponseBytes
    }

    public func transcribe(wavURL: URL, timeout: TimeInterval) async throws -> String {
        try await withTimeout(seconds: timeout, operation: "speech request") {
            try Self.sendRequest(
                socketPath: socketPath,
                wavURL: wavURL,
                maximumResponseBytes: maximumResponseBytes,
                timeout: timeout)
        }
    }

    private static func sendRequest(
        socketPath: String,
        wavURL: URL,
        maximumResponseBytes: Int,
        timeout: TimeInterval
    ) throws -> String {
        if socketPath.isEmpty { throw ScarecrowMacError.speechStack("socket path is empty") }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw ScarecrowMacError.speechStack("could not open socket") }
        defer { _ = close(fd) }
        var socketTimeout = timeval(
            tv_sec: Int(timeout.rounded(.down)),
            tv_usec: Int32((timeout.truncatingRemainder(dividingBy: 1) * 1_000_000).rounded()))
        guard setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &socketTimeout, socklen_t(MemoryLayout<timeval>.size)) == 0,
              setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &socketTimeout, socklen_t(MemoryLayout<timeval>.size)) == 0 else {
            throw ScarecrowMacError.speechStack("could not configure socket timeout")
        }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8) + [0]
        guard pathBytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw ScarecrowMacError.speechStack("socket path is too long") }
        withUnsafeMutableBytes(of: &address.sun_path) { destination in
            destination.copyBytes(from: pathBytes)
        }
        let addressLength = socklen_t(MemoryLayout<sockaddr_un>.size)
        let connected = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, addressLength) }
        }
        guard connected == 0 else {
            if errno == EBUSY { throw ScarecrowMacError.busy }
            throw ScarecrowMacError.speechStack(String(cString: strerror(errno)))
        }
        let request = try JSONSerialization.data(withJSONObject: ["wav_path": wavURL.path], options: []) + Data([10])
        let sent = request.withUnsafeBytes { send(fd, $0.baseAddress, request.count, 0) }
        guard sent == request.count else { throw ScarecrowMacError.speechStack("request was not fully sent") }
        var response = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while response.count < maximumResponseBytes {
            let received = recv(fd, &buffer, buffer.count, 0)
            if received < 0, errno == EAGAIN || errno == EWOULDBLOCK {
                throw ScarecrowMacError.timeout("speech request")
            }
            if received <= 0 { break }
            response.append(contentsOf: buffer[0..<received])
            if response.contains(10) { break }
        }
        guard response.count > 0, response.count <= maximumResponseBytes else { throw ScarecrowMacError.speechStack("empty or oversized response") }
        let line = response.split(separator: 10, maxSplits: 1).first ?? response[...]
        guard let object = try JSONSerialization.jsonObject(with: Data(line)) as? [String: Any] else { throw ScarecrowMacError.speechStack("malformed response") }
        if let status = object["status"] as? String, status.caseInsensitiveCompare("busy") == .orderedSame { throw ScarecrowMacError.busy }
        guard let transcript = object["transcript"] as? String else { throw ScarecrowMacError.speechStack("response has no transcript") }
        return transcript
    }
}

@MainActor
public final class ScarecrowMacViewModel: ObservableObject {
    @Published public var sessionID = ""
    @Published public private(set) var accountState: ScarecrowMacAccountState = .checking
    @Published public private(set) var progressMessage = "Ready"
    @Published public private(set) var progressFraction = 0.0
    @Published public private(set) var transcript = ""
    @Published public private(set) var errorMessage: String?
    private let coordinator: ScarecrowMacCoordinator
    private let account: any ScarecrowMacAccountProviding

    public init(coordinator: ScarecrowMacCoordinator, account: any ScarecrowMacAccountProviding) {
        self.coordinator = coordinator
        self.account = account
    }

    public var canRun: Bool {
        accountState == .available && ScarecrowMacCoordinator.isValidSessionID(sessionID)
    }

    public func refreshAccount() async {
        accountState = .checking
        accountState = await account.accountState()
        if accountState == .unavailable {
            errorMessage = "Sign in to iCloud on this Mac before fetching a session."
        } else if errorMessage == "Sign in to iCloud on this Mac before fetching a session." {
            errorMessage = nil
        }
    }

    public func run() {
        guard accountState == .available else {
            errorMessage = "Sign in to iCloud on this Mac before fetching a session."
            return
        }
        errorMessage = nil
        transcript = ""
        let id = sessionID
        Task {
            do {
                _ = try await coordinator.run(sessionID: id, onProgress: { [weak self] update in
                    Task { @MainActor in self?.progressMessage = update.message; self?.progressFraction = update.fraction }
                }, onTranscript: { [weak self] value in
                    Task { @MainActor in self?.transcript = value }
                })
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }
}

@MainActor
public final class LiveScarecrowMacAccountProvider: ScarecrowMacAccountProviding {
    private let container: CKContainer

    public init(container: CKContainer = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios")) {
        self.container = container
    }

    public func accountState() async -> ScarecrowMacAccountState {
        do {
            return try await container.accountStatus() == .available ? .available : .unavailable
        } catch {
            return .unavailable
        }
    }
}

public struct ScarecrowMacContentView: View {
    @ObservedObject private var model: ScarecrowMacViewModel

    public init(model: ScarecrowMacViewModel) { self.model = model }

    public var body: some View {
        Form {
            Section("iCloud account") {
                Label(
                    model.accountState == .available ? "iCloud account available" : "iCloud account unavailable",
                    systemImage: model.accountState == .available ? "checkmark.circle" : "icloud.slash")
            }
            Section("iCloud session") {
                TextField("Session ID", text: $model.sessionID)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityLabel("Session ID")
                Button("Fetch and transcribe") { model.run() }
                    .disabled(!model.canRun)
                    .accessibilityIdentifier("fetch-and-transcribe")
            }
            Section("Progress") {
                ProgressView(value: model.progressFraction)
                Text(model.progressMessage).accessibilityIdentifier("progress-message")
            }
            if let errorMessage = model.errorMessage {
                Section("Error") { Text(errorMessage).foregroundStyle(.red).accessibilityIdentifier("error-message") }
            }
            Section("Transcript") {
                Text(model.transcript.isEmpty ? "No transcript yet" : model.transcript)
                    .textSelection(.enabled)
                    .accessibilityIdentifier("transcript")
            }
        }
        .padding()
        .frame(minWidth: 480, minHeight: 360)
        .task { await model.refreshAccount() }
    }
}

@main
struct ScarecrowMacApp: App {
    var body: some Scene {
        WindowGroup { ScarecrowMacContentView(model: makeModel()) }
    }

    private func makeModel() -> ScarecrowMacViewModel {
        guard let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first else {
            fatalError("Application Support is unavailable")
        }
        let support = appSupport.appendingPathComponent("Scarecrow", isDirectory: true)
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil {
            return ScarecrowMacViewModel(
                coordinator: ScarecrowMacCoordinator(
                    database: ScarecrowMacTestHostDatabase(),
                    stagingDirectory: support,
                    speechStack: ScarecrowMacTestHostSpeechStack()),
                account: ScarecrowMacTestHostAccount())
        }
        let container = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios")
        return ScarecrowMacViewModel(coordinator: ScarecrowMacCoordinator(
            database: ScarecrowCloudKitDatabase(database: container.privateCloudDatabase),
            stagingDirectory: support,
            speechStack: ScarecrowUnixSpeechStack(socketPath: "/tmp/scarecrow-speech.sock")),
            account: LiveScarecrowMacAccountProvider(container: container))
    }
}

private struct ScarecrowMacTestHostDatabase: ScarecrowCloudDatabase {
    func save(_ record: CKRecord) async throws -> CKRecord {
        throw ScarecrowCloudError.accountUnavailable
    }

    func record(for recordID: CKRecord.ID) async throws -> CKRecord {
        throw ScarecrowCloudError.accountUnavailable
    }
}

private struct ScarecrowMacTestHostSpeechStack: ScarecrowSpeechStack {
    func transcribe(wavURL: URL, timeout: TimeInterval) async throws -> String {
        throw ScarecrowMacError.speechStack("unit-test host does not use the live speech stack")
    }
}

@MainActor
private struct ScarecrowMacTestHostAccount: ScarecrowMacAccountProviding {
    func accountState() async -> ScarecrowMacAccountState { .unavailable }
}
