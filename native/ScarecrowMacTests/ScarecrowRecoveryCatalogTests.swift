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

    func testInterruptedRowShowsTheNameTypedDuringCapture() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-22_18-44-54")
        try makeCompleteLegacySession(session, marker: Data("{\"note\":\"recording-stage\"}\n".utf8))
        try write(
            "{\"type\": \"note\", \"tag\": \"NAME\", \"text\": \"CS540\", \"annotation_id\": \"a\"}\n",
            to: session.appendingPathComponent("transcript.jsonl"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .interruptedRecording)
        XCTAssertEqual(row.displayTitle, "CS540", "A Stop that never finished must not lose the typed Name")
    }

    func testAttachedFilesBlockTrashButNotRecovery() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-22_18-44-55")
        try makeCompleteLegacySession(
            session, marker: Data(#"{"owner":"local-capture","pid":999999999}"#.utf8))
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        XCTAssertEqual(try XCTUnwrap(catalog.load().first).enabledActions.contains(.trash), true)

        try FileManager.default.createDirectory(
            at: session.appendingPathComponent("attachments"), withIntermediateDirectories: false)
        let row = try XCTUnwrap(catalog.load().first)
        XCTAssertFalse(row.enabledActions.contains(.trash))
        XCTAssertTrue(row.enabledActions.contains(.recover))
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

    func testLiveSpeakerOrSummaryDecisionShowsAwaitingDecision() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-11-23_11-47-00")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: session)
        try write(
            #"{"owner":"local-capture","phase":"awaiting-decision","pid":\#(ProcessInfo.processInfo.processIdentifier)}"#,
            to: session.appendingPathComponent(".active"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .awaitingDecision)
        XCTAssertEqual(row.recoveryDisposition, .unavailable(
            reason: "This recording is still active. Stop it from Capture before recovery."))
    }

    func testPinnedRecordedNativeSessionWithBoundDecisionJournalCanResume() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-08_12-06-00")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: session)
        try makeRecordedMarker(summaryJob: pinnedSummaryJob()).write(
            to: session.appendingPathComponent(".active"))
        try FileManager.default.createDirectory(
            at: session.appendingPathComponent(".native-decisions/resolved"),
            withIntermediateDirectories: true)
        try processingControl(segments: 1, systemAudio: false).write(
            to: session.appendingPathComponent(".native-processing-control.json"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingPhase, "recorded")
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertEqual(row.recoveryDisposition, .nativeResume)
        XCTAssertTrue(row.enabledActions.contains(.recover))
    }

    func testPinnedRecordedNativeSessionWithV2AdmissionCheckpointIsListedAsResumable() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-08_12-06-30")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: session)
        try makeRecordedMarker(summaryJob: pinnedSummaryJob()).write(
            to: session.appendingPathComponent(".active"))
        try nativeV2AdmissionCheckpoint(segments: 1, systemAudio: false).write(
            to: session.appendingPathComponent(".native-pipeline.json"))
        try FileManager.default.createDirectory(
            at: session.appendingPathComponent(".native-decisions/resolved"),
            withIntermediateDirectories: true)

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingPhase, "recorded")
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertEqual(row.recoveryDisposition, .nativeResume)
        XCTAssertTrue(row.enabledActions.contains(.recover))
    }

    func testPinnedRecordedNativeSessionWithoutControlUsesClosedWAVLayout() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-08_12-06-45")
        try makePinnedRecordedSession(session, segments: 2, systemAudio: true)
        try syntheticWAV().write(to: session.appendingPathComponent("audio_seg1.wav"))
        try syntheticWAV().write(to: session.appendingPathComponent("audio_seg02.wav"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.recoveryDisposition, .nativeResume)
        XCTAssertTrue(row.enabledActions.contains(.recover))
    }

    func testPinnedRecordedNativeSessionAcceptsTenContiguousSegmentsFromControlMetadata() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-08_12-06-50")
        try makePinnedRecordedSession(session, segments: 10)
        try processingControl(segments: 10, systemAudio: false).write(
            to: session.appendingPathComponent(".native-processing-control.json"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.recoveryDisposition, .nativeResume)
        XCTAssertTrue(row.enabledActions.contains(.recover))
    }

    func testPinnedRecordedNativeSessionRejectsGapBeforeSegmentEleven() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-08_12-06-55")
        try makePinnedRecordedSession(session, segments: 9)
        try syntheticWAV().write(to: session.appendingPathComponent("audio_seg11.wav"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        guard case .unavailable = row.recoveryDisposition else {
            return XCTFail("A gap in the WAV sequence must remain unavailable")
        }
        XCTAssertFalse(row.enabledActions.contains(.recover))
    }

    func testPinnedRecordedNativeSessionRequiresReadableMatchingWAVAndMetadata() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let cases = [
            "malformed-wav", "flac-only", "system-only", "unmatched-system",
            "control-segment-mismatch", "control-system-mismatch", "control-malformed",
            "control-missing-action", "checkpoint-segment-mismatch", "checkpoint-system-mismatch",
            "oversized-mic-segment", "oversized-system-segment",
        ]
        for (index, name) in cases.enumerated() {
            let session = root.appendingPathComponent(String(format: "2026-10-08_12-%02d-00", 20 + index))
            try makePinnedRecordedSession(session)
            switch name {
            case "malformed-wav":
                try Data("not a WAV".utf8).write(to: session.appendingPathComponent("audio.wav"))
            case "flac-only":
                try FileManager.default.removeItem(at: session.appendingPathComponent("audio.wav"))
                try Data("flac".utf8).write(to: session.appendingPathComponent("audio.flac"))
            case "system-only":
                try FileManager.default.removeItem(at: session.appendingPathComponent("audio.wav"))
                try syntheticWAV().write(to: session.appendingPathComponent("audio_sys.wav"))
            case "unmatched-system":
                try syntheticWAV().write(to: session.appendingPathComponent("audio_sys_seg2.wav"))
            case "control-segment-mismatch":
                try processingControl(segments: 2, systemAudio: false).write(
                    to: session.appendingPathComponent(".native-processing-control.json"))
            case "control-system-mismatch":
                try processingControl(segments: 1, systemAudio: true).write(
                    to: session.appendingPathComponent(".native-processing-control.json"))
            case "control-malformed":
                try write("{}\n", to: session.appendingPathComponent(".native-processing-control.json"))
            case "control-missing-action":
                try JSONSerialization.data(withJSONObject: [
                    "version": 1, "n_segments": 1, "sys_audio_enabled": false,
                ]).write(to: session.appendingPathComponent(".native-processing-control.json"))
            case "checkpoint-segment-mismatch":
                try nativeV2AdmissionCheckpoint(segments: 2, systemAudio: false).write(
                    to: session.appendingPathComponent(".native-pipeline.json"))
            case "checkpoint-system-mismatch":
                try nativeV2AdmissionCheckpoint(segments: 1, systemAudio: true).write(
                    to: session.appendingPathComponent(".native-pipeline.json"))
            case "oversized-mic-segment":
                try syntheticWAV().write(
                    to: session.appendingPathComponent("audio_seg999999999999999999999.wav"))
            case "oversized-system-segment":
                try syntheticWAV().write(
                    to: session.appendingPathComponent("audio_sys_seg999999999999999999999.wav"))
            default:
                XCTFail("Unexpected fixture: \(name)")
            }
        }

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(rows.count, cases.count)
        for row in rows {
            XCTAssertEqual(row.processingState, .interruptedRecordingManual, row.name)
            guard case .unavailable = row.recoveryDisposition else {
                return XCTFail("\(row.name) must remain unavailable")
            }
            XCTAssertFalse(row.enabledActions.contains(.recover), row.name)
        }
    }

    func testRecordedNativeResumeRejectsUnpinnedOrUnsafeCheckpointEvidence() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let cases: [(name: String, pin: [String: Any]?, pipeline: Data?, unsafeAudio: Bool, transcript: Bool)] = [
            ("2026-10-08_12-07-00", nil, nil, false, true),
            ("2026-10-08_12-08-00", ["selection": [:], "generation": ["output_budget": 512]], nil, false, true),
            ("2026-10-08_12-09-00", pinnedSummaryJob(), Data(#"{"version":1}"#.utf8), false, true),
            ("2026-10-08_12-10-00", pinnedSummaryJob(), nil, true, true),
            ("2026-10-08_12-11-00", pinnedSummaryJob(), nil, false, false),
            ("2026-10-08_12-12-00", pinnedSummaryJob(), Data("not-json".utf8), false, true),
            ("2026-10-08_12-13-00", pinnedSummaryJob(), Data(#"{"version":3}"#.utf8), false, true),
            ("2026-10-08_12-14-00", pinnedSummaryJob(), Data(#"{"version":2}"#.utf8), false, true),
        ]
        for item in cases {
            let session = root.appendingPathComponent(item.name)
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
            try writeLegacyEvidence(to: session)
            try makeRecordedMarker(summaryJob: item.pin).write(
                to: session.appendingPathComponent(".active"))
            if let pipeline = item.pipeline {
                try pipeline.write(to: session.appendingPathComponent(".native-pipeline.json"))
            }
            if item.unsafeAudio {
                try Data("partial".utf8).write(to: session.appendingPathComponent("audio.wav.partial"))
            }
            if !item.transcript {
                try FileManager.default.removeItem(at: session.appendingPathComponent("transcript.jsonl"))
            }
        }

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(rows.count, cases.count)
        for item in cases {
            let row = try XCTUnwrap(rows.first { $0.canonicalDirectoryName == item.name })
            XCTAssertEqual(row.processingState, .interruptedRecordingManual, item.name)
            guard case .unavailable = row.recoveryDisposition else {
                return XCTFail("\(item.name) must stay unavailable")
            }
            XCTAssertFalse(row.enabledActions.contains(.recover), item.name)
        }

        let symlinkName = "2026-10-08_12-15-00"
        let symlinkSession = root.appendingPathComponent(symlinkName)
        try FileManager.default.createDirectory(at: symlinkSession, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: symlinkSession)
        try makeRecordedMarker(summaryJob: pinnedSummaryJob()).write(
            to: symlinkSession.appendingPathComponent(".active"))
        let checkpointTarget = symlinkSession.appendingPathComponent("pipeline-target.json")
        try nativeV2AdmissionCheckpoint(segments: 1, systemAudio: false).write(to: checkpointTarget)
        try FileManager.default.createSymbolicLink(
            at: symlinkSession.appendingPathComponent(".native-pipeline.json"),
            withDestinationURL: checkpointTarget)

        let symlinkRow = try XCTUnwrap(
            ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
                .first { $0.canonicalDirectoryName == symlinkName })
        XCTAssertEqual(symlinkRow.processingState, .interruptedRecordingManual, symlinkName)
        guard case .unavailable = symlinkRow.recoveryDisposition else {
            return XCTFail("A symlink pipeline checkpoint must stay unavailable")
        }
        XCTAssertFalse(symlinkRow.enabledActions.contains(.recover), symlinkName)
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
        try syntheticWAV().write(to: directory.appendingPathComponent("audio.wav"))
        try write("{}\n", to: directory.appendingPathComponent("transcript.jsonl"))
    }

    private func makePinnedRecordedSession(
        _ directory: URL,
        segments: Int = 1,
        systemAudio: Bool = false
    ) throws {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try writeLegacyEvidence(to: directory)
        if segments > 1 {
            for segment in 2...segments {
                try syntheticWAV().write(
                    to: directory.appendingPathComponent("audio_seg\(segment).wav"))
            }
        }
        if systemAudio {
            for segment in 1...segments {
                let filename = segment == 1 ? "audio_sys.wav" : "audio_sys_seg\(segment).wav"
                try syntheticWAV().write(to: directory.appendingPathComponent(filename))
            }
        }
        try makeRecordedMarker(summaryJob: pinnedSummaryJob()).write(
            to: directory.appendingPathComponent(".active"))
    }

    private func syntheticWAV() -> Data {
        var data = Data()
        data.append(contentsOf: "RIFF".utf8)
        appendLittleEndian(UInt32(38), to: &data)
        data.append(contentsOf: "WAVEfmt ".utf8)
        appendLittleEndian(UInt32(16), to: &data)
        appendLittleEndian(UInt16(1), to: &data)
        appendLittleEndian(UInt16(1), to: &data)
        appendLittleEndian(UInt32(8_000), to: &data)
        appendLittleEndian(UInt32(16_000), to: &data)
        appendLittleEndian(UInt16(2), to: &data)
        appendLittleEndian(UInt16(16), to: &data)
        data.append(contentsOf: "data".utf8)
        appendLittleEndian(UInt32(2), to: &data)
        data.append(contentsOf: [0, 0])
        return data
    }

    private func appendLittleEndian<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
        var littleEndian = value.littleEndian
        withUnsafeBytes(of: &littleEndian) { data.append(contentsOf: $0) }
    }

    private func processingControl(segments: Int, systemAudio: Bool) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "version": 1,
            "action": "skip",
            "requested_at": "2026-10-08T12:00:00",
            "n_segments": segments,
            "sys_audio_enabled": systemAudio,
            "skip_summary": false,
        ], options: [.sortedKeys])
    }

    private func write(_ text: String, to url: URL) throws {
        try Data(text.utf8).write(to: url)
    }

    private func makeRecordedMarker(summaryJob: [String: Any]?) throws -> Data {
        var marker: [String: Any] = ["owner": "local-capture", "phase": "recorded"]
        if let summaryJob { marker["summary_job"] = summaryJob }
        return try JSONSerialization.data(withJSONObject: marker, options: [.sortedKeys])
    }

    private func pinnedSummaryJob() -> [String: Any] {
        [
            "selection": [
                "revision": 1,
                "asset": [
                    "path": "/synthetic/model.gguf",
                    "sha256": String(repeating: "a", count: 64),
                    "size": 1_024,
                    "metadata": [
                        "architecture": "synthetic",
                        "name": "fixture",
                        "quantization": 1,
                        "license": NSNull(),
                        "tensor_count": 2,
                    ],
                ],
                "receipt": NSNull(),
                "invalidated": false,
            ],
            "generation": ["output_budget": 512],
        ]
    }

    private func nativeV2AdmissionCheckpoint(segments: Int, systemAudio: Bool) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "version": 2,
            "completed": [String](),
            "summary_job": pinnedSummaryJob(),
            "admission": [
                "admission_id": "summary-\(String(repeating: "a", count: 32))",
                "admission_digest": String(repeating: "b", count: 64),
            ],
            "n_segments": segments,
            "sys_audio_enabled": systemAudio,
            "skip_summary": false,
        ], options: [.sortedKeys])
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
