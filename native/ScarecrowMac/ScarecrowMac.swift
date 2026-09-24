import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public enum ScarecrowMacTextSize: String, CaseIterable, Identifiable, Sendable {
    case standard
    case large
    case extraLarge

    public static let userDefaultsKey = "ScarecrowMacTextSize"
    public static let defaultChoice = ScarecrowMacTextSize.large

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .standard: return "Standard"
        case .large: return "Large"
        case .extraLarge: return "Extra Large"
        }
    }

    public var dynamicTypeSize: DynamicTypeSize {
        switch self {
        case .standard: return .xLarge
        case .large: return .xxLarge
        case .extraLarge: return .xxxLarge
        }
    }
}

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

public enum ScarecrowMacLibraryLocationError: Error, Equatable, LocalizedError, Sendable {
    case notLocalDirectory

    public var errorDescription: String? {
        "Choose a local folder for the recording library."
    }
}

/// Resolves and persists the Mac-only recording-library location. This never
/// migrates, copies, or deletes recordings; it only selects the root used by
/// future local recorder and transfer work.
public enum ScarecrowMacLibraryLocation {
    public static let userDefaultsKey = "ScarecrowMacRecordingsDirectory"

    public static func resolve(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        savedPath: String? = UserDefaults.standard.string(forKey: userDefaultsKey),
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> URL {
        let selectedPath = environment["SCARECROW_DEFAULT_RECORDINGS_DIR"]
            .flatMap(Self.nonEmptyPath)
            ?? savedPath.flatMap(Self.nonEmptyPath)
        return (selectedPath.map { URL(fileURLWithPath: $0) }
            ?? homeDirectory.appendingPathComponent("recordings", isDirectory: true))
            .standardizedFileURL
    }

    public static func hasEnvironmentOverride(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        environment["SCARECROW_DEFAULT_RECORDINGS_DIR"].flatMap(Self.nonEmptyPath) != nil
    }

    @discardableResult
    public static func validateAndPersist(
        _ directory: URL,
        fileManager: FileManager = .default,
        defaults: UserDefaults = .standard
    ) throws -> URL {
        guard directory.isFileURL else { throw ScarecrowMacLibraryLocationError.notLocalDirectory }
        let standardized = directory.standardizedFileURL
        var isDirectory: ObjCBool = false
        if fileManager.fileExists(atPath: standardized.path, isDirectory: &isDirectory) {
            guard isDirectory.boolValue else { throw ScarecrowMacLibraryLocationError.notLocalDirectory }
        } else {
            try fileManager.createDirectory(at: standardized, withIntermediateDirectories: true)
        }
        defaults.set(standardized.path, forKey: userDefaultsKey)
        return standardized
    }

    private static func nonEmptyPath(_ path: String) -> String? {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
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
public protocol ScarecrowMacTranscribing: Sendable {
    func run(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowMacProgress) -> Void,
        onTranscript: @Sendable @escaping (String) -> Void
    ) async throws -> ScarecrowMacRunResult
}

public struct ScarecrowMacCoordinator: @unchecked Sendable, ScarecrowMacTranscribing {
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

/// Speech-stack daemon protocol version supported by this client.
public enum ScarecrowSpeechDaemonProtocol {
    public static let version = 2
    public static let requestFrameType: UInt8 = 1
    public static let resultFrameType: UInt8 = 2
    public static let errorFrameType: UInt8 = 3

    public static func request(audioPath: String, requestID: String = UUID().uuidString, timeout: TimeInterval) throws -> Data {
        let payload = try JSONSerialization.data(withJSONObject: [
            "protocol_version": version,
            "request_id": requestID,
            "kind": "stt_path",
            "params": ["audio_path": audioPath],
            "lane": "interactive",
            "timeout": timeout,
        ], options: [])
        return frame(type: requestFrameType, payload: payload)
    }

    public static func frame(type: UInt8, payload: Data) -> Data {
        var length = UInt32(payload.count + 1).bigEndian
        var data = Data(bytes: &length, count: MemoryLayout<UInt32>.size)
        data.append(type)
        data.append(payload)
        return data
    }

    public static func transcript(frameType: UInt8, payload: Data) throws -> String {
        guard let object = try JSONSerialization.jsonObject(with: payload) as? [String: Any] else {
            throw ScarecrowMacError.speechStack("malformed response")
        }
        if frameType == errorFrameType {
            let errorClass = (object["error_class"] as? String) ?? (object["error_type"] as? String) ?? ""
            let message = (object["message"] as? String) ?? "speech daemon error"
            if errorClass.caseInsensitiveCompare("busy") == .orderedSame { throw ScarecrowMacError.busy }
            if errorClass.caseInsensitiveCompare("timeout") == .orderedSame { throw ScarecrowMacError.timeout("speech request") }
            throw ScarecrowMacError.speechStack(message)
        }
        guard frameType == resultFrameType,
              let result = object["result"] as? [String: Any],
              let text = result["text"] as? String else {
            throw ScarecrowMacError.speechStack("response has no transcript")
        }
        return text
    }
}

/// A single framed request/response over the speech-stack Unix-domain socket.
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
        let request = try ScarecrowSpeechDaemonProtocol.request(audioPath: wavURL.path, timeout: timeout)
        var sent = 0
        while sent < request.count {
            let count = request.withUnsafeBytes { bytes in
                send(fd, bytes.baseAddress?.advanced(by: sent), request.count - sent, 0)
            }
            guard count > 0 else { throw ScarecrowMacError.speechStack("request was not fully sent") }
            sent += count
        }
        let header = try receiveExactly(fd: fd, count: MemoryLayout<UInt32>.size)
        let frameLength = header.withUnsafeBytes { UInt32(bigEndian: $0.loadUnaligned(as: UInt32.self)) }
        guard frameLength >= 1, frameLength <= maximumResponseBytes else {
            throw ScarecrowMacError.speechStack("empty or oversized response")
        }
        let body = try receiveExactly(fd: fd, count: Int(frameLength))
        guard let frameType = body.first else { throw ScarecrowMacError.speechStack("empty response") }
        return try ScarecrowSpeechDaemonProtocol.transcript(frameType: frameType, payload: body.dropFirst())
    }

    private static func receiveExactly(fd: Int32, count: Int) throws -> Data {
        var result = Data()
        var buffer = [UInt8](repeating: 0, count: min(4096, count))
        while result.count < count {
            let received = recv(fd, &buffer, min(buffer.count, count - result.count), 0)
            if received < 0, errno == EAGAIN || errno == EWOULDBLOCK {
                throw ScarecrowMacError.timeout("speech request")
            }
            guard received > 0 else { throw ScarecrowMacError.speechStack("connection closed before a complete response") }
            result.append(contentsOf: buffer[0..<received])
        }
        return result
    }
}

public enum ScarecrowSpeechStackEndpoint {
    public static let defaultsKey = "SpeechStackSocketPath"

    public static func resolve(defaults: UserDefaults = .standard, bundle: Bundle = .main) -> String? {
        resolve(
            override: defaults.string(forKey: defaultsKey),
            stamped: bundle.object(forInfoDictionaryKey: defaultsKey) as? String)
    }

    public static func resolve(override: String?, stamped: String?) -> String? {
        [override, stamped]
            .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first { !$0.isEmpty }
    }
}

public struct ScarecrowLatestSession: Equatable, Sendable {
    public let sessionID: String
    public let recordedAt: Date?

    public init(sessionID: String, recordedAt: Date? = nil) throws {
        guard ScarecrowMacCoordinator.isValidSessionID(sessionID) else { throw ScarecrowMacError.invalidSessionID }
        self.sessionID = sessionID
        self.recordedAt = recordedAt
    }
}

public protocol ScarecrowLatestSessionProviding: Sendable {
    func fetchLatestSession() async throws -> ScarecrowLatestSession
}

/// The pointer is a single exact record. There are no queries, indexes,
/// subscriptions, or directory scans in the Mac lane.
public struct ScarecrowCloudKitLatestSessionProvider: ScarecrowLatestSessionProviding, @unchecked Sendable {
    public static let recordName = "latest-session"
    public static let recordType = "LatestSession"

    private let database: any ScarecrowCloudDatabase
    private let fetchTimeout: TimeInterval

    public init(database: any ScarecrowCloudDatabase, fetchTimeout: TimeInterval = 10) {
        self.database = database
        self.fetchTimeout = fetchTimeout
    }

    public func fetchLatestSession() async throws -> ScarecrowLatestSession {
        do {
            let record = try await withTimeout(seconds: fetchTimeout, operation: "Latest iCloud session fetch") {
                try await database.record(for: CKRecord.ID(recordName: Self.recordName))
            }
            guard record.recordType == Self.recordType, record.recordID.recordName == Self.recordName,
                  let sessionID = record["session_id"] as? String else {
                throw ScarecrowMacError.invalidRecord("LatestSession pointer is incomplete")
            }
            let recordedAt = (record["created_at"] as? Date) ?? (record["recorded_at"] as? Date)
            return try ScarecrowLatestSession(sessionID: sessionID, recordedAt: recordedAt)
        } catch let error as ScarecrowCloudError {
            switch error {
            case .accountUnavailable: throw ScarecrowMacError.accountUnavailable
            case .permissionDenied: throw ScarecrowMacError.permissionDenied
            case .recordNotFound: throw ScarecrowMacError.recordNotFound(Self.recordName)
            default: throw ScarecrowMacError.invalidRecord(error.localizedDescription)
            }
        } catch is TimeoutError {
            throw ScarecrowMacError.timeout("Latest iCloud session fetch")
        } catch let error as ScarecrowMacError {
            throw error
        } catch {
            throw ScarecrowMacError.invalidRecord(error.localizedDescription)
        }
    }
}

@MainActor
public final class ScarecrowMacViewModel: ObservableObject {
    public typealias Sleep = @Sendable (TimeInterval) async throws -> Void
    public static let defaultPollInterval: TimeInterval = 3

    @Published public private(set) var status = "Starting iCloud watch"
    @Published public private(set) var transcript = ""
    @Published public private(set) var lastRecordingAt: Date?
    @Published public private(set) var isMonitoring = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var progressFraction = 0.0

    private let latestSession: any ScarecrowLatestSessionProviding
    private let coordinator: any ScarecrowMacTranscribing
    private let pollInterval: TimeInterval
    private let sleep: Sleep
    private var monitorTask: Task<Void, Never>?
    private var generation = 0
    private var lastHandledSessionID: String?

    public init(
        latestSession: any ScarecrowLatestSessionProviding,
        coordinator: any ScarecrowMacTranscribing,
        pollInterval: TimeInterval = ScarecrowMacViewModel.defaultPollInterval,
        sleep: @escaping Sleep = ScarecrowMacViewModel.defaultSleep
    ) {
        self.latestSession = latestSession
        self.coordinator = coordinator
        self.pollInterval = max(0.01, pollInterval)
        self.sleep = sleep
    }

    public func startMonitoring() {
        guard monitorTask == nil else { return }
        generation += 1
        let runGeneration = generation
        isMonitoring = true
        status = "Checking iCloud…"
        monitorTask = Task { [weak self] in
            guard let self else { return }
            await self.monitorLoop(generation: runGeneration)
        }
    }

    public func stopMonitoring() {
        generation += 1
        monitorTask?.cancel()
        monitorTask = nil
        isMonitoring = false
        status = "Monitoring paused"
    }

    public func refresh() {
        stopMonitoring()
        startMonitoring()
    }

    private func monitorLoop(generation runGeneration: Int) async {
        defer {
            if generation == runGeneration {
                monitorTask = nil
                isMonitoring = false
            }
        }
        while !Task.isCancelled && generation == runGeneration {
            status = "Checking iCloud…"
            do {
                let pointer = try await latestSession.fetchLatestSession()
                lastRecordingAt = pointer.recordedAt
                if pointer.sessionID != lastHandledSessionID {
                    status = "New recording found"
                    progressFraction = 0
                    let result = try await coordinator.run(
                        sessionID: pointer.sessionID,
                        onProgress: { [weak self] progress in
                            Task { @MainActor in
                                guard let self, self.generation == runGeneration else { return }
                                self.status = progress.message
                                self.progressFraction = progress.fraction
                            }
                        },
                        onTranscript: { _ in })
                    guard generation == runGeneration, !Task.isCancelled else { return }
                    transcript = result.transcript
                    lastHandledSessionID = pointer.sessionID
                }
                errorMessage = nil
                status = "Watching iCloud"
            } catch is CancellationError {
                return
            } catch let error as ScarecrowMacError {
                errorMessage = error.localizedDescription
                status = error == .accountUnavailable ? "iCloud unavailable — retrying" : "Couldn’t check iCloud — retrying"
            } catch {
                errorMessage = error.localizedDescription
                status = "Couldn’t check iCloud — retrying"
            }
            guard generation == runGeneration, !Task.isCancelled else { return }
            status = "Next iCloud check in \(Int(pollInterval.rounded())) seconds"
            do { try await sleep(pollInterval) } catch { return }
        }
    }

    public static let defaultSleep: Sleep = { seconds in
        try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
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

@MainActor
public protocol ScarecrowMacMicrophonePermissionProviding: AnyObject {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { get }
    func requestRecordingPermission() async -> Bool
}

public enum ScarecrowMacMicrophonePermissionState: Equatable {
    case allowed
    case notRequested
    case denied

    public var label: String {
        switch self {
        case .allowed: "Allowed"
        case .notRequested: "Not requested"
        case .denied: "Denied"
        }
    }

    public var detail: String {
        switch self {
        case .allowed: "Scarecrow can use this Mac’s microphone."
        case .notRequested: "Allow microphone access before recording."
        case .denied: "Microphone access is off. Allow Scarecrow in System Settings."
        }
    }

    public var symbolName: String {
        switch self {
        case .allowed: "checkmark.circle"
        case .notRequested: "mic.badge.plus"
        case .denied: "mic.slash"
        }
    }
}

@MainActor
public final class LiveScarecrowMacMicrophonePermissionProvider: ScarecrowMacMicrophonePermissionProviding {
    public init() {}

    public var recordingPermission: ScarecrowMacMicrophonePermissionState {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: .allowed
        case .undetermined: .notRequested
        case .denied: .denied
        @unknown default: .denied
        }
    }

    public func requestRecordingPermission() async -> Bool {
        switch recordingPermission {
        case .allowed:
            return true
        case .denied:
            return false
        case .notRequested:
            return await AVAudioApplication.requestRecordPermission()
        }
    }
}

public enum ScarecrowTranscriptLane: Equatable {
    case microphone
    case system
    case event

    init(source: String?) {
        switch source?.lowercased() {
        case "mic", "microphone": self = .microphone
        case "sys", "system": self = .system
        default: self = .event
        }
    }

    var label: String {
        switch self {
        case .microphone: "MIC"
        case .system: "SYSTEM"
        case .event: "EVENT"
        }
    }
}

public struct ScarecrowTranscriptLine: Equatable {
    public let lane: ScarecrowTranscriptLane
    public let text: String
    /// Recording position, in seconds, when this line arrived. Drives the shared
    /// time column: the two speech lanes drain on different schedules, so
    /// arrival order alone cannot align them against a clock.
    public let elapsed: Double

    public var displayText: String { "[\(lane.label)] \(text)" }

    public init(lane: ScarecrowTranscriptLane, text: String, elapsed: Double = 0) {
        self.lane = lane
        self.text = text
        self.elapsed = elapsed
    }
}

/// One row of the transcript table: every line that landed in the same slice of
/// the recording, split into the three content columns.
///
/// Rows are keyed by slice index rather than by arrival order. The microphone
/// and system-audio lanes drain on different schedules, so a system line for an
/// earlier slice routinely arrives after a later microphone line; merging by
/// index keeps each line in the row it belongs to. This mirrors the TUI's
/// two-column view, which buckets for the same reason.
public struct ScarecrowTranscriptBucket: Equatable, Identifiable {
    /// Width of one row, in seconds of recording time.
    public static let span: Double = 5
    /// Rows retained. Matches the TUI's cap; `Grid` is not lazy, so an
    /// unbounded row count would make a long session's view grow without limit.
    public static let retainedRows = 125

    public let index: Int
    public var microphone: [String]
    public var events: [String]
    public var system: [String]

    public var id: Int { index }
    public var startElapsed: Double { Double(index) * Self.span }

    public init(
        index: Int,
        microphone: [String] = [],
        events: [String] = [],
        system: [String] = []
    ) {
        self.index = index
        self.microphone = microphone
        self.events = events
        self.system = system
    }

    /// Files one line into this row's lane.
    public mutating func append(_ line: ScarecrowTranscriptLine) {
        switch line.lane {
        case .microphone: microphone.append(line.text)
        case .event: events.append(line.text)
        case .system: system.append(line.text)
        }
    }

    /// Groups transcript lines into fixed time slices, keeping the newest rows.
    public static func rows(
        from lines: [ScarecrowTranscriptLine],
        retaining limit: Int = ScarecrowTranscriptBucket.retainedRows
    ) -> [ScarecrowTranscriptBucket] {
        var byIndex: [Int: ScarecrowTranscriptBucket] = [:]
        for line in lines {
            let index = max(0, Int((line.elapsed / span).rounded(.down)))
            var row = byIndex[index] ?? ScarecrowTranscriptBucket(index: index)
            row.append(line)
            byIndex[index] = row
        }
        let ordered = byIndex.keys.sorted().compactMap { byIndex[$0] }
        return ordered.count > limit ? Array(ordered.suffix(limit)) : ordered
    }

    /// Elapsed recording time as `MM:SS`, or `H:MM:SS` past an hour.
    public static func elapsedLabel(_ seconds: Double) -> String {
        let total = Int(max(0, seconds))
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        let secs = total % 60
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, secs)
            : String(format: "%02d:%02d", minutes, secs)
    }

    private static let clockFormatter: DateFormatter = {
        let formatter = DateFormatter()
        // Fixed 24h format: this is a log timestamp, not a localized time.
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm"
        return formatter
    }()

    /// Wall-clock time as `HH:MM`, 24-hour, in the recorder's local zone.
    public static func clockLabel(_ date: Date) -> String {
        clockFormatter.string(from: date)
    }
}

@MainActor
public final class ScarecrowMacCaptureTelemetry: ObservableObject {
    @Published public private(set) var micLevel: Double = 0.0
    @Published public private(set) var systemLevel: Double = 0.0
    @Published public private(set) var elapsed: Double = 0.0
    @Published public private(set) var wordCount: Int = 0

    public init(
        micLevel: Double = 0.0,
        systemLevel: Double = 0.0,
        elapsed: Double = 0.0,
        wordCount: Int = 0
    ) {
        self.micLevel = micLevel
        self.systemLevel = systemLevel
        self.elapsed = elapsed
        self.wordCount = wordCount
    }

    public func update(
        micLevel: Double? = nil,
        systemLevel: Double? = nil,
        elapsed: Double? = nil,
        wordCount: Int? = nil
    ) {
        if let micLevel, self.micLevel != micLevel {
            self.micLevel = micLevel
        }
        if let systemLevel, self.systemLevel != systemLevel {
            self.systemLevel = systemLevel
        }
        if let elapsed, elapsed >= self.elapsed, self.elapsed != elapsed {
            self.elapsed = elapsed
        }
        if let wordCount, self.wordCount != wordCount {
            self.wordCount = wordCount
        }
    }

    public func reset() {
        if micLevel != 0.0 { micLevel = 0.0 }
        if systemLevel != 0.0 { systemLevel = 0.0 }
        if elapsed != 0.0 { elapsed = 0.0 }
        if wordCount != 0 { wordCount = 0 }
    }
}

@MainActor
public final class ScarecrowLocalRecorderViewModel: ObservableObject {
    @Published public private(set) var connectionState: ScarecrowBridgeConnectionState = .disconnected
    @Published public private(set) var runtimeState: ScarecrowBridgeRuntimeState = .idle
    @Published public private(set) var status = "Preparing local recorder"
    @Published public private(set) var transcriptLines: [ScarecrowTranscriptLine] = []
    /// Monotonically advances for every appended line, including when bounded
    /// retention trims an older line and leaves `transcriptLines.count` flat.
    @Published public private(set) var transcriptAppendRevision = 0
    /// The transcript table's rows, maintained incrementally as lines arrive
    /// rather than rebuilt from `transcriptLines` on every SwiftUI body pass
    /// (which, before this, meant every `micLevel`/`systemLevel` meter tick
    /// re-bucketed the whole session).
    @Published public private(set) var transcriptRows: [ScarecrowTranscriptBucket] = []
    /// Timestamp of the latest transcript event from the bridge, used for
    /// delivery latency diagnostics. Content-free and nil outside an active transcript arrival.
    public private(set) var latestTranscriptEventTimestamp: Date?
    /// Earliest unobserved transcript event timestamp since last observation or session reset.
    public private(set) var earliestUnobservedTranscriptTimestamp: Date?
    /// Latest unobserved transcript event timestamp since last observation or session reset.
    public private(set) var latestUnobservedTranscriptTimestamp: Date?
    private var hasPendingTranscriptEvents = false
    private var lastObservedTranscriptAppendRevision = 0
    /// Wall-clock instant the current recording started, used to label the
    /// transcript's time column. Nil outside a session.
    @Published public private(set) var sessionStart: Date?
    public let telemetry: ScarecrowMacCaptureTelemetry
    public var micLevel: Double { telemetry.micLevel }
    public var systemLevel: Double { telemetry.systemLevel }
    public var elapsed: Double { telemetry.elapsed }
    public var wordCount: Int { telemetry.wordCount }
    @Published public private(set) var pendingDecision: ScarecrowBridgeDecisionRequest?
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var annotationNotice: String?
    @Published public private(set) var annotationNoticeIsError = false
    @Published public private(set) var isAnnotationMutationInFlight = false
    @Published public private(set) var annotationMutationLabel: String?
    /// Annotations saved since this session started, oldest first.
    @Published public private(set) var savedAnnotations: [ScarecrowMacSavedAnnotation] = []
    /// Local session counter, bumped at every session boundary. A snapshot
    /// reply is adopted only if no boundary happened between the request and
    /// the reply — otherwise a reply about the PREVIOUS session would repaint
    /// the new one's (empty) list with the old one's annotations.
    private var annotationEpoch = 0
    private var requestedAnnotationEpoch: Int?
    /// Highest revision already applied, so a snapshot that raced past a newer
    /// edit is discarded instead of overwriting it.
    private var appliedAnnotationRevision = 0
    private var annotationSessionID: String?
    /// Start owns a short lifecycle lease while its response is pending. The
    /// recorder refuses read queries during that lease, so refreshes observed
    /// on capabilities/state events are deferred until start completes.
    private var startLifecycleLeaseActive = false
    /// Automatic annotation and input inventory reads share the recorder's
    /// single command slot. Keep one ordered reader and coalesce requests by
    /// session epoch so reconnect/start events cannot race each other.
    private var automaticMetadataRefreshTask: Task<Void, Never>?
    /// True only while the automatic reader owns the recorder command slot.
    /// Start waits for this bounded bridge response, but never for a queued
    /// refresh or the reader's retry backoff.
    private var automaticMetadataCommandInFlight = false
    private var pendingAutomaticAnnotationEpoch: Int?
    private var pendingAutomaticInputEpoch: Int?
    private var requestedAutomaticAnnotationEpoch: Int?
    private var requestedAutomaticInputEpoch: Int?
    /// True once the recorder has sent its own session start. From then on the
    /// locally derived anchor is never used, so a pause cannot move it.
    private var hasAuthoritativeSessionStart = false
    @Published public private(set) var isRetrying = false
    /// A live capture lost its connected recorder before an explicit terminal
    /// lifecycle event. Its visible telemetry stays available until the owner
    /// starts another capture or explicitly stops/discards it.
    @Published public private(set) var recorderSessionInterrupted = false
    @Published public private(set) var capabilities: Set<String> = []
    @Published public private(set) var inputDevices: [ScarecrowBridgeInputDevice] = []
    @Published public private(set) var selectedInputID: Int?
    @Published public private(set) var hasLoadedInputDevices = false

