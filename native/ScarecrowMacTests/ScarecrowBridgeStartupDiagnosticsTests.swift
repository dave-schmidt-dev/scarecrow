import Darwin
import Foundation
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowBridgeStartupDiagnosticsTests: XCTestCase {
    func testParserHandlesIncrementalFactsAndDropsUntrustedValues() {
        var parser = ScarecrowBridgeStartupLineParser()
        let first = Array("SCARECROW_STARTUP pha".utf8)
        XCTAssertEqual(parser.append(first[...]), [])
        let rest = Array("se=worker_socket_bound\n".utf8)
        XCTAssertEqual(parser.append(rest[...]), ["phase=worker_socket_bound"])

        let traceback = Array("  File \"/Users/synthetic-owner/private/server.py\", line 139, in start\n".utf8)
        XCTAssertEqual(parser.append(traceback[...]), ["source=server.py line=139"])
        let exception = Array("PermissionError: /Users/synthetic-owner/private owner-secret\n".utf8)
        XCTAssertEqual(parser.append(exception[...]), ["exception=PermissionError"])
        let privateText = Array("token=owner-secret /Users/synthetic-owner/private\n".utf8)
        XCTAssertEqual(parser.append(privateText[...]), ["unclassified_output"])
    }

    func testParserBoundsOversizedLinesAndHandlesInvalidUTF8() {
        var parser = ScarecrowBridgeStartupLineParser()
        let oversized = Array(repeating: UInt8(0x78), count: 4_096)
        XCTAssertEqual(parser.append(oversized[...]), [])
        let newline = [UInt8(0x0a)]
        XCTAssertEqual(parser.append(newline[...]), [])
        let invalidUTF8: [UInt8] = [0xff, 0xfe, 0x0a]
        XCTAssertEqual(parser.append(invalidUTF8[...]), ["unclassified_output"])
    }

    func testSyntheticChildOutputFloodIsDrainedAndSanitized() async throws {
        let sink = ScarecrowMemoryLogSink(limit: 128)
        let logger = ScarecrowLog(sinks: [sink], minimumLevel: .debug)
        let stdout = Pipe()
        let stderr = Pipe()
        let diagnostics = ScarecrowBridgeStartupDiagnostics(
            stdout: stdout.fileHandleForReading,
            stderr: stderr.fileHandleForReading,
            logger: logger)
        let child = Process()
        child.executableURL = URL(fileURLWithPath: "/bin/sh")
        let floodCommand = """
        i=0
        while [ "$i" -lt 4096 ]; do printf '%0256d' 0; i=$((i + 1)); done
        printf '\\n'
        i=0
        while [ "$i" -lt 4096 ]; do printf '%0256d' 0 >&2; i=$((i + 1)); done
        printf '\\n' >&2
        i=0
        while [ "$i" -lt 32 ]; do
          printf 'noise-marker-%s owner-secret /Users/synthetic-owner/private\\n' "$i"
          printf 'noise-marker-%s owner-secret /Users/synthetic-owner/private\\n' "$i" >&2
          i=$((i + 1))
        done
        i=0
        while [ "$i" -lt 32 ]; do
          printf '  File "/Users/synthetic-owner/private/server.py", line %s, in start\\n' "$((i + 1000))" >&2
          i=$((i + 1))
        done
        printf 'PermissionError: /Users/synthetic-owner/private owner-secret\\n' >&2
        printf 'SCARECROW_STARTUP phase=worker_socket_bound\\n' >&2
        """
        child.arguments = ["-c", floodCommand]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = stdout
        child.standardError = stderr
        defer {
            diagnostics.close()
            if child.isRunning { _ = Darwin.kill(child.processIdentifier, SIGKILL) }
        }
        let exited = expectation(description: "synthetic child exits after both pipes are drained")
        child.terminationHandler = { _ in
            diagnostics.finish()
            exited.fulfill()
        }

        try child.run()
        diagnostics.start()
        await fulfillment(of: [exited], timeout: 8)
        guard !child.isRunning else {
            _ = Darwin.kill(child.processIdentifier, SIGKILL)
            XCTFail("synthetic output child remained blocked")
            return
        }
        XCTAssertEqual(child.terminationStatus, 0)

        for _ in 0..<100 where !sink.records.contains(where: {
            $0.message.contains("phase=worker_socket_bound")
                && $0.message.contains("stream=stderr")
        }) {
            try await Task.sleep(for: .milliseconds(10))
        }
        let messages = sink.records.map(\.message)
        XCTAssertTrue(messages.contains(where: {
            $0.contains("stream=stderr") && $0.contains("phase=worker_socket_bound")
        }))
        XCTAssertTrue(messages.contains(where: {
            $0.contains("stream=stderr") && $0.contains("exception=PermissionError")
        }))
        let stdoutMessages = messages.filter { $0.contains("stream=stdout") }
        let stderrMessages = messages.filter { $0.contains("stream=stderr") }
        XCTAssertLessThanOrEqual(stdoutMessages.count, 24)
        XCTAssertLessThanOrEqual(stderrMessages.count, 24)
        XCTAssertLessThanOrEqual(stdoutMessages.filter { $0.contains("source=") }.count, 8)
        XCTAssertLessThanOrEqual(stderrMessages.filter { $0.contains("source=") }.count, 8)
        XCTAssertLessThanOrEqual(stdoutMessages.filter { $0.contains("unclassified_output") }.count, 1)
        XCTAssertLessThanOrEqual(stderrMessages.filter { $0.contains("unclassified_output") }.count, 1)
        XCTAssertLessThanOrEqual(messages.count, 48)
        XCTAssertTrue(messages.allSatisfy { $0.hasPrefix("child_startup_observation stream=") })
        XCTAssertFalse(messages.contains(where: {
            $0.contains("/Users/") || $0.contains("owner-secret") || $0.contains("noise-marker-")
        }))
        diagnostics.close()
    }

    func testCloseDuringContinuousChildOutputDoesNotWaitForPipeToEmpty() async throws {
        let stdout = Pipe()
        let stderr = Pipe()
        let diagnostics = ScarecrowBridgeStartupDiagnostics(
            stdout: stdout.fileHandleForReading,
            stderr: stderr.fileHandleForReading)
        let child = Process()
        child.executableURL = URL(fileURLWithPath: "/usr/bin/yes")
        child.arguments = ["SCARECROW_STARTUP phase=worker_socket_bound"]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = stdout
        child.standardError = stderr
        defer {
            diagnostics.close()
            if child.isRunning { _ = Darwin.kill(child.processIdentifier, SIGKILL) }
        }
        let exited = expectation(description: "child sees closed diagnostics pipe")
        child.terminationHandler = { _ in
            diagnostics.finish()
            exited.fulfill()
        }

        try child.run()
        diagnostics.start()
        try await Task.sleep(for: .milliseconds(50))
        diagnostics.close()
        await fulfillment(of: [exited], timeout: 3)
        guard !child.isRunning else {
            _ = Darwin.kill(child.processIdentifier, SIGKILL)
            XCTFail("continuous output child did not stop after its pipe closed")
            return
        }
        diagnostics.close()
    }

    @MainActor
    func testDegradedRecorderShowsRetryGuidanceAndClearsAfterReconnect() {
        let bridge = RecoveryPresentationBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let diagnostic = "phase=restart-exhausted error=socket-readiness-timeout /private/secret"

        bridge.emitConnection(.degraded(diagnostic))

        XCTAssertEqual(model.status, "Recorder unavailable")
        // The known kind becomes one plain sentence; the raw diagnostic never shows.
        XCTAssertEqual(model.errorMessage, "The recorder took too long to start. Select Retry to reconnect.")
        XCTAssertEqual(model.degradedFailureKind, .socketReadinessTimeout)
        XCTAssertFalse(model.errorMessage?.contains(diagnostic) ?? true)
        XCTAssertFalse(model.errorMessage?.contains("/private") ?? true)

        model.retryConnection()
        bridge.emitConnection(.connecting)
        XCTAssertEqual(model.status, "Starting local recorder…")
        XCTAssertNil(model.errorMessage)
        XCTAssertNil(model.degradedFailureKind)
        XCTAssertEqual(bridge.disconnectCount, 1)
    }

    @MainActor
    func testDegradedRecorderPreservesInterruptedSessionRecoveryInstruction() {
        let bridge = RecoveryPresentationBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        model.recorderSessionInterrupted = true

        bridge.emitConnection(.degraded("phase=restart-exhausted error=secret"))

        XCTAssertEqual(model.status, "Recorder session interrupted — recovery required")
        XCTAssertEqual(model.errorMessage, "Recorder session interrupted — recover it from Recordings.")
    }

    @MainActor
    func testTerminalResetUsesHumanGuidanceWhenConnectionRemainsDegraded() {
        let bridge = RecoveryPresentationBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.degraded("phase=restart-exhausted error=secret"))
        model.applyRuntimeState(.recording)
        model.applyRuntimeState(.idle)

        XCTAssertEqual(model.errorMessage, "Recorder isn’t available. Select Retry to reconnect.")
    }
}

@MainActor
private final class RecoveryPresentationBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var disconnectCount = 0

    func connect() async {}
    func disconnect() { disconnectCount += 1 }
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest,
        value: String,
        accepted: Bool,
        note: String?
    ) async throws {}
    func emitConnection(_ state: ScarecrowBridgeConnectionState) {
        onConnectionState?(state)
    }
}
