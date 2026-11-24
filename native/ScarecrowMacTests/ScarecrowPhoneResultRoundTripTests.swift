import CryptoKit
import Darwin
import Foundation
import XCTest
@testable import ScarecrowMac
@testable import ScarecrowShared

@MainActor
final class ScarecrowPhoneResultRoundTripTests: XCTestCase {
    private let pairID = "11111111-1111-4111-8111-111111111111"
    private let foreignPairID = "22222222-2222-4222-8222-222222222222"
    private let sessionID = "00000000-0000-4000-8000-0000000000e2"

    private static var sourceRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }

    private static var python: URL {
        if let configured = ProcessInfo.processInfo.environment["SCARECROW_TEST_PYTHON"],
           configured.hasPrefix("/") {
            return URL(fileURLWithPath: configured)
        }
        return sourceRoot.appendingPathComponent(".venv/bin/python")
    }

    private func scratch() throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("phone-result-roundtrip-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }

    private func importedPackage() throws -> ScarecrowMacCanonicalPackage {
        let fixtureURL = Self.sourceRoot.appendingPathComponent("tests/fixtures/ios_mac_saved_recording.json")
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: fixtureURL)) as? [String: Any])
        let audio = try XCTUnwrap(Data(base64Encoded: try XCTUnwrap(fixture["audio_base64"] as? String)))
        let events = Data(try XCTUnwrap(fixture["events_jsonl"] as? String).utf8)
        let prior = try SessionManifestDocument.decodeCanonical(
            Data(try XCTUnwrap(fixture["manifest_json"] as? String).utf8))
        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: sha256(audio),
            chunkBytes: Int64(audio.count),
            eventsSHA256: sha256(events),
            eventsBytes: Int64(events.count),
            createdAt: prior.createdAt)
        return .init(
            document: made.document,
            manifestDigest: made.manifestDigest,
            audioData: audio,
            eventsData: events)
    }

    private func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func localSpeakerID() -> String {
        let digest = sha256(Data("\(sessionID)\0ls:roundtrip".utf8))
        return "local_\(digest.prefix(24))"
    }

    private func probe(
        mode: String,
        root: URL,
        recordingID: String,
        package: ScarecrowMacCanonicalPackage,
        pairID: String? = nil,
        requestID: String = "roundtrip-probe",
        payload: [String: Any] = [:]
    ) throws -> [String: Any] {
        let helper = Self.sourceRoot.appendingPathComponent("tests/phone_result_roundtrip_probe.py")
        var arguments = [
            "-I", "-S", helper.path,
            "--recordings-root", root.path,
            "--recording-id", recordingID,
            "--session-id", package.document.sessionID,
            "--manifest-digest", package.manifestDigest,
            "--mode", mode,
            "--request-id", requestID,
        ]
        if let pairID { arguments += ["--pair-id", pairID] }
        if let cursor = payload["cursor"] as? Int { arguments += ["--cursor", String(cursor)] }
        if let summaryCursor = payload["summary_cursor"] as? Int {
            arguments += ["--summary-cursor", String(summaryCursor)]
        }
        if let byteBudget = payload["byte_budget"] as? Int {
            arguments += ["--byte-budget", String(byteBudget)]
        }
        if let revision = payload["expected_revision"] as? Int {
            arguments += ["--expected-revision", String(revision)]
        }
        if let sourceDigest = payload["expected_source_sha256"] as? String {
            arguments += ["--expected-source-sha256", sourceDigest]
        }

        let result = try RoundTripProcess.run(
            executable: Self.python,
            arguments: arguments,
            sourceRoot: Self.sourceRoot,
            scratch: root)
        XCTAssertFalse(result.timedOut, "Python bridge probe exceeded its deadline")
        XCTAssertFalse(result.oversized, "Python bridge probe exceeded its output bound")
        XCTAssertEqual(result.exitCode, 0, String(decoding: result.stderr, as: UTF8.self))
        guard mode == "query" else { return [:] }
        return try XCTUnwrap(JSONSerialization.jsonObject(with: result.stdout) as? [String: Any])
    }

    private func assembled(
        _ delivery: ScarecrowNearbyResultDelivery
    ) throws -> (ScarecrowNearbyResultSnapshot, ScarecrowNearbyResultContent) {
        try delivery.validateBeforeSend()
        let payload = delivery.payload
        let frames = try ScarecrowNearbyResultExchange.frames(for: payload)
        XCTAssertEqual(frames.first?.kind, .resultSnapshot)
        XCTAssertEqual(frames.first?.sequence, 2)
        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        for frame in frames.dropFirst() {
            XCTAssertEqual(frame.kind, .resultChunk)
            let wire = try ScarecrowNearbyFrameCodec.encode(frame)
            let decoded = try ScarecrowNearbyFrameCodec.decode(wire)
            try assembler.append(decoded.payload)
        }
        let content = try assembler.finish()
        let snapshot = ScarecrowNearbyResultSnapshot(
            revision: payload.header.revision,
            contentDigest: payload.header.contentDigest,
            content: content)
        return (snapshot, content)
    }

    private func fetch(
        provider: ScarecrowNearbyResultsProvider,
        source: ScarecrowNearbyResultSource
    ) async throws -> (ScarecrowNearbyResultSnapshot, ScarecrowNearbyResultContent) {
        let delivery = try await provider.beginDelivery(for: source)
        defer { delivery.release() }
        return try assembled(delivery)
    }

    func testRealImportPythonProjectionMacProviderAndSharedConsumerRoundTrip() async throws {
        let root = try scratch()
        let package = try importedPackage()
        let committed = try await ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
            .commit(package, pairID: pairID, onProgress: { _ in })
        XCTAssertEqual(committed.disposition, .imported)
        XCTAssertEqual(committed.pairID, pairID)
        let receiptURL = try XCTUnwrap(committed.receiptURL)
        let directory = receiptURL.deletingLastPathComponent()
        let recordingID = directory.lastPathComponent
        let preserved = try Dictionary(uniqueKeysWithValues: [
            "audio.wav", "iphone_events.jsonl", "transcript.jsonl", "phone_import.json",
        ].map { name in
            (name, try Data(contentsOf: directory.appendingPathComponent(name)))
        })
        XCTAssertEqual(preserved["audio.wav"], package.audioData)
        XCTAssertEqual(preserved["iphone_events.jsonl"], package.eventsData)
        let admission = try XCTUnwrap(
            JSONSerialization.jsonObject(
                with: Data(contentsOf: directory.appendingPathComponent("phone_processing_admission.json")))
                as? [String: Any])
        XCTAssertEqual(admission["pair_id"] as? String, pairID)
        XCTAssertEqual(admission["session_id"] as? String, package.document.sessionID)
        XCTAssertEqual(admission["manifest_digest"] as? String, package.manifestDigest)

        try probe(mode: "local", root: root, recordingID: recordingID, package: package)
        let bridge = PythonResultBridge(
            root: root,
            recordingID: recordingID,
            sessionID: package.document.sessionID,
            manifestDigest: package.manifestDigest,
            pairID: pairID,
            python: Self.python,
            sourceRoot: Self.sourceRoot)
        let pageProvider = ScarecrowMacBridgeResultPageProvider(bridge: bridge)
        let provider = ScarecrowNearbyResultsProvider(
            recordingsDirectory: root,
            pairID: pairID,
            pages: pageProvider)
        let source = try ScarecrowNearbyResultSource(
            pairID: pairID,
            sessionID: package.document.sessionID,
            manifestDigest: package.manifestDigest)

        let interruptedDelivery = try await provider.beginDelivery(for: source)
        try interruptedDelivery.validateBeforeSend()
        let interruptedFrames = try ScarecrowNearbyResultExchange.frames(
            for: interruptedDelivery.payload)
        XCTAssertEqual(interruptedFrames.first?.kind, .resultSnapshot)
        var interruptedAssembler = ScarecrowNearbyResultAssembler(
            header: interruptedDelivery.payload.header)
        XCTAssertThrowsError(try interruptedAssembler.finish(), "a header without result chunks is incomplete")
        interruptedDelivery.release()

        let (firstSnapshot, first) = try await fetch(provider: provider, source: source)
        XCTAssertEqual(first.source, source)
        XCTAssertEqual(first.summary?.text, "Synthetic Mac summary: the team agreed on a paper crane.")
        XCTAssertEqual(first.summary?.currency, .current)
        XCTAssertEqual(first.labels.count, 1)
        XCTAssertEqual(first.labels.first?.entryID, "speech-1")
        XCTAssertEqual(first.labels.first?.speaker, .recordingLocal(id: localSpeakerID()))

        let fixtureURL = Self.sourceRoot.appendingPathComponent(
            "tests/fixtures/nearby_result_roundtrip_v1.json")
        let golden = try ScarecrowNearbyResultContent.decodeCanonical(Data(contentsOf: fixtureURL))
        let normalized = try ScarecrowNearbyResultContent(
            source: golden.source,
            summary: first.summary,
            labels: first.labels)
        XCTAssertEqual(try normalized.canonicalData(), try Data(contentsOf: fixtureURL))

        let (duplicateSnapshot, duplicate) = try await fetch(provider: provider, source: source)
        XCTAssertEqual(duplicate, first)
        XCTAssertEqual(duplicateSnapshot.revision, firstSnapshot.revision)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: firstSnapshot.revision,
                storedContentDigest: firstSnapshot.contentDigest,
                incoming: duplicateSnapshot),
            .duplicate)

        try probe(mode: "confirmed", root: root, recordingID: recordingID, package: package)
        let (updatedSnapshot, updated) = try await fetch(provider: provider, source: source)
        XCTAssertGreaterThan(updatedSnapshot.revision, firstSnapshot.revision)
        XCTAssertEqual(updated.summary?.text, "Updated Mac summary: the team will finish the paper crane.")
        XCTAssertEqual(updated.labels.map(\.entryID), ["speech-1"])
        XCTAssertEqual(updated.labels.first?.speaker, .confirmed(name: "Avery"))
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: firstSnapshot.revision,
                storedContentDigest: firstSnapshot.contentDigest,
                incoming: updatedSnapshot),
            .accept)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: updatedSnapshot.revision,
                storedContentDigest: updatedSnapshot.contentDigest,
                incoming: firstSnapshot),
            .stale)

        try probe(mode: "withdrawn", root: root, recordingID: recordingID, package: package)
        let (withdrawnSnapshot, withdrawn) = try await fetch(provider: provider, source: source)
        XCTAssertGreaterThan(withdrawnSnapshot.revision, updatedSnapshot.revision)
        XCTAssertNil(withdrawn.summary)
        XCTAssertTrue(withdrawn.labels.isEmpty)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: updatedSnapshot.revision,
                storedContentDigest: updatedSnapshot.contentDigest,
                incoming: withdrawnSnapshot),
            .accept)

        let wrongSource = ScarecrowMacBridgeResultPageProvider(bridge: bridge)
        do {
            _ = try await wrongSource.page(
                sessionID: package.document.sessionID,
                pairID: foreignPairID,
                manifestDigest: package.manifestDigest,
                cursor: 0,
                summaryCursor: 0,
                byteBudget: ScarecrowMacBridgeResultPageProvider.pageByteBudget,
                expectedRevision: nil,
                expectedSourceDigest: nil)
            XCTFail("Python pair binding must reject a result request from another pair")
        } catch let error as ScarecrowNearbyResultsProviderError {
            XCTAssertEqual(error, .unavailable)
        }

        for (name, bytes) in preserved {
            XCTAssertEqual(
                try Data(contentsOf: directory.appendingPathComponent(name)),
                bytes,
                "result processing must preserve \(name)")
        }
        XCTAssertEqual(try Data(contentsOf: receiptURL), preserved["phone_import.json"])
    }
}