    /// The text shown by the input menu always identifies the recorder's
    /// selected microphone. Before the recorder has returned its inventory,
    /// avoid guessing from a system-default device.
    public var activeInputLabel: String {
        guard connectionState == .connected else { return "Active mic: Unavailable" }
        guard hasLoadedInputDevices else { return "Active mic: Loading…" }
        guard !inputDevices.isEmpty else { return "Active mic: No microphone available" }
        guard let selectedInputID else { return "Active mic: No active microphone" }
        guard let device = inputDevices.first(where: { $0.id == selectedInputID }) else {
            return "Active mic: Device unavailable"
        }
        return "Active mic: \(device.name)"
    }
    @Published public private(set) var micMuted = false
    @Published public private(set) var systemMuted = false
    @Published public private(set) var micGain = "normal"
    @Published public private(set) var systemGain = "normal"
    @Published public private(set) var processingProgress: String?
    @Published public private(set) var isRequestingMicrophonePermission = false
    @Published public private(set) var isStarting = false
    @Published public private(set) var isPausing = false
    @Published public private(set) var microphonePermissionState: ScarecrowMacMicrophonePermissionState
    @Published public private(set) var isAwaitingSummaryRevision = false
    @Published public private(set) var pendingProcessingControl: String?
    @Published public var speakerRecallNotice: String?
    /// Whether the live transcript should auto-scroll to new lines. True by
    /// default; false once the owner has scrolled up to read history, so a
    /// new line arriving mid-recording does not yank them back to the bottom.
    @Published public private(set) var isFollowingTranscript = true

    @Published public var sessionName = ""
    @Published public var contextText = ""
    @Published public var taskText = ""
    @Published public var speakerHints = ""
    @Published public var noteText = ""
    @Published public var decisionText = ""
    @Published public var summaryRevisionInstructions = ""

    private let bridge: any ScarecrowBridgeServing
    private let microphonePermission: any ScarecrowMacMicrophonePermissionProviding

    public init(
        bridge: any ScarecrowBridgeServing,
        microphonePermission: any ScarecrowMacMicrophonePermissionProviding = LiveScarecrowMacMicrophonePermissionProvider(),
        telemetry: ScarecrowMacCaptureTelemetry = ScarecrowMacCaptureTelemetry()
    ) {
        self.bridge = bridge
        self.microphonePermission = microphonePermission
        self.telemetry = telemetry
        microphonePermissionState = microphonePermission.recordingPermission
        bridge.onConnectionState = { [weak self] state in self?.apply(connection: state) }
        bridge.onEvent = { [weak self] event in self?.apply(event: event) }
    }

    public var canStart: Bool {
        !isRequestingMicrophonePermission
            && !isStarting
            && connectionState == .connected
            && [.idle, .stopped, .discarded].contains(runtimeState)
    }
    public var canPause: Bool { runtimeState == .recording && !isPausing }
    public var canResume: Bool { runtimeState == .paused }
    public var canStop: Bool { runtimeState == .recording || runtimeState == .paused }
    public var canAnnotate: Bool { runtimeState == .recording || runtimeState == .paused }
    public var canChangeRecordingsDirectory: Bool {
        ![.recording, .paused, .processing].contains(runtimeState)
    }
    public var showsConnectionProgress: Bool {
        if isRetrying { return true }
        switch connectionState {
        case .connecting, .restarting: return true
        default: return false
        }
    }
    public var supportsAudioControls: Bool { capabilities.contains("audio_controls") }
    public var supportsInputSelection: Bool { capabilities.contains("input_devices") }
    public var canSwitchInput: Bool {
        connectionState == .connected
            && supportsInputSelection
            && hasLoadedInputDevices
            && canStop
    }
    public var supportsQuickStop: Bool { capabilities.contains("quick_stop") }
    public var supportsSpeakerRecall: Bool { capabilities.contains("speaker_recall") }
    public var unsupportedCapabilityMessage: String? {
        guard connectionState == .connected, !supportsAudioControls else { return nil }
        return "This recorder does not advertise audio controls. Update or reconnect the local recorder."
    }

    public func connect() async { await bridge.connect() }
    public func disconnect() { bridge.disconnect() }
    public func reconfigure(recordingsDirectory: URL) async {
        guard canChangeRecordingsDirectory else { return }
        status = "Switching recording folder…"
        await bridge.reconfigure(recordingsDirectory: recordingsDirectory.standardizedFileURL)
    }
    public func retryConnection() {
        isRetrying = true
        status = "Reconnecting local recorder…"
        bridge.disconnect()
        Task { await bridge.connect() }
    }

    public func refreshMicrophonePermission() {
        microphonePermissionState = microphonePermission.recordingPermission
    }

    public func requestMicrophonePermission() {
        guard microphonePermissionState == .notRequested,
              !isRequestingMicrophonePermission else { return }
        requestMicrophonePermission(startPayload: nil)
    }

    public func start() {
        guard canStart else { return }
        let payload = sessionName.isEmpty ? [:] : ["session_name": sessionName]
        isStarting = true
        startLifecycleLeaseActive = true
        requestMicrophonePermission(startPayload: payload)
    }

    private func requestMicrophonePermission(startPayload: [String: String]?) {
        isRequestingMicrophonePermission = true
        errorMessage = nil
        status = "Requesting microphone access…"
        Task { @MainActor [weak self] in
            guard let self else { return }
            let granted = await microphonePermission.requestRecordingPermission()
            guard !Task.isCancelled else { return }
            isRequestingMicrophonePermission = false
            refreshMicrophonePermission()
            guard granted else {
                isStarting = false
                finishStartLifecycleLease()
                status = "Microphone access required"
                errorMessage = "Microphone access is required to record. Allow Scarecrow in System Settings, then try again."
                return
            }
            status = "Microphone access allowed"
            guard let startPayload else { return }
            guard connectionState == .connected,
                  [.idle, .stopped, .discarded].contains(runtimeState) else {
                isStarting = false
                finishStartLifecycleLease()
                return
            }
            // The bridge bounds every command response. Await only the read
            // that already owns its one command slot; queued metadata stays
            // held by the lease and cannot turn this into an unbounded wait.
            await waitForInFlightAutomaticMetadataCommand()
            guard connectionState == .connected,
                  [.idle, .stopped, .discarded].contains(runtimeState) else {
                isStarting = false
                finishStartLifecycleLease()
                return
            }
            command(
                "start",
                payload: startPayload,
                onFailure: { [weak self] in
                    guard let self else { return }
                    isStarting = false
                    finishStartLifecycleLease()
                },
                onSuccess: { [weak self] in
                    self?.finishStartLifecycleLease()
                })
        }
    }
    public func pause() {
        guard canPause else { return }
        isPausing = true
        status = "Pausing…"
        command(
            "pause",
            onFailure: { [weak self] in self?.isPausing = false })
    }
    public func resume() { command("resume") }
    public func stop() { command("stop") }
    public func stopWithoutSummary() {
        guard canStop else { return }
        guard supportsQuickStop else {
            errorMessage = "This recorder does not advertise quick stop. Update or reconnect the local recorder."
            return
        }
        command("stop_without_summary")
    }
    public func discard() {
        if runtimeState == .processing {
            requestProcessingControl("discard")
        } else {
            command("discard")
        }
    }
    public func skipProcessing() { requestProcessingControl("skip") }
    public func flush() { command("flush") }
    public func refreshInputDevices(reportFailure: Bool = true) {
        command("input_devices", reportFailure: reportFailure)
    }
    /// The transcript view reports whether its bottom sentinel is visible,
    /// i.e. whether the owner is at the live edge or has scrolled up.
    public func setIsFollowingTranscript(_ following: Bool) {
        isFollowingTranscript = following
    }
    /// "Jump to latest" -- resumes auto-scroll on the next appended line.
    public func jumpToLatestTranscript() {
        isFollowingTranscript = true
    }
    /// Asks the recorder what the durable annotation history currently means.
    ///
    /// The saved-annotation list is maintained optimistically, so a client
    /// that connects to a capture already in progress, or reconnects after a
    /// dropped socket, would otherwise show an empty pane over a session full
    /// of notes. Replaying the projection is the only correct repair:
    /// reissuing the create/update/delete commands would duplicate operations.
    public func refreshAnnotations(reportFailure: Bool = true) {
        guard Self.activeRuntimeStates.contains(runtimeState) else { return }
        requestedAnnotationEpoch = annotationEpoch
        command("annotations", reportFailure: reportFailure)
    }

    /// Serializes best-effort metadata reads that the recorder admits one at a
    /// time. Each session epoch schedules at most one read of each kind. An
    /// annotation failure is isolated so input discovery still runs.
    private func refreshAutomaticMetadata(annotations: Bool, inputDevices: Bool) {
        guard connectionState == .connected else { return }
        let epoch = annotationEpoch
        if annotations,
           Self.activeRuntimeStates.contains(runtimeState),
           requestedAutomaticAnnotationEpoch != epoch {
            requestedAutomaticAnnotationEpoch = epoch
            pendingAutomaticAnnotationEpoch = epoch
            // Some peers publish the snapshot event before the send waiter
            // resumes. Correlate it at scheduling time so that early reply
            // is judged against the session that requested it.
            requestedAnnotationEpoch = epoch
        }
        if inputDevices,
           supportsInputSelection,
           requestedAutomaticInputEpoch != epoch {
            requestedAutomaticInputEpoch = epoch
            pendingAutomaticInputEpoch = epoch
        }
        guard !startLifecycleLeaseActive,
              automaticMetadataRefreshTask == nil else { return }
        automaticMetadataRefreshTask = Task { @MainActor [weak self] in
            await self?.drainAutomaticMetadataRefreshes()
        }
    }

    private func drainAutomaticMetadataRefreshes() async {
        while connectionState == .connected, !startLifecycleLeaseActive {
            if let epoch = pendingAutomaticAnnotationEpoch {
                pendingAutomaticAnnotationEpoch = nil
                guard epoch == annotationEpoch,
                      Self.activeRuntimeStates.contains(runtimeState) else { continue }
                requestedAnnotationEpoch = epoch
                do {
                    try await sendAutomaticMetadataCommand("annotations")
                    clearTransientRecorderTimeout()
                } catch {
                    // Input inventory is independent and is still attempted below.
                }
                continue
            }
            if let epoch = pendingAutomaticInputEpoch {
                pendingAutomaticInputEpoch = nil
                guard epoch == annotationEpoch,
                      connectionState == .connected,
                      supportsInputSelection else { continue }
                await sendAutomaticInputInventory(epoch: epoch)
                continue
            }
            break
        }
        automaticMetadataRefreshTask = nil
        if connectionState == .connected, !startLifecycleLeaseActive,
           pendingAutomaticAnnotationEpoch != nil || pendingAutomaticInputEpoch != nil {
            automaticMetadataRefreshTask = Task { @MainActor [weak self] in
                await self?.drainAutomaticMetadataRefreshes()
            }
        }
    }

    private func waitForInFlightAutomaticMetadataCommand() async {
        guard automaticMetadataCommandInFlight,
              let task = automaticMetadataRefreshTask else { return }
        await task.value
    }

    private func sendAutomaticMetadataCommand(_ name: String) async throws {
        automaticMetadataCommandInFlight = true
        defer { automaticMetadataCommandInFlight = false }
        try await bridge.send(command: name, payload: [:])
    }

    private func finishStartLifecycleLease() {
        startLifecycleLeaseActive = false
        refreshAutomaticMetadata(
            annotations: Self.activeRuntimeStates.contains(runtimeState),
            inputDevices: supportsInputSelection)
    }

    /// A user action may briefly own the recorder's command slot. Retry input
    /// discovery once after that lease can resolve, then stop; every other
    /// failure remains best effort and a reconnect can schedule a fresh read.
    private func sendAutomaticInputInventory(epoch: Int) async {
        guard !startLifecycleLeaseActive else { return }
        do {
            try await sendAutomaticMetadataCommand("input_devices")
            clearTransientRecorderTimeout()
        } catch {
            guard error as? ScarecrowBridgeClientError ==
                    .commandFailed("command operation is active"),
                  !startLifecycleLeaseActive else { return }
            try? await Task.sleep(for: .milliseconds(150))
            guard epoch == annotationEpoch,
                  connectionState == .connected,
                  !startLifecycleLeaseActive,
                  supportsInputSelection else { return }
            do {
                try await sendAutomaticMetadataCommand("input_devices")
                clearTransientRecorderTimeout()
            } catch {
                // One retry is the limit for this session epoch.
            }
        }
    }
    public func switchInput(to id: Int) {
        guard canSwitchInput, inputDevices.contains(where: { $0.id == id }) else { return }
        let previous = selectedInputID
        selectedInputID = id
        command("switch_input", payload: ["device_id": String(id)]) { [weak self] in
            self?.selectedInputID = previous
        }
    }
    public func setMuted(source: String, muted: Bool) {
        let previous = source == "mic" ? micMuted : systemMuted
        if source == "mic" { micMuted = muted } else { systemMuted = muted }
        command("mute", payload: ["source": source, "muted": String(muted)]) { [weak self] in
            if source == "mic" { self?.micMuted = previous } else { self?.systemMuted = previous }
        }
    }
    public func setGain(source: String, preset: String) {
        let previous = source == "mic" ? micGain : systemGain
        if source == "mic" { micGain = preset } else { systemGain = preset }
        command("gain", payload: ["source": source, "preset": preset]) { [weak self] in
            if source == "mic" { self?.micGain = previous } else { self?.systemGain = previous }
        }
    }
    public func recoverProcessing(sessionID: String) {
        // Targeted recovery asks the runtime to resume one named protected
        // session in place. It must never disconnect the bridge: a bare
        // reconnect would kill the very work Reprocess/Resume Decision
        // claims to resume, and would recover whatever session the runtime
        // discovers rather than the one the user selected.
        guard runtimeState != .processing else { return }
        command("recover", payload: ["session_dir": sessionID])
    }

    private func requestProcessingControl(_ action: String) {
        guard runtimeState == .processing,
              action == "discard" || pendingProcessingControl == nil else { return }
        pendingProcessingControl = action
        processingProgress = action == "discard"
            ? "Discard requested; finishing the current step safely…"
            : "Skip requested; finishing the current step safely…"
        Task {
            do {
                try await bridge.send(
                    command: action == "discard"
                        ? "discard_processing"
                        : "skip_processing",
                    payload: [:])
                errorMessage = nil
            } catch {
                pendingProcessingControl = nil
                record(error)
            }
        }
    }

    public func recallSpeakers() {
        guard supportsSpeakerRecall else { return }
        command("speaker_recall")
    }

    public func submitContext() { submitAnnotation(.context) }
    public func submitTask() { submitAnnotation(.task) }
    public func submitSpeakerHints() { submitAnnotation(.speakers) }
    public func submitNote() { submitAnnotation(.notes) }
    public func submitName() { submitAnnotation(.name) }

    public func resolveDecision(accepted: Bool) {
        guard let request = pendingDecision else { return }
        let value = decisionText.trimmingCharacters(in: .whitespacesAndNewlines)
        submitDecision(request, value: value, accepted: accepted, note: nil)
    }

    public func acceptSpeakerSuggestion() {
        guard let request = pendingDecision,
              request.kind.caseInsensitiveCompare("speaker") == .orderedSame,
              let suggestion = request.suggestion else { return }
        submitDecision(request, value: suggestion.name, accepted: true, note: nil)
    }

    public func acceptSummary() {
        guard let request = pendingDecision, request.kind.caseInsensitiveCompare("summary") == .orderedSame else { return }
        let editedBody = decisionText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !editedBody.isEmpty else {
            errorMessage = "The summary cannot be empty."
            return
        }
        submitDecision(request, value: "accept", accepted: true, note: editedBody)
    }

    public func sendSummaryForRevision() {
        guard let request = pendingDecision, request.kind.caseInsensitiveCompare("summary") == .orderedSame else { return }
        let instructions = summaryRevisionInstructions.trimmingCharacters(
            in: .whitespacesAndNewlines)
        guard !instructions.isEmpty else {
            errorMessage = "Enter revision instructions before sending."
            return
        }
        submitDecision(
            request,
            value: "edit",
            accepted: true,
            note: instructions,
            keepPendingForSummaryRevision: true)
    }

    public func applySummaryChanges() { sendSummaryForRevision() }

    public func acceptTasks() {
        guard let request = pendingDecision, request.kind.caseInsensitiveCompare("task") == .orderedSame else { return }
        submitDecision(request, value: "accept", accepted: true, note: nil)
    }

    public func replaceTasks() {
        guard let request = pendingDecision, request.kind.caseInsensitiveCompare("task") == .orderedSame else { return }
        let replacement = decisionText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !replacement.isEmpty else {
            errorMessage = "Enter replacement tasks before applying changes."
            return
        }
        submitDecision(request, value: "replace", accepted: true, note: replacement)
    }

    private func submitDecision(
        _ request: ScarecrowBridgeDecisionRequest,
        value: String,
        accepted: Bool,
        note: String?,
        keepPendingForSummaryRevision: Bool = false
    ) {
        let requestID = request.id
        Task {
            do {
                try await bridge.sendDecision(request, value: value, accepted: accepted, note: note)
                errorMessage = nil
                guard pendingDecision?.id == requestID else {
                    ScarecrowLog.shared.debug(
                        ScarecrowLogCategory.bridge,
                        "Discarding decision ack for a request no longer on screen")
                    return
                }
                if keepPendingForSummaryRevision {
                    isAwaitingSummaryRevision = true
                    summaryRevisionInstructions = ""
                } else {
                    pendingDecision = nil
                    decisionText = ""
                    summaryRevisionInstructions = ""
                }
            } catch {
                if pendingDecision?.id == requestID {
                    isAwaitingSummaryRevision = false
                }
                record(error)
            }
        }
    }

    private func submitAnnotation(_ kind: ScarecrowMacAnnotationCategory) {
        let draft: String
        switch kind {
        case .context: draft = contextText
        case .task: draft = taskText
        case .speakers: draft = speakerHints
        case .notes: draft = noteText
        case .name: draft = sessionName
        }
        createAnnotation(kind, text: draft) { [weak self] _ in
            guard let self else { return }
            switch kind {
            case .context: if self.contextText == draft { self.contextText = "" }
            case .task: if self.taskText == draft { self.taskText = "" }
            case .speakers: if self.speakerHints == draft { self.speakerHints = "" }
            case .notes: if self.noteText == draft { self.noteText = "" }
            // Session name is also the start payload, so it remains available
            // for the active recording after its annotation is confirmed.
            case .name: break
            }
        }
    }

    /// Creates a durable annotation before revealing it in the local session list.
    public func createAnnotation(
        _ category: ScarecrowMacAnnotationCategory,
        text: String,
        onSuccess: @escaping @MainActor (ScarecrowMacSavedAnnotation) -> Void = { _ in }
    ) {
        guard runtimeState == .recording || runtimeState == .paused else { return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty || category.flagsMomentWhenEmpty else { return }
        guard beginAnnotationMutation(label: "Saving…") else { return }
        annotationNotice = nil
        let payloadValue = value.isEmpty ? "" : value
        let requestEpoch = annotationEpoch
        let annotation = ScarecrowMacSavedAnnotation(
            command: category.command,
            text: payloadValue,
            elapsed: elapsed,
            source: "mac")
        Task {
            defer { finishAnnotationMutation() }
            do {
                try await bridge.send(command: category.command, payload: [
                    "annotation_id": annotation.id.uuidString,
                    "source": annotation.source,
                    "text": payloadValue,
                ])
                guard requestEpoch == annotationEpoch else {
                    ScarecrowLog.shared.debug(
                        ScarecrowLogCategory.bridge,
                        "Discarding annotation create from a previous session")
                    return
                }
                savedAnnotations.append(annotation)
                annotationNoticeIsError = false
                annotationNotice = "\(category.title) saved."
                onSuccess(annotation)
            } catch {
                if requestEpoch == annotationEpoch {
                    annotationNoticeIsError = true
                    annotationNotice = "Couldn’t save \(category.title.lowercased()). Check the recorder and try Save again."
                }
                record(error)
            }
        }
    }

    /// Appends an update event, then replaces the local projection on success.
    public func updateAnnotation(
        _ annotation: ScarecrowMacSavedAnnotation,
        text: String,
        onSuccess: @escaping @MainActor (ScarecrowMacSavedAnnotation) -> Void = { _ in }
    ) {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return }
        guard beginAnnotationMutation(label: "Updating…") else { return }
        annotationNotice = nil
        let requestEpoch = annotationEpoch
        let updated = annotation.updating(text: value)
        Task {
            defer { finishAnnotationMutation() }
            do {
                try await bridge.send(command: "annotation_update", payload: [
                    "annotation_id": annotation.id.uuidString,
                    "operation_id": UUID().uuidString,
                    "source": annotation.source,
                    "text": value,
                ])
                guard requestEpoch == annotationEpoch else {
                    ScarecrowLog.shared.debug(
                        ScarecrowLogCategory.bridge,
                        "Discarding annotation update from a previous session")
                    return
                }
                guard let index = savedAnnotations.firstIndex(where: { $0.id == annotation.id }) else {
                    // The update reached the recorder, but this id is no longer
                    // in the local list (e.g. deleted from elsewhere). Silence
                    // here would look like the edit vanished with no cause.
                    annotationNoticeIsError = true
                    annotationNotice = "\(annotation.categoryTitle) was updated, but is no longer in this session’s list."
                    return
                }
                savedAnnotations[index] = updated
                annotationNoticeIsError = false
                annotationNotice = "\(annotation.categoryTitle) updated."
                onSuccess(updated)
            } catch {
                if requestEpoch == annotationEpoch {
                    annotationNoticeIsError = true
                    annotationNotice = "Couldn’t update \(annotation.categoryTitle.lowercased()). Check the recorder and try Save again."
                }
                record(error)
            }
        }
    }

    /// Appends a delete event, then removes the local projection on success.
    public func deleteAnnotation(
        _ annotation: ScarecrowMacSavedAnnotation,
        onSuccess: @escaping @MainActor () -> Void = {}
    ) {
        guard beginAnnotationMutation(label: "Deleting…") else { return }
        annotationNotice = nil
        Task {
            defer { finishAnnotationMutation() }
            do {
                try await bridge.send(command: "annotation_delete", payload: [
                    "annotation_id": annotation.id.uuidString,
                    "operation_id": UUID().uuidString,
                    "source": annotation.source,
                ])
                savedAnnotations.removeAll { $0.id == annotation.id }
                annotationNoticeIsError = false
                annotationNotice = "\(annotation.categoryTitle) deleted."
                onSuccess()
            } catch {
                annotationNoticeIsError = true
                annotationNotice = "Couldn’t delete \(annotation.categoryTitle.lowercased()). Check the recorder and try Delete again."
                record(error)
            }
        }
    }

    private func beginAnnotationMutation(label: String) -> Bool {
        guard !isAnnotationMutationInFlight else { return false }
        isAnnotationMutationInFlight = true
        annotationMutationLabel = label
        return true
    }

    private func finishAnnotationMutation() {
        isAnnotationMutationInFlight = false
        annotationMutationLabel = nil
    }

    private func command(
        _ name: String,
        payload: [String: String] = [:],
        reportFailure: Bool = true,
        onFailure: (@MainActor () -> Void)? = nil,
        onSuccess: (@MainActor () -> Void)? = nil
    ) {
        Task {
            do {
                try await bridge.send(command: name, payload: payload)
                clearTransientRecorderTimeout()
                onSuccess?()
            }
            catch {
                if name == "pause",
                   error as? ScarecrowBridgeClientError == .commandFailed(
                       "Recorder response timed out.") {
                    if runtimeState == .paused {
                        clearTransientRecorderTimeout()
                        return
                    }
                    if runtimeState == .recording {
                        // The bridge timeout abandons only its waiter. The
                        // recorder may still own the Pause operation; keep
                        // the control pending so another tap cannot collide.
                        record(error)
                        return
                    }
                }
                onFailure?()
                if name == "start",
                   runtimeState == .recording,
                   error as? ScarecrowBridgeClientError == .commandFailed(
                       "Recorder response timed out.") {
                    clearTransientRecorderTimeout()
                    return
                }
                if reportFailure { record(error) }
            }
        }
    }

    private func clearTransientRecorderTimeout() {
        guard errorMessage == "Recorder response timed out." else { return }
        errorMessage = nil
    }

