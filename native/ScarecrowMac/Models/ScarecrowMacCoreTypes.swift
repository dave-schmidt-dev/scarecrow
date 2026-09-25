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

struct ManifestRecordValues {
    let record: CKRecord
    let asset: CKAsset
    let digest: String
    let totalBytes: Int64
}

struct ChunkRecordValues {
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
