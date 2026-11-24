import Foundation
import XCTest
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared

final class ScarecrowPhoneResultGoldenConsumerTests: XCTestCase {
    private static var sourceRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }

    func testMacResultGoldenBytesDecodeAndFollowSharedRevisionRules() throws {
        let fixtureURL = Self.sourceRoot.appendingPathComponent(
            "tests/fixtures/nearby_result_roundtrip_v1.json")
        let bytes = try Data(contentsOf: fixtureURL)
        let content = try ScarecrowNearbyResultContent.decodeCanonical(bytes)
        XCTAssertEqual(try content.canonicalData(), bytes)
        XCTAssertEqual(content.source.pairID, "11111111-1111-4111-8111-111111111111")
        XCTAssertEqual(content.source.sessionID, "00000000-0000-4000-8000-0000000000e2")
        XCTAssertEqual(content.source.manifestDigest, String(repeating: "a", count: 64))
        XCTAssertEqual(content.summary?.text, "Synthetic Mac summary: the team agreed on a paper crane.")
        XCTAssertEqual(content.summary?.currency, .current)
        XCTAssertEqual(content.labels.count, 1)
        XCTAssertEqual(content.labels.first?.entryID, "speech-1")
        let localID = "local_69baa0a5b22eb1b5f4a7957c"
        XCTAssertEqual(content.labels.first?.speaker, .recordingLocal(id: localID))

        let line = ScarecrowSavedTranscriptLine(id: "speech-1", text: "Café 雪", seekability: .untimed)
        let localNumbers = ScarecrowPhoneResultSpeakerDisplay.localSpeakerNumbers(
            lines: [line], labels: content.labels)
        let caption = ScarecrowPhoneResultSpeakerDisplay.caption(
            for: try XCTUnwrap(content.labels.first?.speaker),
            localSpeakerNumbers: localNumbers)
        XCTAssertEqual(caption, "Speaker 1 · anonymous")
        XCTAssertEqual(localNumbers[localID], 1)
        XCTAssertFalse(caption.contains(localID), "opaque local identity must stay out of the phone label")

        let payload = try ScarecrowNearbyResultPayload(content: content, revision: 4)
        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        for chunk in payload.chunks {
            try assembler.append(chunk)
        }
        let received = try assembler.finish()
        XCTAssertEqual(received, content)

        let current = ScarecrowNearbyResultSnapshot(
            revision: payload.header.revision,
            contentDigest: payload.header.contentDigest,
            content: received)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: nil,
                storedContentDigest: nil,
                incoming: current),
            .accept)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: 5,
                storedContentDigest: current.contentDigest,
                incoming: current),
            .stale)
    }
}