    private func apply(connection: ScarecrowBridgeConnectionState) {
        let losesConnectedRecorder: Bool
        switch connection {
        case .disconnected, .restarting, .degraded:
            losesConnectedRecorder = true
        case .connecting, .connected:
            losesConnectedRecorder = false
        }
        if losesConnectedRecorder,
           Self.activeRuntimeStates.contains(runtimeState),
           !recorderSessionInterrupted {
            recorderSessionInterrupted = true
            // Deliberately bounded: no transcript, session path, or child
            // diagnostic reaches the native lifecycle log.
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.bridge,
                "lifecycle=connected_session_interrupted state=\(runtimeState.rawValue)")
        }
        connectionState = connection
        // A device ID is meaningful only for the bridge connection that
        // supplied it. Do not keep old microphone options visible across a
        // loss or a newly established connection.
        hasLoadedInputDevices = false
        inputDevices = []
        selectedInputID = nil
        if losesConnectedRecorder {
            isPausing = false
            isStarting = false
            startLifecycleLeaseActive = false
            pendingAutomaticAnnotationEpoch = nil
            pendingAutomaticInputEpoch = nil
            requestedAutomaticAnnotationEpoch = nil
            requestedAutomaticInputEpoch = nil
        }
        switch connection {
        case .disconnected:
            if recorderSessionInterrupted {
                status = "Recorder session interrupted — reconnecting…"
                errorMessage = "Recorder session interrupted — recover it from Recordings."
            } else {
                if !isRetrying { status = "Local recorder disconnected" }
                errorMessage = nil
            }
        case .connecting:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — reconnecting…"
                : "Starting local recorder…"
            isRetrying = true
            if !recorderSessionInterrupted { errorMessage = nil }
        case .connected:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — checking recovery…"
                : "Local recorder ready"
            isRetrying = false
            if !recorderSessionInterrupted { errorMessage = nil }
        case .restarting(let attempt):
            status = "Recorder interrupted — restart \(attempt) of 3"
            isRetrying = true
            errorMessage = recorderSessionInterrupted
                ? "Recorder session interrupted — recover it from Recordings."
                : nil
        case .degraded(let reason):
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — recovery required"
                : "Recorder unavailable"
            isRetrying = false
            errorMessage = recorderSessionInterrupted
                ? "Recorder session interrupted — recover it from Recordings."
                : reason
            ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, reason)
        }
    }

    /// Runtime states in which a capture session owns the on-screen telemetry.
    private static let activeRuntimeStates: Set<ScarecrowBridgeRuntimeState> = [
        .recording, .paused, .processing,
    ]
    /// Runtime states that end a capture session. `.error` is deliberately absent:
    /// a failed session keeps its transcript and drafts so a retry is not punitive.
    private static let terminalRuntimeStates: Set<ScarecrowBridgeRuntimeState> = [
        .idle, .stopped, .discarded,
    ]
    private static let diagnosticCommandNames: Set<String> = [
        "annotations", "annotation_create", "annotation_delete", "annotation_update",
        "context", "discard", "discard_processing", "flush", "gain", "input_devices",
        "mute", "note", "pause", "recover", "resume", "skip_processing", "speaker",
        "speaker_recall", "start", "stop", "stop_without_summary", "switch_input", "task",
    ]

    private static func diagnosticErrorCode(_ errorCode: String?) -> String {
        guard let errorCode,
              !errorCode.isEmpty,
              errorCode.count <= 64,
              errorCode.unicodeScalars.allSatisfy({
                  (48...57).contains($0.value)
                      || (65...90).contains($0.value)
                      || (97...122).contains($0.value)
                      || $0.value == 45
                      || $0.value == 95
              }) else {
            return "unknown"
        }
        return errorCode
    }

    private func recordRefusedCommandReply(_ event: ScarecrowBridgeEvent) {
        guard event.success == false else { return }
        let command = event.responseCommand.flatMap {
            Self.diagnosticCommandNames.contains($0) ? $0 : nil
        } ?? "unknown"
        let state = event.state?.rawValue ?? runtimeState.rawValue
        // Keep the diagnostic attributable without serializing response text,
        // request IDs, or payload fields into the native log.
        ScarecrowLog.shared.warning(
            ScarecrowLogCategory.bridge,
            "command_refused command=\(command) error_code=\(Self.diagnosticErrorCode(event.errorCode)) state=\(state)")
    }

    /// Applies a runtime state and clears per-session state on session boundaries.
    ///
    /// Without this, the view model accumulated one session's transcript, levels and
    /// drafts into the next: stopping or discarding left the previous session's
    /// transcript on screen, and starting again appended to it.
    private func applyRuntimeState(_ state: ScarecrowBridgeRuntimeState) {
        guard runtimeState != state else { return }
        let previous = runtimeState
        runtimeState = state
        if state != .recording { isPausing = false }
        if state == .paused { clearTransientRecorderTimeout() }
        if state == .recording || Self.terminalRuntimeStates.contains(state) {
            isStarting = false
        }
        let wasActive = Self.activeRuntimeStates.contains(previous)
        if state == .recording && !wasActive {
            // Defensive: a fresh session never inherits stale telemetry, even if the
            // previous session ended without a terminal event reaching us.
            resetSessionTelemetry()
            sessionStart = Date()
            recorderSessionInterrupted = false
        }
        // A replacement bridge begins idle. It did not deliver a durable stop
        // for the active session this client was showing, so treating that
        // snapshot as a terminal transition would erase the only live view of
        // its transcript and drafts.
        if wasActive && state == .idle && recorderSessionInterrupted {
            status = "Recorder session interrupted — transcript and drafts are preserved. Recover it from Recordings."
            errorMessage = "Recorder session interrupted — recover it from Recordings."
            return
        }
        if wasActive && Self.terminalRuntimeStates.contains(state) {
            ScarecrowLog.shared.flush()
            resetSessionTelemetry()
            resetSessionDrafts()
            recorderSessionInterrupted = false
            // A warning/error raised during the ended session must not remain
            // attached to the next idle capture card. Connection degradation
            // is independent state and remains visible until the bridge
            // reports recovery.
            if case .degraded(let reason) = connectionState {
                errorMessage = reason
                return
            }
            errorMessage = nil
        }
    }

    /// Replaces the local annotation list with the recorder's projection.
    ///
    /// Three snapshots must be refused, and each one is a real failure mode
    /// rather than a hypothetical: a reply about a session that has since
    /// ended (it would repaint the new session with the old one's notes), a
    /// reply older than an edit already applied locally (it would silently
    /// revert that edit), and a reply for a different session id than the one
    /// this list is already showing.
    private func applyAnnotationSnapshot(_ event: ScarecrowBridgeEvent) {
        guard let annotations = event.annotations else { return }
        guard requestedAnnotationEpoch == annotationEpoch else {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot from a previous session")
            return
        }
        let revision = event.annotationRevision ?? 0
        if revision < appliedAnnotationRevision {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot older than a local edit")
            return
        }
        // The live session id arrives on the state event, so a reply from a
        // session that has since ended is refused even though the local list
        // was cleared at the boundary and no longer remembers it.
        if let known = annotationSessionID, let incoming = event.annotationSessionID,
           known != incoming {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot for a different session")
            return
        }
        annotationSessionID = event.annotationSessionID ?? annotationSessionID
        appliedAnnotationRevision = revision
        savedAnnotations = annotations.compactMap { item in
            // An id the client cannot parse cannot be targeted by a later
            // edit or delete, so it is dropped rather than shown as editable.
            guard let id = UUID(uuidString: item.id) else { return nil }
            return ScarecrowMacSavedAnnotation(
                id: id, command: item.command, text: item.text,
                elapsed: item.elapsed, source: item.source)
        }
    }

    /// Seconds of transcript history retained in memory: the 125-bucket,
    /// 5s-per-bucket display window plus one full bucket of slack so the
    /// oldest row on screen is never starved of lines mid-slice. The durable
    /// record is `transcript.jsonl` on disk, so trimming older in-memory
    /// lines loses nothing real.
    private static let transcriptRetentionSeconds: Double =
        Double(ScarecrowTranscriptBucket.retainedRows + 1) * ScarecrowTranscriptBucket.span

    /// Appends one transcript line, trims lines older than the retention
    /// window, and folds the line into `transcriptRows` in place -- so the
    /// row projection is maintained as data arrives instead of being
    /// rebuilt from the full line history on every SwiftUI body pass.
    private func appendTranscriptLine(_ line: ScarecrowTranscriptLine) {
        transcriptLines.append(line)
        transcriptAppendRevision += 1
        let cutoff = line.elapsed - Self.transcriptRetentionSeconds
        if cutoff > 0, transcriptLines.first?.elapsed ?? .infinity < cutoff {
            transcriptLines.removeAll { $0.elapsed < cutoff }
        }

        let index = max(0, Int((line.elapsed / ScarecrowTranscriptBucket.span).rounded(.down)))
        if let last = transcriptRows.indices.last, transcriptRows[last].index == index {
            transcriptRows[last].append(line)
        } else if let position = transcriptRows.firstIndex(where: { $0.index == index }) {
            transcriptRows[position].append(line)
        } else {
            var bucket = ScarecrowTranscriptBucket(index: index)
            bucket.append(line)
            let insertAt = transcriptRows.firstIndex(where: { $0.index > index }) ?? transcriptRows.count
            transcriptRows.insert(bucket, at: insertAt)
        }
        if transcriptRows.count > ScarecrowTranscriptBucket.retainedRows {
            transcriptRows.removeFirst(transcriptRows.count - ScarecrowTranscriptBucket.retainedRows)
        }
    }

    private func recordUnobservedTranscriptEvent(timestamp: Date?) {
        if !hasPendingTranscriptEvents {
            hasPendingTranscriptEvents = true
            earliestUnobservedTranscriptTimestamp = timestamp
            latestUnobservedTranscriptTimestamp = timestamp
        } else {
            latestUnobservedTranscriptTimestamp = timestamp
            if let timestamp {
                if let earliest = earliestUnobservedTranscriptTimestamp {
                    if timestamp < earliest {
                        earliestUnobservedTranscriptTimestamp = timestamp
                    }
                }
            }
        }
    }

    /// Content-free diagnostic recording the numeric age of the transcript event
    /// when SwiftUI observes an append revision rather than a line count.
    public func recordTranscriptAppendRevisionObserved(
        appendRevision: Int,
        lineCount: Int,
        at observationTime: Date = Date()
    ) {
        let earliestAgeMs: Int
        if let timestamp = earliestUnobservedTranscriptTimestamp {
            earliestAgeMs = max(0, Int((observationTime.timeIntervalSince(timestamp) * 1_000).rounded()))
        } else {
            earliestAgeMs = -1
        }
        let latestAgeMs: Int
        if let timestamp = latestUnobservedTranscriptTimestamp {
            latestAgeMs = max(0, Int((observationTime.timeIntervalSince(timestamp) * 1_000).rounded()))
        } else {
            latestAgeMs = -1
        }
        let deltaLines = max(0, appendRevision - lastObservedTranscriptAppendRevision)
        ScarecrowLog.shared.info(
            ScarecrowLogCategory.bridge,
            "transcript_delivery stage=swiftui_line_count earliest_age_ms=\(earliestAgeMs) latest_age_ms=\(latestAgeMs) delta_lines=\(deltaLines) lines=\(lineCount)")
        hasPendingTranscriptEvents = false
        earliestUnobservedTranscriptTimestamp = nil
        latestUnobservedTranscriptTimestamp = nil
        latestTranscriptEventTimestamp = nil
        lastObservedTranscriptAppendRevision = appendRevision
    }

    /// Compatibility entry point for non-SwiftUI observers. The production
    /// view observes `transcriptAppendRevision` so retention never hides an
    /// append from the follow and content-free timing hook.
    public func recordTranscriptLineCountObserved(
        lineCount: Int,
        at observationTime: Date = Date()
    ) {
        recordTranscriptAppendRevisionObserved(
            appendRevision: transcriptAppendRevision,
            lineCount: lineCount,
            at: observationTime)
    }

    /// Clears what the live capture screen displays about the current session.
    private func resetSessionTelemetry() {
        transcriptLines = []
        savedAnnotations = []
        transcriptRows = []
        latestTranscriptEventTimestamp = nil
        hasPendingTranscriptEvents = false
        earliestUnobservedTranscriptTimestamp = nil
        latestUnobservedTranscriptTimestamp = nil
        lastObservedTranscriptAppendRevision = transcriptAppendRevision
        isFollowingTranscript = true
        annotationEpoch += 1
        requestedAnnotationEpoch = nil
        appliedAnnotationRevision = 0
        annotationSessionID = nil
        pendingAutomaticAnnotationEpoch = nil
        pendingAutomaticInputEpoch = nil
        requestedAutomaticAnnotationEpoch = nil
        requestedAutomaticInputEpoch = nil
        sessionStart = nil
        hasAuthoritativeSessionStart = false
        telemetry.reset()
        speakerRecallNotice = nil
        processingProgress = nil
    }

    /// Clears the per-session text the owner typed. Device preferences
    /// (selected input, gains, mutes) are not session state and are left alone.
    private func resetSessionDrafts() {
        sessionName = ""
        contextText = ""
        taskText = ""
        speakerHints = ""
        noteText = ""
        // decisionText/summaryRevisionInstructions are deliberately absent:
        // they belong to the decision lifecycle, which sets them when a request
        // arrives and clears them when it resolves or the pipeline fails. A
        // request can outlive the terminal state (skip-summary emits
        // pipeline_finished without clearing it, then LIFECYCLE stopped), so
        // blanking them here would empty a card still on screen.
    }

    private func apply(event: ScarecrowBridgeEvent) {
        recordRefusedCommandReply(event)
        if event.name == "capabilities" {
            if capabilities != event.capabilities { capabilities = event.capabilities }
            if capabilities.contains("input_devices"), !startLifecycleLeaseActive {
                let sessionIsActive = Self.activeRuntimeStates.contains(runtimeState)
                refreshAutomaticMetadata(
                    annotations: sessionIsActive,
                    inputDevices: true)
            }
        }
        if event.name == "input_devices" {
            hasLoadedInputDevices = true
            if inputDevices != event.inputDevices { inputDevices = event.inputDevices }
            if let activeInputID = event.activeInputID, selectedInputID != activeInputID {
                selectedInputID = activeInputID
            }
        }
        let previousState = runtimeState
        if let state = event.state { applyRuntimeState(state) }
        // After the state, so a snapshot is judged against the session that is
        // live now rather than the one that was live a line ago.
        if event.name == "annotation_snapshot" {
            if event.success == false {
                // Correlation is what makes this reachable: a refused reply
                // carries no projection, so before it this was just another
                // anonymous error and the pane went on showing a list it
                // could no longer vouch for.
                status = "Could not refresh annotations — \(event.text ?? "the recorder refused")"
            } else {
                applyAnnotationSnapshot(event)
            }
        } else if let live = event.annotationSessionID, !live.isEmpty {
            annotationSessionID = live
        }
        if runtimeState == .recording && previousState != .recording {
            // A client that attached mid-session, or reconnected, learns the
            // durable annotations here rather than showing an empty pane.
            if !startLifecycleLeaseActive {
                refreshAutomaticMetadata(annotations: true, inputDevices: supportsInputSelection)
            }
        }
        // A response may arrive after the awaiter has already timed out. It is
        // still useful activity, but only clears the transient timeout banner;
        // warnings and lifecycle/interruption errors remain visible.
        if event.success == true { clearTransientRecorderTimeout() }
        telemetry.update(
            micLevel: event.micLevel,
            systemLevel: event.systemLevel,
            elapsed: event.name == "transcript" ? nil : event.elapsed,
            wordCount: event.wordCount
        )
        // The recorder's own session start, when it sends one. `elapsed`
        // excludes paused time while wall time keeps running, so deriving the
        // anchor locally slides it forward by the length of every pause and
        // relabels every transcript line recorded before it.
        if let authoritative = event.sessionStartedAt {
            hasAuthoritativeSessionStart = true
            if sessionStart != authoritative { sessionStart = authoritative }
        }
        if let elapsed = event.elapsed,
           event.name != "transcript",
           !hasAuthoritativeSessionStart {
            let anchor = Date().addingTimeInterval(-elapsed)
            // Re-anchor only when unset or materially adrift. Recomputing every
            // event would make the wall-clock column jitter with bridge latency;
            // the drift branch is what corrects a session picked up mid-flight,
            // where the first elapsed is already minutes in.
            if let existing = sessionStart {
                if abs(existing.timeIntervalSince(anchor)) > 2, sessionStart != anchor {
                    sessionStart = anchor
                }
            } else {
                sessionStart = anchor
            }
        }
        if event.name == "transcript" {
            let applyStart = Date()
            let ageMs: Int
            if let timestamp = event.timestamp {
                ageMs = max(0, Int((applyStart.timeIntervalSince(timestamp) * 1_000).rounded()))
            } else {
                ageMs = -1
            }
            if let text = event.text {
                recordUnobservedTranscriptEvent(timestamp: event.timestamp)
                latestTranscriptEventTimestamp = event.timestamp
                appendTranscriptLine(
                    .init(
                        lane: .init(source: event.source),
                        text: text,
                        elapsed: event.elapsed ?? self.elapsed))
            }
            let durationMs = max(0, Int((Date().timeIntervalSince(applyStart) * 1_000).rounded()))
            ScarecrowLog.shared.info(
                ScarecrowLogCategory.bridge,
                "transcript_delivery stage=apply age_ms=\(ageMs) duration_ms=\(durationMs)")
        }
        if let decision = event.decision {
            pendingDecision = decision
            isAwaitingSummaryRevision = false
            summaryRevisionInstructions = ""
            if decision.kind.caseInsensitiveCompare("summary") == .orderedSame {
                decisionText = decision.summary?.trimmingCharacters(
                    in: .whitespacesAndNewlines) ?? ""
            } else if decision.kind.caseInsensitiveCompare("task") == .orderedSame {
                decisionText = ""
            } else if decision.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                if let prefill = decision.prefill?.trimmingCharacters(in: .whitespacesAndNewlines), !prefill.isEmpty {
                    decisionText = prefill
                } else {
                    decisionText = decision.options.first ?? ""
                }
            } else {
                decisionText = decision.options.first ?? ""
            }
            errorMessage = nil
            processingProgress = nil
        }
        if runtimeState == .processing, event.name == "status", let text = event.text {
            processingProgress = text
            errorMessage = nil
        }
        if event.name == "pipeline_finished" {
            pendingProcessingControl = nil
            if event.success == true {
                if event.discarded == true {
                    processingProgress = "Recording discarded"
                    status = "Recording discarded"
                    pendingDecision = nil
                } else if event.processingSkipped == true {
                    processingProgress = "Remaining processing skipped"
                    status = "Recording saved; remaining processing skipped"
                    pendingDecision = nil
                } else if event.summarySkipped == true {
                    processingProgress = "Saved without summary"
                    status = "Saved without summary"
                } else {
                    processingProgress = "Processing complete"
                }
                errorMessage = nil
            } else if errorMessage == nil {
                processingProgress = "Processing interrupted — retry is available"
            } else {
                processingProgress = nil
            }
            if event.success != true,
               pendingDecision?.kind.caseInsensitiveCompare("summary") == .orderedSame {
                pendingDecision = nil
                decisionText = ""
                summaryRevisionInstructions = ""
                isAwaitingSummaryRevision = false
            }
        }
        if event.name == "speaker_recall" {
            if let hint = event.recallHint, !hint.isEmpty {
                speakerHints = hint
                if let prior = event.recallPriorSession, !prior.isEmpty {
                    speakerRecallNotice = "Recalled from \(prior)"
                } else {
                    speakerRecallNotice = "Recalled from prior session"
                }
            } else if let prior = event.recallPriorSession, !prior.isEmpty {
                speakerRecallNotice = "Recalled from \(prior)"
            } else if event.recallTimedOut == true {
                speakerRecallNotice = "Speaker recall timed out — try again"
            } else {
                speakerRecallNotice = "No prior speakers found"
            }
        }
        if event.name == "command_error" {
            if event.responseCommand == "pause" { isPausing = false }
            errorMessage = event.text ?? "The recorder rejected this action."
        }
        // A refused annotation refresh already got a message naming what
        // failed; the bare recorder error would replace it with something the
        // owner cannot act on.
        let hasSpecificFailureMessage = event.name == "annotation_snapshot" && event.success == false
        let isReplacementIdleSnapshot = recorderSessionInterrupted
            && event.name == "state"
            && event.state == .idle
        if let text = event.text, event.name != "transcript", event.name != "command_error",
           !hasSpecificFailureMessage, !isReplacementIdleSnapshot {
            if status != text { status = text }
        }
        if event.name == "warning" || event.name == "error" {
            if errorMessage != event.text { errorMessage = event.text }
        }
    }

    private func record(_ error: Error) {
        errorMessage = error.localizedDescription
    }
}

public struct ScarecrowMacRecordingRow: Identifiable, Equatable, Sendable {
    public enum Source: String, Sendable { case local = "Mac", phone = "iPhone" }

    public enum Location: String, Sendable {
        case mac = "Mac"
        case both = "Both"
    }

    public enum TransferBadge: String, Sendable {
        case received = "Received"
    }

    public enum Action: String, CaseIterable, Sendable {
        case rename
        case editDetails
        case shareAudio
        case reprocess
        case recover
    }

    public enum ProcessingState: String, Sendable {
        case complete
        case interrupted
        case interruptedRecording = "interrupted-recording"
        case interruptedRecordingManual = "interrupted-recording-manual"
        case awaitingDecision = "awaiting-decision"
    }

    public struct Artifact: Identifiable, Equatable, Sendable {
        public enum Kind: String, CaseIterable, Sendable {
            case transcript, summary, html, pdf

            var filename: String {
                switch self {
                case .transcript: return "transcript.jsonl"
                case .summary: return "summary.md"
                case .html: return "summary.html"
                case .pdf: return "summary.pdf"
                }
            }
        }
        public var id: Kind { kind }
        public let kind: Kind
        public let url: URL
    }

    public let id: String
    public let canonicalDirectoryName: String
    public let displayTitle: String?
    public let details: String?
    public let recordedAt: Date
    public let source: Source
    public let byteCount: Int64?
    public let location: Location
    public let transferBadge: TransferBadge?
    public let enabledActions: Set<Action>
    public let audioURL: URL
    public let artifacts: [Artifact]
    public let processingState: ProcessingState

    public var name: String { displayTitle ?? canonicalDirectoryName }

    public init(
        id: String,
        canonicalDirectoryName: String,
        displayTitle: String? = nil,
        details: String? = nil,
        recordedAt: Date,
        source: Source,
        byteCount: Int64?,
        location: Location,
        transferBadge: TransferBadge?,
        enabledActions: Set<Action>,
        audioURL: URL,
        artifacts: [Artifact] = [],
        processingState: ProcessingState = .complete
    ) {
        self.id = id
        self.canonicalDirectoryName = canonicalDirectoryName
        self.displayTitle = displayTitle
        self.details = details
        self.recordedAt = recordedAt
        self.source = source
        self.byteCount = byteCount
        self.location = location
        self.transferBadge = transferBadge
        self.enabledActions = enabledActions
        self.audioURL = audioURL
        self.artifacts = artifacts
        self.processingState = processingState
    }
}

public struct ScarecrowMacArtifactDocument: Equatable, Sendable {
    public let kind: ScarecrowMacRecordingRow.Artifact.Kind
    public let title: String
    public let text: String
}

public enum ScarecrowSummaryMarkdownBlock: Equatable, Sendable {
    case heading(level: Int, text: String)
    case paragraph(String)
    case unorderedList([String])
    case orderedList([String])
    case code(language: String?, text: String)
    case plain(String)
}

public enum ScarecrowSummaryMarkdown {
    private static let codeFence = "\u{60}\u{60}\u{60}"

    private enum ParseError: Error {
        case unclosedCodeFence
    }

    public static func blocks(from markdown: String) -> [ScarecrowSummaryMarkdownBlock] {
        do {
            return try parse(markdown)
        } catch {
            return [.plain(markdown)]
        }
    }

    public static func inlineAttributedString(_ markdown: String) -> AttributedString? {
        try? AttributedString(markdown: markdown)
    }

    private static func parse(_ markdown: String) throws -> [ScarecrowSummaryMarkdownBlock] {
        let lines = markdown.components(separatedBy: .newlines)
        var blocks: [ScarecrowSummaryMarkdownBlock] = []
        var index = 0
        while index < lines.count {
            let line = lines[index]
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty {
                index += 1
                continue
            }
            if trimmed.hasPrefix(codeFence) {
                let languageText = String(trimmed.dropFirst(codeFence.count))
                    .trimmingCharacters(in: .whitespaces)
                var codeLines: [String] = []
                index += 1
                while index < lines.count,
                      !lines[index].trimmingCharacters(in: .whitespaces)
                        .hasPrefix(codeFence) {
                    codeLines.append(lines[index])
                    index += 1
                }
                guard index < lines.count else { throw ParseError.unclosedCodeFence }
                blocks.append(.code(
                    language: languageText.isEmpty ? nil : languageText,
                    text: codeLines.joined(separator: "\n")))
                index += 1
                continue
            }
            if let heading = heading(from: line) {
                blocks.append(.heading(level: heading.level, text: heading.text))
                index += 1
                continue
            }
            if unorderedItem(from: line) != nil {
                var items: [String] = []
                while index < lines.count, let item = unorderedItem(from: lines[index]) {
                    items.append(item)
                    index += 1
                }
                blocks.append(.unorderedList(items))
                continue
            }
            if orderedItem(from: line) != nil {
                var items: [String] = []
                while index < lines.count, let item = orderedItem(from: lines[index]) {
                    items.append(item)
                    index += 1
                }
                blocks.append(.orderedList(items))
                continue
            }
            var paragraphLines: [String] = []
            while index < lines.count, !startsBlock(lines[index]) {
                paragraphLines.append(lines[index].trimmingCharacters(in: .whitespaces))
                index += 1
            }
            blocks.append(.paragraph(paragraphLines.joined(separator: " ")))
        }
        return blocks
    }

