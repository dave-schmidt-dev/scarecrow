import CryptoKit
import Foundation
import XCTest

@_spi(Testing) import ScarecrowMac
import ScarecrowShared

/// Imported phone recordings are private: every directory the importer creates
/// is 0700 and every file it writes is 0600, whatever the process umask.
final class ScarecrowImportPermissionTests: XCTestCase {
    func testNearbyStagingDirectoriesAreOwnerOnly() async throws {
        let recordings = try temporaryRoot().appendingPathComponent("recordings", isDirectory: true)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: recordings)

        let stage = try await committer.createNearbyStagingDirectory()

        for url in [recordings, stage.deletingLastPathComponent(), stage] {
            XCTAssertEqual(try mode(of: url), 0o700, url.lastPathComponent)
        }
    }

    func testACommittedRecordingIsOwnerOnlyThroughout() async throws {
        let recordings = try temporaryRoot().appendingPathComponent("recordings", isDirectory: true)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: recordings)
        let audio = Data("RIFF-permission-audio".utf8)
        let events = try ScarecrowEventsAsset(events: [
            ScarecrowSessionEvent(kind: .note, timestamp: Date(timeIntervalSince1970: 0), text: "private"),
        ]).canonicalJSONLData()
        let made = try SessionManifestDocument.make(
            sessionID: UUID().uuidString.lowercased(),
            chunkSHA256: digest(audio),
            chunkBytes: Int64(audio.count),
            eventsSHA256: digest(events),
            eventsBytes: Int64(events.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_400))

        let committed = try await committer.commit(
            .init(document: made.document, manifestDigest: made.manifestDigest, audioData: audio, eventsData: events),
            onProgress: { _ in })

        XCTAssertEqual(committed.disposition, .imported)
        let receipt = try XCTUnwrap(committed.receiptURL)
        let session = receipt.deletingLastPathComponent()
        XCTAssertEqual(try mode(of: recordings), 0o700)
        XCTAssertEqual(try mode(of: session), 0o700)
        let names = try FileManager.default.contentsOfDirectory(atPath: session.path)
        XCTAssertFalse(names.isEmpty)
        for name in names {
            XCTAssertEqual(try mode(of: session.appendingPathComponent(name)), 0o600, name)
        }
        XCTAssertEqual(try mode(of: recordings.appendingPathComponent(".native-import-index.json")), 0o600)
    }

    private func temporaryRoot() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-import-mode-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: url) }
        return url
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func mode(of url: URL) throws -> Int {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        return try XCTUnwrap(attributes[.posixPermissions] as? Int) & 0o777
    }
}
