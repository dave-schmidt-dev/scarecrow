import Foundation
import XCTest
@testable import ScarecrowMac

/// The session layout mirror: flat, hidden, symlinked and mid-migration recordings.
final class ScarecrowSessionLayoutTests: XCTestCase {
    private var recording: URL!

    override func setUpWithError() throws {
        let root = try temporaryDirectory(for: self)
        recording = root.appendingPathComponent("2026-11-11_10-00-00", isDirectory: true)
        try FileManager.default.createDirectory(at: recording, withIntermediateDirectories: true)
    }

    /// Creates a directory inside the recording and returns its URL.
    private func makeDirectory(_ name: String) throws -> URL {
        let url = recording.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        return url
    }

    /// A folder URL made before the folder exists has no trailing slash.
    func testRecordingBelongsToARootWhoseURLPredatesTheFolder() throws {
        let root = try temporaryDirectory(for: self).appendingPathComponent("library")
        let session = root.appendingPathComponent("2026-12-21_10-00-00")
        XCTAssertFalse(root.absoluteString.hasSuffix("/"))
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)

        XCTAssertTrue(session.isDirectChild(of: root))
        XCTAssertTrue(session.isDirectChild(of: URL(fileURLWithPath: root.path, isDirectory: true)))
        XCTAssertFalse(root.isDirectChild(of: root))
        XCTAssertFalse(session.appendingPathComponent("nested").isDirectChild(of: root))
        XCTAssertFalse(root.appendingPathComponent("../elsewhere").isDirectChild(of: root))
        XCTAssertNotEqual(
            ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root).unavailableReason,
            "Audio is outside this library.")
    }

    func testFlatRecordingKeepsStateFilesInTheRecordingRoot() throws {
        XCTAssertEqual(try ScarecrowSessionLayout.stateDirectory(for: recording), recording)
        XCTAssertEqual(try ScarecrowSessionLayout.url(.speakers, in: recording),
                       recording.appendingPathComponent("speakers.json"))
    }

    func testHiddenRecordingKeepsStateFilesInTheStateDirectory() throws {
        let hidden = try makeDirectory(".scarecrow")
        XCTAssertEqual(try ScarecrowSessionLayout.stateDirectory(for: recording), hidden)
        XCTAssertEqual(try ScarecrowSessionLayout.url(.recordingDocument, in: recording),
                       hidden.appendingPathComponent("recording_document.json"))
    }

    func testSymlinkedStateDirectoryIsTreatedAsFlat() throws {
        let target = try makeDirectory("elsewhere")
        try FileManager.default.createSymbolicLink(
            at: recording.appendingPathComponent(ScarecrowSessionLayout.stateDirectoryName),
            withDestinationURL: target)
        XCTAssertEqual(try ScarecrowSessionLayout.stateDirectory(for: recording), recording)
        XCTAssertEqual(try ScarecrowSessionLayout.url(.speakers, in: recording),
                       recording.appendingPathComponent("speakers.json"))
    }

    func testTransitionMarkerThrowsInsteadOfGuessing() throws {
        try "moving".write(to: recording.appendingPathComponent(
            ScarecrowSessionLayout.transitionMarkerName),
            atomically: true, encoding: .utf8)
        XCTAssertThrowsError(try ScarecrowSessionLayout.stateDirectory(for: recording)) { error in
            guard case ScarecrowSessionLayout.LayoutError.inTransition = error else {
                return XCTFail("Expected inTransition, got \(error)")
            }
        }
        XCTAssertThrowsError(try ScarecrowSessionLayout.url(.speakers, in: recording))
    }

    func testHiddenDirectoryBesideTheMarkerStillThrows() throws {
        _ = try makeDirectory(".scarecrow")
        try "moving".write(to: recording.appendingPathComponent(
            ScarecrowSessionLayout.transitionMarkerName),
            atomically: true, encoding: .utf8)
        XCTAssertThrowsError(try ScarecrowSessionLayout.stateDirectory(for: recording)) { error in
            guard case ScarecrowSessionLayout.LayoutError.inTransition = error else {
                return XCTFail("Expected inTransition, got \(error)")
            }
        }
    }

    func testSymlinkedStateDirectoryWithMarkerStillThrows() throws {
        let target = try makeDirectory("elsewhere")
        try FileManager.default.createSymbolicLink(
            at: recording.appendingPathComponent(ScarecrowSessionLayout.stateDirectoryName),
            withDestinationURL: target)
        try "moving".write(to: recording.appendingPathComponent(
            ScarecrowSessionLayout.transitionMarkerName),
            atomically: true, encoding: .utf8)
        XCTAssertThrowsError(try ScarecrowSessionLayout.stateDirectory(for: recording)) { error in
            guard case ScarecrowSessionLayout.LayoutError.inTransition = error else {
                return XCTFail("Expected inTransition, got \(error)")
            }
        }
    }

    func testEntryNamesSplitRootAndStateListingsIncludingHiddenNames() throws {
        try "{}".write(to: recording.appendingPathComponent("speakers.json"),
            atomically: true, encoding: .utf8)
        let flat = try ScarecrowSessionLayout.entryNames(in: recording)
        XCTAssertEqual(flat.state, [], "A flat recording keeps its state entries in the root")
        XCTAssertTrue(flat.root.contains("speakers.json"))

        try FileManager.default.removeItem(at: recording.appendingPathComponent("speakers.json"))
        let hidden = try makeDirectory(".scarecrow")
        try "{}".write(to: hidden.appendingPathComponent("speakers.json"),
            atomically: true, encoding: .utf8)
        try "{}".write(to: hidden.appendingPathComponent(".native-pipeline.json.partial"),
            atomically: true, encoding: .utf8)
        let entries = try ScarecrowSessionLayout.entryNames(in: recording)
        XCTAssertEqual(Set(entries.state), ["speakers.json", ".native-pipeline.json.partial"],
                       "The state listing includes dot-prefixed names")
        XCTAssertTrue(entries.root.contains(".scarecrow"))
        XCTAssertFalse(entries.root.contains("speakers.json"),
                       "Migrated state files leave the root listing")
    }

    func testEntryNamesThrowInsteadOfGuessingInTransition() throws {
        try "moving".write(to: recording.appendingPathComponent(
            ScarecrowSessionLayout.transitionMarkerName),
            atomically: true, encoding: .utf8)
        XCTAssertThrowsError(try ScarecrowSessionLayout.entryNames(in: recording)) { error in
            guard case ScarecrowSessionLayout.LayoutError.inTransition = error else {
                return XCTFail("Expected inTransition, got \(error)")
            }
        }
    }

    func testSupportAudioFollowsTheStateDirectoryAndCaptureAudioStaysInTheRoot() throws {
        let hidden = try makeDirectory(".scarecrow")
        XCTAssertEqual(try ScarecrowSessionLayout.audioAssetDirectory(for: recording, assetID: "audio"),
                       recording)
        XCTAssertEqual(try ScarecrowSessionLayout.audioAssetDirectory(for: recording, assetID: "audio_sys"),
                       recording)
        XCTAssertEqual(try ScarecrowSessionLayout.audioAssetDirectory(for: recording, assetID: "aec_near_input"),
                       hidden)
        XCTAssertEqual(try ScarecrowSessionLayout.audioAssetDirectory(for: recording, assetID: "aec_near_input_seg2"),
                       hidden)
        XCTAssertEqual(try ScarecrowSessionLayout.supportAudioURL(for: recording, assetID: "aec_near_input"),
                       hidden.appendingPathComponent("aec_near_input.wav"))
        XCTAssertEqual(try ScarecrowSessionLayout.supportProvenanceURL(for: recording, assetID: "aec_near_input"),
                       hidden.appendingPathComponent("aec_near_input.provenance.jsonl"))
    }

    func testSegmentSidecarsUseTheCanonicalStem() throws {
        XCTAssertEqual(try ScarecrowSessionLayout.diarizationURL(for: recording, channel: "mic", segment: 1),
                       recording.appendingPathComponent("diarization_mic.json"))
        XCTAssertEqual(try ScarecrowSessionLayout.diarizationURL(for: recording, channel: "mic", segment: 2),
                       recording.appendingPathComponent("diarization_mic_seg2.json"))
        XCTAssertEqual(try ScarecrowSessionLayout.embeddingsURL(for: recording, channel: "sys", segment: 3),
                       recording.appendingPathComponent("embeddings_sys_seg3.json"))
    }

    func testLegacyOutputURLPrefersRootThenTuckedThenRoot() throws {
        let hidden = try makeDirectory(".scarecrow")
        let tucked = hidden.appendingPathComponent(
            ScarecrowSessionLayout.StateFile.legacyOutputs.rawValue, isDirectory: true)
        try FileManager.default.createDirectory(at: tucked, withIntermediateDirectories: false)
        try Data("root".utf8).write(to: recording.appendingPathComponent("summary.html"))
        try Data("tucked".utf8).write(to: tucked.appendingPathComponent("summary.html"))
        try Data("tucked-only".utf8).write(to: tucked.appendingPathComponent("summary.pdf"))

        XCTAssertEqual(
            try ScarecrowSessionLayout.legacyOutputURL(named: "summary.html", in: recording),
            recording.appendingPathComponent("summary.html"),
            "A root file wins over a tucked copy")
        XCTAssertEqual(
            try ScarecrowSessionLayout.legacyOutputURL(named: "summary.pdf", in: recording),
            tucked.appendingPathComponent("summary.pdf"),
            "A tucked-only file falls back under legacy_outputs")
        XCTAssertEqual(
            try ScarecrowSessionLayout.legacyOutputURL(named: "summary.print.html", in: recording),
            recording.appendingPathComponent("summary.print.html"),
            "Neither present returns the root path for writers")
    }

    func testCanonicalArtifactsFindsTuckedHTMLButNotTuckedSummary() throws {
        let root = recording.deletingLastPathComponent()
        let hidden = try makeDirectory(".scarecrow")
        let tucked = hidden.appendingPathComponent(
            ScarecrowSessionLayout.StateFile.legacyOutputs.rawValue, isDirectory: true)
        try FileManager.default.createDirectory(at: tucked, withIntermediateDirectories: false)
        try Data("html".utf8).write(to: tucked.appendingPathComponent("summary.html"))
        try Data("md".utf8).write(to: tucked.appendingPathComponent("summary.md"))
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        let artifacts = catalog.canonicalArtifacts(in: recording)
        XCTAssertTrue(artifacts.contains(where: {
            $0.kind == .html && $0.url.lastPathComponent == "summary.html"
        }), "Tucked summary.html remains a catalog artifact")
        XCTAssertFalse(artifacts.contains(where: { $0.kind == .summary }),
                       "summary.md stays root-only even when a tucked copy exists")
    }

    func testCanonicalArtifactsRejectsATuckedLinkIntoAnotherRecording() throws {
        let root = recording.deletingLastPathComponent()
        let other = root.appendingPathComponent("other-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: other, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: other) }
        let foreign = other.appendingPathComponent("summary.html")
        try Data("other recording".utf8).write(to: foreign)
        let hidden = try makeDirectory(".scarecrow")
        let tucked = hidden.appendingPathComponent(
            ScarecrowSessionLayout.StateFile.legacyOutputs.rawValue, isDirectory: true)
        try FileManager.default.createDirectory(at: tucked, withIntermediateDirectories: false)
        try FileManager.default.createSymbolicLink(
            at: tucked.appendingPathComponent("summary.html"), withDestinationURL: foreign)
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        XCTAssertFalse(
            catalog.canonicalArtifacts(in: recording).contains(where: { $0.kind == .html }),
            "A tucked link that leaves the recording is never offered as its artifact")
    }
}
