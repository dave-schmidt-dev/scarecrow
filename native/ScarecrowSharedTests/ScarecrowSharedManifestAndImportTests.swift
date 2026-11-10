import Foundation
import XCTest
@testable import ScarecrowShared

extension ScarecrowSharedTests {
    func testDeterministicNamesAndCanonicalManifest() throws {
        // Test v2 manifest (with events)
        let madeV2 = try SessionManifestDocument.make(
            sessionID: "session-v2",
            chunkSHA256: String(repeating: "a", count: 64),
            chunkBytes: 1024,
            eventsSHA256: String(repeating: "e", count: 64),
            eventsBytes: 256,
            createdAt: Date(timeIntervalSince1970: 0)
        )

        XCTAssertEqual(ScarecrowRecordNames.manifest(sessionID: "session-v2"), "manifest-session-v2")
        XCTAssertEqual(madeV2.manifestDigest.count, 64)
        XCTAssertEqual(madeV2.document.v, 2)
        XCTAssertEqual(
            madeV2.document.chunkRecordName,
            "chunk-session-v2-\(madeV2.manifestDigest.prefix(16))-0"
        )
        XCTAssertEqual(
            madeV2.document.eventsRecordName,
            "events-session-v2-\(madeV2.manifestDigest.prefix(16))"
        )
        XCTAssertEqual(try madeV2.document.validatedManifestDigest(), madeV2.manifestDigest)

        let dataV2 = try madeV2.document.canonicalData()
        XCTAssertEqual(try SessionManifestDocument.decodeCanonical(dataV2), madeV2.document)
        let jsonV2 = try XCTUnwrap(String(data: dataV2, encoding: .utf8))
        XCTAssertTrue(jsonV2.contains("\"v\":2"))
        XCTAssertTrue(jsonV2.contains("\"sample_rate\":16000"))
        XCTAssertTrue(jsonV2.contains("\"channel_count\":1"))
        XCTAssertTrue(jsonV2.contains("\"pcm_encoding\":\"wav-lpcm-16000-mono-int16-le\""))
        XCTAssertTrue(jsonV2.contains("\"events_bytes\":256"))

        // Test v1 manifest (legacy audio-only)
        let madeV1 = try SessionManifestDocument.make(
            sessionID: "session-v1",
            chunkSHA256: String(repeating: "b", count: 64),
            chunkBytes: 512,
            createdAt: Date(timeIntervalSince1970: 0)
        )
        XCTAssertEqual(madeV1.document.v, 1)
        XCTAssertNil(madeV1.document.eventsRecordName)
        XCTAssertEqual(try madeV1.document.validatedManifestDigest(), madeV1.manifestDigest)
    }

    func testCanonicalJSONLEventsAssetAndCounts() throws {
        let timestamp = Date(timeIntervalSince1970: 1000)
        let events = [
            ScarecrowSessionEvent.note(text: "User note", timestamp: timestamp, id: "note-1"),
            ScarecrowSessionEvent.context(text: "Safari context", key: "browser", timestamp: timestamp, id: "ctx-1"),
            ScarecrowSessionEvent.task(text: "Follow up with team", completed: false, timestamp: timestamp, id: "task-1"),
            ScarecrowSessionEvent.speakerHint(label: "SPEAKER_00", name: "Alice", timestamp: timestamp, id: "spk-1"),
            ScarecrowSessionEvent.lifecycle(event: "recording_started", timestamp: timestamp, id: "life-1"),
            ScarecrowSessionEvent.lifecycle(event: "recording_stopped", timestamp: timestamp, id: "life-2")
        ]

        let asset = ScarecrowEventsAsset(events: events)
        let jsonlData = try asset.canonicalJSONLData()
        let jsonlString = String(decoding: jsonlData, as: UTF8.self)

        let lines = jsonlString.split(separator: "\n")
        XCTAssertEqual(lines.count, 6)

        let decodedAsset = try ScarecrowEventsAsset.decodeCanonicalJSONL(jsonlData)
        XCTAssertEqual(decodedAsset.events.count, 6)
        XCTAssertEqual(decodedAsset.events[0].id, "note-1")
        XCTAssertEqual(decodedAsset.events[0].kind, .note)
        XCTAssertEqual(decodedAsset.events[0].text, "User note")

        let counts = decodedAsset.eventCounts()
        XCTAssertEqual(counts["note"], 1)
        XCTAssertEqual(counts["context"], 1)
        XCTAssertEqual(counts["task"], 1)
        XCTAssertEqual(counts["speaker_hint"], 1)
        XCTAssertEqual(counts["lifecycle"], 2)

        let digest = try asset.sha256()
        XCTAssertEqual(digest.count, 64)
    }

