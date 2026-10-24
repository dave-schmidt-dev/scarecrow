import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowSpeakerDecisionEvidenceTests: XCTestCase {
    private func decision(kind: String = "speaker", context: String) throws -> ScarecrowBridgeDecisionRequest {
        let frame = #"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"d1","kind":"\#(kind)","prompt":"Name SPEAKER_00 in segment 1","options":["skip"],"context":\#(context)}}"#
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(frame.utf8)))
        return try XCTUnwrap(event.decision)
    }

    func testSpeakerRequestCarriesTalkTimeSourceAndSamples() throws {
        let request = try decision(context: #"{"source":"sys","duration_s":3121.4,"samples":["  Welcome back to ITN540.  ","Open the lab handout."],"prefill":"DrBoateng"}"#)
        let evidence = try XCTUnwrap(request.speakerEvidence)
        XCTAssertEqual(evidence.samples, ["Welcome back to ITN540.", "Open the lab handout."])
        XCTAssertEqual(evidence.summaryLabel, "52 min of speech · System")
        XCTAssertEqual(request.prefill, "DrBoateng")
    }

    func testShortMicSpeakerShowsSeconds() throws {
        let evidence = try XCTUnwrap(try decision(context: #"{"source":"mic","duration_s":12.6,"samples":[]}"#).speakerEvidence)
        XCTAssertEqual(evidence.summaryLabel, "13 s of speech · Mic")
        XCTAssertEqual(evidence.samples, [])
    }

    func testSamplesAreFilteredCappedAndTruncated() throws {
        let long = String(repeating: "a", count: ScarecrowSpeakerDecisionEvidence.maxSampleCharacters + 50)
        let request = try decision(context: #"{"samples":["", "   ", 7, null, "one", "\#(long)", "three", "four"]}"#)
        let evidence = try XCTUnwrap(request.speakerEvidence)
        XCTAssertEqual(evidence.samples.count, ScarecrowSpeakerDecisionEvidence.maxSamples)
        XCTAssertEqual(evidence.samples[0], "one")
        XCTAssertEqual(evidence.samples[1].count, ScarecrowSpeakerDecisionEvidence.maxSampleCharacters)
        XCTAssertEqual(evidence.samples[2], "three")
        XCTAssertNil(evidence.summaryLabel)
    }

    func testInvalidDurationAndUnknownSourceShowNoSummary() throws {
        for duration in ["0", "-4", "\"52\"", "null"] {
            let request = try decision(context: #"{"source":"unknown","duration_s":\#(duration),"samples":["hi"]}"#)
            XCTAssertNil(request.speakerEvidence?.summaryLabel, duration)
            XCTAssertEqual(request.speakerEvidence?.samples, ["hi"], duration)
        }
    }

    func testNoEvidenceWithoutContentOrForOtherKinds() throws {
        XCTAssertNil(try decision(context: #"{"source":"unknown","duration_s":0,"samples":[]}"#).speakerEvidence)
        XCTAssertNil(try decision(context: "{}").speakerEvidence)
        XCTAssertNil(try decision(kind: "summary", context: #"{"source":"sys","duration_s":60,"samples":["hi"]}"#).speakerEvidence)
    }
}