@MainActor
private final class PythonResultBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?

    private let root: URL
    private let recordingID: String
    private let sessionID: String
    private let manifestDigest: String
    private let pairID: String
    private let python: URL
    private let sourceRoot: URL

    init(
        root: URL,
        recordingID: String,
        sessionID: String,
        manifestDigest: String,
        pairID: String,
        python: URL,
        sourceRoot: URL
    ) {
        self.root = root
        self.recordingID = recordingID
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.pairID = pairID
        self.python = python
        self.sourceRoot = sourceRoot
    }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest,
        value: String,
        accepted: Bool,
        note: String?
    ) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        guard name == ScarecrowMacBridgeResultPageProvider.commandName,
              payload["session_id"] as? String == sessionID,
              payload["manifest_digest"] as? String == manifestDigest else {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        let requestPair = payload["pair_id"] as? String ?? pairID
        let result = try RoundTripProcess.run(
            executable: python,
            arguments: [
                "-I", "-S", sourceRoot.appendingPathComponent(
                    "tests/phone_result_roundtrip_probe.py").path,
                "--recordings-root", root.path,
                "--recording-id", recordingID,
                "--session-id", sessionID,
                "--manifest-digest", manifestDigest,
                "--mode", "query",
                "--request-id", requestID,
                "--pair-id", requestPair,
            ] + Self.pageArguments(payload),
            sourceRoot: sourceRoot,
            scratch: root)
        guard !result.timedOut, !result.oversized, result.exitCode == 0,
              let message = try JSONSerialization.jsonObject(with: result.stdout) as? [String: Any],
              let ok = message["ok"] as? Bool,
              let state = message["state"] as? String,
              let responsePayload = message["payload"] as? [String: Any] else {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: ok,
            state: state,
            payload: responsePayload,
            errorCode: message["error_code"] as? String,
            error: message["error"] as? String)
    }

    private static func pageArguments(_ payload: [String: Any]) -> [String] {
        var arguments: [String] = []
        for (key, flag) in [
            ("cursor", "--cursor"),
            ("summary_cursor", "--summary-cursor"),
            ("byte_budget", "--byte-budget"),
            ("expected_revision", "--expected-revision"),
            ("expected_source_sha256", "--expected-source-sha256"),
        ] {
            guard let value = payload[key] else { continue }
            arguments += [flag, String(describing: value)]
        }
        return arguments
    }
}

