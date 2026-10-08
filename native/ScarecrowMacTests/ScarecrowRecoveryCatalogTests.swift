import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowRecoveryCatalogTests: XCTestCase {
    func testOwnerlessNoPhaseAndAwaitingDecisionExposeDigestBoundLegacyReprocess() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let markerBytes = [
            "2026-10-08_12-00-00": Data("{\"note\":\"recording-stage\"}\n".utf8),
            "2026-10-08_12-01-00": Data("{\"phase\":\"awaiting-decision\"}\n".utf8),
        ]
        for (name, marker) in markerBytes {
            let session = root.appendingPathComponent(name)
            try makeCompleteLegacySession(session, marker: marker)
        }

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(rows.count, 2)
        for row in rows {
            let marker = try XCTUnwrap(markerBytes[row.canonicalDirectoryName])
            XCTAssertEqual(
                row.recoveryDisposition,
                .legacyReprocess(markerDigest: Self.sha256(marker)))
            XCTAssertEqual(row.enabledActions, [.recover])
        }
        XCTAssertEqual(
            rows.first { $0.processingPhase == nil }?.processingState,
            .interruptedRecording)
        XCTAssertEqual(
            rows.first { $0.processingPhase == "awaiting-decision" }?.processingState,
            .awaitingDecision)
    }

    func testNativeLiveMalformedIncompleteAndProtectedRowsCannotUseLegacyRecovery() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let live = root.appendingPathComponent("2026-10-08_12-00-00")
        let malformed = root.appendingPathComponent("2026-10-08_12-01-00")
        let incomplete = root.appendingPathComponent("2026-10-08_12-02-00")
        let protected = root.appendingPathComponent("2026-10-08_12-03-00")
        let native = root.appendingPathComponent("2026-10-08_12-04-00")
        let unknownOwner = root.appendingPathComponent("2026-10-08_12-05-00")
        for directory in [live, malformed, incomplete, protected, native, unknownOwner] {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            try writeLegacyEvidence(to: directory)
        }
        try write(
            "{\"pid\":\(ProcessInfo.processInfo.processIdentifier)}\n",
            to: live.appendingPathComponent(".active"))
        try write("not-json", to: malformed.appendingPathComponent(".active"))
        try write("{}\n", to: incomplete.appendingPathComponent(".active"))
        try Data().write(to: incomplete.appendingPathComponent("audio.wav.partial"))
        try write("{}\n", to: protected.appendingPathComponent(".active"))
        try Data("protected".utf8).write(to: protected.appendingPathComponent(".native-pipeline.json"))
        try write(#"{"owner":["unknown"]}"#, to: unknownOwner.appendingPathComponent(".active"))
        try write(
            #"{"owner":"local-capture","phase":"summarize","pid":999999999}"#,
            to: native.appendingPathComponent(".active"))

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(rows.count, 6)
        let byName = Dictionary(uniqueKeysWithValues: rows.map { ($0.canonicalDirectoryName, $0) })
        for name in [live.lastPathComponent, malformed.lastPathComponent,
                     incomplete.lastPathComponent, protected.lastPathComponent,
                     unknownOwner.lastPathComponent] {
            let row = try XCTUnwrap(byName[name])
            guard case .legacyUnavailable(let reason) = row.recoveryDisposition else {
                return XCTFail("\(name) must have disabled recovery")
            }
            XCTAssertFalse(reason.isEmpty)
            XCTAssertFalse(row.enabledActions.contains(.recover))
        }
        let liveRow = try XCTUnwrap(byName[live.lastPathComponent])
        XCTAssertEqual(liveRow.processingState, .active)
        let nativeRow = try XCTUnwrap(byName[native.lastPathComponent])
        XCTAssertEqual(nativeRow.recoveryDisposition, .nativeResume)
        XCTAssertTrue(nativeRow.enabledActions.contains(.recover))
    }

    private func makeRoot() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    private func makeCompleteLegacySession(_ directory: URL, marker: Data) throws {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: directory)
        try marker.write(to: directory.appendingPathComponent(".active"))
    }

    private func writeLegacyEvidence(to directory: URL) throws {
        try Data("synthetic audio".utf8).write(to: directory.appendingPathComponent("audio.wav"))
        try write("{}\n", to: directory.appendingPathComponent("transcript.jsonl"))
    }

    private func write(_ text: String, to url: URL) throws {
        try Data(text.utf8).write(to: url)
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
