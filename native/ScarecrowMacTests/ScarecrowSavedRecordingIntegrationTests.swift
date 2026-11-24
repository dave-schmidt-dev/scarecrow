import CryptoKit
import Darwin
import Foundation
import XCTest
@testable import ScarecrowMac
@testable import ScarecrowShared

@MainActor
final class ScarecrowSavedRecordingIntegrationTests: XCTestCase {
    private let sessionID = "00000000-0000-4000-8000-0000000000e2"
    private static var sourceRoot: URL {
        URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    }
    private static var probePython: URL {
        if let configured = ProcessInfo.processInfo.environment["SCARECROW_TEST_PYTHON"],
           configured.hasPrefix("/") {
            return URL(fileURLWithPath: configured)
        }
        return sourceRoot.appendingPathComponent(".venv/bin/python")
    }

    private func scratch() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("saved-recording-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }

    private func package() throws -> ScarecrowMacCanonicalPackage {
        let data = try Data(contentsOf: Self.sourceRoot.appendingPathComponent("tests/fixtures/ios_mac_saved_recording.json"))
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let audio = try XCTUnwrap(Data(base64Encoded: try XCTUnwrap(fixture["audio_base64"] as? String)))
        let events = Data(try XCTUnwrap(fixture["events_jsonl"] as? String).utf8)
        let original = try SessionManifestDocument.decodeCanonical(Data(try XCTUnwrap(fixture["manifest_json"] as? String).utf8))
        // The pinned parser fixture predates UUID-only delivery. Preserve its
        // asset bytes, while production Swift creates the real delivery envelope.
        let made = try SessionManifestDocument.make(sessionID: sessionID,
            chunkSHA256: sha(audio), chunkBytes: Int64(audio.count), eventsSHA256: sha(events),
            eventsBytes: Int64(events.count), createdAt: original.createdAt)
        return .init(document: made.document, manifestDigest: made.manifestDigest, audioData: audio, eventsData: events)
    }

    private func sha(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }

    private func marker(pid: Int32 = Int32.max, created: Double? = 1, owner: String = "native-import-supervisor",
                        phase: String = "native-import-processing", token: String = "00000000-0000-4000-8000-000000000001") throws -> Data {
        var value: [String: Any] = ["pid": pid, "owner": owner, "phase": phase, "token": token]
        if let created { value["create_time"] = created }
        return try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    }

    private func waitForRefresh(_ model: ScarecrowMacRecordingsViewModel) async throws {
        let deadline = Date().addingTimeInterval(5)
        while model.isRefreshing && Date() < deadline { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(model.isRefreshing)
        XCTAssertNil(model.errorMessage)
    }

    func testMidMigrationImportIsListedWithoutActions() async throws {
        let root = try scratch()
        let committed = try await ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
            .commit(try package(), onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        let before = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(before.processingState, .complete)
        try FileManager.default.createDirectory(
            at: directory.appendingPathComponent(ScarecrowSessionLayout.transitionMarkerName),
            withIntermediateDirectories: false)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.source, .phone)
        XCTAssertTrue(row.enabledActions.isEmpty)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        guard case .unavailable = row.recoveryDisposition else {
            return XCTFail("Expected an unavailable disposition, got \(row.recoveryDisposition)")
        }
    }

    func testColdLocalRefreshRepairsOnlyCompletedDeadImportAndReconfigureAlsoRepairs() async throws {
        let root = try scratch()
        let package = try package()
        let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
        let committed = try await store.commit(package, onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        let markerURL = directory.appendingPathComponent(".active")
        let originalReceipt = try Data(contentsOf: directory.appendingPathComponent("phone_import.json"))
        try marker().write(to: markerURL)
        // Catalog reads remain pure, and never make the ownership repair.
        XCTAssertEqual(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().count, 1)
        XCTAssertTrue(FileManager.default.fileExists(atPath: markerURL.path))
        let model = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        model.refresh()
        try await waitForRefresh(model)
        XCTAssertEqual(model.rows.count, 1)
        XCTAssertEqual(model.rows.first?.id, sessionID)
        XCTAssertEqual(model.rows.first?.processingState, .complete)
        XCTAssertEqual(model.rows.first?.source, .phone)
        XCTAssertFalse(FileManager.default.fileExists(atPath: markerURL.path))
        XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("phone_import.json")), originalReceipt)
        try marker().write(to: markerURL)
        model.reconfigure(recordingsDirectory: root)
        try await waitForRefresh(model)
        XCTAssertEqual(model.rows.count, 1)
        XCTAssertFalse(FileManager.default.fileExists(atPath: markerURL.path))
    }

    func testForeignLiveReusedUnknownUnreadableChangedAndDecisionMarkersStayProtected() async throws {
        let root = try scratch()
        let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
        let committed = try await store.commit(package(), onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        let url = directory.appendingPathComponent(".active")
        for data in [try marker(owner: "pipeline"), try marker(phase: "awaiting-decision"),
                     try ScarecrowNativeImportMarker.make().data, try marker(pid: getpid(), created: 2),
                     try marker(created: nil), try marker(token: "foreign-token"), Data("unreadable".utf8)] {
            try data.write(to: url, options: .atomic)
            ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
            XCTAssertEqual(try Data(contentsOf: url), data)
        }
        for name in [".native-pipeline.json", ".native-processing-control.json", ".native-decisions", "task_review.json", "summary_review.json", ".pending-decision"] {
            try marker().write(to: url)
            let protected = directory.appendingPathComponent(name)
            try Data("protected".utf8).write(to: protected)
            ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
            XCTAssertTrue(FileManager.default.fileExists(atPath: url.path))
            try FileManager.default.removeItem(at: protected)
        }
        try marker().write(to: url)
        let replacement = try marker(token: "00000000-0000-4000-8000-000000000099")
        ScarecrowImportMarkerRecovery(recordingsDirectory: root, beforeRemoval: { marker in
            try replacement.write(to: marker, options: .atomic)
        }).recoverCompletedImports()
        XCTAssertEqual(try Data(contentsOf: url), replacement)
        try FileManager.default.removeItem(at: url)
        try FileManager.default.createSymbolicLink(at: url, withDestinationURL: directory.appendingPathComponent("phone_import.json"))
        ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
        XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: url.path), directory.appendingPathComponent("phone_import.json").path)
    }

