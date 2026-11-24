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

    func testQuoteAudioPreservesPositionsAndRejectsUnsafeOrWrongSourceFiles() throws {
        let clip = #"{"kind":"quote","ranges":[{"file":"audio_sys_seg2.flac","start_s":1.25,"end_s":2.5,"duration_s":10,"byte_count":2000,"modified_s":1000}]}"#
        let context = #"{"recording_id":"synthetic","source":"sys","samples":["","first","second"],"sample_audio":[null,\#(clip),null]}"#
        let evidence = try XCTUnwrap(try decision(context: context).speakerEvidence)
        XCTAssertEqual(evidence.recordingID, "synthetic")
        XCTAssertEqual(evidence.samples, ["first", "second"])
        XCTAssertEqual(evidence.sampleAudio.count, 2)
        XCTAssertEqual(evidence.sampleAudio[0]?.ranges.first?.start, 1.25)
        XCTAssertNil(evidence.sampleAudio[1])
        for name in ["../audio_sys.wav", "/audio_sys.wav", "audio.wav"] {
            let bad = context.replacingOccurrences(of: "audio_sys_seg2.flac", with: name)
            XCTAssertNil(try decision(context: bad).speakerEvidence?.sampleAudio[0])
        }
        let invalidEnd = context.replacingOccurrences(of: #""end_s":2.5"#, with: #""end_s":20"#)
        XCTAssertNil(try decision(context: invalidEnd).speakerEvidence?.sampleAudio[0])
    }

    func testTranscriptSeekDecoderBindsEntryDigestAndExactAssetMetadata() throws {
        let digest = String(repeating: "a", count: 64)
        let audioDigest = String(repeating: "b", count: 64)
        let modified = Int64(1_700_000_000_123_456_789)
        let range: [String: Any] = [
            "audio_asset_id": "audio_sys_seg2", "file": "audio_sys_seg2.flac",
            "start_frame": 1_600, "end_frame": 3_200, "sample_rate": 16_000,
            "asset_frames": 8_000, "audio_sha256": audioDigest,
            "byte_count": 4_096, "modified_ns": modified,
        ]
        let seek: [String: Any] = [
            "status": "seekable", "entry_id": "entry-1", "source_digest": digest,
            "source": "sys", "precision": "stt_chunk", "ranges": [range],
        ]
        func decode(_ audioSeek: [String: Any]) -> ScarecrowRecordingEntry? {
            ScarecrowRecordingEntry.fromDictionary([
                "entry_id": "entry-1", "line_index": 0, "source_digest": digest,
                "entry_type": "transcript", "source": "sys", "elapsed": 9.0,
                "text": "imported words", "audio_seek": audioSeek,
            ])
        }
        let entry = try XCTUnwrap(decode(seek))
        XCTAssertEqual(entry.audioSeek?.status, .seekable)
        XCTAssertEqual(entry.audioSeek?.precision, .sttChunk)
        XCTAssertEqual(try XCTUnwrap(entry.audioSeek?.ranges.first?.startSeconds), 0.1, accuracy: 1e-9)
        XCTAssertEqual(entry.audioSeek?.ranges.first?.modifiedNanoseconds, modified)
        XCTAssertTrue(try XCTUnwrap(entry.audioSeek).isApproximate)

        var staleEntry = seek; staleEntry["entry_id"] = "other"
        var staleDigest = seek; staleDigest["source_digest"] = String(repeating: "c", count: 64)
        var badRange = range; badRange["file"] = "../audio_sys_seg2.flac"
        var unsafeAsset = seek; unsafeAsset["ranges"] = [badRange]
        var unavailableWithRange = seek; unavailableWithRange["status"] = "unavailable"
        unavailableWithRange["reason"] = "missing_map"
        var unavailableNoReason = seek; unavailableNoReason["status"] = "unavailable"
        unavailableNoReason["ranges"] = []; unavailableNoReason["reason"] = ""
        for invalidSeek in [staleEntry, staleDigest, unsafeAsset,
                            unavailableWithRange, unavailableNoReason] {
            let retainedTranscript = try XCTUnwrap(decode(invalidSeek))
            XCTAssertEqual(retainedTranscript.text, "imported words")
            XCTAssertNil(retainedTranscript.audioSeek,
                         "Invalid replay metadata must be dropped without hiding transcript text")
        }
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

    func testTwoPeopleCandidatesAreBoundAndSplitAtWhitespaceWordIndex() throws {
        let source = String(repeating: "a", count: 64)
        let digest = String(repeating: "b", count: 64)
        let frame = #"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"d2","kind":"speaker","prompt":"Two people?","options":["skip"],"context":{"expected_revision":7,"expected_source_sha256":"\#(source)","split_candidates":[{"entry_id":"entry1","source_digest":"\#(digest)","text":"hello there","words":["hello","there"]},{"entry_id":"entry2","source_digest":"\#(digest)","text":"good morning","words":["good","morning"]}]}}}"#
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(frame.utf8)))
        let evidence = try XCTUnwrap(event.decision?.speakerEvidence)
        XCTAssertTrue(evidence.supportsTwoPeople)
        XCTAssertEqual(evidence.expectedRevision, 7)
        XCTAssertEqual(evidence.splitCandidates.map(\.entryID), ["entry1", "entry2"])

        let assignments = [
            ScarecrowTwoPeopleCandidateDraft(candidate: evidence.splitCandidates[0], assignment: .split, boundary: 1),
            ScarecrowTwoPeopleCandidateDraft(candidate: evidence.splitCandidates[1], assignment: .second),
        ]
        let answer = try XCTUnwrap(ScarecrowSpeakerSplitDecision(evidence: evidence,
            firstName: "Avery", secondName: "Riley", assignments: assignments))
        let value = try XCTUnwrap(answer.wireValue)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(value.utf8)) as? [String: Any])
        XCTAssertEqual(object["action"] as? String, "two_people")
        XCTAssertEqual(object["expected_revision"] as? Int, 7)
        XCTAssertEqual(object["expected_source_sha256"] as? String, source)
        let items = try XCTUnwrap(object["items"] as? [[String: Any]])
        XCTAssertEqual(items[0]["at_words"] as? [Int], [1])
        XCTAssertEqual(items[0]["speakers"] as? [String], ["Avery", "Riley"])
        XCTAssertEqual(items[1]["at_words"] as? [Int], [])
        XCTAssertEqual(items[1]["speakers"] as? [String], ["Riley"])
    }

    func testMalformedCandidatesDoNotEnableTwoPeople() throws {
        let source = String(repeating: "a", count: 64)
        let digest = String(repeating: "b", count: 64)
        let context = #"{"expected_revision":1,"expected_source_sha256":"\#(source)","split_candidates":[{"entry_id":"entry1","source_digest":"\#(digest)","text":"hello there","words":["hello"]}]}"#
        XCTAssertNil(try decision(context: context).speakerEvidence,
                     "Malformed candidates must not surface a two-person decision")
    }

    func testNegativeRevisionDoesNotEnableTwoPeople() throws {
        let source = String(repeating: "a", count: 64)
        let digest = String(repeating: "b", count: 64)
        let context = #"{"expected_revision":-1,"expected_source_sha256":"\#(source)","split_candidates":[{"entry_id":"entry1","source_digest":"\#(digest)","text":"hello there","words":["hello","there"]}]}"#
        let evidence = try XCTUnwrap(try decision(context: context).speakerEvidence)
        XCTAssertFalse(evidence.supportsTwoPeople)
        XCTAssertNil(ScarecrowSpeakerSplitDecision(evidence: evidence, firstName: "Avery",
            secondName: "Riley", assignments: [ScarecrowTwoPeopleCandidateDraft(candidate: evidence.splitCandidates[0])]))
    }
}