private enum RoundTripProcess {
    struct Result {
        let exitCode: Int32
        let stdout: Data
        let stderr: Data
        let timedOut: Bool
        let oversized: Bool
    }

    static func run(
        executable: URL,
        arguments: [String],
        sourceRoot: URL,
        scratch: URL,
        deadline: TimeInterval = 20,
        maximumOutput: Int = 32 * 1024
    ) throws -> Result {
        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.currentDirectoryURL = scratch
        process.environment = [
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": sourceRoot.path,
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": scratch.path,
        ]
        let output = Pipe()
        let errors = Pipe()
        process.standardOutput = output
        process.standardError = errors
        try process.run()
        let pid = process.processIdentifier
        var reaped = false
        defer {
            if !reaped {
                if process.isRunning { _ = kill(pid, SIGKILL) }
                process.waitUntilExit()
            }
            try? output.fileHandleForReading.close()
            try? errors.fileHandleForReading.close()
        }
        let outputFD = output.fileHandleForReading.fileDescriptor
        let errorFD = errors.fileHandleForReading.fileDescriptor
        _ = fcntl(outputFD, F_SETFL, O_NONBLOCK)
        _ = fcntl(errorFD, F_SETFL, O_NONBLOCK)
        var stdout = Data()
        var stderr = Data()
        let expires = Date().addingTimeInterval(deadline)
        var timedOut = false
        var oversized = false
        repeat {
            drain(outputFD, into: &stdout, limit: maximumOutput)
            drain(errorFD, into: &stderr, limit: maximumOutput)
            oversized = stdout.count > maximumOutput || stderr.count > maximumOutput
            timedOut = Date() >= expires
            if oversized || timedOut {
                _ = kill(pid, SIGKILL)
                break
            }
            if !process.isRunning { break }
            usleep(10_000)
        } while true
        process.waitUntilExit()
        reaped = true
        drain(outputFD, into: &stdout, limit: maximumOutput)
        drain(errorFD, into: &stderr, limit: maximumOutput)
        oversized = oversized || stdout.count > maximumOutput || stderr.count > maximumOutput
        return .init(
            exitCode: process.terminationStatus,
            stdout: stdout,
            stderr: stderr,
            timedOut: timedOut,
            oversized: oversized)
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