    private static func startsBlock(_ line: String) -> Bool {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        return trimmed.isEmpty
            || trimmed.hasPrefix(codeFence)
            || heading(from: line) != nil
            || unorderedItem(from: line) != nil
            || orderedItem(from: line) != nil
    }

    private static func heading(from line: String) -> (level: Int, text: String)? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        let hashes = trimmed.prefix { $0 == "#" }
        guard (1...6).contains(hashes.count) else { return nil }
        let remainder = trimmed.dropFirst(hashes.count)
        guard remainder.first == " " else { return nil }
        return (
            hashes.count,
            String(remainder.dropFirst()).trimmingCharacters(in: .whitespaces))
    }

    private static func unorderedItem(from line: String) -> String? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        guard let prefix = ["- ", "* ", "+ "].first(where: trimmed.hasPrefix) else {
            return nil
        }
        return String(trimmed.dropFirst(prefix.count))
    }

    private static func orderedItem(from line: String) -> String? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        let digits = trimmed.prefix { $0.isNumber }
        guard !digits.isEmpty else { return nil }
        let remainder = trimmed.dropFirst(digits.count)
        if remainder.hasPrefix(". ") || remainder.hasPrefix(") ") {
            return String(remainder.dropFirst(2))
        }
        return nil
    }
}

public enum ScarecrowMacArtifactLoadError: Error, Equatable, LocalizedError {
    case unsupported
    case outsideLibrary
    case invalidFile
    case tooLarge(maximumBytes: Int)
    case unreadable
    case malformedTranscript(line: Int)

    public var errorDescription: String? {
        switch self {
        case .unsupported: "This artifact opens in its default app."
        case .outsideLibrary: "The artifact is outside the Scarecrow recordings library."
        case .invalidFile: "The canonical artifact is no longer available."
        case .tooLarge(let maximumBytes):
            "The artifact exceeds the \(ByteCountFormatter.string(fromByteCount: Int64(maximumBytes), countStyle: .file)) viewer limit."
        case .unreadable: "The artifact could not be read as UTF-8 text."
        case .malformedTranscript(let line): "Transcript line \(line) is not valid JSONL."
        }
    }
}

public struct ScarecrowMacArtifactLoader: Sendable {
    public static let defaultMaximumBytes = 4 * 1_024 * 1_024

    private let recordingsDirectory: URL
    private let maximumBytes: Int

    public init(
        recordingsDirectory: URL,
        maximumBytes: Int = ScarecrowMacArtifactLoader.defaultMaximumBytes
    ) {
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        self.maximumBytes = max(1, maximumBytes)
    }

    public func load(
        _ artifact: ScarecrowMacRecordingRow.Artifact
    ) async throws -> ScarecrowMacArtifactDocument {
        let root = recordingsDirectory
        let limit = maximumBytes
        return try await Task.detached(priority: .userInitiated) {
            try Self.loadSynchronously(artifact, root: root, maximumBytes: limit)
        }.value
    }

    private static func loadSynchronously(
        _ artifact: ScarecrowMacRecordingRow.Artifact,
        root: URL,
        maximumBytes: Int
    ) throws -> ScarecrowMacArtifactDocument {
        guard artifact.kind == .transcript || artifact.kind == .summary else {
            throw ScarecrowMacArtifactLoadError.unsupported
        }
        let resolvedRoot = root.resolvingSymlinksInPath().standardizedFileURL
        let resolvedURL = artifact.url.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path + "/"
        guard resolvedURL.path.hasPrefix(rootPrefix),
              resolvedURL.lastPathComponent == artifact.kind.filename else {
            throw ScarecrowMacArtifactLoadError.outsideLibrary
        }
        let values: URLResourceValues
        do {
            values = try resolvedURL.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        } catch {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard values.isRegularFile == true else {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard let fileSize = values.fileSize else {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard fileSize <= maximumBytes else {
            throw ScarecrowMacArtifactLoadError.tooLarge(maximumBytes: maximumBytes)
        }
        let data: Data
        do {
            let handle = try FileHandle(forReadingFrom: resolvedURL)
            defer { try? handle.close() }
            data = try handle.read(upToCount: maximumBytes + 1) ?? Data()
        } catch {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard data.count <= maximumBytes else {
            throw ScarecrowMacArtifactLoadError.tooLarge(maximumBytes: maximumBytes)
        }
        switch artifact.kind {
        case .summary:
            guard let text = String(data: data, encoding: .utf8) else {
                throw ScarecrowMacArtifactLoadError.unreadable
            }
            return .init(kind: .summary, title: "Summary", text: text)
        case .transcript:
            return .init(
                kind: .transcript,
                title: "Transcript",
                text: try normalizedTranscript(data))
        case .html, .pdf:
            throw ScarecrowMacArtifactLoadError.unsupported
        }
    }

    private static func normalizedTranscript(_ data: Data) throws -> String {
        guard let raw = String(data: data, encoding: .utf8) else {
            throw ScarecrowMacArtifactLoadError.unreadable
        }
        var lines: [String] = []
        for (offset, rawLine) in raw.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty else { continue }
            guard let lineData = line.data(using: .utf8),
                  let event = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                throw ScarecrowMacArtifactLoadError.malformedTranscript(line: offset + 1)
            }
            let source = event["source"] as? String
            let lane = ScarecrowTranscriptLane(source: source)
            if let text = (event["text"] as? String)?.trimmingCharacters(
                in: .whitespacesAndNewlines), !text.isEmpty {
                lines.append("[\(lane.label)] \(text)")
            } else if let type = event["type"] as? String {
                let label = type.replacingOccurrences(of: "_", with: " ").capitalized
                lines.append("[EVENT] \(label)")
            }
        }
        return lines.isEmpty ? "No transcript entries." : lines.joined(separator: "\n\n")
    }
}

public struct ScarecrowMacRecordingResolvedState: Equatable, Sendable {
    public let location: ScarecrowMacRecordingRow.Location
    public let transferBadge: ScarecrowMacRecordingRow.TransferBadge?
    public let enabledActions: Set<ScarecrowMacRecordingRow.Action>
}

public struct ScarecrowMacLibrarySummary: Equatable, Sendable {
    public let recordingCount: Int
    public let totalLocalBytes: Int64
    public let unknownSizeCount: Int
    public let recordingsDirectory: URL

    public init(rows: [ScarecrowMacRecordingRow], recordingsDirectory: URL) {
        recordingCount = rows.count
        totalLocalBytes = rows.reduce(into: Int64(0)) { total, row in
            guard let bytes = row.byteCount, bytes > 0, total <= Int64.max - bytes else { return }
            total += bytes
        }
        unknownSizeCount = rows.reduce(into: 0) { count, row in
            if (row.byteCount ?? 0) <= 0 { count += 1 }
        }
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
    }
}

public enum ScarecrowMacRecordingResolver {
    public static func resolve(
        hasValidatedMacAsset: Bool,
        hasVerifiedIPhoneAsset: Bool,
        isComplete: Bool,
        isQuarantined: Bool,
        transferBadge: ScarecrowMacRecordingRow.TransferBadge?
    ) -> ScarecrowMacRecordingResolvedState {
        let location: ScarecrowMacRecordingRow.Location = hasVerifiedIPhoneAsset ? .both : .mac
        let enabledActions: Set<ScarecrowMacRecordingRow.Action> =
            hasValidatedMacAsset && isComplete && !isQuarantined
            ? Set(ScarecrowMacRecordingRow.Action.allCases)
            : []
        return .init(location: location, transferBadge: transferBadge, enabledActions: enabledActions)
    }
}

public struct ScarecrowMacRecordingMetadata: Codable, Equatable, Sendable {
    public var displayTitle: String?
    public var details: String?

    public init(displayTitle: String? = nil, details: String? = nil) {
        self.displayTitle = Self.normalized(displayTitle)
        self.details = Self.normalized(details)
    }

    private static func normalized(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : String(trimmed.prefix(2_000))
    }
}

/// Mutable user metadata keyed by immutable recording session identity.
/// This root sidecar is deliberately outside canonical recording directories.
public struct ScarecrowMacRecordingMetadataStore: Sendable {
    public static let sidecarName = ".recording-library-metadata.json"
    public let recordingsDirectory: URL

    public init(recordingsDirectory: URL) { self.recordingsDirectory = recordingsDirectory }

    public func load() throws -> [String: ScarecrowMacRecordingMetadata] {
        let url = recordingsDirectory.appendingPathComponent(Self.sidecarName)
        guard Self.isRegularFile(url) else { return [:] }
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        guard data.count <= 4 * 1_024 * 1_024 else {
            throw ScarecrowCloudError.invalidRecord("recording metadata sidecar is too large")
        }
        return try JSONDecoder().decode([String: ScarecrowMacRecordingMetadata].self, from: data)
    }

    public func update(sessionID: String, displayTitle: String?, details: String?) throws {
        guard ScarecrowMacCoordinator.isValidSessionID(sessionID) else {
            throw ScarecrowMacError.invalidSessionID
        }
        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        var records = try load()
        let metadata = ScarecrowMacRecordingMetadata(displayTitle: displayTitle, details: details)
        if metadata.displayTitle == nil && metadata.details == nil {
            records.removeValue(forKey: sessionID)
        } else {
            records[sessionID] = metadata
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(records)
        let target = recordingsDirectory.appendingPathComponent(Self.sidecarName)
        let temporary = recordingsDirectory.appendingPathComponent(".recording-metadata-\(UUID().uuidString).tmp")
        try data.write(to: temporary, options: .withoutOverwriting)
        let descriptor = open(temporary.path, O_RDONLY)
        guard descriptor >= 0 else { throw ScarecrowMacError.stagingFailed("could not open recording metadata") }
        defer { close(descriptor) }
        guard fsync(descriptor) == 0 else { throw ScarecrowMacError.stagingFailed("could not sync recording metadata") }
        if FileManager.default.fileExists(atPath: target.path) {
            _ = try FileManager.default.replaceItemAt(target, withItemAt: temporary)
        } else {
            try FileManager.default.moveItem(at: temporary, to: target)
        }
        let directoryDescriptor = open(recordingsDirectory.path, O_RDONLY)
        guard directoryDescriptor >= 0 else { throw ScarecrowMacError.stagingFailed("could not open recordings directory") }
        defer { close(directoryDescriptor) }
        guard fsync(directoryDescriptor) == 0 else { throw ScarecrowMacError.stagingFailed("could not sync recordings directory") }
    }

    private static func isRegularFile(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }
}

/// Reads only completed local sessions and durably indexed phone imports.
public struct ScarecrowMacRecordingCatalog: Sendable {
    private struct ImportIndexEntry: Decodable {
        let audioSHA256: String
        let audioBytes: Int64
        let directory: String
        let eventsSHA256: String?
        let eventsBytes: Int64?
        let manifestDigest: String

        private enum CodingKeys: String, CodingKey {
            case audioSHA256 = "audio_sha256"
            case audioBytes = "audio_bytes"
            case directory
            case eventsSHA256 = "events_sha256"
            case eventsBytes = "events_bytes"
            case manifestDigest = "manifest_digest"
        }

        private enum LegacyCodingKeys: String, CodingKey {
            case audioSHA256
            case audioBytes
            case directory
            case eventsSHA256
            case eventsBytes
            case manifestDigest
        }

        init(from decoder: Decoder) throws {
            if let canonical = try? decoder.container(keyedBy: CodingKeys.self),
               let audioSHA256 = try? canonical.decode(String.self, forKey: .audioSHA256),
               let audioBytes = try? canonical.decode(Int64.self, forKey: .audioBytes),
               let directory = try? canonical.decode(String.self, forKey: .directory),
               let manifestDigest = try? canonical.decode(String.self, forKey: .manifestDigest) {
                self.audioSHA256 = audioSHA256
                self.audioBytes = audioBytes
                self.directory = directory
                self.eventsSHA256 = try canonical.decodeIfPresent(String.self, forKey: .eventsSHA256)
                self.eventsBytes = try canonical.decodeIfPresent(Int64.self, forKey: .eventsBytes)
                self.manifestDigest = manifestDigest
                return
            }

            let legacy = try decoder.container(keyedBy: LegacyCodingKeys.self)
            audioSHA256 = try legacy.decode(String.self, forKey: .audioSHA256)
            audioBytes = try legacy.decode(Int64.self, forKey: .audioBytes)
            directory = try legacy.decode(String.self, forKey: .directory)
            eventsSHA256 = try legacy.decodeIfPresent(String.self, forKey: .eventsSHA256)
            eventsBytes = try legacy.decodeIfPresent(Int64.self, forKey: .eventsBytes)
            manifestDigest = try legacy.decode(String.self, forKey: .manifestDigest)
        }
    }
    private struct IndexedPhoneRecording {
        let sessionID: String
        let entry: ImportIndexEntry
    }

    private let recordingsDirectory: URL

    public init(recordingsDirectory: URL) {
        self.recordingsDirectory = recordingsDirectory
    }

    public func load() throws -> [ScarecrowMacRecordingRow] {
        guard isDirectory(recordingsDirectory) else { return [] }
        let metadata = try ScarecrowMacRecordingMetadataStore(recordingsDirectory: recordingsDirectory).load()
        let indexedPhoneDirectories = try phoneDirectories()
        let candidates = try FileManager.default.contentsOfDirectory(
            at: recordingsDirectory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )
        return candidates.compactMap { directory in
            guard !directory.lastPathComponent.hasPrefix("."), isDirectory(directory) else { return nil }
            if let indexed = indexedPhoneDirectories[directory.lastPathComponent] {
                return phoneRow(directory, indexed: indexed, metadata: metadata[indexed.sessionID])
            }
            return localRow(directory, metadata: metadata[directory.lastPathComponent])
        }.sorted { left, right in
            if left.recordedAt != right.recordedAt { return left.recordedAt > right.recordedAt }
            return left.name < right.name
        }
    }

    public func canonicalArtifacts(in sessionDirectory: URL) -> [ScarecrowMacRecordingRow.Artifact] {
        let resolvedRoot = recordingsDirectory.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path + "/"
        let session = sessionDirectory.resolvingSymlinksInPath().standardizedFileURL
        guard session.path.hasPrefix(rootPrefix) else { return [] }
        return ScarecrowMacRecordingRow.Artifact.Kind.allCases.compactMap { kind in
            let url = session.appendingPathComponent(kind.filename)
                .resolvingSymlinksInPath().standardizedFileURL
            guard url.path.hasPrefix(rootPrefix), isRegularFile(url) else { return nil }
            return .init(kind: kind, url: url)
        }
    }

    private func phoneDirectories() throws -> [String: IndexedPhoneRecording] {
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        guard isRegularFile(indexURL) else { return [:] }
        let data = try Data(contentsOf: indexURL, options: .mappedIfSafe)
        guard data.count <= 4 * 1_024 * 1_024 else { return [:] }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowCloudError.invalidRecord("native import index root is not an object")
        }
        let decoder = JSONDecoder()
        return object.reduce(into: [:]) { result, item in
            let (sessionID, value) = item
            guard let entryData = try? JSONSerialization.data(withJSONObject: value),
                  let entry = try? decoder.decode(ImportIndexEntry.self, from: entryData) else {
                ScarecrowLog.shared.warning(
                    ScarecrowLogCategory.importer,
                    "Skipping unreadable catalog index entry for \(sessionID)")
                return
            }
            guard entry.directory == URL(fileURLWithPath: entry.directory).lastPathComponent,
                  !entry.directory.hasPrefix(".") else { return }
            result[entry.directory] = .init(sessionID: sessionID, entry: entry)
        }
    }

    private func phoneRow(
        _ directory: URL,
        indexed: IndexedPhoneRecording,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let audioURL = directory.appendingPathComponent("audio.wav")
        let iphoneEventsURL = directory.appendingPathComponent("iphone_events.jsonl")
        let transcriptURL = directory.appendingPathComponent("transcript.jsonl")
        guard isRegularFile(receiptURL), isRegularFile(audioURL),
              isRegularFile(iphoneEventsURL), isRegularFile(transcriptURL),
              let data = try? Data(contentsOf: receiptURL, options: .mappedIfSafe),
              data.count <= 256 * 1_024,
              let receipt = try? PhoneImportReceipt.decodeCanonical(data),
              receipt.status == "imported",
              receipt.sessionID == indexed.sessionID,
              receipt.manifestDigest == indexed.entry.manifestDigest,
              receipt.audioSHA256 == indexed.entry.audioSHA256,
              receipt.audioByteCount == indexed.entry.audioBytes,
              receipt.eventsSHA256 == indexed.entry.eventsSHA256,
              receipt.eventsByteCount == indexed.entry.eventsBytes,
              regularFileByteCount(audioURL) == receipt.audioByteCount,
              fileSHA256(audioURL) == receipt.audioSHA256 else { return nil }
        let canonicalEventsAreValid: Bool
        if let expectedBytes = receipt.eventsByteCount,
           let expectedDigest = receipt.eventsSHA256 {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == expectedBytes
                && fileSHA256(iphoneEventsURL) == expectedDigest
        } else {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == 0
        }
        guard canonicalEventsAreValid else { return nil }
        let byteCount = safeDirectoryByteCount(directory)
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        return .init(
            id: indexed.sessionID,
            canonicalDirectoryName: directory.lastPathComponent,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: receipt.importedAt,
            source: .phone,
            byteCount: byteCount,
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            enabledActions: resolved.enabledActions,
            audioURL: audioURL,
            artifacts: canonicalArtifacts(in: directory)
        )
    }

    private func localRow(
        _ directory: URL,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let name = directory.lastPathComponent
        guard !name.hasSuffix("_phone"), let recordedAt = timestamp(from: name) else { return nil }
        let activeURL = directory.appendingPathComponent(".active")
        let active = isRegularFile(activeURL)
        guard active || isRegularFile(directory.appendingPathComponent("transcript.jsonl")) else { return nil }
        let marker = active ? activeMarker(at: activeURL) : nil
        // A malformed marker is evidence that needs manual filesystem review,
        // not enough information to expose a recovery action in the app.
        if active, marker == nil { return nil }
        // This mirrors the Python session liveness protection: a process that
        // still owns the marker is never exposed or mutated by the catalog.
        if active, markerOwnerIsLive(marker, markerURL: activeURL) { return nil }
        guard let files = try? FileManager.default.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ), let audioURL = files.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }).first(where: { file in
            let filename = file.lastPathComponent.lowercased()
            return isRegularFile(file)
                && filename.hasPrefix("audio")
                && (filename.hasSuffix(".wav") || filename.hasSuffix(".flac"))
                && !filename.hasSuffix(".incomplete")
                && !filename.hasSuffix(".partial")
        }) else { return nil }
        let hasUnsafeAudio = files.contains { file in
            let name = file.lastPathComponent.lowercased()
            return isRegularFile(file)
                && name.hasPrefix("audio")
                && (name.hasSuffix(".incomplete") || name.hasSuffix(".partial"))
        }
        let processingState: ScarecrowMacRecordingRow.ProcessingState
        if active, let phase = marker?["phase"] as? String {
            if phase == "awaiting-decision" {
                processingState = .awaitingDecision
            } else if ["compress", "diarize", "summarize", "review"].contains(phase) {
                processingState = .interrupted
            } else {
                return nil
            }
        } else if active {
            guard marker?["owner"] as? String == "local-capture" else { return nil }
            processingState = hasUnsafeAudio
                ? .interruptedRecordingManual
                : .interruptedRecording
        } else if files.contains(where: { $0.lastPathComponent.hasSuffix(".incomplete") }) {
            return nil
        } else {
            processingState = .complete
        }
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: processingState == .complete,
            isQuarantined: false,
            transferBadge: nil)
        return .init(
            id: name,
            canonicalDirectoryName: name,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: recordedAt,
            source: .local,
            byteCount: safeDirectoryByteCount(directory),
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            enabledActions: processingState == .complete ? resolved.enabledActions : [.recover, .reprocess],
            audioURL: audioURL,
            artifacts: canonicalArtifacts(in: directory),
            processingState: processingState
        )
    }

    private func timestamp(from name: String) -> Date? {
        guard name.count >= 19 else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = .current
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        return formatter.date(from: String(name.prefix(19)))
    }

    private func safeDirectoryByteCount(_ directory: URL) -> Int64? {
        guard let files = try? FileManager.default.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else { return nil }
        var total: Int64 = 0
        for file in files where isRegularFile(file) {
            var info = stat()
            guard lstat(file.path, &info) == 0, info.st_size >= 0,
                  total <= Int64.max - info.st_size else { return nil }
            total += info.st_size
        }
        return total
    }

    private func isDirectory(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR
    }

    private func isRegularFile(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    private func activeMarker(at url: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              data.count <= 64 * 1_024,
              let marker = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        return marker
    }

    private func markerOwnerIsLive(_ marker: [String: Any]?, markerURL: URL) -> Bool {
        guard let rawPID = (marker?["pid"] as? NSNumber)?.int32Value,
              rawPID > 0 else { return false }
        guard kill(rawPID, 0) == 0 else {
            // EPERM proves a process exists but belongs to another account;
            // fail safe just as the Python owner check does.
            return errno == EPERM
        }
        guard let storedCreateTime = (marker?["create_time"] as? NSNumber)?.doubleValue else {
            return true // Legacy marker: a live PID remains protected.
        }
        var info = proc_bsdinfo()
        let read = proc_pidinfo(
            rawPID,
            PROC_PIDTBSDINFO,
            0,
            &info,
            Int32(MemoryLayout<proc_bsdinfo>.size))
        guard read == Int32(MemoryLayout<proc_bsdinfo>.size) else {
            return true // Cannot disprove identity, so never expose it.
        }
        let currentCreateTime = Double(info.pbi_start_tvsec)
            + Double(info.pbi_start_tvusec) / 1_000_000
        if currentCreateTime == storedCreateTime { return true }
        // Match the Python fallback for clock-adjusted create-time readings:
        // a process begun after the marker cannot own it, while an older one
        // remains protected rather than risking a live recording.
        guard let values = try? markerURL.resourceValues(
            forKeys: [.contentModificationDateKey]),
            let markerMTime = values.contentModificationDate?.timeIntervalSince1970
        else { return true }
        return currentCreateTime <= markerMTime + 5
    }

    private func regularFileByteCount(_ url: URL) -> Int64? {
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0 else { return nil }
        return info.st_size
    }

    private func fileSHA256(_ url: URL) -> String? {
        guard isRegularFile(url), let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        do {
            while let data = try handle.read(upToCount: 1_024 * 1_024), !data.isEmpty {
                hasher.update(data: data)
            }
            return hasher.finalize().map { String(format: "%02x", $0) }.joined()
        } catch {
            return nil
        }
    }
}

@MainActor
public final class ScarecrowMacRecordingsViewModel: ObservableObject {
    @Published public private(set) var rows: [ScarecrowMacRecordingRow] = []
    @Published public private(set) var isRefreshing = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var recordingsDirectory: URL
    private var catalog: ScarecrowMacRecordingCatalog
    private var metadataStore: ScarecrowMacRecordingMetadataStore
    private var refreshGeneration = 0

    public init(recordingsDirectory: URL) {
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        self.catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        self.metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
    }

    public func reconfigure(recordingsDirectory: URL) {
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
        refresh()
    }

    public func refresh() {
        refreshGeneration += 1
        let generation = refreshGeneration
        isRefreshing = true
        errorMessage = nil
        let catalog = catalog
        Task {
            do {
                let loadedRows = try await Task.detached { try catalog.load() }.value
                guard generation == refreshGeneration else { return }
                rows = loadedRows
            } catch {
                guard generation == refreshGeneration else { return }
                errorMessage = "Recordings could not be refreshed."
            }
            if generation == refreshGeneration { isRefreshing = false }
        }
    }