    private struct InterruptedIndexFlush: ScarecrowMacImportDurability {
        func synchronizeFile(at url: URL) throws {
            if url.lastPathComponent == ".native-import-index.json" {
                throw NSError(domain: "SyntheticInterruptedIndexFlush", code: 1)
            }
            try ScarecrowMacPOSIXImportDurability().synchronizeFile(at: url)
        }
        func synchronizeDirectory(at url: URL) throws {
            try ScarecrowMacPOSIXImportDurability().synchronizeDirectory(at: url)
        }
    }

    func testRealSwiftCommitPassesProductionPythonDocumentProbeAndExactReplayRepairsIndex() async throws {
        let root = try scratch()
        let package = try package()
        let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
        let interrupted = ScarecrowMacCanonicalCommitter(recordingsDirectory: root, durability: InterruptedIndexFlush())
        do {
            _ = try await interrupted.commit(package, onProgress: { _ in })
            XCTFail("interrupted durable index flush must not report success")
        } catch {}
        let directory = try XCTUnwrap(try FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)
            .first { $0.lastPathComponent.hasSuffix("_phone") })
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let originalReceipt = try Data(contentsOf: receiptURL)
        let indexURL = root.appendingPathComponent(".native-import-index.json")
        // Model the failed flush's lost index plus the previous owner's death.
        // Canonical bytes and exact receipt come from the real failed commit.
        try FileManager.default.removeItem(at: indexURL)
        try marker().write(to: directory.appendingPathComponent(".active"))
        let replay = try await store.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .duplicate)
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceipt)
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        XCTAssertEqual(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().count, 1)
        let sourceRoot = Self.sourceRoot
        let probePython = Self.probePython
        let result = try await Task.detached {
            try ProbeProcess.run(executable: probePython, arguments: [
                "-I", "-S", sourceRoot.appendingPathComponent("tests/ios_mac_document_probe.py").path,
                "--recordings-root", root.path, "--session", directory.lastPathComponent,
                "--expected-session-id", package.document.sessionID, "--expected-manifest-digest", package.manifestDigest,
            ], sourceRoot: sourceRoot, scratch: root)
        }.value
        XCTAssertEqual(result.exitCode, 0, String(decoding: result.stderr, as: UTF8.self))
        XCTAssertFalse(result.timedOut)
        XCTAssertFalse(result.oversized)
        let output = try XCTUnwrap(JSONSerialization.jsonObject(with: result.stdout) as? [String: Any])
        XCTAssertEqual(output["status"] as? String, "ok")
        XCTAssertEqual(output["source_conflict_rejected"] as? Bool, true)
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceipt)
        XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("audio.wav")), package.audioData)
        XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("iphone_events.jsonl")), package.eventsData)
        XCTAssertEqual(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().count, 1)
        let directories = try FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.hasSuffix("_phone") }
        XCTAssertEqual(directories, [directory])
    }

    func testChangedReceiptBoundAssetsCannotRepairMarkerOrDestroyPriorGoodBytes() async throws {
        for filename in ["audio.wav", "iphone_events.jsonl", "phone_import.json"] {
            let root = try scratch()
            let package = try package()
            let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
            let imported = try await store.commit(package, onProgress: { _ in })
            let directory = try XCTUnwrap(imported.receiptURL).deletingLastPathComponent()
            let audioBefore = try Data(contentsOf: directory.appendingPathComponent("audio.wav"))
            let receiptBefore = try Data(contentsOf: directory.appendingPathComponent("phone_import.json"))
            let file = directory.appendingPathComponent(filename)
            let original = try Data(contentsOf: file)
            try Data("altered".utf8).write(to: file)
            try marker().write(to: directory.appendingPathComponent(".active"))
            ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
            XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
            let replay = try await store.commit(package, onProgress: { _ in })
            XCTAssertEqual(replay.disposition, .quarantined)
            if filename != "audio.wav" { XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("audio.wav")), audioBefore) }
            if filename != "phone_import.json" { XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("phone_import.json")), receiptBefore) }
            try original.write(to: file)
        }
    }

    func testNoKnownEventsAndAudioOnlyImportsClearHotAndColdMarkersWithoutInventingSpeech() async throws {
        let unknown = Data("{\"id\":\"future\",\"kind\":\"future_confetti\",\"timestamp\":\"2026-01-02T03:04:05Z\"}\n".utf8)
        for events in [Optional<Data>.none, unknown] {
            let parent = try scratch()
            let root = URL(fileURLWithPath: parent.appendingPathComponent("recordings").path, isDirectory: false)
            let source = try package()
            let made = try SessionManifestDocument.make(sessionID: sessionID,
                chunkSHA256: sha(source.audioData), chunkBytes: Int64(source.audioData.count),
                eventsSHA256: events.map(sha), eventsBytes: events.map { Int64($0.count) },
                createdAt: source.document.createdAt)
            let incoming = ScarecrowMacCanonicalPackage(document: made.document, manifestDigest: made.manifestDigest,
                audioData: source.audioData, eventsData: events)
            // The root URL was made before the directory existed and carries
            // no directory hint; containment must compare standardized paths.
            let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
            let committed = try await store.commit(incoming, onProgress: { _ in })
            let receipt = try XCTUnwrap(committed.receipt)
            let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
            let active = directory.appendingPathComponent(".active")
            XCTAssertFalse(FileManager.default.fileExists(atPath: active.path), "hot owned marker clears")
            XCTAssertTrue(receipt.eventCounts.values.allSatisfy { $0 == 0 })
            let originalReceipt = try Data(contentsOf: directory.appendingPathComponent("phone_import.json"))
            try FileManager.default.removeItem(at: directory.appendingPathComponent("transcript.jsonl"))
            if events == nil {
                try FileManager.default.removeItem(at: directory.appendingPathComponent("iphone_events.jsonl"))
            }
            try marker().write(to: active)
            ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
            XCTAssertFalse(FileManager.default.fileExists(atPath: active.path), "cold no-known-events marker clears")
            XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("phone_import.json")), originalReceipt)
            XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("audio.wav")), incoming.audioData)
            XCTAssertFalse(FileManager.default.fileExists(atPath: directory.appendingPathComponent("transcript.jsonl").path),
                "recovery must not invent a speech projection")
            let replay = try await store.commit(incoming, onProgress: { _ in })
            XCTAssertEqual(replay.disposition, .duplicate)
            XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("phone_import.json")), originalReceipt)
            if let events {
                XCTAssertEqual(try Data(contentsOf: directory.appendingPathComponent("iphone_events.jsonl")), events)
                // An expected raw events asset remains mandatory, even when
                // every event kind is unknown to the projection reader.
                try FileManager.default.removeItem(at: directory.appendingPathComponent("iphone_events.jsonl"))
                try marker().write(to: active)
                ScarecrowImportMarkerRecovery(recordingsDirectory: root).recoverCompletedImports()
                XCTAssertTrue(FileManager.default.fileExists(atPath: active.path))
            }
        }
    }

    func testProbeHarnessBoundsFailureOutputDeadlineAndReapsEveryChild() async throws {
        let root = try scratch()
        let sourceRoot = Self.sourceRoot
        let python = Self.probePython
        for code in ["raise SystemExit(7)", "pass", "print('x' * 100000)", "import time; time.sleep(30)"] {
            let result = try await Task.detached {
                try ProbeProcess.run(executable: python, arguments: ["-I", "-S", "-c", code], sourceRoot: sourceRoot,
                                     scratch: root, deadline: 0.3, maximumOutput: 4096)
            }.value
            if code == "raise SystemExit(7)" {
                XCTAssertEqual(result.exitCode, 7)
                XCTAssertFalse(result.timedOut)
                XCTAssertFalse(result.oversized)
            } else if code == "pass" {
                XCTAssertEqual(result.exitCode, 0)
                XCTAssertTrue(result.stdout.isEmpty)
                XCTAssertFalse(result.timedOut)
                XCTAssertFalse(result.oversized)
            } else if code.hasPrefix("print") {
                XCTAssertTrue(result.oversized)
                XCTAssertFalse(result.timedOut)
            } else {
                XCTAssertTrue(result.timedOut)
                XCTAssertFalse(result.oversized)
            }
            XCTAssertTrue(result.waitedForExit, "owned Process must finish waitUntilExit before returning")
        }
    }

    func testPhoneGeneratedPackageWithLostAcknowledgementReplaysExactReceiptAndPreservesIdentities() async throws {
        let root = try scratch()
        let package = try package()
        let store = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)

        // Initial delivery: Mac archives the package and emits a valid canonical receipt.
        let firstCommit = try await store.commit(package, onProgress: { _ in })
        XCTAssertEqual(firstCommit.disposition, .imported)
        let firstReceipt = try XCTUnwrap(firstCommit.receipt)
        let receiptURL = try XCTUnwrap(firstCommit.receiptURL)
        let directory = receiptURL.deletingLastPathComponent()

        XCTAssertEqual(firstReceipt.sessionID, sessionID)
        XCTAssertEqual(firstReceipt.manifestDigest, package.manifestDigest)
        XCTAssertEqual(firstReceipt.audioSHA256, sha(package.audioData))
        XCTAssertEqual(firstReceipt.eventsSHA256, package.eventsData.map(sha))
        XCTAssertEqual(firstReceipt.audioByteCount, Int64(package.audioData.count))
        XCTAssertEqual(firstReceipt.eventsByteCount, package.eventsData.map { Int64($0.count) })

        let originalReceiptBytes = try Data(contentsOf: receiptURL)
        let originalAudioBytes = try Data(contentsOf: directory.appendingPathComponent("audio.wav"))
        let originalEventsBytes = try Data(contentsOf: directory.appendingPathComponent("iphone_events.jsonl"))

        // Simulate lost acknowledgement: phone disconnects before receiving receipt,
        // reconnects, and retries the exact same package bytes.
        let replay = try await store.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .duplicate)
        let replayedReceipt = try XCTUnwrap(replay.receipt)
        XCTAssertEqual(replayedReceipt.sessionID, firstReceipt.sessionID)
        XCTAssertEqual(replayedReceipt.manifestDigest, firstReceipt.manifestDigest)
        XCTAssertEqual(replayedReceipt.audioSHA256, firstReceipt.audioSHA256)
        XCTAssertEqual(replayedReceipt.eventsSHA256, firstReceipt.eventsSHA256)
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceiptBytes)

        // Verify unchanged WAV and event hashes on disk
        let currentAudioBytes = try Data(contentsOf: directory.appendingPathComponent("audio.wav"))
        let currentEventsBytes = try Data(contentsOf: directory.appendingPathComponent("iphone_events.jsonl"))
        XCTAssertEqual(currentAudioBytes, originalAudioBytes)
        XCTAssertEqual(currentEventsBytes, originalEventsBytes)
        XCTAssertEqual(sha(currentAudioBytes), firstReceipt.audioSHA256)
        XCTAssertEqual(sha(currentEventsBytes), firstReceipt.eventsSHA256)

        // Verify exactly one archive directory exists
        let phoneDirectories = try FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.hasSuffix("_phone") }
        XCTAssertEqual(phoneDirectories.count, 1)
        XCTAssertEqual(
            phoneDirectories.first?.resolvingSymlinksInPath().path,
            directory.resolvingSymlinksInPath().path)
    }
}

