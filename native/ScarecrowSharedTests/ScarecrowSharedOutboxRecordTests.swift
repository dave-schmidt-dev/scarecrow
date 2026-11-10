import Foundation
import XCTest
@testable import ScarecrowShared

extension ScarecrowSharedTests {
    func testNearbyHeaderRejectsMalformedAndAggregateOverLimitDeclarations() throws {
        let record = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000002",
            createdAt: Date(timeIntervalSince1970: 1),
            audioByteCount: 1,
            audioSHA256: String(repeating: "a", count: 64),
            eventsFileName: "iphone_events.jsonl",
            eventsByteCount: 1,
            eventsSHA256: String(repeating: "b", count: 64),
            manifestDigest: String(repeating: "c", count: 64))
        let valid = try ScarecrowNearbyPackageHeader(record: record)
        try valid.validate()
        var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(valid)) as? [String: Any])
        json["audioBytes"] = ScarecrowNearbyConstants.maximumAudioBytes + 1
        let malformed = try JSONDecoder().decode(
            ScarecrowNearbyPackageHeader.self,
            from: JSONSerialization.data(withJSONObject: json))
        XCTAssertThrowsError(try malformed.validate())

        json["audioBytes"] = ScarecrowNearbyConstants.maximumAudioBytes
        json["eventsBytes"] = ScarecrowNearbyConstants.maximumEventsBytes
        let aggregate = try JSONDecoder().decode(
            ScarecrowNearbyPackageHeader.self,
            from: JSONSerialization.data(withJSONObject: json))
        XCTAssertThrowsError(try aggregate.validate())
    }

    func testOutboxRecordSerializationAndDefaults() throws {
        let record = ScarecrowOutboxRecord(
            sessionID: "sess-outbox-01",
            createdAt: Date(timeIntervalSince1970: 500),
            audioFileName: "audio.wav",
            audioByteCount: 32000,
            audioSHA256: String(repeating: "a", count: 64),
            eventsFileName: "iphone_events.jsonl",
            eventsByteCount: 128,
            eventsSHA256: String(repeating: "e", count: 64),
            manifestDigest: String(repeating: "m", count: 64),
            state: .queued,
            lastError: nil,
            retryCount: 0,
            updatedAt: Date(timeIntervalSince1970: 500),
            isMarkedIncomplete: false
        )

        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(record)

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let decoded = try decoder.decode(ScarecrowOutboxRecord.self, from: data)

        XCTAssertEqual(decoded, record)
        XCTAssertEqual(decoded.id, "sess-outbox-01")
        XCTAssertEqual(decoded.sessionID, "sess-outbox-01")
        XCTAssertEqual(decoded.audioByteCount, 32000)
        XCTAssertEqual(decoded.eventsByteCount, 128)
        XCTAssertEqual(decoded.state, .queued)
        XCTAssertFalse(decoded.isMarkedIncomplete)

        // Test all states
        for state in ScarecrowOutboxPackageState.allCases {
            var r = record
            r.state = state
            let d = try encoder.encode(r)
            let dec = try decoder.decode(ScarecrowOutboxRecord.self, from: d)
            XCTAssertEqual(dec.state, state)
        }
    }
}