    public func updateMetadata(sessionID: String, displayTitle: String?, details: String?) {
        errorMessage = nil
        let store = metadataStore
        Task {
            do {
                try await Task.detached {
                    try store.update(sessionID: sessionID, displayTitle: displayTitle, details: details)
                }.value
                refresh()
            } catch {
                errorMessage = "Recording details could not be saved."
            }
        }
    }

    public func reportActionError(_ message: String) { errorMessage = message }
}

private struct ScarecrowMacSharePayload: Identifiable {
    let id = UUID()
    let url: URL
}

/// One annotation the owner saved during this session.
///
/// The recorder owns the durable copy in the session's JSONL; this is the
/// screen's short memory of it, so an editor can show what has already been
/// said instead of reopening as a blank box every time.
public struct ScarecrowMacSavedAnnotation: Identifiable, Equatable, Sendable {
    /// Stable client identity supplied to the recorder with the create command.
    public let id: UUID
    /// Bridge command name: `context`, `task`, `speaker`, `note` or `name`.
    public let command: String
    public let text: String
    public let elapsed: Double
    public let source: String

    public init(
        id: UUID = UUID(), command: String, text: String, elapsed: Double, source: String = "mac"
    ) {
        self.id = id
        self.command = command
        self.text = text
        self.elapsed = elapsed
        self.source = source
    }

    public var categoryTitle: String {
        ScarecrowMacAnnotationCategory(command: command)?.title ?? "Annotation"
    }

    public var categoryTag: String {
        ScarecrowMacAnnotationCategory(command: command)?.tag ?? "[\(command.uppercased())]"
    }

    public var isFlaggedMoment: Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && (ScarecrowMacAnnotationCategory(command: command)?.flagsMomentWhenEmpty == true)
    }

    public var displayBody: String {
        if isFlaggedMoment {
            return "Moment flagged"
        }
        return text
    }

    public var displayLine: String {
        let body = displayBody
        if body.isEmpty {
            return categoryTag
        }
        return "\(categoryTag) \(body)"
    }

    public func updating(text: String) -> ScarecrowMacSavedAnnotation {
        .init(id: id, command: command, text: text, elapsed: elapsed, source: source)
    }
}

public struct ScarecrowMacTimelineItem: Identifiable, Equatable {
    public enum Content: Equatable {
        case bucket(ScarecrowTranscriptBucket)
        case annotation(ScarecrowMacSavedAnnotation)
    }

    public let id: String
    public let elapsed: Double
    public let content: Content

    public init(bucket: ScarecrowTranscriptBucket) {
        self.id = "bucket-\(bucket.index)"
        self.elapsed = bucket.startElapsed
        self.content = .bucket(bucket)
    }

    public init(annotation: ScarecrowMacSavedAnnotation) {
        self.id = "annotation-\(annotation.id.uuidString)"
        self.elapsed = annotation.elapsed
        self.content = .annotation(annotation)
    }

    public var isAnnotation: Bool {
        if case .annotation = content { return true }
        return false
    }

    public var annotation: ScarecrowMacSavedAnnotation? {
        if case .annotation(let item) = content { return item }
        return nil
    }

    public var bucket: ScarecrowTranscriptBucket? {
        if case .bucket(let item) = content { return item }
        return nil
    }

    /// Pure, deterministic merge of transcript buckets and saved annotations into
    /// chronological timeline order.
    ///
    /// When a transcript bucket and an annotation share the exact same elapsed time,
    /// the annotation sorts first so context/task flags precede the speech of that slice.
    /// Multiple annotations at the same elapsed time maintain their relative saved order.
    public static func merge(
        buckets: [ScarecrowTranscriptBucket],
        annotations: [ScarecrowMacSavedAnnotation]
    ) -> [ScarecrowMacTimelineItem] {
        var items: [ScarecrowMacTimelineItem] = []
        items.reserveCapacity(buckets.count + annotations.count)

        for bucket in buckets {
            items.append(ScarecrowMacTimelineItem(bucket: bucket))
        }
        for annotation in annotations {
            items.append(ScarecrowMacTimelineItem(annotation: annotation))
        }

        return items.enumerated().sorted { first, second in
            if first.element.elapsed != second.element.elapsed {
                return first.element.elapsed < second.element.elapsed
            }
            let firstIsAnnotation = first.element.isAnnotation
            let secondIsAnnotation = second.element.isAnnotation
            if firstIsAnnotation != secondIsAnnotation {
                return firstIsAnnotation
            }
            return first.offset < second.offset
        }.map(\.element)
    }
}

public enum ScarecrowMacAnnotationCategory: String, CaseIterable, Identifiable, Sendable {
    case context
    case task
    case speakers
    case notes
    case name

    public var tag: String {
        switch self {
        case .context: return "[CONTEXT]"
        case .task: return "[TASK]"
        case .speakers: return "[SPEAKERS]"
        case .notes: return "[NOTE]"
        case .name: return "[NAME]"
        }
    }

    public init?(command: String) {
        guard let category = Self.allCases.first(where: { $0.command == command }) else {
            return nil
        }
        self = category
    }

    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .context: return "Context"
        case .task: return "Task"
        case .speakers: return "Speakers"
        case .notes: return "Notes"
        case .name: return "Name"
        }
    }
    public var symbolName: String {

        switch self {
        case .context: return "text.bubble"
        case .task: return "checkmark.circle"
        case .speakers: return "person.2"
        case .notes: return "note.text"
        case .name: return "tag"
        }
    }
    /// Bridge command name, and the key the saved-annotation store is grouped by.
    public var command: String {
        switch self {
        case .context: return "context"
        case .task: return "task"
        case .speakers: return "speaker"
        case .notes: return "note"
        case .name: return "name"
        }
    }
    /// What this annotation does to the finished recording. The editors used to
    /// open as unlabelled text boxes, which said nothing about which one to use.
    public var purpose: String {
        switch self {
        case .context:
            return "Background for the summary: what this meeting is, who called it, what matters."
        case .task:
            return "An action item to carry into the summary's task list."
        case .speakers:
            return "Who is talking on each side, so the transcript is attributed by name."
        case .notes:
            return "A timestamped note kept alongside the transcript."
        case .name:
            return "The name this recording is filed under."
        }
    }
    /// Concrete syntax, where the field has any. Nil means plain prose.
    public var formatHint: String? {
        switch self {
        case .speakers:
            return "Example: mic:Dave sys:Mike,Justin  —  bare names are treated as mic. Quote a name to keep its spaces: sys:\"Dr. Smith\""
        case .context, .task, .notes, .name:
            return nil
        }
    }
    /// Placeholder shown while the editor is empty.
    public var prompt: String {
        switch self {
        case .context: return "Quarterly planning with the platform team…"
        case .task: return "Send the revised timeline to Mike…"
        case .speakers: return "Add speaker names…"
        case .notes: return "Note…"
        case .name: return "Session name (optional)"
        }
    }
    /// Plural label for the saved-entry list.
    public var savedLabel: String {
        switch self {
        case .context: return "Context saved this session"
        case .task: return "Tasks flagged this session"
        case .speakers: return "Speakers set this session"
        case .notes: return "Notes taken this session"
        case .name: return "Names set this session"
        }
    }
    /// Whether an empty save is meaningful (it flags the moment, no body text).
    public var flagsMomentWhenEmpty: Bool { self == .task || self == .context }
}

/// The pane's category selection is independent of visibility, so a close and
/// reopen keeps the current draft in the Capture view.
public struct ScarecrowMacAnnotationPaneState: Equatable, Sendable {
    public private(set) var selectedCategory: ScarecrowMacAnnotationCategory?

    public init(selectedCategory: ScarecrowMacAnnotationCategory? = nil) {
        self.selectedCategory = selectedCategory
    }

    public mutating func open(_ category: ScarecrowMacAnnotationCategory) {
        selectedCategory = category
    }

    public mutating func close() { selectedCategory = nil }
}

@MainActor
public final class ScarecrowMacNearbyViewModel: ObservableObject {
    public enum State: Equatable { case notPaired, pairing, confirming(String), paired, deniedOrUnavailable(String) }

    @Published public private(set) var state: State = .notPaired
    @Published public private(set) var status = "No iPhone paired."
    @Published public private(set) var pairedAt: Date?
    @Published public private(set) var lastSeenAt: Date?
    @Published public private(set) var peerInstallID: String?
    @Published public private(set) var peerDisplayName: String?
    @Published public private(set) var isTransferActive = false
    private let keychain: ScarecrowNearbyKeychain
    private let pairingServer: ScarecrowNearbyPairingServer
    @Published public private(set) var recordingsDirectory: URL
    private let onRecordingCommitted: @MainActor @Sendable () -> Void
    private var receiver: ScarecrowNearbyReceiver?
    private var approval: CheckedContinuation<Bool, Never>?
    private var foregroundEligible = false

    public init(
        keychain: ScarecrowNearbyKeychain = .init(service: "com.zerodelta.scarecrow.mac.nearby"),
        recordingsDirectory: URL? = nil,
        onRecordingCommitted: @escaping @MainActor @Sendable () -> Void = {}
    ) {
        self.keychain = keychain
        self.pairingServer = ScarecrowNearbyPairingServer(keychain: keychain)
        self.recordingsDirectory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        self.onRecordingCommitted = onRecordingCommitted
        refreshPairState()
    }

    public func setForegroundEligible(_ eligible: Bool) {
        foregroundEligible = eligible
        if !eligible {
            approval?.resume(returning: false); approval = nil
            pairingServer.stop()
        }
        reconcileTransferListener()
    }

    public func startPairing() {
        approval?.resume(returning: false); approval = nil
        receiver?.stop(); receiver = nil
        state = .pairing
        status = "Opening a two-minute pairing window"
        do {
            try pairingServer.start(
                onStatus: { [weak self] message in self?.status = message },
                approval: { [weak self] code in
                    guard let self else { return false }
                    self.state = .confirming(code)
                    return await withCheckedContinuation { self.approval = $0 }
                },
                onPaired: { [weak self] pair in
                    self?.applyPair(pair)
                    self?.reconcileTransferListener()
                })
        } catch {
            state = .deniedOrUnavailable(error.localizedDescription)
            status = error.localizedDescription
        }
    }

    public func confirm() { approval?.resume(returning: true); approval = nil }
    public func deny() { approval?.resume(returning: false); approval = nil }

    public func forget() {
        approval?.resume(returning: false); approval = nil
        pairingServer.stop(); receiver?.stop(); receiver = nil
        if let pairs = try? keychain.loadPairs() { pairs.forEach { ScarecrowNearbyContactStore.remove(pairID: $0.pairID); try? keychain.removePair($0.pairID) } }
        state = .notPaired
        pairedAt = nil
        lastSeenAt = nil
        peerInstallID = nil
        peerDisplayName = nil
        status = "Pair forgotten. Nearby credentials were removed."
    }

    public func refresh() {
        refreshPairState()
    }

    @discardableResult
    public func reconfigure(recordingsDirectory: URL) -> Bool {
        guard !isTransferActive else {
            status = "Wait for the current direct transfer to finish before changing folders."
            return false
        }
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        reconcileTransferListener()
        return true
    }

    @_spi(Testing) public func receiveReceiverStatus(_ message: String) {
        switch message {
        case "Authenticating paired iPhone", "Receiving direct recording":
            isTransferActive = true
        case "Ready for direct transfers from the paired iPhone",
             "Direct recording committed",
             "Direct transfer failed; iCloud retry remains available",
             "Direct transfer listener stopped",
             "Direct transfers paused":
            isTransferActive = false
        default:
            break
        }
        status = message
    }

    private func refreshPairState() {
        if let pair = try? keychain.selectedPair() {
            applyPair(pair)
            status = "Paired. Direct listener starts only while Scarecrow is active."
        } else {
            state = .notPaired
            pairedAt = nil
            lastSeenAt = nil
            peerInstallID = nil
            peerDisplayName = nil
            status = "No iPhone paired."
        }
    }

    @_spi(Testing) public func applyPair(_ pair: ScarecrowNearbyPairRecord) {
        state = .paired
        pairedAt = pair.pairedAt
        lastSeenAt = ScarecrowNearbyContactStore.lastSeen(pairID: pair.pairID)
        peerInstallID = pair.peerInstallID
        peerDisplayName = pair.peerDisplayName
    }

    private func reconcileTransferListener() {
        receiver?.stop(); receiver = nil
        guard foregroundEligible, let pair = try? keychain.selectedPair() else {
            if state == .paired { status = "Paired; direct transfers paused while Scarecrow is not active." }
            return
        }
        do {
            let receiver = ScarecrowNearbyReceiver(
                pair: pair,
                identity: try keychain.loadOrCreateIdentity(),
                committer: ScarecrowMacCanonicalCommitter(recordingsDirectory: recordingsDirectory),
                onStatus: { [weak self] message in
                    Task { @MainActor in self?.receiveReceiverStatus(message) }
                },
                onCommitted: { [weak self] in
                    Task { @MainActor in self?.onRecordingCommitted() }
                })
            try receiver.start()
            self.receiver = receiver
        } catch {
            state = .deniedOrUnavailable(error.localizedDescription)
            status = error.localizedDescription
        }
    }
}

/// The Mac app's action buttons. AppKit's `.borderedProminent` and `.bordered`
/// paint the *system* accent, which lands as blue inside a warm palette, so
/// every deliberate control uses this style instead.
struct ScarecrowMacActionButtonStyle: ButtonStyle {
    enum Emphasis {
        /// The one affirmative action in a rail.
        case prominent
        /// A secondary action that must stay legible but not compete.
        case standard
        /// An action that discards work.
        case destructive
    }

    var emphasis: Emphasis = .standard
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        let background: Color
        let foreground: Color
        switch emphasis {
        case .prominent:
            background = Color.scarecrowAccent
            foreground = Color.scarecrowAccentInk
        case .standard:
            background = Color.scarecrowSurface
            foreground = Color.scarecrowTextPrimary
        case .destructive:
            background = Color.scarecrowSurface
            foreground = Color.scarecrowError
        }
        let border: Color = emphasis == .prominent ? Color.scarecrowAccent : Color.scarecrowBorder
        return configuration.label
            .font(ScarecrowDesign.Typography.label)
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
            .background(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .fill(isEnabled ? background : Color.scarecrowDisabledBackground)
                .overlay(
                    RoundedRectangle(
                        cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                        style: .continuous
                    )
                    .strokeBorder(isEnabled ? border : Color.scarecrowBorder)
                )
            )
            .foregroundStyle(isEnabled ? foreground : Color.scarecrowDisabledForeground)
            .opacity(configuration.isPressed ? 0.75 : 1)
            .contentShape(Rectangle())
    }
}

/// Artifact chips on a recording row. SwiftUI's link button style and a bare
/// `Link` both paint the system accent, which is the one colour the warm
/// palette does not contain. The chip keeps link affordance -- accent text,
/// underline on hover -- without the blue.
private struct ScarecrowMacArtifactChipStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        Chip(configuration: configuration)
    }

    /// The hover state lives in a real `View`. A `ButtonStyle` is not part of
    /// the view graph, so `@State` declared on the style itself has no storage
    /// to attach to and the hover never redraws.
    private struct Chip: View {
        let configuration: Configuration
        @State private var isHovering = false

        var body: some View {
            configuration.label
                .font(.system(.caption, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowAccent)
                .underline(isHovering)
                .opacity(configuration.isPressed ? 0.6 : 1)
                .onHover { isHovering = $0 }
        }
    }
}

/// Settings detail rows share one label column so values line up down the
/// card. A bare `LabeledContent` outside a `Form` lets every row negotiate its
/// own gutter, which is why the device and library fields never aligned.
private struct ScarecrowSettingsRowStyle: LabeledContentStyle {
    static let labelColumnWidth: CGFloat = 132

    func makeBody(configuration: Configuration) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.m) {
            configuration.label
                .font(ScarecrowDesign.Typography.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .frame(width: Self.labelColumnWidth, alignment: .leading)
            configuration.content
                .font(ScarecrowDesign.Typography.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct ScarecrowMacAccessRow: View {
    let label: String
    let detail: String
    let symbolName: String
    let identifier: String

    var body: some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(label)
                    .font(ScarecrowDesign.Typography.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(identifier)
        .accessibilityLabel(label)
        .accessibilityValue(detail)
    }
}

private struct ScarecrowMacArtifactViewerSelection: Identifiable {
    let artifact: ScarecrowMacRecordingRow.Artifact

    var id: String { "\(artifact.kind.rawValue):\(artifact.url.path)" }
}

private struct ScarecrowSummaryMarkdownView: View {
    let blocks: [ScarecrowSummaryMarkdownBlock]

    init(markdown: String) {
        blocks = ScarecrowSummaryMarkdown.blocks(from: markdown)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                switch block {
                case .heading(let level, let text):
                    inlineText(text)
                        .font(headingFont(level))
                case .paragraph(let text):
                    inlineText(text)
                        .font(ScarecrowDesign.Typography.body)
                case .unorderedList(let items):
                    list(items, ordered: false)
                case .orderedList(let items):
                    list(items, ordered: true)
                case .code(_, let text):
                    Text(text)
                        .font(.body.monospaced())
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.scarecrowSurface)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                case .plain(let text):
                    Text(text)
                        .font(ScarecrowDesign.Typography.body)
                }
            }
        }
        .foregroundStyle(Color.scarecrowTextPrimary)
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    @ViewBuilder
    private func inlineText(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    @ViewBuilder
    private func list(_ items: [String], ordered: Bool) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            ForEach(Array(items.enumerated()), id: \.offset) { index, item in
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    Text(ordered ? "\(index + 1)." : "•")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    inlineText(item)
                        .font(ScarecrowDesign.Typography.body)
                }
            }
        }
    }

    private func headingFont(_ level: Int) -> Font {
        switch level {
        case 1: .title.weight(.bold)
        case 2: .title2.weight(.semibold)
        case 3: .title3.weight(.semibold)
        default: .headline
        }
    }
}

private struct ScarecrowMacArtifactViewer: View {
    private enum LoadState {
        case loading
        case loaded(ScarecrowMacArtifactDocument)
        case failed(String)
    }

    let selection: ScarecrowMacArtifactViewerSelection
    let loader: ScarecrowMacArtifactLoader
    @Environment(\.dismiss) private var dismiss
    @State private var loadState: LoadState = .loading

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
            Text(selection.artifact.kind.rawValue.capitalized)
                .font(.title2.weight(.semibold))
            Group {
                switch loadState {
                case .loading:
                    ProgressView("Loading \(selection.artifact.kind.rawValue)…")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                case .loaded(let document):
                    ScrollView {
                        if document.kind == .transcript {
                            Text(document.text)
                                .font(.body.monospaced())
                                .foregroundStyle(Color.scarecrowTextPrimary)
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .topLeading)
                        } else {
                            ScarecrowSummaryMarkdownView(markdown: document.text)
                        }
                    }
                    .accessibilityIdentifier("scarecrow.artifact-viewer.content")
                case .failed(let message):
                    ScarecrowSessionCard {
                        Label(message, systemImage: "exclamationmark.triangle")
                            .foregroundStyle(Color.scarecrowError)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                    .accessibilityIdentifier("scarecrow.artifact-viewer.error")
                }
            }
            Divider()
            HStack {
                Spacer()
                Button("Done") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier(
                        ScarecrowMacContentView.artifactViewerDismissIdentifier)
            }
            .accessibilityIdentifier(
                ScarecrowMacContentView.artifactViewerFooterIdentifier)
        }
        .padding(24)
        .frame(minWidth: 560, minHeight: 460)
        .background(Color.scarecrowBackground)
        .task(id: selection.id) {
            loadState = .loading
            do {
                loadState = .loaded(try await loader.load(selection.artifact))
            } catch {
                loadState = .failed(error.localizedDescription)
            }
        }
    }
}

/// What the capture ring does in the current runtime state.
///
/// Stop is deliberately absent. A recording ends by pausing first, then choosing
/// an explicit terminal action, rather than by a standalone Stop that competed
/// with Start for the same control.
public enum ScarecrowMacCaptureRingAction: Equatable, Sendable {
    case start
    case pause
    case resume

    public var title: String {
        switch self {
        case .start: "Start"
        case .pause: "Pause"
        case .resume: "Resume"
        }
    }

    public var symbolName: String {
        switch self {
        case .start: "record.circle"
        case .pause: "pause.fill"
        case .resume: "play.fill"
        }
    }

    public var accessibilityLabel: String {
        switch self {
        case .start: "Start recording"
        case .pause: "Pause recording"
        case .resume: "Resume recording"
        }
    }

    /// The capture rail retains one stable footprint across lifecycle states.
    public var controlDiameter: CGFloat { 92 }

    /// Resolves the ring's action from the capability flags the view model
    /// already publishes. `nil` means the ring is inert (for example while
    /// processing, where the rail owns the available actions).
    public static func resolve(
        canPause: Bool, canResume: Bool, canStart: Bool,
        isStartPending: Bool = false, isPausePending: Bool = false
    ) -> ScarecrowMacCaptureRingAction? {
        if canPause || isPausePending { return .pause }
        if canResume { return .resume }
        if isStartPending { return .start }
        if canStart { return .start }
        return nil
    }
}

/// Pure presentation rules for the fixed-width microphone ladder.
public enum ScarecrowMacLevelMeterBehavior {
    public static let segmentCount = 12

    /// A square-root curve makes ordinary speech levels visible without
    /// over-emphasizing the top of the meter.
    public static func scaledLevel(_ level: Double, muted: Bool = false) -> Double {
        guard !muted else { return 0 }
        let clamped = min(max(level, 0), 1)
        return clamped == 0 ? 0 : sqrt(clamped)
    }

    public static func litSegments(_ level: Double, muted: Bool = false) -> Int {
        Int((scaledLevel(level, muted: muted) * Double(segmentCount)).rounded(.up))
    }

    /// A peak marker is only valid while there is a current nonzero signal.
    /// This keeps silence visually silent even when the input settles at zero.
    public static func peakIndex(_ level: Double, muted: Bool = false) -> Int? {
        let scaled = scaledLevel(level, muted: muted)
        guard scaled > 0 else { return nil }
        return min(segmentCount - 1, Int((scaled * Double(segmentCount)).rounded(.up)) - 1)
    }
}

public struct ScarecrowMacContentView: View {
    private static let availableDestinations = ScarecrowDesign.Destination.allCases.filter { $0 != .inputs && $0 != .connections }
    /// Exposed for contract tests so both native shells keep one Settings order.
    public static let settingsCards = ScarecrowDesign.settingsCards
    public static let settingsContentMaxWidth: CGFloat = 660
    public static let artifactViewerFooterIdentifier =
        "scarecrow.artifact-viewer.footer"
    public static let artifactViewerDismissIdentifier =
        "scarecrow.artifact-viewer.footer.done"
    public static let systemAudioPermissionGuidance =
        "macOS requests System Audio Recording when the first tap-backed recording starts."
    /// Preference callbacks briefly report the transcript sentinel before a
    /// programmatic scroll has settled. Those frames are not evidence that
    /// the owner manually scrolled away from the live edge.
    public static func shouldApplyTranscriptFollowSentinel(
        viewportHeight: CGFloat,
        programmaticScrollUntil: Date?,
        now: Date = Date()
    ) -> Bool {
        guard viewportHeight > 0 else { return false }
        return programmaticScrollUntil.map { $0 <= now } ?? true
    }
    public static func artifactButtonIdentifier(
        sessionID: String,
        kind: ScarecrowMacRecordingRow.Artifact.Kind
    ) -> String {
        "scarecrow.recording.\(sessionID).artifact.\(kind.rawValue)"
    }

    public static func artifactButtonAccessibilityLabel(
        sessionID: String,
        kind: ScarecrowMacRecordingRow.Artifact.Kind
    ) -> String {
        "Open \(kind.rawValue) for \(sessionID)"
    }