    func testCanonicalEventJSONLUsesRawUnicodeAndIntegralStringMetadata() throws {
        let event = ScarecrowSessionEvent.transcriptSegment(
            text: "Héllo 😀\n\t\u{0001}",
            rangeStartMilliseconds: 12,
            rangeEndMilliseconds: 42,
            captureOffsetMilliseconds: 9,
            commitSequence: 7,
            sourceID: "  mic-main  ",
            timestamp: Date(timeIntervalSince1970: 1_000),
            id: "transcript-1")
        let data = try ScarecrowEventsAsset(events: [event]).canonicalJSONLData()
        let expected = #"{"id":"transcript-1","kind":"transcript_segment","metadata":{"annotation_source_id":"  mic-main  ","capture_offset_ms":"9","commit_sequence":"7","range_end_ms":"42","range_start_ms":"12"},"text":"Héllo 😀\n\t\u0001","timestamp":"1970-01-01T00:16:40Z"}"# + "\n"
        XCTAssertEqual(String(decoding: data, as: UTF8.self), expected)
        XCTAssertFalse(String(decoding: data, as: UTF8.self).contains("\\u00e9"))

        let decoded = try ScarecrowEventsAsset.decodeCanonicalJSONL(data)
        XCTAssertEqual(decoded.events, [
            .init(
                id: "transcript-1",
                kind: .transcriptSegment,
                timestamp: Date(timeIntervalSince1970: 1_000),
                text: "Héllo 😀\n\t\u{0001}",
                metadata: [
                    "annotation_source_id": "mic-main",
                    "capture_offset_ms": "9",
                    "commit_sequence": "7",
                    "range_end_ms": "42",
                    "range_start_ms": "12",
                ]),
        ])
    }

