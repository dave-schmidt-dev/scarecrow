import AppKit
import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowMacAudioImportFlowTests: XCTestCase {
    func testImportCommandContainsOnlyOpaqueStageAndAttestedMetadataThenReleasesQuotaOnCommit() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let sourceURL = root.appendingPathComponent("private-source.wav")
        try Data("synthetic source".utf8).write(to: sourceURL)
        let bridge = AudioImportFlowBridge()
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 }
        let reservation = try quota.reserve(audioBytes: 100, eventsBytes: nil)
        let stage = makeStage(root: root, reservation: reservation)
        bridge.reply = { command, payload in
            XCTAssertEqual(command, "import_audio_begin")
            return Self.status(
                stageID: payload["stage_id"] as? String ?? "",
                state: "completed",
                phase: "complete",
                stageClaimed: true,
                committed: true,
                recordingID: Self.recordingID())
        }
        let released = ImportQuotaReleaseProbe()
        let model = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: quota,
            refreshLibrary: {},
            stageFile: { _, _, _, _, _ in stage },
            discardStage: { _, _, _ in },
            releaseStageQuota: { stageID, _, quota in
                released.record(stageID)
                quota.release(reservation)
            },
            recoverStages: { _, _ in [] })

        try await waitUntil { model.canChooseFile }
        model.importFile(from: sourceURL)
        try await waitUntil { if case .completed = model.displayState { true } else { false } }

        let begin = try XCTUnwrap(bridge.commands.first)
        XCTAssertEqual(begin.name, "import_audio_begin")
        XCTAssertEqual(begin.payload["stage_id"] as? String, stage.stageID.uuidString.lowercased())
        XCTAssertEqual(begin.payload["source_sha256"] as? String, stage.sourceSHA256)
        XCTAssertEqual(begin.payload["source_bytes"] as? Int64, stage.sourceByteCount)
        XCTAssertEqual(begin.payload["source_format"] as? String, "wav")
        XCTAssertEqual(begin.payload["audio_sha256"] as? String, stage.audioSHA256)
        XCTAssertEqual(begin.payload["sample_rate"] as? Int, 16_000)
        XCTAssertEqual(begin.payload["channels"] as? Int, 1)
        XCTAssertEqual(begin.payload["sample_format"] as? String, "s16le")
        XCTAssertEqual(begin.payload["frames"] as? Int64, stage.frameCount)
        XCTAssertNil(begin.payload["path"])
        XCTAssertNil(begin.payload["recordings_root"])
        XCTAssertFalse(begin.payload.values.contains { String(describing: $0).contains(sourceURL.path) })
        XCTAssertEqual(released.ids, [stage.stageID])
        XCTAssertEqual(quota.reservedBytes, 0)
        XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.isSuperset(of: [
            "import_audio_begin", "import_audio_status", "import_audio_cancel", "import_audio_resume",
        ]))
    }

    func testClaimedUncommittedStageStaysRecoverableUntilCommit() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 }
        let reservation = try quota.reserve(audioBytes: 100, eventsBytes: nil)
        let stage = makeStage(root: root, reservation: reservation)
        let intentID = UUID().uuidString.lowercased()
        var committed = false
        let bridge = AudioImportFlowBridge()
        bridge.reply = { command, payload in
            let stageID = payload["stage_id"] as? String ?? stage.stageID.uuidString.lowercased()
            return Self.status(
                stageID: stageID,
                intentID: intentID,
                state: committed ? "completed" : "running",
                phase: committed ? "complete" : "transcribing",
                stageClaimed: true,
                committed: committed,
                recordingID: committed ? Self.recordingID() : nil)
        }
        let released = ImportQuotaReleaseProbe()
        let importer = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: quota,
            refreshLibrary: {},
            stageFile: { _, _, _, _, _ in stage },
            discardStage: { _, _, _ in },
            releaseStageQuota: { stageID, _, _ in released.record(stageID) },
            recoverStages: { _, _ in [] })

        try await waitUntil { importer.canChooseFile }
        importer.importFile(from: root.appendingPathComponent("source.m4a"))
        try await waitUntil {
            if case .running(let status) = importer.displayState { status.stageClaimed && !status.committed }
            else { false }
        }
        XCTAssertTrue(released.ids.isEmpty, "The stage receipt must survive the claimed but uncommitted interval.")

        let relaunched = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 },
            refreshLibrary: {},
            recoverStages: { _, _ in [stage] })
        try await waitUntil { relaunched.displayState == .staged }
        XCTAssertEqual(relaunched.retryLabel, "Resume")

        committed = true
        try await waitUntil { released.ids == [stage.stageID] }
    }

    func testDeferredUnclaimedImportCancellationDrainsAndCleansStage() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 }
        let reservation = try quota.reserve(audioBytes: 100, eventsBytes: nil)
        let stage = makeStage(root: root, reservation: reservation)
        let intentID = UUID().uuidString.lowercased()
        let bridge = AudioImportFlowBridge()
        bridge.reply = { command, payload in
            Self.status(
                stageID: payload["stage_id"] as? String ?? stage.stageID.uuidString.lowercased(),
                intentID: intentID,
                state: command == "import_audio_cancel" ? "cancelled" : "deferred",
                phase: command == "import_audio_cancel" ? "cancelled" : "claiming")
        }
        let discarded = ImportStageDiscardProbe()
        let importer = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: quota,
            refreshLibrary: {},
            stageFile: { _, _, _, _, _ in stage },
            discardStage: { stageID, _, _ in discarded.record(stageID) },
            recoverStages: { _, _ in [] })

        try await waitUntil { importer.canChooseFile }
        importer.importFile(from: root.appendingPathComponent("source.wav"))
        try await waitUntil {
            if case .running(let status) = importer.displayState { status.state == "deferred" }
            else { false }
        }
        importer.cancel()
        try await waitUntil { importer.displayState == .idle }

        XCTAssertTrue(bridge.commands.contains { $0.name == "import_audio_cancel" })
        XCTAssertEqual(discarded.ids, [stage.stageID])
    }

    func testRootChangeReconcilesRecoveredStageBeforeCancellingOldRootIntent() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 }
        let reservation = try quota.reserve(audioBytes: 100, eventsBytes: nil)
        let stage = makeStage(root: root, reservation: reservation)
        let intentID = UUID().uuidString.lowercased()
        let bridge = AudioImportFlowBridge()
        bridge.reply = { command, payload in
            let stageID = payload["stage_id"] as? String ?? stage.stageID.uuidString.lowercased()
            return Self.status(
                stageID: stageID,
                intentID: intentID,
                state: command == "import_audio_cancel" ? "cancelled" : "running",
                phase: command == "import_audio_cancel" ? "cancelled" : "transcribing",
                stageClaimed: true)
        }
        let released = ImportQuotaReleaseProbe()
        let importer = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: quota,
            refreshLibrary: {},
            releaseStageQuota: { stageID, _, _ in released.record(stageID) },
            recoverStages: { _, _ in [stage] })

        try await waitUntil { importer.displayState == .staged }
        let prepared = await importer.prepareForRootChange()
        XCTAssertTrue(prepared)
        XCTAssertEqual(bridge.commands.map { $0.name }, ["import_audio_begin", "import_audio_cancel"])
        XCTAssertEqual(released.ids, [stage.stageID])
        XCTAssertTrue(importer.canChooseFile)
    }

    func testLateCancelReplyCannotOverwriteAReplacedOperation() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let bridge = AudioImportFlowBridge()
        let importer = ScarecrowMacAudioImportViewModel(
            bridge: bridge,
            recordingsRoot: root,
            quota: ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 },
            refreshLibrary: {},
            recoverStages: { _, _ in [] })
        try await waitUntil { !importer.isBusy }

        let stageID = UUID().uuidString.lowercased()
        let intentID = UUID().uuidString.lowercased()
        let status = try ScarecrowMacAudioImportJobStatus.decode(
            Self.status(stageID: stageID, intentID: intentID, state: "running", phase: "transcribing"),
            expectedStageID: stageID)
        importer.activeJob = status
        importer.displayState = .running(status)
        bridge.asyncReply = { command, _ in
            XCTAssertEqual(command, "import_audio_cancel")
            try await Task.sleep(for: .milliseconds(100))
            return Self.status(
                stageID: stageID,
                intentID: intentID,
                state: "cancelled",
                phase: "cancelled")
        }
        let generation = importer.operationID
        let cancelTask = Task { await importer.cancelJob(status, generation: generation) }
        try await waitUntil { bridge.commands.contains { $0.name == "import_audio_cancel" } }

        importer.resetForNewOperation()
        importer.displayState = .staged
        await cancelTask.value

        XCTAssertEqual(importer.displayState, .staged)
        XCTAssertNil(importer.activeJob)
    }

    func testImportStatusRejectsBooleanIntegersAndStaleIntentCorrelation() throws {
        let stageID = UUID().uuidString.lowercased()
        let intentID = UUID().uuidString.lowercased()
        let payload = Self.status(
            stageID: stageID,
            intentID: intentID,
            state: "running",
            phase: "transcribing")
        XCTAssertNoThrow(try ScarecrowMacAudioImportJobStatus.decode(
            payload, expectedStageID: stageID, expectedIntentID: intentID,
            expectedIntentDigest: Self.digest))

        var booleanFrames = payload
        booleanFrames["processed_frames"] = true
        XCTAssertThrowsError(try ScarecrowMacAudioImportJobStatus.decode(
            booleanFrames, expectedStageID: stageID, expectedIntentID: intentID,
            expectedIntentDigest: Self.digest))

        XCTAssertThrowsError(try ScarecrowMacAudioImportJobStatus.decode(
            payload, expectedStageID: UUID().uuidString.lowercased(),
            expectedIntentID: intentID, expectedIntentDigest: Self.digest))
        XCTAssertThrowsError(try ScarecrowMacAudioImportJobStatus.decode(
            payload, expectedStageID: stageID, expectedIntentID: intentID,
            expectedIntentDigest: String(repeating: "b", count: 64)))
    }

    func testHeadlessLibraryShowsImportActionAndProgressStatus() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let bridge = AudioImportFlowBridge()
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: root)
        let quota = ScarecrowMacImportQuota(floorBytes: 0) { 1_000_000 }
        let importer = ScarecrowMacAudioImportViewModel(
            bridge: bridge, recordingsRoot: root, quota: quota, refreshLibrary: {},
            recoverStages: { _, _ in [] })
        try await waitUntil { !importer.isBusy }
        let view = ScarecrowRecordingLibraryView(
            library: library, client: client, audioImport: importer, autoRefresh: false)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 900, height: 900)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }

        await ScarecrowHostingAccessibility.drain(host)
        let importButton = await ScarecrowHostingAccessibility.element(
            "scarecrow.recordings.importAudio", in: host)
        let noStatus = await ScarecrowHostingAccessibility.element(
            "scarecrow.recordings.importStatus", in: host)
        XCTAssertNotNil(importButton)
        XCTAssertNil(noStatus)

        importer.displayState = .decoding(.init(phase: .decoding, framesDecoded: 50, totalFrames: 100))
        await ScarecrowHostingAccessibility.drain(host)
        let status = await ScarecrowHostingAccessibility.element(
            "scarecrow.recordings.importStatus", in: host)
        XCTAssertNotNil(status)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host).contains("Decoding audio… 50%"))
    }

    private func makeStage(root: URL, reservation: UUID) -> ScarecrowMacAudioImportStage {
        .init(
            stageID: UUID(),
            stagedURL: root.appendingPathComponent(".audio_import_inbox/stage.wav"),
            audioSHA256: Self.digest,
            byteCount: 244,
            frameCount: 100,
            sampleRate: 16_000,
            channels: 1,
            sourceSHA256: String(repeating: "a", count: 64),
            sourceByteCount: 200,
            sourceFormat: .wav,
            quotaReservationID: reservation)
    }

    private static let digest = String(repeating: "a", count: 64)

    private static func recordingID() -> String {
        "2026-11-23_12-00-00_audioimport_\(UUID().uuidString.lowercased())"
    }

    private static func status(
        stageID: String,
        intentID: String = UUID().uuidString.lowercased(),
        state: String,
        phase: String,
        stageClaimed: Bool = false,
        committed: Bool = false,
        recordingID: String? = nil
    ) -> [String: Any] {
        [
            "schema_version": 1,
            "stage_id": stageID,
            "intent_id": intentID,
            "intent_digest": digest,
            "state": state,
            "phase": phase,
            "processed_frames": 0,
            "total_frames": 100,
            "stage_claimed": stageClaimed,
            "committed": committed,
            "recording_id": recordingID.map { $0 as Any } ?? NSNull() as Any,
            "error": NSNull(),
        ]
    }

    private func waitUntil(
        timeout: Duration = .seconds(3),
        condition: @MainActor () -> Bool
    ) async throws {
        let deadline = ContinuousClock.now + timeout
        while !condition(), ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(condition(), "The import state did not reach its expected value.")
    }
}