private enum ProbeProcess {
    struct Result: Sendable {
        let exitCode: Int32
        let stdout: Data
        let stderr: Data
        let timedOut: Bool
        let oversized: Bool
        let waitedForExit: Bool
    }

    /// Drain both pipes while the child runs; timeout/overflow always kill and reap.
    static func run(executable: URL, arguments: [String], sourceRoot: URL, scratch: URL,
                    deadline: TimeInterval = 20, maximumOutput: Int = 64 * 1024) throws -> Result {
        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.currentDirectoryURL = scratch
        process.environment = ["PATH": "/usr/bin:/bin", "PYTHONPATH": sourceRoot.path,
            "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": scratch.path]
        let output = Pipe(), errors = Pipe()
        process.standardOutput = output
        process.standardError = errors
        try process.run()
        let pid = process.processIdentifier
        var waitedForExit = false
        defer {
            if !waitedForExit {
                if process.isRunning { kill(pid, SIGKILL) }
                process.waitUntilExit()
            }
            try? output.fileHandleForReading.close()
            try? errors.fileHandleForReading.close()
        }
        let outFD = output.fileHandleForReading.fileDescriptor
        let errFD = errors.fileHandleForReading.fileDescriptor
        _ = fcntl(outFD, F_SETFL, O_NONBLOCK)
        _ = fcntl(errFD, F_SETFL, O_NONBLOCK)
        var stdout = Data(), stderr = Data()
        let expires = Date().addingTimeInterval(deadline)
        var timedOut = false, oversized = false
        repeat {
            drain(outFD, into: &stdout, limit: maximumOutput)
            drain(errFD, into: &stderr, limit: maximumOutput)
            oversized = stdout.count > maximumOutput || stderr.count > maximumOutput
            timedOut = Date() >= expires
            if oversized || timedOut {
                // SIGKILL cannot be ignored, so waitUntilExit remains bounded
                // for these owned synthetic child processes.
                kill(pid, SIGKILL)
                break
            }
            if !process.isRunning { break }
            usleep(10_000)
        } while true
        process.waitUntilExit()
        waitedForExit = true
        drain(outFD, into: &stdout, limit: maximumOutput)
        drain(errFD, into: &stderr, limit: maximumOutput)
        return .init(exitCode: process.terminationStatus, stdout: stdout, stderr: stderr,
            timedOut: timedOut, oversized: oversized || stdout.count > maximumOutput || stderr.count > maximumOutput,
            waitedForExit: waitedForExit)
    }

    private static func drain(_ fd: Int32, into data: inout Data, limit: Int) {
        var buffer = [UInt8](repeating: 0, count: 4096)
        while data.count <= limit {
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count <= 0 { return }
            data.append(contentsOf: buffer.prefix(count))
        }
    }
}