    @ObservedObject private var model: ScarecrowLocalRecorderViewModel
    @StateObject private var nearby: ScarecrowMacNearbyViewModel
    @StateObject private var recordings: ScarecrowMacRecordingsViewModel
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var confirmsDiscard = false
    @State private var isEditingSummary = false
    @State private var selection: ScarecrowDesign.Destination? = .capture
    @State private var renameTarget: ScarecrowMacRecordingRow?
    @State private var detailsTarget: ScarecrowMacRecordingRow?
    @State private var editDraft = ""
    @State private var sharedAudio: ScarecrowMacSharePayload?
    @State private var annotationPane = ScarecrowMacAnnotationPaneState()
    @State private var selectedAnnotationID: UUID?
    @State private var annotationDraft = ""
    @State private var draftCategory: ScarecrowMacAnnotationCategory?
    @State private var confirmsAnnotationDelete = false
    @State private var showsInactiveAnnotationAlert = false
    @State private var artifactViewer: ScarecrowMacArtifactViewerSelection?
    @State private var recordingsDirectory: URL
    @State private var shareExporter: ScarecrowMacShareExporter
    @State private var liveTranscriptBottomSentinelFrame: CGRect = .zero
    @State private var liveTranscriptViewportHeight: CGFloat = .zero
    /// Layout emits a transient off-screen sentinel while a programmatic
    /// scroll is settling. Ignore that frame so appends do not look like a
    /// manual scroll-away gesture.
    @State private var liveTranscriptProgrammaticScrollUntil: Date?
    /// The window's actual content width. The root `GeometryReader` receives
    /// the hosting window's proposal before the sidebar, pane, or editor can
    /// contribute an intrinsic width. Start from the minimum supported width
    /// so the first frame is conservative until the proposal arrives.
    @State private var captureContentWidth: CGFloat = 720
    @AppStorage(ScarecrowMacTextSize.userDefaultsKey)
    private var textSizeRawValue = ScarecrowMacTextSize.defaultChoice.rawValue
    /// Collapsed by default and remembered across launches. Reclaiming the
    /// sidebar's width is what the capture screen was given when the split view
    /// came out; the toggle makes that a choice again rather than a removal.
    @AppStorage("ScarecrowMacSidebarExpanded")
    private var sidebarExpanded = false
    /// Remembered across launches like the expanded flag. Dragging the divider
    /// writes this; below the label threshold it resolves to the icon rail.
    @AppStorage("ScarecrowMacSidebarWidth")
    private var storedSidebarWidth: Double = 208
    @State private var sidebarDragStartWidth: CGFloat?
    /// The live width while a drag is in flight. A drag must not read the
    /// snapped width: `resolvedSidebarWidth(stored:)` collapses to the rail the
    /// moment the width crosses below the label threshold, which would jump the
    /// sidebar to 64pt under a cursor still at 149 and then bounce it back on
    /// the next delta. Snapping belongs at release, not during the gesture.
    @State private var sidebarDragWidth: CGFloat?
    /// Guards the cursor push/pop pair. An unmatched push leaves the resize
    /// cursor stuck across the whole window, and hiding the sidebar while the
    /// pointer rests on the handle suppresses the exit event that would balance
    /// it -- the container stops hit-testing before SwiftUI reports the exit.
    @State private var isHoveringSidebarHandle = false

    private var resolvedSidebarWidth: CGFloat {
        if let dragging = sidebarDragWidth {
            return min(max(dragging, Self.sidebarRailWidth), Self.sidebarMaxWidth)
        }
        return Self.resolvedSidebarWidth(stored: CGFloat(storedSidebarWidth))
    }

    /// Labels render only when the sidebar is wide enough to hold them.
    private var showsSidebarLabels: Bool {
        resolvedSidebarWidth >= Self.sidebarLabelThreshold
    }

    /// The header's leading column tracks the sidebar only while labels show.
    /// At rail width the column would sit under the traffic lights, so it keeps
    /// the collapsed geometry and its divider hides -- the same treatment the
    /// fully hidden sidebar already uses, so no border jogs against the rail.
    private var sidebarHeaderColumnWidth: CGFloat {
        showsSidebar && showsSidebarLabels
            ? resolvedSidebarWidth
            : ScarecrowMacContentView.trafficLightInset + 30
    }

    private var showsSidebar: Bool {
        Self.showsSidebar(expanded: sidebarExpanded)
    }

    /// The capture controls use the width left after the optional sidebar.
    private var captureLayout: CaptureLayout {
        Self.captureLayout(
            windowWidth: captureContentWidth,
            sidebarWidth: showsSidebar ? resolvedSidebarWidth + 1 : 0)
    }

    public init(model: ScarecrowLocalRecorderViewModel, recordingsDirectory: URL? = nil) {
        self.model = model
        let directory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        _recordingsDirectory = State(initialValue: directory)
        _shareExporter = State(initialValue: ScarecrowMacShareExporter(recordingsDirectory: directory))
        let recordingsModel = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        _recordings = StateObject(wrappedValue: recordingsModel)
        _nearby = StateObject(wrappedValue: ScarecrowMacNearbyViewModel(
            recordingsDirectory: directory,
            onRecordingCommitted: { [weak recordingsModel] in recordingsModel?.refresh() }
        ))
    }

    public var body: some View {
        GeometryReader { geometry in
            let proposedWidth = Self.captureContentWidth(windowProposal: geometry.size.width)
            VStack(spacing: 0) {
                destinationSwitcher
                HStack(spacing: 0) {
                    HStack(spacing: 0) {
                        destinationSidebar
                        Rectangle()
                            .fill(Color.scarecrowBorder)
                            .frame(width: 1)
                            .overlay(sidebarResizeHandle)
                    }
                    .frame(width: resolvedSidebarWidth + 1)
                    .offset(x: showsSidebar ? 0 : -resolvedSidebarWidth)
                    .frame(
                        width: showsSidebar ? resolvedSidebarWidth + 1 : 0,
                        alignment: .leading)
                    .clipped()
                    .opacity(showsSidebar ? 1 : 0)
                    .allowsHitTesting(showsSidebar)
                    .accessibilityHidden(!showsSidebar)

                    Group {
                        switch selection ?? .capture {
                        case .capture: captureScreen
                        case .recordings: recordingsScreen
                        case .inputs: settingsScreen
                        case .connections: settingsScreen
                        case .settings: settingsScreen
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                .animation(.easeInOut(duration: 0.22), value: showsSidebar)
            }
            // Keep every destination inside the hosting window's proposal.
            // Without this boundary, a fixed annotation pane or editor can
            // expand the root's fitting width and make `captureLayout` select
            // its wide branch against a width the user cannot actually see.
            .frame(
                width: proposedWidth,
                height: geometry.size.height,
                alignment: .topLeading)
            .clipped()
            .onAppear { captureContentWidth = proposedWidth }
            .onChange(of: geometry.size.width) { _, width in
                captureContentWidth = Self.captureContentWidth(windowProposal: width)
            }
        }
        .background(Color.scarecrowBackground.ignoresSafeArea())
        .ignoresSafeArea(.container, edges: .top)
        .preferredColorScheme(.dark)
        .dynamicTypeSize(textSize.dynamicTypeSize)
        .frame(minWidth: 720, minHeight: 620)
        .task { await model.connect() }
        .onChange(of: scenePhase, initial: true) { _, phase in
            nearby.setForegroundEligible(phase == .active)
            if phase == .active { model.refreshMicrophonePermission() }
        }
        .onChange(of: model.runtimeState) { previous, state in
            let startsFreshSession = state == .recording
                && previous != .recording
                && previous != .paused
            if startsFreshSession
                || state == .processing
                || [.idle, .stopped, .discarded].contains(state)
            {
                resetAnnotationPaneForSessionBoundary()
            }
        }
        .alert(
            model.runtimeState == .processing
                ? "Discard this saved recording?"
                : "Discard this recording?",
            isPresented: $confirmsDiscard
        ) {
            Button("Keep Recording", role: .cancel) {}
            Button("Discard Recording", role: .destructive) { model.discard() }
        } message: {
            Text("The local session will be moved to Scarecrow’s discarded recordings and cannot be resumed.")
        }
        .alert("Rename Recording", isPresented: Binding(
            get: { renameTarget != nil },
            set: { if !$0 { renameTarget = nil } }
        )) {
            TextField("Recording title", text: $editDraft)
            Button("Cancel", role: .cancel) { renameTarget = nil }
            Button("Save") {
                if let row = renameTarget {
                    recordings.updateMetadata(
                        sessionID: row.id,
                        displayTitle: editDraft,
                        details: row.details)
                }
                renameTarget = nil
            }
        }
        .alert("Edit Details", isPresented: Binding(
            get: { detailsTarget != nil },
            set: { if !$0 { detailsTarget = nil } }
        )) {
            TextField("Recording details", text: $editDraft)
            Button("Cancel", role: .cancel) { detailsTarget = nil }
            Button("Save") {
                if let row = detailsTarget {
                    recordings.updateMetadata(
                        sessionID: row.id,
                        displayTitle: row.displayTitle,
                        details: editDraft)
                }
                detailsTarget = nil
            }
        }
        .sheet(item: $sharedAudio) { payload in
            VStack(spacing: ScarecrowDesign.Spacing.l) {
                Text("Share Audio").font(.headline)
                ShareLink(item: payload.url) { Label("Open Share Sheet", systemImage: "square.and.arrow.up") }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                Button("Done") { sharedAudio = nil }
            }
            .padding(24)
        }
        .alert("Start a recording", isPresented: $showsInactiveAnnotationAlert) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Annotations are attached to the active recording.")
        }
        .alert("Delete annotation?", isPresented: $confirmsAnnotationDelete) {
            Button("Keep", role: .cancel) {}
            Button("Delete", role: .destructive) { deleteSelectedAnnotation() }
        } message: {
            Text("This removes the item from the active session after the recorder confirms it.")
        }
        .sheet(item: $artifactViewer) { selection in
            ScarecrowMacArtifactViewer(
                selection: selection,
                loader: ScarecrowMacArtifactLoader(
                    recordingsDirectory: recordingsDirectory))
        }
    }

    private var destinationSwitcher: some View {
        HStack(spacing: 0) {
            HStack(spacing: 0) {
                Spacer(minLength: ScarecrowMacContentView.trafficLightInset)
                sidebarToggle
                Spacer(minLength: 0)
            }
            .padding(.trailing, showsSidebar ? 10 : 0)
            .frame(width: sidebarHeaderColumnWidth, alignment: .leading)

            HStack(spacing: ScarecrowDesign.Spacing.m) {
                Image("BrandMark")
                    .resizable()
                    .scaledToFit()
                    .frame(width: 36, height: 36)
                    .accessibilityHidden(true)
                Text("Scarecrow")
                    .font(.system(.title2, design: .default, weight: .bold))
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Text(currentDestination.title)
                    .font(.system(.body, design: .default, weight: .semibold))
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.header.destination")
            }
                .frame(maxWidth: .infinity, alignment: .leading)

            Label(recorderAccess.label, systemImage: recorderAccess.symbolName)
                .font(.system(.caption, design: .monospaced, weight: .bold))
                .foregroundStyle(
                    model.connectionState == .connected
                        ? Color.scarecrowAccent : Color.scarecrowTextSecondary)
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .trailing)
                .accessibilityIdentifier("scarecrow.header.recorderStatus")
        }
        .padding(.trailing, 16)
        .padding(.vertical, 10)
        .background(Color.scarecrowSurface)
        .overlay(alignment: .leading) {
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(width: 1)
                .offset(x: sidebarHeaderColumnWidth)
                .opacity(showsSidebar && showsSidebarLabels ? 1 : 0)
        }
        .overlay(alignment: .bottom) {
            Rectangle().fill(Color.scarecrowBorder).frame(height: 1)
        }
        .animation(.easeInOut(duration: 0.22), value: showsSidebar)
    }

    /// Opens and closes the destination sidebar.
    ///
    /// The window runs with a hidden title bar and no toolbar -- an empty
    /// toolbar band was rejected once already, and hiding the band takes the
    /// close/minimize/zoom buttons with it -- so the toggle lives in the
    /// expanded sidebar header or beside the brand when collapsed.
    private var sidebarToggle: some View {
        Button {
            withAnimation(.easeInOut(duration: 0.22)) { sidebarExpanded.toggle() }
        } label: {
            Image(systemName: "sidebar.leading")
                .font(.system(.title2, design: .default, weight: .semibold))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(width: 30, height: 30)
                .contentShape(Rectangle())
        }
        .offset(y: Self.trafficLightControlOffset)
        .buttonStyle(.plain)
        .help(sidebarExpanded ? "Hide the sidebar" : "Show the sidebar")
        .accessibilityLabel(sidebarExpanded ? "Hide sidebar" : "Show sidebar")
        .accessibilityIdentifier("scarecrow.header.sidebarToggle")
    }

    /// Drags the boundary between the sidebar and the workspace. Released
    /// below the label threshold, the sidebar snaps to the icon rail rather
    /// than resting at an in-between width that truncates every label.
    private var sidebarResizeHandle: some View {
        Rectangle()
            .fill(Color.clear)
            .frame(width: 8)
            .contentShape(Rectangle())
            .onHover { inside in
                setSidebarHandleCursor(active: inside)
            }
            .onChange(of: showsSidebar) { _, visible in
                if !visible { setSidebarHandleCursor(active: false) }
            }
            .onDisappear { setSidebarHandleCursor(active: false) }
            .gesture(
                DragGesture(minimumDistance: 1, coordinateSpace: .global)
                    .onChanged { value in
                        let start = sidebarDragStartWidth ?? resolvedSidebarWidth
                        sidebarDragStartWidth = start
                        sidebarDragWidth = min(
                            max(start + value.translation.width, Self.sidebarRailWidth),
                            Self.sidebarMaxWidth)
                    }
                    .onEnded { _ in
                        let finished = sidebarDragWidth ?? resolvedSidebarWidth
                        sidebarDragStartWidth = nil
                        withAnimation(.easeInOut(duration: 0.16)) {
                            storedSidebarWidth = Double(
                                finished < Self.sidebarLabelThreshold
                                    ? Self.sidebarRailWidth
                                    : finished)
                            sidebarDragWidth = nil
                        }
                    }
            )
            .accessibilityHidden(true)
    }

    /// Pushes and pops the resize cursor exactly once per hover, so no path
    /// can leave the stack unbalanced.
    private func setSidebarHandleCursor(active: Bool) {
        guard active != isHoveringSidebarHandle else { return }
        isHoveringSidebarHandle = active
        if active {
            NSCursor.resizeLeftRight.push()
        } else {
            NSCursor.pop()
        }
    }

    /// Capture, Recordings and Settings, in a sidebar rather than the header.
    /// At rail width the row is the symbol alone; the title stays as the
    /// tooltip and the accessibility label, so nothing is lost with the words.
    private var destinationSidebar: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(Self.availableDestinations) { destination in
                Button {
                    selection = destination
                } label: {
                    Group {
                        if showsSidebarLabels {
                            Label(destination.title, systemImage: destination.symbolName)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        } else {
                            Image(systemName: destination.symbolName)
                                .frame(maxWidth: .infinity, alignment: .center)
                        }
                    }
                    .font(.system(.body, design: .default, weight: .semibold))
                    .padding(.horizontal, showsSidebarLabels ? 12 : 4)
                    .padding(.vertical, 9)
                    .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                    .background(
                        selection == destination ? Color.scarecrowAccent : Color.clear,
                        in: RoundedRectangle(cornerRadius: 8))
                    .foregroundStyle(
                        selection == destination
                            ? Color.scarecrowAccentInk : Color.scarecrowTextSecondary)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(destination.title)
                .accessibilityLabel(destination.title)
                .accessibilityIdentifier(destination.navigationIdentifier)
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 12)
        .frame(width: resolvedSidebarWidth, alignment: .topLeading)
        .background(Color.scarecrowSurface)
        .accessibilityIdentifier("scarecrow.sidebar")
    }

    private var currentDestination: ScarecrowDesign.Destination { selection ?? .capture }

    private var captureScreen: some View {
        captureWorkspace
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }
            .accessibilityIdentifier(ScarecrowDesign.Destination.capture.pageIdentifier)
    }

    private var captureWorkspace: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureControlRow

                if model.canStop && model.runtimeState != .processing {
                    audioControlStrip
                        .frame(maxWidth: .infinity, alignment: .center)
                }

