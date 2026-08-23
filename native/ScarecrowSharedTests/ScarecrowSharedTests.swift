import CloudKit
import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowShared

final class ScarecrowSharedTests: XCTestCase {
    final class FakeDatabase: ScarecrowCloudDatabase {
        var saved: [CKRecord] = []

        func save(_ record: CKRecord) async throws -> CKRecord {
            saved.append(record)
            return record
        }

        func record(for recordID: CKRecord.ID) async throws -> CKRecord {
            guard let record = saved.first(where: { $0.recordID == recordID }) else {
                throw ScarecrowCloudError.recordNotFound(recordID.recordName)
            }
            return record
        }
    }

    func testDeterministicNamesAndCanonicalManifest() throws {
        let made = try SessionManifestDocument.make(
            sessionID: "session-a",
            chunkSHA256: String(repeating: "a", count: 64),
            chunkBytes: 3,
            createdAt: Date(timeIntervalSince1970: 0))

        XCTAssertEqual(ScarecrowRecordNames.manifest(sessionID: "session-a"), "manifest-session-a")
        XCTAssertEqual(made.manifestDigest.count, 64)
        XCTAssertEqual(
            made.document.chunkRecordName,
            "chunk-session-a-\(made.manifestDigest.prefix(16))-0")
        XCTAssertEqual(try made.document.validatedManifestDigest(), made.manifestDigest)

        let data = try made.document.canonicalData()
        XCTAssertEqual(try SessionManifestDocument.decodeCanonical(data), made.document)
        let json = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertTrue(json.contains("\"sample_rate\":16000"))
        XCTAssertTrue(json.contains("\"channel_count\":1"))
        XCTAssertTrue(json.contains("\"pcm_encoding\":\"wav-lpcm-16000-mono-int16-le\""))
    }

    func testExactCloudKitRecordFieldContract() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let manifestURL = directory.appendingPathComponent("manifest.json")
        let audioURL = directory.appendingPathComponent("audio.wav")
        try Data("manifest".utf8).write(to: manifestURL)
        try Data([1, 2, 3]).write(to: audioURL)
        let digest = String(repeating: "b", count: 64)

        let manifest = try SessionManifestRecord(
            sessionID: "s1",
            manifestDigest: digest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: 3).record()
        XCTAssertEqual(manifest.recordType, "SessionManifest")
        XCTAssertEqual(manifest.recordID.recordName, "manifest-s1")
        XCTAssertEqual(Set(manifest.allKeys()), Set([
            "session_id", "manifest_digest", "manifest", "chunk_count", "total_bytes", "v"
        ]))
        XCTAssertTrue(manifest["manifest"] is CKAsset)
        XCTAssertEqual(manifest["chunk_count"] as? Int64, 1)

        let chunk = try SessionChunkRecord(
            sessionID: "s1",
            sha256: String(repeating: "c", count: 64),
            manifestDigest: digest,
            bytes: CKAsset(fileURL: audioURL)).record()
        XCTAssertEqual(chunk.recordType, "SessionChunk")
        XCTAssertEqual(chunk.recordID.recordName, "chunk-s1-\(digest.prefix(16))-0")
        XCTAssertEqual(Set(chunk.allKeys()), Set([
            "session_id", "n", "sha256", "manifest_digest", "bytes"
        ]))
        XCTAssertTrue(chunk["bytes"] is CKAsset)
        XCTAssertEqual(chunk["n"] as? Int64, 0)
    }

    func testUploaderSavesChunkThenManifestAndReportsProgress() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let audio = Data([82, 73, 70, 70, 1, 2, 3, 4])
        let audioURL = directory.appendingPathComponent("closed.wav")
        let manifestURL = directory.appendingPathComponent("manifest.json")
        try audio.write(to: audioURL)
        let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let database = FakeDatabase()
        var phases: [ScarecrowProgress.Phase] = []

        let result = try await ScarecrowSessionUploader(database: database).upload(
            sessionID: "session-b",
            createdAt: Date(timeIntervalSince1970: 0),
            audioURL: audioURL,
            manifestURL: manifestURL,
            byteCount: Int64(audio.count),
            audioSHA256: digest,
            onProgress: { phases.append($0.phase) })

        XCTAssertEqual(database.saved.map(\.recordType), ["SessionChunk", "SessionManifest"])
        XCTAssertEqual(result.manifestRecordName, "manifest-session-b")
        XCTAssertEqual(result.chunkRecordName, "chunk-session-b-\(result.manifestDigest.prefix(16))-0")
        XCTAssertEqual(phases, [.validating, .stagingManifest, .savingChunk, .savingManifest, .complete])
        _ = try SessionManifestDocument.decodeCanonical(Data(contentsOf: manifestURL))
    }

    func testUploaderRejectsIntegrityMismatchBeforeSaving() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let audioURL = directory.appendingPathComponent("closed.wav")
        try Data([1, 2, 3]).write(to: audioURL)
        let database = FakeDatabase()

        do {
            _ = try await ScarecrowSessionUploader(database: database).upload(
                sessionID: "session-c",
                createdAt: Date(),
                audioURL: audioURL,
                manifestURL: directory.appendingPathComponent("manifest.json"),
                byteCount: 4,
                audioSHA256: String(repeating: "0", count: 64),
                onProgress: { _ in })
            XCTFail("Expected integrity mismatch")
        } catch let error as ScarecrowCloudError {
            guard case .integrityMismatch = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }
        XCTAssertTrue(database.saved.isEmpty)
    }
}
