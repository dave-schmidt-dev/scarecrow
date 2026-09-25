import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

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

struct TimeoutError: Error {}

func withTimeout<T: Sendable>(seconds: TimeInterval, operation: String, body: @escaping @Sendable () async throws -> T) async throws -> T {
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