                if case .degraded = model.connectionState {
                    recorderRecovery
                } else if model.showsConnectionProgress || model.isRequestingMicrophonePermission {
                    recorderConnectionStatus
                } else if let error = model.errorMessage {
                    recorderActionError(error)
                }
                if let notice = model.annotationNotice {
                    annotationStatusNotice(notice, isError: model.annotationNoticeIsError)
                }
                if let progress = model.processingProgress, model.runtimeState == .processing {
                    Label(progress, systemImage: "arrow.triangle.2.circlepath")
                        .font(.caption)
                        .accessibilityIdentifier("scarecrow.processing.progress")
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 12))

            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                if let request = model.pendingDecision,
                   request.kind.caseInsensitiveCompare("summary") == .orderedSame {
                    summaryReviewPage(request)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    transcript
                        .frame(maxHeight: .infinity)
                    if let request = model.pendingDecision { decisionCard(request) }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    /// The wide row keeps the ring in its familiar trailing position. At the
    /// minimum window width the utility controls and paused actions each get a
    /// complete row, so neither is forced beyond the capture surface.
    @ViewBuilder
    private var captureControlRow: some View {
        if captureLayout.controlsComposition == .stacked {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureUtilityStrip
                    .frame(maxWidth: .infinity, alignment: .leading)
                HStack(spacing: ScarecrowDesign.Spacing.m) {
                    Spacer(minLength: 0)
                    recordingRail
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
        } else {
            HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.m) {
                captureUtilityStrip
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .layoutPriority(2)
                Divider().frame(height: 52)
                recordingRail
                    .fixedSize(horizontal: true, vertical: false)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var recordingRail: some View {
        HStack(spacing: ScarecrowDesign.Spacing.m) {
            // Terminal actions belong to the paused state. Keeping them before
            // the ring makes this right-aligned rail grow leftward, so its
            // fixed 92-point ring never shifts when they appear.
            if model.canResume {
                Button("Process") { model.stop() }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .accessibilityIdentifier("process")
            }

            if model.runtimeState == .processing {
                Button("Skip Processing") { model.skipProcessing() }
                    .disabled(model.pendingProcessingControl != nil)
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("skip-processing")
                Button("Discard Recording", role: .destructive) {
                    confirmsDiscard = true
                }
                .disabled(model.pendingProcessingControl == "discard")
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                .accessibilityIdentifier("discard-processing")
            } else if model.supportsQuickStop && model.canResume {
                Button("Skip Summary") { model.stopWithoutSummary() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("stop-without-summary")
            }
            if model.runtimeState != .processing && model.canResume {
                Button("Discard", role: .destructive) { confirmsDiscard = true }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    .accessibilityIdentifier("discard")
            }

            recordingControl(accessibilityIdentifier: "scarecrow.captureRing")
        }
        .accessibilityIdentifier("recording-rail")
    }

    private var captureRingAction: ScarecrowMacCaptureRingAction? {
        ScarecrowMacCaptureRingAction.resolve(
            canPause: model.canPause, canResume: model.canResume, canStart: model.canStart,
            isStartPending: model.isStarting, isPausePending: model.isPausing)
    }

    private func recordingControl(accessibilityIdentifier: String) -> some View {
        let action = captureRingAction
        let isEnabled = action != nil && !model.isStarting && !model.isPausing
        let isIdleStart = action == .start
        let isLive = model.canStop
        let isPausePending = model.isPausing
        let isStartPresentation = isIdleStart
        let controlDiameter = (action ?? .start).controlDiameter
        let foreground = (isEnabled || isPausePending)
            ? ((isLive || isStartPresentation) ? Color.scarecrowAccentInk : Color.scarecrowTextPrimary)
            : (isStartPresentation ? Color.scarecrowAccentInk : Color.scarecrowDisabledForeground)
        let background: Color
        if isStartPresentation {
            background = Color.scarecrowAccent
        } else if isPausePending {
            background = Color.scarecrowRecording
        } else if !isEnabled {
            background = Color.scarecrowDisabledBackground
        } else if isLive {
            background = Color.scarecrowRecording
        } else {
            background = Color.scarecrowSurface
        }
        let border: Color = isStartPresentation
            ? Color.scarecrowAccent
            : ((isEnabled || isPausePending)
                ? (isLive ? Color.scarecrowRecording : Color.scarecrowAccent)
                : Color.scarecrowDisabledForeground)
        let accessibilityLabel = model.isPausing
            ? "Pausing recording"
            : (action ?? .start).accessibilityLabel

        return Button {
            switch action {
            case .start: model.start()
            case .pause: model.pause()
            case .resume: model.resume()
            case nil: break
            }
        } label: {
            VStack(spacing: ScarecrowDesign.Spacing.xs) {
                Image(systemName: (action ?? .start).symbolName)
                    .imageScale(isIdleStart ? .large : .medium)
                    .fontWeight(.semibold)
                Text(model.isPausing ? "Pausing…" : (action ?? .start).title)
                    .font(isIdleStart
                        ? .system(.headline, design: .default, weight: .semibold)
                        : ScarecrowDesign.Typography.eyebrow)
            }
            .foregroundStyle(foreground)
            .frame(width: controlDiameter, height: controlDiameter)
            .background(background)
            .clipShape(Circle())
            .overlay(Circle().stroke(border, lineWidth: 2))
        }
        .buttonStyle(.plain)
        .disabled(!isEnabled)
        .frame(width: controlDiameter, height: controlDiameter)
        .accessibilityIdentifier(accessibilityIdentifier)
        .accessibilityLabel(accessibilityLabel)
        .animation(
            reduceMotion ? nil : .easeInOut(duration: 0.18),
            value: model.runtimeState)
    }

    private var recordingsScreen: some View {
        destinationContainer(.recordings) {
            HStack {
                Text("Completed recordings on this Mac")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Spacer()
                Button("Refresh", systemImage: "arrow.clockwise") { recordings.refresh() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(recordings.isRefreshing)
                    .accessibilityIdentifier("scarecrow.recordings.refresh")
            }
            if recordings.isRefreshing && recordings.rows.isEmpty {
                ProgressView("Refreshing recordings…")
            } else if let error = recordings.errorMessage {
                ScarecrowSessionCard { Text(error) }
            } else if recordings.rows.isEmpty {
                ScarecrowSessionCard {
                    Text("No completed recordings yet.")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.recordings.empty")
                }
            } else {
                LazyVStack(spacing: ScarecrowDesign.Spacing.s) {
                    ForEach(recordings.rows) { row in
                        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                            HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.m) {
                                Image(systemName: row.source == .phone ? "iphone" : "desktopcomputer")
                                    .foregroundStyle(Color.scarecrowAccent)
                                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                    Text(Self.recordingHeadline(row))
                                        .font(.headline)
                                    Text(Self.recordingSubtitle(row))
                                        .font(.system(.caption, design: .monospaced))
                                        .foregroundStyle(Color.scarecrowTextMuted)
                                    if let details = row.details {
                                        Text(details)
                                            .font(.caption)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                    }
                                    if row.processingState != .complete {
                                        Text(Self.recordingRecoveryLabel(
                                            row.processingState,
                                            runtimeState: model.runtimeState))
                                            .font(.caption)
                                            .foregroundStyle(Color.scarecrowError)
                                    }
                                    if !row.artifacts.isEmpty {
                                        HStack(spacing: ScarecrowDesign.Spacing.m) {
                                            ForEach(row.artifacts) { artifact in
                                                if artifact.kind == .transcript || artifact.kind == .summary {
                                                    Button(artifact.kind.rawValue.capitalized) {
                                                        artifactViewer = .init(artifact: artifact)
                                                    }
                                                    .buttonStyle(ScarecrowMacArtifactChipStyle())
                                                    .accessibilityIdentifier(
                                                        Self.artifactButtonIdentifier(
                                                            sessionID: row.id,
                                                            kind: artifact.kind))
                                                    .accessibilityLabel(
                                                        Self.artifactButtonAccessibilityLabel(
                                                            sessionID: row.id,
                                                            kind: artifact.kind))
                                                } else {
                                                    Link(artifact.kind.rawValue.capitalized, destination: artifact.url)
                                                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                                                }
                                            }
                                        }
                                        .font(.caption)
                                    }
                                }
                                Spacer()
                                VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.xs) {
                                    Text(row.location.rawValue)
                                        .font(ScarecrowDesign.Typography.caption)
                                        .foregroundStyle(Color.scarecrowTextMuted)
                                        .accessibilityIdentifier("scarecrow.recording.location.\(row.id)")
                                    if let transferBadge = row.transferBadge {
                                        Text(transferBadge.rawValue)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                            .accessibilityIdentifier("scarecrow.recording.transfer.\(row.id)")
                                    }
                                    if let bytes = row.byteCount {
                                        Text(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))
                                            .font(ScarecrowDesign.Typography.caption)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                    }
                                }
                            }
                        }
                        .contextMenu {
                            if row.enabledActions.contains(.rename) {
                                Button("Rename") {
                                    editDraft = row.displayTitle ?? ""
                                    renameTarget = row
                                }
                            }
                            if row.enabledActions.contains(.editDetails) {
                                Button("Edit Details") {
                                    editDraft = row.details ?? ""
                                    detailsTarget = row
                                }
                            }
                            if row.enabledActions.contains(.shareAudio) {
                                Button("Share Audio", systemImage: "square.and.arrow.up") { share(row) }
                            }
                            if row.processingState != .complete,
                               model.runtimeState != .processing,
                               row.enabledActions.contains(.reprocess) || row.enabledActions.contains(.recover) {
                                Button(Self.recoveryActionLabel(row.processingState)) {
                                    selection = .capture
                                    model.recoverProcessing(sessionID: row.canonicalDirectoryName)
                                }
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recording.\(row.id)")
                    }
                }
                .accessibilityIdentifier("scarecrow.recordings.catalog")
            }
        }
        .task { recordings.refresh() }
    }

    /// A recording's own timestamp reads better than the folder name macOS
    /// gives it, but the folder name is the session's lookup key -- it is what
    /// `recoverProcessing(sessionID:)` takes and what the owner sees in Finder.
    /// So the date leads and the key survives on the line below.
    private static func recordingRecoveryLabel(
        _ state: ScarecrowMacRecordingRow.ProcessingState,
        runtimeState: ScarecrowBridgeRuntimeState
    ) -> String {
        switch state {
        case .complete:
            return ""
        case .awaitingDecision:
            return "Awaiting a decision"
        case .interrupted:
            return runtimeState == .processing ? "Processing" : "Processing interrupted"
        case .interruptedRecording:
            return "Interrupted during recording — review recovery"
        case .interruptedRecordingManual:
            return "Interrupted during recording — manual recovery required"
        }
    }

    private static func recoveryActionLabel(
        _ state: ScarecrowMacRecordingRow.ProcessingState
    ) -> String {
        switch state {
        case .awaitingDecision: return "Resume Decision"
        case .interruptedRecording: return "Review Recovery"
        case .interruptedRecordingManual: return "Review Recovery"
        case .complete, .interrupted: return "Reprocess"
        }
    }

    private static func recordingHeadline(_ row: ScarecrowMacRecordingRow) -> String {
        row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)
    }

    private static func recordingSubtitle(_ row: ScarecrowMacRecordingRow) -> String {
        guard row.displayTitle != nil else { return row.canonicalDirectoryName }
        let stamp = row.recordedAt.formatted(date: .abbreviated, time: .shortened)
        return "\(stamp)  ·  \(row.canonicalDirectoryName)"
    }

    private func share(_ row: ScarecrowMacRecordingRow) {
        let exporter = shareExporter
        Task {
            do {
                sharedAudio = ScarecrowMacSharePayload(url: try await Task.detached {
                    try exporter.export(row)
                }.value)
            } catch {
                recordings.reportActionError("Recording audio could not be shared.")
            }
        }
    }

    private var deviceAndTransferCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.deviceAndTransfer)
                Text("Direct transfer goes to your paired iPhone first; iCloud takes over only when it is unavailable.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                deviceDetails
                if case .confirming(let code) = nearby.state {
                    Text(code)
                        .font(.title.monospacedDigit().weight(.bold))
                        .accessibilityIdentifier("scarecrow.pairingCode")
                    Text("Confirm only if this exact 8-digit code is visible on the iPhone.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    HStack {
                        Button("Confirm") { nearby.confirm() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                            .accessibilityIdentifier("scarecrow.pairing.confirm")
                        Button("Doesn’t Match", role: .destructive) { nearby.deny() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    }
                } else if nearby.state == .paired {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Button("Re-pair") { nearby.forget(); nearby.startPairing() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                        Button("Forget iPhone", role: .destructive) { nearby.forget() }
                            .buttonStyle(
                                ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    }
                } else {
                    Button("Pair an iPhone") { nearby.startPairing() }
                        .disabled(nearby.state == .pairing)
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .accessibilityIdentifier("scarecrow.pairing.start")
                }
            }
        }
        .accessibilityIdentifier("scarecrow.settings.deviceAndTransfer")
    }

    private var deviceDetails: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            LabeledContent("This Mac", value: ProcessInfo.processInfo.hostName)
            LabeledContent("Paired iPhone", value: nearby.peerDisplayName ?? "Not paired")
            LabeledContent("Connection", value: nearby.status)
                .accessibilityIdentifier("scarecrow.pairing.status")
            if let pairedAt = nearby.pairedAt {
                LabeledContent(
                    "Paired",
                    value: pairedAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Paired", value: "Not paired")
            }
            if let lastSeenAt = nearby.lastSeenAt {
                LabeledContent(
                    "Last direct contact",
                    value: lastSeenAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Last direct contact", value: "None yet")
            }
        }
        .labeledContentStyle(ScarecrowSettingsRowStyle())
    }

    private var settingsScreen: some View {
        ScrollView {
            LazyVGrid(
                columns: [
                    GridItem(
                        .adaptive(minimum: 380, maximum: 660),
                        spacing: ScarecrowDesign.Spacing.l,
                        alignment: .top)
                ],
                alignment: .leading,
                spacing: ScarecrowDesign.Spacing.l
            ) {
                appearanceSettingsCard
                ForEach(Self.settingsCards) { card in
                    settingsCard(for: card)
                }
            }
            .frame(maxWidth: Self.settingsContentMaxWidth * 3, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(24)
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
        .onAppear {
            nearby.refresh()
            recordings.refresh()
            model.refreshMicrophonePermission()
        }
    }

    private var appearanceSettingsCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Image(systemName: "textformat.size")
                        .foregroundStyle(Color.scarecrowAccent)
                        .accessibilityHidden(true)
                    Text("Appearance")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                }
                Text("Text size applies throughout Scarecrow.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("Text size")
                        .font(ScarecrowDesign.Typography.label)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    ForEach(ScarecrowMacTextSize.allCases) { option in
                        Button(option.title) { textSizeRawValue = option.rawValue }
                            .buttonStyle(
                                ScarecrowMacActionButtonStyle(
                                    emphasis: textSizeRawValue == option.rawValue
                                        ? .prominent
                                        : .standard))
                            .accessibilityAddTraits(
                                textSizeRawValue == option.rawValue
                                    ? [.isSelected] : [])
                    }
                }
                .accessibilityIdentifier("scarecrow.settings.textSize")
            }
        }
        .accessibilityIdentifier("scarecrow.settings.appearance")
    }

    @ViewBuilder
    private func settingsCard(for card: ScarecrowDesign.SettingsCard) -> some View {
        switch card {
        case .deviceAndTransfer:
            deviceAndTransferCard
        case .recordings:
            recordingsSettingsCard
        case .access:
            accessCard
        }
    }

    private var recordingsSettingsCard: some View {
        let summary = ScarecrowMacLibrarySummary(
            rows: recordings.rows,
            recordingsDirectory: recordingsDirectory)
        return ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.recordings)
                if recordings.isRefreshing {
                    ProgressView("Loading local library…")
                        .accessibilityIdentifier("scarecrow.settings.library-loading")
                } else {
                    LabeledContent("Local recordings", value: summary.recordingCount.formatted())
                    LabeledContent("Local audio", value: libraryByteSummary(summary))
                }
                LabeledContent("Folder") {
                    Text(summary.recordingsDirectory.path)
                        .textSelection(.enabled)
                        .multilineTextAlignment(.leading)
                }
                Button("Choose Folder…") { chooseRecordingsDirectory() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(
                        !model.canChangeRecordingsDirectory
                            || nearby.isTransferActive
                            || ScarecrowMacLibraryLocation.hasEnvironmentOverride()
                    )
                    .accessibilityIdentifier("scarecrow.settings.library-choose-folder")
                if ScarecrowMacLibraryLocation.hasEnvironmentOverride() {
                    Text("This launch’s folder is set by SCARECROW_DEFAULT_RECORDINGS_DIR.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                } else if nearby.isTransferActive {
                    Text("Wait for the current phone transfer to finish before changing folders.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                Text("Recordings stay in their current folder until you move or delete them; choosing a new folder does not move existing recordings.")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .labeledContentStyle(ScarecrowSettingsRowStyle())
            .accessibilityIdentifier("scarecrow.settings.library-summary")
        }
        .accessibilityIdentifier("scarecrow.settings.recordings")
    }

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.access)
                Text("Review the local recorder and capture input Scarecrow uses on this Mac.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                ScarecrowMacAccessRow(
                    label: recorderAccess.label,
                    detail: recorderAccess.detail,
                    symbolName: recorderAccess.symbolName,
                    identifier: "scarecrow.recorderStatus")
                ScarecrowMacAccessRow(
                    label: "Microphone: \(model.microphonePermissionState.label)",
                    detail: model.microphonePermissionState.detail,
                    symbolName: model.microphonePermissionState.symbolName,
                    identifier: "scarecrow.settings.microphonePermission")
                if model.isRequestingMicrophonePermission {
                    ProgressView("Requesting microphone access…")
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-progress")
                } else if model.microphonePermissionState == .notRequested {
                    Button("Allow Microphone") { model.requestMicrophonePermission() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-allow")
                } else if model.microphonePermissionState == .denied {
                    Button("Open System Settings") { openSystemSettings() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-settings")
                }
                ScarecrowMacAccessRow(
                    label: "System Audio Recording",
                    detail: Self.systemAudioPermissionGuidance,
                    symbolName: "speaker.wave.2.circle",
                    identifier: "scarecrow.settings.systemAudioPermission")
                Button("Open System Settings") { openSystemSettings() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.settings.systemAudioPermission-settings")
                ScarecrowMacAccessRow(
                    label: captureAccess.label,
                    detail: captureAccess.detail,
                    symbolName: captureAccess.symbolName,
                    identifier: "scarecrow.captureInputStatus")
                if case .degraded = model.connectionState {
                    retryRecorderButton
                } else if model.connectionState == .disconnected {
                    retryRecorderButton
                }
            }
        }
        .accessibilityIdentifier("scarecrow.settings.access")
    }

    private var retryRecorderButton: some View {
        Button("Retry Recorder") { model.retryConnection() }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .accessibilityIdentifier("scarecrow.settings.retryRecorder")
    }

    private var recorderAccess: (label: String, detail: String, symbolName: String) {
        switch model.connectionState {
        case .connected:
            return ("READY", model.status, "checkmark.circle")
        case .connecting, .restarting:
            return ("CONNECTING", model.status, "arrow.triangle.2.circlepath")
        case .disconnected:
            return ("NEEDS ACTION", model.status, "bolt.horizontal.circle")
        case .degraded:
            return ("NEEDS ACTION", model.errorMessage ?? model.status, "exclamationmark.triangle")
        }
    }

    private var captureAccess: (label: String, detail: String, symbolName: String) {
        guard model.connectionState == .connected else {
            return ("UNAVAILABLE", "Recorder runtime becomes available when the local recorder connects.", "bolt.slash")
        }
        switch model.runtimeState {
        case .recording:
            return ("ACTIVE", "Recorder runtime is capturing audio.", "waveform.circle.fill")
        case .paused:
            return ("PAUSED", "Recorder runtime is paused.", "pause.circle")
        case .processing:
            return ("PROCESSING", "Recorder runtime is finishing the current recording.", "arrow.triangle.2.circlepath")
        case .error:
            return ("NEEDS ACTION", model.errorMessage ?? "Recorder runtime needs attention.", "exclamationmark.triangle")
        case .idle, .stopped, .discarded:
            return ("READY", "Recorder runtime is ready to start.", "checkmark.circle")
        }
    }

    private func openSystemSettings() {
        guard let settingsURL = NSWorkspace.shared.urlForApplication(
            withBundleIdentifier: "com.apple.systempreferences") else { return }
        NSWorkspace.shared.open(settingsURL)
    }

    private func settingsCardTitle(_ card: ScarecrowDesign.SettingsCard) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: card.symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text(card.title)
                .font(ScarecrowDesign.Typography.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .accessibilityElement(children: .combine)
    }

    private func chooseRecordingsDirectory() {
        guard model.canChangeRecordingsDirectory,
              !nearby.isTransferActive,
              !ScarecrowMacLibraryLocation.hasEnvironmentOverride() else { return }
        let panel = NSOpenPanel()
        panel.title = "Choose Recording Folder"
        panel.prompt = "Choose Folder"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = true
        panel.directoryURL = recordingsDirectory
        guard panel.runModal() == .OK, let selected = panel.url else { return }
        guard !nearby.isTransferActive else {
            nearby.receiveReceiverStatus(
                "Wait for the current direct transfer to finish before changing folders.")
            return
        }
        do {
            let directory = try ScarecrowMacLibraryLocation.validateAndPersist(selected)
            recordingsDirectory = directory
            shareExporter = ScarecrowMacShareExporter(recordingsDirectory: directory)
            recordings.reconfigure(recordingsDirectory: directory)
            guard nearby.reconfigure(recordingsDirectory: directory) else { return }
            Task { await model.reconfigure(recordingsDirectory: directory) }
        } catch {
            recordings.reportActionError(error.localizedDescription)
        }
    }

    private func libraryByteSummary(_ summary: ScarecrowMacLibrarySummary) -> String {
        let known = ByteCountFormatter.string(fromByteCount: summary.totalLocalBytes, countStyle: .file)
        guard summary.unknownSizeCount > 0 else { return known }
        return "\(known) + \(summary.unknownSizeCount) unknown"
    }

    private var recorderRecovery: some View {
        HStack(spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(Color.scarecrowError)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("Local recorder isn’t available")
                    .font(.headline)
                Text(model.errorMessage ?? "Scarecrow could not connect to the recorder.")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            Spacer()
            Button("Retry") { model.retryConnection() }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
        }
        .padding(12)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 10))
        .accessibilityIdentifier("scarecrow.recorder.recovery")
    }

    private var recorderConnectionStatus: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ProgressView().controlSize(.small)
            Text(model.status)
                .font(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(Color.scarecrowSurface, in: Capsule())
        .accessibilityIdentifier("scarecrow.recorder.reconnecting")
    }

    private func recorderActionError(_ message: String) -> some View {
        Label(message, systemImage: "exclamationmark.triangle.fill")
            .font(.caption)
            .foregroundStyle(Color.scarecrowError)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.scarecrowSurface, in: Capsule())
            .accessibilityIdentifier("scarecrow.recorder.action-error")
    }

    private func annotationStatusNotice(_ notice: String, isError: Bool) -> some View {
        Label(notice, systemImage: isError ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
            .font(.caption)
            .foregroundStyle(isError ? Color.scarecrowError : Color.scarecrowSuccess)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.scarecrowSurface, in: Capsule())
            .accessibilityIdentifier("scarecrow.annotation.notice")
    }

    private func destinationContainer<Content: View>(
        _ destination: ScarecrowDesign.Destination,
        @ViewBuilder content: () -> Content
    ) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
                content()
                Spacer(minLength: 0)
            }
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    private var captureUtilityStrip: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                captureMetricsStrip
                Spacer(minLength: 0)
                captureAnnotationStrip
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureMetricsStrip
                captureAnnotationStrip
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private var captureMetricsStrip: some View {
        HStack(spacing: ScarecrowDesign.Spacing.xl) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                levelGauge(
                    "Mic", symbol: "mic.fill", mutedSymbol: "mic.slash.fill",
                    identifier: "meter-mic", muted: model.micMuted,
                    gain: model.micGain, source: "mic")
                levelGauge(
                    "System", symbol: "speaker.wave.2.fill", mutedSymbol: "speaker.slash.fill",
                    identifier: "meter-system", muted: model.systemMuted,
                    gain: model.systemGain, source: "sys")
            }
            Divider().frame(height: 48)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ScarecrowMacCaptureElapsedView(telemetry: model.telemetry)
                ScarecrowMacCaptureWordCountView(telemetry: model.telemetry)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private struct ScarecrowMacCaptureElapsedView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text(ScarecrowMacContentView.formatElapsed(telemetry.elapsed))
                .font(ScarecrowDesign.Typography.metricInline)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityIdentifier("capture-elapsed")
        }
    }

    private struct ScarecrowMacCaptureWordCountView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text("\(telemetry.wordCount) words")
                .font(.system(.body, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("word-count")
                .frame(minWidth: 80, idealWidth: 120, maxWidth: 160, alignment: .leading)
        }
    }

    private var captureAnnotationStrip: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ForEach(ScarecrowMacAnnotationCategory.allCases) { category in
                Button {
                    openAnnotationPane(category)
                } label: {
                    VStack(spacing: ScarecrowDesign.Spacing.xs) {
                        Image(systemName: category.symbolName)
                            .font(.system(.headline, design: .default, weight: .medium))
                        Text(category.title)
                            .font(.system(.body, design: .default, weight: .semibold))
                    }
                    .frame(
                        minWidth: 64,
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(category.title)
                .accessibilityIdentifier("annotation-\(category.rawValue)")
                .disabled(model.isAnnotationMutationInFlight)
            }
        }
        .fixedSize(horizontal: true, vertical: false)
    }

    private var audioControlStrip: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let message = model.unsupportedCapabilityMessage {
                Text(message)
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.audio-controls.unsupported")
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    inputControl
                }
                .fixedSize(horizontal: true, vertical: false)

                VStack(spacing: ScarecrowDesign.Spacing.s) {
                    inputControl
                }
            }
            .frame(maxWidth: .infinity, alignment: .center)
            .disabled(!model.supportsAudioControls || !model.canStop)
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .controlSize(.small)
        }
        .accessibilityIdentifier("scarecrow.audio-controls")
    }

    private var inputControl: some View {
        Menu(model.activeInputLabel) {
            ForEach(model.inputDevices) { device in
                Button(device.name) { model.switchInput(to: device.id) }
            }
        }
        .disabled(!model.canSwitchInput)
        .accessibilityLabel(model.activeInputLabel)
    }

    /// Leading clearance for the standard close/minimize/zoom buttons. The shell
    /// draws flush to the top of the window, so the header's leading edge would
    /// otherwise sit underneath them. The three buttons end around x=68 on macOS.
    static let trafficLightInset: CGFloat = 78
    /// Align the custom sidebar control with the standard traffic-light centers.
    /// The brand row is taller than the titlebar controls, leaving it 12pt low.
    static let trafficLightControlOffset: CGFloat = -12
    static let sidebarWidth: CGFloat = 208
    /// Icon-only rail, the shape Signal and Messages collapse to. Wide enough
    /// for a centered symbol inside the standard hit target, too narrow for a
    /// label -- dragging below `sidebarLabelThreshold` snaps here.
    static let sidebarRailWidth: CGFloat = 64
    /// Under this width a label cannot render without truncating, so the
    /// sidebar drops to icons rather than clipping words.
    static let sidebarLabelThreshold: CGFloat = 150
    static let sidebarMaxWidth: CGFloat = 220

    public struct CaptureLayout: Equatable, Sendable {
        public enum ControlsComposition: Equatable, Sendable {
            case horizontal
            case stacked
        }

        public let controlsComposition: ControlsComposition
    }

    static let horizontalCaptureControlsMinimumWidth: CGFloat = 840

    public static func captureLayout(
        windowWidth: CGFloat,
        sidebarWidth: CGFloat
    ) -> CaptureLayout {
        let workspaceWidth = max(0, windowWidth - sidebarWidth)
        return CaptureLayout(
            controlsComposition: workspaceWidth < horizontalCaptureControlsMinimumWidth
                ? .stacked
                : .horizontal)
    }

    /// Use the host's width proposal as the sole composition input. Child
    /// fitting widths are intentionally absent: they can be inflated by a
    /// fixed annotation pane while the visible window remains narrow.
    public static func captureContentWidth(windowProposal: CGFloat) -> CGFloat {
        max(0, windowProposal)
    }

    /// The stored width resolved into one the sidebar can actually draw.
    static func resolvedSidebarWidth(stored: CGFloat) -> CGFloat {
        if stored < sidebarLabelThreshold { return sidebarRailWidth }
        return min(max(stored, sidebarRailWidth), sidebarMaxWidth)
    }

    /// Inline annotations do not change the user's sidebar preference.
    static func showsSidebar(expanded: Bool) -> Bool {
        return expanded
    }

    /// Width of the transcript's time column. Sized for "H:MM:SS" in the
    /// monospaced caption face, which is the widest label it ever holds.
    static let transcriptTimeColumnWidth: CGFloat = 62

    /// The system-message column is a metadata gutter, not a speech lane -- it
    /// carries segment banners and event notices, and is empty for most of a
    /// session. An equal share left it blank while the two speech columns
    /// wrapped early. Fixed rather than content-sized so the pinned header above
    /// the scroll view stays aligned with the rows below it.
    static let transcriptEventColumnWidth: CGFloat = 168

    private static let transcriptColumnSpacing = ScarecrowDesign.Spacing.m
    /// Compact row separation preserves the transcript's continuous reading
    /// rhythm without turning adjacent timestamp buckets into card rows.
    private static let transcriptRowSpacing: CGFloat = 3

    private struct ScarecrowTranscriptBottomFrameKey: PreferenceKey {
        nonisolated(unsafe) static var defaultValue: CGRect = .zero
        static func reduce(value: inout CGRect, nextValue: () -> CGRect) {
            value = nextValue()
        }
    }

    private struct ScarecrowTranscriptViewportHeightKey: PreferenceKey {
        nonisolated(unsafe) static var defaultValue: CGFloat = .zero
        static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
            value = nextValue()
        }
    }

    private var transcript: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("LIVE TRANSCRIPT")
                .font(ScarecrowDesign.Typography.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            if !model.transcriptLines.isEmpty || !model.savedAnnotations.isEmpty {
                transcriptColumnHeader
            }
            ZStack(alignment: .bottom) {
                if model.transcriptLines.isEmpty && model.savedAnnotations.isEmpty && annotationPane.selectedCategory == nil {
                    transcriptEmptyState
                }
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                            transcriptRows
                        }
                        .accessibilityIdentifier("live-transcript")
                        Color.clear
                            .frame(height: 1)
                            .id("scarecrow.mac.liveTranscript.bottom")
                            .background(
                                GeometryReader { geometry in
                                    Color.clear.preference(
                                        key: ScarecrowTranscriptBottomFrameKey.self,
                                        value: geometry.frame(in: .named("scarecrowLiveTranscriptViewport")))
                                })
                    }
                    .background(
                        GeometryReader { geometry in
                            Color.clear.preference(
                                key: ScarecrowTranscriptViewportHeightKey.self,
                                value: geometry.size.height)
                        })
                    .coordinateSpace(name: "scarecrowLiveTranscriptViewport")
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .onPreferenceChange(ScarecrowTranscriptBottomFrameKey.self) { frame in
                        liveTranscriptBottomSentinelFrame = frame
                    }
                    .onPreferenceChange(ScarecrowTranscriptViewportHeightKey.self) { height in
                        liveTranscriptViewportHeight = height
                    }
                    .onChange(of: liveTranscriptBottomSentinelFrame) { _, frame in
                        // The sentinel is a 1pt marker just past the last row. Its
                        // top edge lands inside the viewport only when the owner
                        // is at (or very near) the live edge.
                        guard Self.shouldApplyTranscriptFollowSentinel(
                            viewportHeight: liveTranscriptViewportHeight,
                            programmaticScrollUntil: liveTranscriptProgrammaticScrollUntil,
                            now: Date()) else { return }
                        model.setIsFollowingTranscript(frame.minY < liveTranscriptViewportHeight + 24)
                    }
                    .onChange(of: model.transcriptAppendRevision) { _, newRevision in
                        model.recordTranscriptAppendRevisionObserved(
                            appendRevision: newRevision,
                            lineCount: model.transcriptLines.count)
                        if model.isFollowingTranscript {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .onChange(of: model.savedAnnotations.count) { _, _ in
                        if model.isFollowingTranscript {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .onChange(of: model.isFollowingTranscript) { _, following in
                        if following {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .safeAreaInset(edge: .bottom, spacing: ScarecrowDesign.Spacing.m) {
                        VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.s) {
                            if !model.isFollowingTranscript && (!model.transcriptLines.isEmpty || !model.savedAnnotations.isEmpty) {
                                Button {
                                    model.jumpToLatestTranscript()
                                } label: {
                                    HStack(spacing: ScarecrowDesign.Spacing.xs) {
                                        Image(systemName: "arrow.down")
                                        Text("Jump to latest")
                                    }
                                    .font(ScarecrowDesign.Typography.label)
                                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                                    .padding(.vertical, ScarecrowDesign.Spacing.s)
                                    .background(
                                        RoundedRectangle(
                                            cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                                            style: .continuous
                                        )
                                        .fill(Color.scarecrowSurface)
                                        .overlay(
                                            RoundedRectangle(
                                                cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                                                style: .continuous
                                            )
                                            .strokeBorder(Color.scarecrowBorder)
                                        )
                                    )
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("scarecrow.mac.liveTranscript.jumpToLatest")
                            }
                            if let category = annotationPane.selectedCategory {
                                inlineAnnotationEditor(category)
                                    .id("scarecrow.mac.inlineAnnotationEditor")
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .trailing)
                    }
                }
            }
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func scrollTranscriptToLatest(_ proxy: ScrollViewProxy) {
        liveTranscriptProgrammaticScrollUntil = Date().addingTimeInterval(0.5)
        proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)
    }

    /// The resting state of the transcript card. It occupies the full height of
    /// the scroll view so the card reads as deliberately empty rather than as a
    /// view that failed to draw its contents.
    private var transcriptEmptyState: some View {
        VStack(spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: "waveform")
                .font(.system(size: 28, weight: .light))
                .foregroundStyle(Color.scarecrowTextMuted)
            VStack(spacing: ScarecrowDesign.Spacing.xs) {
                Text("No transcript yet")
                    .font(ScarecrowDesign.Typography.section)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text("Press Start to capture this Mac.")
                    .font(ScarecrowDesign.Typography.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.vertical, ScarecrowDesign.Spacing.xxl)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("No transcript yet. Press Start to capture this Mac.")
        .accessibilityIdentifier("scarecrow.mac.liveTranscript.emptyState")
    }

    /// Names the four columns. The textual "[MIC] " prefix is gone from the rows,
    /// so the header is what identifies which column is which.
    private var transcriptColumnHeader: some View {
        HStack(alignment: .bottom, spacing: Self.transcriptColumnSpacing) {
            Text("TIME").frame(width: Self.transcriptTimeColumnWidth, alignment: .leading)
            Text("MIC").frame(maxWidth: .infinity, alignment: .leading)
            Text("SYSTEM")
                .frame(width: Self.transcriptEventColumnWidth, alignment: .leading)
            Text("SYS AUDIO").frame(maxWidth: .infinity, alignment: .leading)
        }
        .font(ScarecrowDesign.Typography.eyebrow)
        .foregroundStyle(Color.scarecrowTextMuted)
        .accessibilityHidden(true)
    }

    /// Stacked elapsed recording time over wall-clock time, as the TUI shows it.
    private func transcriptTimeCell(_ row: ScarecrowTranscriptBucket) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(ScarecrowTranscriptBucket.elapsedLabel(row.startElapsed))
                .foregroundStyle(Color.scarecrowTextSecondary)
            if let start = model.sessionStart {
                Text(
                    ScarecrowTranscriptBucket.clockLabel(
                        start.addingTimeInterval(row.startElapsed))
                )
                .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .font(ScarecrowDesign.Typography.eyebrow)
        .monospacedDigit()
        .frame(width: Self.transcriptTimeColumnWidth, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private var timelineItems: [ScarecrowMacTimelineItem] {
        ScarecrowMacTimelineItem.merge(
            buckets: model.transcriptRows,
            annotations: model.savedAnnotations
        )
    }

    /// Time-bucketed rows keep late-arriving mic and system batches beside the
    /// recording position they belong to. Saved annotations are interleaved as
    /// slim rows spanning the transcript columns.
    private var transcriptRows: some View {
        Grid(
            alignment: .topLeading,
            horizontalSpacing: Self.transcriptColumnSpacing,
            verticalSpacing: Self.transcriptRowSpacing
        ) {
            ForEach(timelineItems) { item in
                timelineGridRow(for: item)
            }
        }
        .font(ScarecrowDesign.Typography.body)
        .foregroundStyle(Color.scarecrowTextPrimary)
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    @ViewBuilder
    private func timelineGridRow(for item: ScarecrowMacTimelineItem) -> some View {
        switch item.content {
        case .bucket(let row):
            GridRow {
                transcriptTimeCell(row)
                transcriptLaneCell(row.microphone, lane: .microphone)
                transcriptLaneCell(row.events, lane: .event)
                transcriptLaneCell(row.system, lane: .system)
            }
        case .annotation(let annotation):
            GridRow {
                annotationTimeCell(annotation)
                annotationRowCell(annotation)
                    .gridCellColumns(3)
            }
        }
    }

    private func annotationTimeCell(_ annotation: ScarecrowMacSavedAnnotation) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(ScarecrowTranscriptBucket.elapsedLabel(annotation.elapsed))
                .foregroundStyle(Color.scarecrowTextSecondary)
            if let start = model.sessionStart {
                Text(
                    ScarecrowTranscriptBucket.clockLabel(
                        start.addingTimeInterval(annotation.elapsed))
                )
                .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .font(ScarecrowDesign.Typography.eyebrow)
        .monospacedDigit()
        .frame(width: Self.transcriptTimeColumnWidth, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private func annotationRowCell(_ annotation: ScarecrowMacSavedAnnotation) -> some View {
        let isSelected = selectedAnnotationID == annotation.id
        return Button {
            selectAnnotation(annotation)
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                Text(annotation.categoryTag)
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .foregroundStyle(Color.scarecrowAccent)
                Text(annotation.displayBody)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(
                        annotation.isFlaggedMoment
                            ? Color.scarecrowTextSecondary
                            : Color.scarecrowTextPrimary
                    )
                Spacer(minLength: 0)
            }
            .padding(.horizontal, ScarecrowDesign.Spacing.s)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .background(
                Color.scarecrowAccent.opacity(isSelected ? 0.14 : 0.06)
            )
            .overlay(alignment: .top) {
                Color.scarecrowAccent.opacity(0.27).frame(height: 1)
            }
            .overlay(alignment: .bottom) {
                Color.scarecrowAccent.opacity(0.27).frame(height: 1)
            }
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("scarecrow.annotation-pane.item.\(annotation.id.uuidString)")
        .accessibilityLabel(annotation.displayLine)
    }

    /// One column of one timestamp row. Cells stay unpadded and unboxed so
    /// decoder chunk boundaries do not become card-like visual blocks.
    private func transcriptLaneCell(
        _ texts: [String], lane: ScarecrowTranscriptLane
    ) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(texts.indices, id: \.self) { index in
                Text(texts[index])
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .font(transcriptLaneFont(for: lane))
                    .foregroundStyle(transcriptLaneForeground(for: lane))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityLabel(
                        ScarecrowTranscriptLine(lane: lane, text: texts[index]).displayText)
            }
        }
        .frame(
            maxWidth: lane == .event ? Self.transcriptEventColumnWidth : .infinity,
            alignment: .topLeading)
    }

    private func transcriptLaneForeground(for lane: ScarecrowTranscriptLane) -> Color {
        switch lane {
        case .microphone, .system: Color.scarecrowTextPrimary
        case .event: Color.scarecrowTextSecondary
        }
    }

    private func transcriptLaneFont(for lane: ScarecrowTranscriptLane) -> Font {
        switch lane {
        case .microphone, .system: ScarecrowDesign.Typography.body
        case .event: ScarecrowDesign.Typography.eyebrow
        }
    }

    /// Renders a single line of markdown inline, falling back to the raw text.
    /// Used where a block renderer would impose paragraph spacing on one line.
    @ViewBuilder
    private func inlineMarkdown(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    private func summaryReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(alignment: .firstTextBaseline) {
                    Text("SUMMARY REVIEW")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .foregroundStyle(Color.scarecrowAccent)
                    Spacer()
                    // The summary is markdown, so it is rendered by default and
                    // edited on request: a bare TextEditor showed the owner raw
                    // syntax on the one screen where the prose matters most.
                    Button(isEditingSummary ? "Done" : "Edit") {
                        isEditingSummary.toggle()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.summary-edit-toggle")
                    .disabled(model.isAwaitingSummaryRevision)
                }
                inlineMarkdown(request.prompt)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                if isEditingSummary {
                    TextEditor(text: $model.decisionText)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .scrollContentBackground(.hidden)
                        .padding(10)
                        .background(Color.scarecrowBackground)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                        .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                            Color.scarecrowBorder, lineWidth: 1))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .accessibilityIdentifier("scarecrow.summary-editor")
                        .disabled(model.isAwaitingSummaryRevision)
                } else {
                    ScrollView {
                        // Renders the live editable body, so an edit made in the
                        // editor round-trips straight into the preview.
                        ScarecrowSummaryMarkdownView(markdown: model.decisionText)
                            .padding(10)
                    }
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .accessibilityIdentifier("scarecrow.summary-preview")
                }
                Text("Revision instructions")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                TextEditor(text: $model.summaryRevisionInstructions)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .scrollContentBackground(.hidden)
                    .padding(8)
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(minHeight: 64, maxHeight: 96)
                    .accessibilityIdentifier("scarecrow.summary-revision.instructions")
                    .disabled(model.isAwaitingSummaryRevision)
                if model.isAwaitingSummaryRevision {
                    ProgressView("Generating revised summary…")
                        .accessibilityIdentifier("scarecrow.summary-revision.progress")
                }
                HStack {
                    Button("Send for Revision") { model.sendSummaryForRevision() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                    Spacer()
                    Button("Accept") { model.acceptSummary() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                }
                .disabled(model.isAwaitingSummaryRevision)
            }
        }
        .accessibilityIdentifier("scarecrow.summary-review")
        // Every summary review opens rendered, never in whatever mode the
        // previous review was left in.
        .onAppear { isEditingSummary = false }
    }

    private func decisionCard(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                Text("\(request.kind.uppercased()) DECISION").font(ScarecrowDesign.Typography.eyebrow).foregroundStyle(Color.scarecrowAccent)
                inlineMarkdown(request.prompt).foregroundStyle(Color.scarecrowTextPrimary)
                if request.kind.caseInsensitiveCompare("task") == .orderedSame {
                    if let tasks = request.tasks, !tasks.isEmpty {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            ForEach(Array(tasks.enumerated()), id: \.offset) { _, task in
                                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                                    Text("•").foregroundStyle(Color.scarecrowTextSecondary)
                                    inlineMarkdown(task)
                                }
                            }
                        }
                    } else {
                        Text("No task candidates were provided.")
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    Text("Replacement tasks, one per line")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    TextEditor(text: $model.decisionText)
                        .frame(minHeight: 72, maxHeight: 120)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.scarecrowTextSecondary.opacity(0.3)))
                    HStack {
                        Button("Accept") { model.acceptTasks() }
                        Button("Replace Tasks") { model.replaceTasks() }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else if request.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                    if let suggestion = request.suggestion {
                        HStack {
                            Text(suggestion.displayLabel)
                                .font(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .accessibilityIdentifier("scarecrow.speaker.suggestion")
                            Spacer()
                            Button("Accept Suggestion") {
                                model.acceptSpeakerSuggestion()
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier("scarecrow.speaker.accept-suggestion")
                        }
                    }
                    TextField("Speaker name", text: $model.decisionText)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("scarecrow.speaker.name")
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Skip") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else {
                    TextField("Decision", text: $model.decisionText).textFieldStyle(.roundedBorder)
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Reject") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                }
            }
        }
    }

    /// The icon is the mute target; the meter body is the gain menu. Keeping both
    /// actions on the existing meter row leaves the capture strip compact while
    /// making the active gain visible at a glance.
    private func levelGauge(
        _ label: String,
        symbol: String,
        mutedSymbol: String,
        identifier: String,
        muted: Bool,
        gain: String,
        source: String
    ) -> some View {
        ScarecrowMacLevelGauge(
            label: label,
            symbol: symbol,
            mutedSymbol: mutedSymbol,
            identifier: identifier,
            muted: muted,
            gain: gain,
            source: source,
            telemetry: model.telemetry,
            model: model
        )
    }

    private struct ScarecrowMacLevelGauge: View {
        let label: String
        let symbol: String
        let mutedSymbol: String
        let identifier: String
        let muted: Bool
        let gain: String
        let source: String
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry
        @ObservedObject var model: ScarecrowLocalRecorderViewModel

        var body: some View {
            let value = source == "mic" ? telemetry.micLevel : telemetry.systemLevel
            return HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button {
                    model.setMuted(source: source, muted: !muted)
                } label: {
                    Image(systemName: muted ? mutedSymbol : symbol)
                        .font(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .frame(
                            minWidth: ScarecrowDesign.Metrics.minimumHitTarget,
                            minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityLabel(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityIdentifier("\(identifier)-toggle")

                ZStack(alignment: .leading) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        HStack(spacing: ScarecrowDesign.Spacing.xs) {
                            Text("\(label) · \(gain.capitalized)")
                            Image(systemName: "chevron.down")
                                .font(.caption2)
                        }
                        .font(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        ScarecrowMacLevelMeter(level: muted ? 0 : value, isMuted: muted)
                            .frame(width: 184, alignment: .leading)
                    }
                    .frame(width: 184, alignment: .leading)
                    .frame(
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget,
                        alignment: .leading)
                    .allowsHitTesting(false)

                    // A native borderless Menu only renders part of a composite
                    // label on macOS. Keep the visible ladder in SwiftUI and let
                    // the transparent menu target cover the whole gain row.
                    Menu {
                        ForEach(["low", "normal", "high"], id: \.self) { preset in
                            Button(preset.capitalized) { model.setGain(source: source, preset: preset) }
                        }
                    } label: {
                        Color.clear
                            .frame(width: 184, height: ScarecrowDesign.Metrics.minimumHitTarget)
                            .contentShape(Rectangle())
                    }
                    .menuStyle(.borderlessButton)
                    .accessibilityLabel("\(label) gain")
                    .accessibilityValue("\(gain.capitalized), \(muted ? "muted" : "active")")
                    .accessibilityIdentifier(identifier)
                }
            }
            .opacity(muted ? 0.55 : 1)
            .frame(minWidth: 184, maxWidth: 280, alignment: .leading)
            .disabled(!model.supportsAudioControls || !model.canStop)
        }
    }

    /// A segmented ladder rather than a continuous bar. A single filled capsule
    /// vanished at idle -- an empty track reads as a divider -- while discrete
    /// segments stay legible unlit, make the clip zone a fixed position rather
    /// than a color change, and need no animation loop to look alive.
    private struct ScarecrowMacLevelMeter: View {
        let level: Double
        var isMuted = false

        private static let segmentCount = 12
        private static let segmentSpacing: CGFloat = 2
        private static let segmentHeight: CGFloat = 8
        /// Segment fractions above these switch the ladder into caution and clip.
        private static let cautionFraction = 0.7
        private static let clipFraction = 0.85

        var body: some View {
            let lit = ScarecrowMacLevelMeterBehavior.litSegments(level, muted: isMuted)
            let peakIndex = ScarecrowMacLevelMeterBehavior.peakIndex(level, muted: isMuted) ?? -1
            return HStack(spacing: Self.segmentSpacing) {
                ForEach(0..<Self.segmentCount, id: \.self) { index in
                    RoundedRectangle(cornerRadius: 1.5, style: .continuous)
                        .fill(Self.segmentColor(
                            index: index, lit: lit, peakIndex: peakIndex, muted: isMuted))
                        // The meter is a fixed-width Menu label. Without a
                        // flexible width proposal, each shape collapses to its
                        // intrinsic width and the ladder disappears.
                        .frame(maxWidth: .infinity)
                }
            }
            .frame(height: Self.segmentHeight)
        }

        private static func segmentColor(
            index: Int, lit: Int, peakIndex: Int, muted: Bool
        ) -> Color {
            if muted { return Color.scarecrowTextMuted.opacity(0.16) }
            let fraction = Double(index + 1) / Double(segmentCount)
            let full: Color
            if fraction > clipFraction {
                full = Color.scarecrowError
            } else if fraction > cautionFraction {
                full = Color.scarecrowAccent
            } else {
                full = Color.scarecrowSuccess
            }
            if index < lit { return full }
            if index == peakIndex { return full.opacity(0.7) }
            return Color.scarecrowTextMuted.opacity(0.22)
        }
    }

    private func inlineAnnotationEditor(_ category: ScarecrowMacAnnotationCategory) -> some View {
        annotationDetail(category)
            .background(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .fill(Color.scarecrowSurface)
            )
            .overlay(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .strokeBorder(Color.scarecrowBorder, lineWidth: 1)
            )
            .accessibilityIdentifier("scarecrow.annotation-pane")
    }

    private func annotationDetail(_ category: ScarecrowMacAnnotationCategory) -> some View {
        let selected = model.savedAnnotations.first { $0.id == selectedAnnotationID }
        let isNew = selected == nil
        let isEmpty = annotationDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack(alignment: .firstTextBaseline) {
                Picker("Category", selection: categoryBinding) {
                    ForEach(ScarecrowMacAnnotationCategory.allCases) { option in
                        Text(option.title).tag(option)
                    }
                }
                .pickerStyle(.menu)
                .disabled(model.isAnnotationMutationInFlight)
                .accessibilityIdentifier("scarecrow.annotation-pane.category")

                if let selected {
                    Text("\(selected.categoryTitle) • \(formatElapsed(selected.elapsed))")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.metadata")
                } else {
                    Text("New \(category.title.lowercased()) item")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.metadata")
                }

                Spacer()

                if selected != nil {
                    Button {
                        beginNewAnnotation(category)
                    } label: {
                        Text("New")
                    }
                    .buttonStyle(.plain)
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("New annotation")
                    .accessibilityIdentifier("scarecrow.annotation-pane.add")
                }

                Button("Close") { annotationPane.close() }
                    .buttonStyle(.plain)
                    .disabled(model.isAnnotationMutationInFlight)
                    .accessibilityIdentifier("scarecrow.annotation-pane.close")
            }
            Text(category.purpose)
                .font(ScarecrowDesign.Typography.body)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("scarecrow.annotation-pane.guidance")
            if let hint = category.formatHint {
                Text(hint)
                    .font(.callout.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.annotation-pane.formatHint")
            }
            if model.canAnnotate && category.flagsMomentWhenEmpty && isNew {
                Text("Save an empty draft to flag this moment without text.")
                    .font(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            if category == .speakers, let notice = model.speakerRecallNotice {
                HStack {
                    Text(notice).font(.callout)
                    Spacer()
                    if notice.hasPrefix("Recalled from"), !model.speakerHints.isEmpty {
                        Button("Use recalled names") { annotationDraft = model.speakerHints }
                            .buttonStyle(.plain)
                            .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                            .accessibilityIdentifier("scarecrow.speaker-recall.use")
                    }
                    Button("Dismiss") { model.speakerRecallNotice = nil }
                        .buttonStyle(.plain)
                        .disabled(model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.speaker-recall.dismiss")
                }
                .padding(8)
                .background(Color.scarecrowBackground, in: RoundedRectangle(cornerRadius: 6))
                .accessibilityIdentifier("scarecrow.speaker-recall.notice")
            }
            if category == .name {
                TextField(category.prompt, text: $annotationDraft)
                    .font(ScarecrowDesign.Typography.body)
                    .textFieldStyle(.roundedBorder)
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityIdentifier("scarecrow.annotation-pane.editor")
            } else {
                TextEditor(text: $annotationDraft)
                    .font(ScarecrowDesign.Typography.body)
                    .frame(minHeight: 70, maxHeight: 140)
                    .overlay(alignment: .topLeading) {
                        if isEmpty {
                            Text(category.prompt)
                                .font(ScarecrowDesign.Typography.body)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .padding(.horizontal, 5)
                                .padding(.top, 0)
                                .allowsHitTesting(false)
                        }
                    }
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("\(category.title) editor")
                    .accessibilityIdentifier("scarecrow.annotation-pane.editor")
            }
            if let notice = model.annotationNotice, model.annotationNoticeIsError {
                annotationStatusNotice(notice, isError: true)
                    .accessibilityIdentifier("scarecrow.annotation-pane.error")
            }
            if let label = model.annotationMutationLabel {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    ProgressView().controlSize(.small)
                    Text(label)
                        .font(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                .accessibilityIdentifier("scarecrow.annotation-pane.progress")
            }
            HStack {
                if category == .speakers && model.supportsSpeakerRecall {
                    Button("Recall") { model.recallSpeakers() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.speaker-recall.button")
                }
                Spacer()
                if selected != nil {
                    Button("Delete", role: .destructive) { confirmsAnnotationDelete = true }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                        .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.annotation-pane.delete")
                }
                Button(isNew && category.flagsMomentWhenEmpty && isEmpty ? "Flag This Moment" : "Save") {
                    saveAnnotation(category, selected: selected)
                }
                .disabled(
                    !model.canAnnotate
                        || model.isAnnotationMutationInFlight
                        || (!isNew && isEmpty))
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .accessibilityIdentifier("scarecrow.annotation-pane.save")
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .accessibilityIdentifier("scarecrow.annotation-pane.detail")
    }

    private var categoryBinding: Binding<ScarecrowMacAnnotationCategory> {
        Binding(
            get: { annotationPane.selectedCategory ?? .notes },
            set: { openAnnotationPane($0) })
    }

    private func openAnnotationPane(_ category: ScarecrowMacAnnotationCategory) {
        guard model.canAnnotate else {
            annotationPane.close()
            showsInactiveAnnotationAlert = true
            return
        }
        let reopeningDraft = annotationPane.selectedCategory == nil && draftCategory == category
        annotationPane.open(category)
        guard !reopeningDraft else { return }
        beginNewAnnotation(category)
    }

    private func beginNewAnnotation(_ category: ScarecrowMacAnnotationCategory? = nil) {
        let selection = category ?? annotationPane.selectedCategory ?? .notes
        annotationPane.open(selection)
        selectedAnnotationID = nil
        draftCategory = selection
        annotationDraft = ""
    }

    private func selectAnnotation(_ annotation: ScarecrowMacSavedAnnotation) {
        guard let category = ScarecrowMacAnnotationCategory(command: annotation.command) else { return }
        annotationPane.open(category)
        selectedAnnotationID = annotation.id
        draftCategory = category
        annotationDraft = annotation.text
    }

    private func saveAnnotation(
        _ category: ScarecrowMacAnnotationCategory,
        selected: ScarecrowMacSavedAnnotation?
    ) {
        if let selected {
            model.updateAnnotation(selected, text: annotationDraft) { updated in
                selectAnnotation(updated)
            }
        } else {
            model.createAnnotation(category, text: annotationDraft) { annotation in
                selectAnnotation(annotation)
            }
        }
    }

    private func deleteSelectedAnnotation() {
        guard let annotation = model.savedAnnotations.first(where: { $0.id == selectedAnnotationID }) else { return }
        model.deleteAnnotation(annotation) {
            beginNewAnnotation(annotationPane.selectedCategory)
        }
    }

    private func resetAnnotationPaneForSessionBoundary() {
        annotationPane.close()
        selectedAnnotationID = nil
        annotationDraft = ""
        draftCategory = nil
        confirmsAnnotationDelete = false
        showsInactiveAnnotationAlert = false
    }

    private func formatElapsed(_ value: Double) -> String {
        Self.formatElapsed(value)
    }

    fileprivate static func formatElapsed(_ value: Double) -> String {
        String(format: "%02d:%02d", Int(value) / 60, Int(value) % 60)
    }

    private var textSize: ScarecrowMacTextSize {
        ScarecrowMacTextSize(rawValue: textSizeRawValue) ?? .defaultChoice
    }
}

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
    }
}

@main
struct ScarecrowMacApp: App {
    @StateObject private var recorder: ScarecrowLocalRecorderViewModel
    @NSApplicationDelegateAdaptor(ScarecrowMacApplicationDelegate.self)
    private var applicationDelegate

    init() {
        ScarecrowLog.bootstrapForApp("mac")
        let recordingsDirectory = ScarecrowMacLibraryLocation.resolve()
        let recorder = ScarecrowLocalRecorderViewModel(
            bridge: ScarecrowBridgeClient(
                socketPath: ScarecrowBridgeConfiguration.socketPath(),
                environment: ScarecrowBridgeConfiguration.environment(
                    byInjectingRecordingsDirectory: recordingsDirectory,
                    into: ProcessInfo.processInfo.environment)))
        _recorder = StateObject(wrappedValue: recorder)
    }

    var body: some Scene {
        Window("Scarecrow", id: "main") {
            if NSClassFromString("XCTestCase") != nil {
                Text("Scarecrow Mac test host")
                    .accessibilityIdentifier("mac-test-host")
            } else {
                ScarecrowMacContentView(model: recorder)
                    // The adaptor's delegate is only reliable once the scene
                    // is live; configure is idempotent across window reopens.
                    .onAppear { applicationDelegate.configure(recorder: recorder) }
            }
        }
        .windowStyle(.hiddenTitleBar)
    }
}