@MainActor
private final class AudioImportFlowBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [(name: String, payload: [String: Any])] = []
    var reply: (String, [String: Any]) throws -> [String: Any] = { _, _ in [:] }
    var asyncReply: (@MainActor (String, [String: Any]) async throws -> [String: Any])?

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void) -> ScarecrowBridgeCancellable {
        ScarecrowBridgeAnyCancellable {}
    }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        commands.append((name, payload))
        let result: [String: Any]
        if let asyncReply {
            result = try await asyncReply(name, payload)
        } else {
            result = try reply(name, payload)
        }
        return .init(
            requestID: requestID,
            command: name,
            ok: true,
            state: "idle",
            payload: result)
    }
}

private final class ImportQuotaReleaseProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [UUID] = []
    var ids: [UUID] { lock.withLock { values } }
    func record(_ id: UUID) { lock.withLock { values.append(id) } }
}

private final class ImportStageDiscardProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [UUID] = []
    var ids: [UUID] { lock.withLock { values } }
    func record(_ id: UUID) { lock.withLock { values.append(id) } }
}

final class ScarecrowMacAudioImportCatalogTests: XCTestCase {
    func testVerifiedImportHasDistinctIdentityProvenanceAndResumeRecovery() throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let session = try makeSession(root: root)
        var row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.source, .imported)
        XCTAssertEqual(row.importedSourceFormat, "m4a")
        XCTAssertEqual(row.importedSourceSHA256, Self.digest)
        XCTAssertNotNil(row.importedSourceDescription)
        XCTAssertTrue(row.enabledActions.contains(.shareAudio))
        XCTAssertFalse(row.enabledActions.contains(.reprocess))
        XCTAssertEqual(row.audioInventory.channels.map(\.name), ["imported"])
        XCTAssertEqual(row.audioInventory.channels.first?.segments.first?.expectedSHA256,
                       try Self.fileDigest(session.appendingPathComponent("audio_sys.wav")))

        try FileManager.default.removeItem(at: session.appendingPathComponent("audio_import_complete.json"))
        let receiptData = try Data(contentsOf: session.appendingPathComponent("audio_import.json"))
        let receipt = try XCTUnwrap(try JSONSerialization.jsonObject(with: receiptData) as? [String: Any])
        let stageID = try XCTUnwrap(receipt["stage_id"] as? String)
        let intentID = try XCTUnwrap(receipt["intent_id"] as? String)
        let marker: [String: Any] = [
            "owner": "local-capture",
            "origin": "audio-file-import",
            "pid": 1,
            "create_time": 0.0,
            "start": 1.0,
            "phase": "held",
            "import_held": true,
            "intent_id": intentID,
            "intent_digest": Self.digest,
        ]
        try JSONSerialization.data(withJSONObject: marker)
            .write(to: session.appendingPathComponent(".active"))
        row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.source, .imported)
        XCTAssertTrue(row.needsRecovery)
        XCTAssertTrue(row.enabledActions.contains(.recover))
        guard case .audioImportResume(let stageID, let intentID, let digest) = row.recoveryDisposition else {
            return XCTFail("Expected import-specific Resume recovery.")
        }
        XCTAssertEqual(stageID, receipt["stage_id"] as? String)
        XCTAssertEqual(intentID, receipt["intent_id"] as? String)
        XCTAssertEqual(digest, Self.digest)
    }

    func testMissingCompletionProofRemainsResumableAndInvalidProofIsUnavailable() throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let session = try makeSession(root: root)
        try FileManager.default.removeItem(at: session.appendingPathComponent("audio_import_complete.json"))

        var row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .interrupted)
        guard case .audioImportResume = row.recoveryDisposition else {
            return XCTFail("A missing completion proof should remain resumable from the stable intent.")
        }

        try Data(#"{"version":1}"#.utf8)
            .write(to: session.appendingPathComponent("audio_import_complete.json"))
        row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        guard case .audioImportUnavailable = row.recoveryDisposition else {
            return XCTFail("A present but invalid completion proof must be surfaced as unavailable.")
        }
    }

    func testReservedImportAddressWithInvalidReceiptIsVisibleButNeverNativeOrShareable() throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let name = "2026-11-23_12-00-00_audioimport_\(UUID().uuidString.lowercased())"
        let session = root.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        try Data("not a receipt".utf8).write(to: session.appendingPathComponent("audio_import.json"))
        try Data("synthetic".utf8).write(to: session.appendingPathComponent("audio.wav"))
        try Data(#"{"type":"transcript","text":"not enough to impersonate a Mac capture"}"#.utf8)
            .write(to: session.appendingPathComponent("transcript.jsonl"))

        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.source, .imported)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        XCTAssertTrue(row.enabledActions.isEmpty)
        XCTAssertFalse(row.enabledActions.contains(.shareAudio))
        guard case .audioImportUnavailable = row.recoveryDisposition else {
            return XCTFail("An invalid reserved receipt must be surfaced as an import error.")
        }
    }

    private func makeSession(root: URL) throws -> URL {
        let address = "2026-11-23_12-00-00_audioimport_\(UUID().uuidString.lowercased())"
        let session = root.appendingPathComponent(address, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        let audio = Self.oneFrameWAV()
        var transcript = Data(#"{"type":"note","source":"sys","text":"SPEAKERS: auto-detect"}"#.utf8)
        transcript.append(0x0a)
        try audio.write(to: session.appendingPathComponent("audio_sys.wav"))
        try transcript.write(to: session.appendingPathComponent("transcript.jsonl"))
        let stageID = UUID().uuidString.lowercased()
        let intentID = UUID().uuidString.lowercased()
        let receipt: [String: Any] = [
            "schema_version": 1,
            "origin": "audio-file-import",
            "stage_id": stageID,
            "intent_id": intentID,
            "intent_digest": Self.digest,
            "recording_id": address,
            "source": [
                "sha256": Self.digest,
                "bytes": 1024,
                "format": "m4a",
                "verification": "mac-attested",
            ],
            "audio_file": "audio_sys.wav",
            "audio_sha256": Self.fileDigest(audio),
            "audio_bytes": audio.count,
            "sample_rate": 16_000,
            "channels": 1,
            "sample_format": "s16le",
            "frames": 1,
            "transcript_file": "transcript.jsonl",
            "transcript_sha256": Self.fileDigest(transcript),
            "transcript_bytes": transcript.count,
            "transcript_entries": 1,
            "transcript_segments": 0,
            "speaker_input": "auto_detect",
        ]
        try JSONSerialization.data(withJSONObject: receipt, options: [.sortedKeys])
            .write(to: session.appendingPathComponent("audio_import.json"))
        let completion: [String: Any] = [
            "version": 1,
            "recording_id": address,
            "intent_id": intentID,
            "intent_digest": Self.digest,
            "audio_sha256": Self.fileDigest(audio),
            "transcript_sha256": Self.fileDigest(transcript),
        ]
        try JSONSerialization.data(withJSONObject: completion, options: [.sortedKeys])
            .write(to: session.appendingPathComponent("audio_import_complete.json"))
        return session
    }

    private static let digest = String(repeating: "a", count: 64)

    private static func oneFrameWAV() -> Data {
        var data = Data()
        data.append(contentsOf: "RIFF".utf8)
        appendLE(UInt32(38), to: &data)
        data.append(contentsOf: "WAVEfmt ".utf8)
        appendLE(UInt32(16), to: &data)
        appendLE(UInt16(1), to: &data)
        appendLE(UInt16(1), to: &data)
        appendLE(UInt32(16_000), to: &data)
        appendLE(UInt32(32_000), to: &data)
        appendLE(UInt16(2), to: &data)
        appendLE(UInt16(16), to: &data)
        data.append(contentsOf: "data".utf8)
        appendLE(UInt32(2), to: &data)
        appendLE(UInt16(0), to: &data)
        return data
    }

    private static func appendLE<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
        var value = value.littleEndian
        withUnsafeBytes(of: &value) { data.append(contentsOf: $0) }
    }

    private static func fileDigest(_ url: URL) throws -> String {
        fileDigest(try Data(contentsOf: url))
    }

    private static func fileDigest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
