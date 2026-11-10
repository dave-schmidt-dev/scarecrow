import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
extension ScarecrowMacTests {
    func testTranscriptDeliveryProbeEmitsContentFreeTimingDiagnosticsAcrossApplyAndSwiftUIObservation() throws {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        defer { ScarecrowLog.shared.replaceSinks([]) }

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        // 1. Emit transcript event with timestamp 200ms in the past
        let eventTimestamp = Date().addingTimeInterval(-0.200)
        let textContent = "classified-conversation-line"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: textContent, source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 1.0, decision: nil,
            timestamp: eventTimestamp))

        let applyRecords = sink.drain()
        let applyRecord = applyRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=apply") }
        XCTAssertNotNil(applyRecord, "Transcript apply must emit timing diagnostic")
        guard let applyMsg = applyRecord?.message else { return }
        XCTAssertTrue(applyMsg.contains("stage=apply"))
        XCTAssertTrue(applyMsg.contains("age_ms="))
        XCTAssertTrue(applyMsg.contains("duration_ms="))
        XCTAssertFalse(applyMsg.contains(textContent), "Transcript text must not be logged")
        XCTAssertFalse(applyMsg.contains("payload"), "Payload must not be logged")
        let applyAge = try XCTUnwrap(parseDiagnosticField(applyMsg, key: "age_ms"))
        XCTAssertGreaterThanOrEqual(applyAge, 150, "Apply age must be non-zero and bounded")
        XCTAssertLessThanOrEqual(applyAge, 5000, "Apply age must be bounded")
        XCTAssertEqual(model.latestTranscriptEventTimestamp, eventTimestamp)
        XCTAssertEqual(model.earliestUnobservedTranscriptTimestamp, eventTimestamp)
        XCTAssertEqual(model.latestUnobservedTranscriptTimestamp, eventTimestamp)

        // 2. SwiftUI observes the new transcript line count for the first event
        XCTAssertEqual(model.transcriptRows.count, 1)
        XCTAssertEqual(model.transcriptLines.count, 1)
        let observationTime = Date()
        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: observationTime)

        let uiRecords = sink.drain()
        let uiRecord = uiRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=swiftui_line_count") }
        XCTAssertNotNil(uiRecord, "SwiftUI line count observation must emit timing diagnostic")
        guard let uiMsg = uiRecord?.message else { return }
        XCTAssertTrue(uiMsg.contains("stage=swiftui_line_count"))
        XCTAssertTrue(uiMsg.contains("earliest_age_ms="))
        XCTAssertTrue(uiMsg.contains("latest_age_ms="))
        XCTAssertTrue(uiMsg.contains("delta_lines=1"))
        XCTAssertTrue(uiMsg.contains("lines=1"))
        XCTAssertFalse(uiMsg.contains(textContent), "Transcript text must not be logged")
        XCTAssertFalse(uiMsg.contains("payload"), "Payload must not be logged")
        let uiEarliest = try XCTUnwrap(parseDiagnosticField(uiMsg, key: "earliest_age_ms"))
        let uiLatest = try XCTUnwrap(parseDiagnosticField(uiMsg, key: "latest_age_ms"))
        XCTAssertGreaterThanOrEqual(uiEarliest, 150)
        XCTAssertLessThanOrEqual(uiEarliest, 5000)
        XCTAssertEqual(uiEarliest, uiLatest, "Single event observation must have identical earliest and latest ages")
        XCTAssertNil(model.earliestUnobservedTranscriptTimestamp, "Observation must reset pending earliest timestamp")
        XCTAssertNil(model.latestUnobservedTranscriptTimestamp, "Observation must reset pending latest timestamp")

        // 2b. Emit second transcript event in the same five-second bucket (elapsed 2.0 lands in bucket index 0)
        let secondTimestamp = Date().addingTimeInterval(-0.150)
        let secondTextContent = "classified-second-line-same-bucket"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: secondTextContent, source: "sys",
            micLevel: nil, systemLevel: nil, elapsed: 2.0, decision: nil,
            timestamp: secondTimestamp))

        let secondApplyRecords = sink.drain()
        let secondApplyRecord = secondApplyRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=apply") }
        XCTAssertNotNil(secondApplyRecord)
        guard let secondApplyMsg = secondApplyRecord?.message else { return }
        XCTAssertTrue(secondApplyMsg.contains("age_ms="))
        XCTAssertTrue(secondApplyMsg.contains("duration_ms="))
        XCTAssertFalse(secondApplyMsg.contains(secondTextContent), "Transcript text must not be logged")
        XCTAssertFalse(secondApplyMsg.contains("payload"), "Payload must not be logged")
        XCTAssertEqual(model.latestTranscriptEventTimestamp, secondTimestamp)
        XCTAssertEqual(model.earliestUnobservedTranscriptTimestamp, secondTimestamp)
        XCTAssertEqual(model.latestUnobservedTranscriptTimestamp, secondTimestamp)

        // Both events are in the same bucket: row count remains 1 while line count advances to 2
        XCTAssertEqual(model.transcriptRows.count, 1, "Row count must not change when second line is in same bucket")
        XCTAssertEqual(model.transcriptLines.count, 2, "Line count must increment for second line in same bucket")

        let secondObservationTime = Date()
        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: secondObservationTime)

        let secondUiRecords = sink.drain()
        let secondUiRecord = secondUiRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=swiftui_line_count") }
        XCTAssertNotNil(secondUiRecord, "SwiftUI line count observation must emit timing diagnostic for second event in same bucket")
        guard let secondUiMsg = secondUiRecord?.message else { return }
        XCTAssertTrue(secondUiMsg.contains("stage=swiftui_line_count"))
        XCTAssertTrue(secondUiMsg.contains("earliest_age_ms="))
        XCTAssertTrue(secondUiMsg.contains("latest_age_ms="))
        XCTAssertTrue(secondUiMsg.contains("delta_lines=1"))
        XCTAssertTrue(secondUiMsg.contains("lines=2"))
        XCTAssertFalse(secondUiMsg.contains(secondTextContent), "Transcript text must not be logged")
        XCTAssertFalse(secondUiMsg.contains("payload"), "Payload must not be logged")
        let secondEarliest = try XCTUnwrap(parseDiagnosticField(secondUiMsg, key: "earliest_age_ms"))
        let secondLatest = try XCTUnwrap(parseDiagnosticField(secondUiMsg, key: "latest_age_ms"))
        XCTAssertGreaterThanOrEqual(secondEarliest, 100)
        XCTAssertLessThanOrEqual(secondEarliest, 5000)
        XCTAssertEqual(secondEarliest, secondLatest)
        XCTAssertNil(model.earliestUnobservedTranscriptTimestamp)
        XCTAssertNil(model.latestUnobservedTranscriptTimestamp)

        // 3. Test future timestamp clamping
        let futureTimestamp = Date().addingTimeInterval(10.0)
        let futureText = "future text"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: futureText, source: "sys",
            micLevel: nil, systemLevel: nil, elapsed: 6.0, decision: nil,
            timestamp: futureTimestamp))
        let futureApply = sink.drain().first { $0.message.contains("stage=apply") }
        XCTAssertNotNil(futureApply)
        XCTAssertTrue(futureApply?.message.contains("age_ms=0") == true, "Future timestamp must be clamped to 0")
        XCTAssertFalse(futureApply?.message.contains(futureText) == true, "Transcript text must not be logged")
        XCTAssertFalse(futureApply?.message.contains("payload") == true, "Payload must not be logged")

        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: Date())
        let futureUi = sink.drain().first { $0.message.contains("stage=swiftui_line_count") }
        XCTAssertNotNil(futureUi)
        XCTAssertTrue(futureUi?.message.contains("earliest_age_ms=0") == true, "Future timestamp must clamp to 0 in observation")
        XCTAssertTrue(futureUi?.message.contains("latest_age_ms=0") == true, "Future timestamp must clamp to 0 in observation")
        XCTAssertTrue(futureUi?.message.contains("delta_lines=1") == true)
        XCTAssertTrue(futureUi?.message.contains("lines=3") == true)
        XCTAssertFalse(futureUi?.message.contains(futureText) == true, "Transcript text must not be logged")
        XCTAssertFalse(futureUi?.message.contains("payload") == true, "Payload must not be logged")

        // 4. Test absent timestamp safe handling
        let noTsText = "no ts"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: noTsText, source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 7.0, decision: nil,
            timestamp: nil))
        let absentApply = sink.drain().first { $0.message.contains("stage=apply") }
        XCTAssertNotNil(absentApply)
        XCTAssertTrue(absentApply?.message.contains("age_ms=-1") == true, "Absent timestamp must be safely handled as -1")
        XCTAssertFalse(absentApply?.message.contains(noTsText) == true, "Transcript text must not be logged")
        XCTAssertFalse(absentApply?.message.contains("payload") == true, "Payload must not be logged")

        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: Date())
        let absentUi = sink.drain().first { $0.message.contains("stage=swiftui_line_count") }
        XCTAssertNotNil(absentUi)
        XCTAssertTrue(absentUi?.message.contains("earliest_age_ms=-1") == true, "Absent timestamp must be handled safely as -1")
        XCTAssertTrue(absentUi?.message.contains("latest_age_ms=-1") == true, "Absent timestamp must be handled safely as -1")
        XCTAssertTrue(absentUi?.message.contains("delta_lines=1") == true)
        XCTAssertTrue(absentUi?.message.contains("lines=4") == true)
        XCTAssertFalse(absentUi?.message.contains(noTsText) == true, "Transcript text must not be logged")
        XCTAssertFalse(absentUi?.message.contains("payload") == true, "Payload must not be logged")

        // 5. Test meter event avoids timing diagnostic logging
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.8, systemLevel: 0.2, elapsed: 8.0, decision: nil,
            timestamp: Date().addingTimeInterval(-0.500)))
        let meterRecords = sink.drain()
        XCTAssertFalse(meterRecords.contains { $0.message.contains("transcript_delivery") }, "Must avoid per-meter logging")
    }

    func testTranscriptDeliveryProbeCoalescingMultipleLinesReportsOldestAndLatestAges() throws {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        defer { ScarecrowLog.shared.replaceSinks([]) }

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        let anchor = Date()

        // 1. Emit an older transcript event (500ms in the past)
        let olderTimestamp = anchor.addingTimeInterval(-0.500)
        let olderText = "classified-older-speech"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: olderText, source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 1.0, decision: nil,
            timestamp: olderTimestamp))

        // 2. Emit a fresh transcript event (50ms in the past) BEFORE observation occurs
        let freshTimestamp = anchor.addingTimeInterval(-0.050)
        let freshText = "classified-fresh-speech"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: freshText, source: "sys",
            micLevel: nil, systemLevel: nil, elapsed: 2.0, decision: nil,
            timestamp: freshTimestamp))

        // Assert unobserved state before observation
        XCTAssertEqual(model.transcriptLines.count, 2)
        XCTAssertEqual(model.earliestUnobservedTranscriptTimestamp, olderTimestamp)
        XCTAssertEqual(model.latestUnobservedTranscriptTimestamp, freshTimestamp)

        // Clear apply records before observation
        _ = sink.drain()

        // 3. Single observation occurs for both lines
        let observationTime = anchor
        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: observationTime)

        let uiRecords = sink.drain()
        let uiRecord = try XCTUnwrap(uiRecords.first {
            $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=swiftui_line_count")
        })
        let msg = uiRecord.message

        // Verify content-free structure
        XCTAssertTrue(msg.contains("stage=swiftui_line_count"))
        XCTAssertTrue(msg.contains("earliest_age_ms="))
        XCTAssertTrue(msg.contains("latest_age_ms="))
        XCTAssertTrue(msg.contains("delta_lines=2"), "Must report 2 delta lines for coalesced batch")
        XCTAssertTrue(msg.contains("lines=2"))
        XCTAssertFalse(msg.contains(olderText), "Transcript text must not be logged")
        XCTAssertFalse(msg.contains(freshText), "Transcript text must not be logged")
        XCTAssertFalse(msg.contains("payload"), "Payload must not be logged")

        // Assert numeric ages with bounded real clock:
        // Earliest age remains old (~500ms), latest age remains fresh (~50ms)
        let earliestAge = try XCTUnwrap(parseDiagnosticField(msg, key: "earliest_age_ms"))
        let latestAge = try XCTUnwrap(parseDiagnosticField(msg, key: "latest_age_ms"))
        XCTAssertGreaterThanOrEqual(earliestAge, 400, "Earliest age must remain old")
        XCTAssertLessThanOrEqual(earliestAge, 5000, "Earliest age must be bounded")
        XCTAssertGreaterThanOrEqual(latestAge, 20, "Latest age must be non-zero and bounded")
        XCTAssertLessThanOrEqual(latestAge, 350, "Latest age must remain fresh")
        XCTAssertGreaterThan(earliestAge, latestAge, "Oldest delayed line must not be hidden by fresh line")

        // 4. Assert pending tracking is reset on observation
        XCTAssertNil(model.earliestUnobservedTranscriptTimestamp)
        XCTAssertNil(model.latestUnobservedTranscriptTimestamp)
        XCTAssertNil(model.latestTranscriptEventTimestamp)

        // Re-observation without new events reports -1 and delta_lines=0
        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: anchor)
        let emptyUi = try XCTUnwrap(sink.drain().first { $0.message.contains("stage=swiftui_line_count") })
        XCTAssertTrue(emptyUi.message.contains("earliest_age_ms=-1"))
        XCTAssertTrue(emptyUi.message.contains("latest_age_ms=-1"))
        XCTAssertTrue(emptyUi.message.contains("delta_lines=0"))
        XCTAssertTrue(emptyUi.message.contains("lines=2"))

        // 5. Assert session reset clears pending tracking
        bridge.emit(.init(
            name: "transcript", state: .recording, text: "subsequent line", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 3.0, decision: nil,
            timestamp: anchor.addingTimeInterval(-0.100)))
        XCTAssertNotNil(model.earliestUnobservedTranscriptTimestamp)
        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertNil(model.earliestUnobservedTranscriptTimestamp, "Session reset must clear pending tracking")
        XCTAssertNil(model.latestUnobservedTranscriptTimestamp, "Session reset must clear pending tracking")

        // Drain prior transcript and terminal records so meter assertion isolates the meter event
        _ = sink.drain()

        // 6. Meter event must not emit transcript delivery diagnostics
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.5, systemLevel: 0.1, elapsed: 4.0, decision: nil,
            timestamp: anchor.addingTimeInterval(-0.200)))
        let meterLogs = sink.drain()
        XCTAssertFalse(meterLogs.contains { $0.message.contains("transcript_delivery") }, "Must avoid per-meter logging")
    }

    func testTranscriptWithoutTextDoesNotPolluteTheNextAppendedLineTiming() throws {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        defer { ScarecrowLog.shared.replaceSinks([]) }

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        let now = Date()

        bridge.emit(.init(
            name: "transcript", state: .recording, text: nil, source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 1, decision: nil,
            timestamp: now.addingTimeInterval(-10)))
        XCTAssertTrue(sink.drain().contains { $0.message.contains("stage=apply") })
        XCTAssertTrue(model.transcriptLines.isEmpty)

        bridge.emit(.init(
            name: "transcript", state: .recording, text: "valid", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 2, decision: nil,
            timestamp: now.addingTimeInterval(-0.1)))
        _ = sink.drain()
        model.recordTranscriptLineCountObserved(lineCount: model.transcriptLines.count, at: now)

        let observation = try XCTUnwrap(sink.drain().first {
            $0.message.contains("stage=swiftui_line_count")
        })
        XCTAssertTrue(observation.message.contains("delta_lines=1"))
        XCTAssertLessThan(
            try XCTUnwrap(parseDiagnosticField(observation.message, key: "earliest_age_ms")),
            1_000)
    }

    func testTerminalSessionTransitionFlushesBufferedTimingDiagnosticsToFileSink() throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-test-\(UUID().uuidString)", isDirectory: true)
        let fileSink = try ScarecrowFileLogSink(
            directory: tempDir,
            flushThreshold: 1 << 20)
        ScarecrowLog.shared.replaceSinks([fileSink])
        defer {
            ScarecrowLog.shared.replaceSinks([])
            try? FileManager.default.removeItem(at: tempDir)
        }

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        let transcriptText = "classified speech content"
        bridge.emit(.init(
            name: "transcript", state: .recording, text: transcriptText, source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 1.0, decision: nil,
            timestamp: Date().addingTimeInterval(-0.100)))

        // Confirm its timing record is still buffered
        let bufferedContents = try String(contentsOf: fileSink.fileURL, encoding: .utf8)
        XCTAssertFalse(
            bufferedContents.contains("transcript_delivery"),
            "Timing diagnostics must remain buffered in ScarecrowFileLogSink before terminal transition")

        // Emit terminal state
        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        // Confirm the timing record was written
        let writtenContents = try String(contentsOf: fileSink.fileURL, encoding: .utf8)
        XCTAssertTrue(
            writtenContents.contains("transcript_delivery"),
            "Terminal session transition must flush buffered timing diagnostics to disk")
        XCTAssertTrue(
            writtenContents.contains("stage=apply"),
            "Must flush stage=apply timing diagnostic")
        XCTAssertFalse(
            writtenContents.contains(transcriptText),
            "Transcript text must not be written to log")
        XCTAssertFalse(
            writtenContents.contains("payload"),
            "Payload must not be written to log")
    }
}