    func testLegacyElapsedOverflowIsRejectedNotTrapped() throws {
        let row = #"{"type":"transcript","text":"hi","elapsed":\#(Int.max)}"#
        XCTAssertThrowsError(try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(row.utf8))) { error in
            XCTAssertEqual(error as? ScarecrowEventDecodingError, .invalidMetadata("elapsed"))
        }
        let valid = #"{"type":"transcript","text":"hi","elapsed":3}"#
        let asset = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(valid.utf8))
        XCTAssertEqual(
            asset.events.first?.metadata?[ScarecrowEventMetadataKey.captureOffsetMilliseconds], "3000")
    }

    func testLegacyProjectionKeepsCanonicalIdentitySeparate() throws {
        let started = Date(timeIntervalSince1970: 1_000)
        let asset = ScarecrowEventsAsset(events: [
            .lifecycle(event: "recording_started", timestamp: started, id: "start"),
            .context(text: "Weekly sync", key: "recording_name", timestamp: started, id: "title"),
            .transcriptSegment(
                text: "hello phone",
                rangeStartMilliseconds: 1_000,
                rangeEndMilliseconds: 4_500,
                captureOffsetMilliseconds: 1_000,
                commitSequence: 1,
                timestamp: started,
                id: "speech"),
            .speakerHint(label: "SPEAKER_00", name: "Ada", timestamp: started, id: "hint"),
            .lifecycle(
                event: "transcript_coverage_gap",
                metadata: [
                    ScarecrowEventMetadataKey.rangeStartMilliseconds: "4500",
                    ScarecrowEventMetadataKey.rangeEndMilliseconds: "6000",
                ],
                timestamp: started,
                id: "gap"),
            .lifecycle(event: "recording_stopped", timestamp: started, id: "stop"),
        ])
        let canonical = try asset.canonicalJSONLData()
        let legacy = try asset.legacyTranscriptJSONL(sessionDirectory: "2026-08-24_phone")
        let rows = try legacy.split(separator: 0x0A).filter { !$0.isEmpty }.map {
            try JSONSerialization.jsonObject(with: Data($0)) as! [String: Any]
        }

        XCTAssertNotEqual(canonical, legacy)
        XCTAssertTrue(rows.contains { $0["type"] as? String == "session_start" })
        XCTAssertTrue(rows.contains { ($0["source"] as? String) == "mic" })
        XCTAssertFalse(rows.contains { ($0["tag"] as? String) == "SPEAKERS" })
        XCTAssertTrue(rows.contains { ($0["text"] as? String) == "Phone speaker hint: Ada" })
        XCTAssertTrue(rows.contains { ($0["text"] as? String) == "Transcript coverage unavailable from 4500ms to 6000ms." })
        XCTAssertTrue(rows.contains { $0["type"] as? String == "session_metrics" && ($0["elapsed"] as? Int) == 6 })
    }

    func testEventDecoderImportsLegacyRowsSkipsUnknownKindsAndKeepsFixedCounts() throws {
        let legacy = #"{"schema_version":1,"text":"hello","type":"transcript"}"#
        let future = #"{"id":"future-1","kind":"future_annotation","timestamp":"1970-01-01T00:00:00Z"}"#
        let asset = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data("\(legacy)\n\(future)\n".utf8))
        XCTAssertEqual(asset.events.count, 1)
        XCTAssertEqual(asset.events[0].kind, .transcriptSegment)
        XCTAssertEqual(asset.events[0].text, "hello")
        XCTAssertEqual(asset.eventCounts(), [
            "context": 0,
            "lifecycle": 0,
            "note": 0,
            "speaker_hint": 0,
            "task": 0,
            "transcript_segment": 1,
        ])
    }

    func testEventDecoderRejectsUnboundedAnnotationSourceIDs() throws {
        for sourceID in ["   ", String(repeating: "a", count: 129)] {
            let event = ScarecrowSessionEvent(
                id: "source-test",
                kind: .note,
                timestamp: Date(timeIntervalSince1970: 0),
                text: "note",
                metadata: ["annotation_source_id": sourceID])
            let data = try ScarecrowEventsAsset(events: [event]).canonicalJSONLData()
            XCTAssertThrowsError(try ScarecrowEventsAsset.decodeCanonicalJSONL(data)) {
                XCTAssertEqual($0 as? ScarecrowEventDecodingError, .invalidAnnotationSourceID)
            }
        }
    }

    func testDeterministicPhoneImportReceipt() throws {
        let receipt = PhoneImportReceipt(
            sessionID: "session-receipt-01",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            eventsSHA256: String(repeating: "3", count: 64),
            audioByteCount: 16000,
            eventsByteCount: 500,
            importedAt: Date(timeIntervalSince1970: 500),
            eventCounts: ["note": 2, "task": 1, "context": 1, "speaker_hint": 1, "lifecycle": 2],
            status: "imported"
        )

        let canonicalData = try receipt.canonicalData()
        let decoded = try PhoneImportReceipt.decodeCanonical(canonicalData)
        XCTAssertEqual(decoded, receipt)
        XCTAssertEqual(receipt.eventCounts.count, ScarecrowEventKind.allCases.count)
        XCTAssertEqual(receipt.eventCounts["transcript_segment"], 0)

        let digest = try receipt.receiptDigest()
        XCTAssertEqual(digest.count, 64)
    }

    func testPhoneImportReceiptValidationSuccessAndMismatches() throws {
        let receipt = PhoneImportReceipt(
            sessionID: "valid-session",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            eventsSHA256: String(repeating: "3", count: 64),
            audioByteCount: 16000,
            eventsByteCount: 500,
            importedAt: Date(timeIntervalSince1970: 100),
            eventCounts: ["note": 1],
            status: "imported"
        )

        // Exact match succeeds
        XCTAssertNoThrow(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "3", count: 64),
                expectedEventsByteCount: 500
            )
        )

        // Session ID mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "other-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Manifest digest mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "9", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Audio SHA mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "9", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Audio byte count mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 999
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Events SHA mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "9", count: 64),
                expectedEventsByteCount: 500
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Events byte count mismatch
        XCTAssertThrowsError(
            try receipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000,
                expectedEventsSHA256: String(repeating: "3", count: 64),
                expectedEventsByteCount: 999
            )
        ) { error in
            guard case ScarecrowCloudError.receiptMismatch = error else {
                return XCTFail("Expected receiptMismatch but got \(error)")
            }
        }

        // Invalid status
        let badStatusReceipt = PhoneImportReceipt(
            sessionID: "valid-session",
            manifestDigest: String(repeating: "1", count: 64),
            audioSHA256: String(repeating: "2", count: 64),
            audioByteCount: 16000,
            importedAt: Date(timeIntervalSince1970: 100),
            eventCounts: [:],
            status: "failed"
        )
        XCTAssertThrowsError(
            try badStatusReceipt.validate(
                expectedSessionID: "valid-session",
                expectedManifestDigest: String(repeating: "1", count: 64),
                expectedAudioSHA256: String(repeating: "2", count: 64),
                expectedAudioByteCount: 16000
            )
        ) { error in
            guard case ScarecrowCloudError.invalidRecord = error else {
                return XCTFail("Expected invalidRecord but got \(error)")
            }
        }
    }
}
