import Foundation
import XCTest
@testable import ScarecrowMac

/// Replays `tests/fixtures/live_speaker_deltas.json`, the frames a Python bridge writer sent,
/// through the real client and checks every rebuilt snapshot against the full payload.
final class ScarecrowLiveSpeakerDeltaChainTests: XCTestCase {
    private struct Step {
        let frame: Data
        let isDelta: Bool
        let expected: [String: Any]
    }

    private func steps() throws -> [Step] {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("tests/fixtures/live_speaker_deltas.json")
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        return try XCTUnwrap(fixture["steps"] as? [[String: Any]]).map { step in
            let frame = try XCTUnwrap(step["frame"] as? [String: Any])
            return Step(frame: try JSONSerialization.data(withJSONObject: frame),
                        isDelta: frame["event"] as? String == "live_speakers_delta",
                        expected: try XCTUnwrap(step["expected"] as? [String: Any]))
        }
    }

    private func canonical(_ object: Any) throws -> String {
        String(decoding: try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]), as: UTF8.self)
    }

    func testEveryRebuiltFrameEqualsItsFullSnapshot() throws {
        let steps = try steps()
        XCTAssertTrue(steps.contains(where: \.isDelta))
        var chain = ScarecrowLiveSpeakerDeltaChain()
        for (index, step) in steps.enumerated() {
            let outcome = chain.resolve(step.frame)
            let frame: Data
            switch outcome {
            case .unchanged:
                XCTAssertFalse(step.isDelta, "step \(index)")
                frame = step.frame
            case .rebuilt(let full):
                XCTAssertTrue(step.isDelta, "step \(index)")
                frame = full
            case .mismatch, .dropped:
                return XCTFail("step \(index) did not apply")
            }
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: frame) as? [String: Any])
            XCTAssertEqual(object["event"] as? String, "live_speakers")
            XCTAssertEqual(try canonical(XCTUnwrap(object["payload"])), try canonical(step.expected), "step \(index)")
            let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame))
            XCTAssertEqual(event.liveSpeakers, try ScarecrowLiveSpeakers.decode(step.expected), "step \(index)")
        }
    }

    @MainActor
    func testClientAsksForOneResyncAfterAGapThenWaitsForAFullFrame() throws {
        let steps = try steps()
        let lost = try XCTUnwrap(steps.firstIndex(where: \.isDelta))
        let healed = try XCTUnwrap(steps.indices.first { $0 > lost && !steps[$0].isDelta })
        XCTAssertGreaterThan(healed, lost + 2, "the gap must span more than one delta")
        let client = ScarecrowBridgeClient(socketPath: "/synthetic-unused.sock", bridgeCommand: [],
                                           environment: [:], maximumRestarts: 0, ownerToken: "synthetic")
        var delivered: [String] = []
        client.onEvent = { event in
            if let speakers = event.liveSpeakers {
                delivered.append("\(speakers.sessionID ?? "")#\(speakers.assignments.count)")
            } else {
                delivered.append(event.name)
            }
        }
        for (index, step) in steps.enumerated() where index != lost {
            XCTAssertTrue(try client.consume(step.frame))
        }
        let expected = steps.indices.filter { $0 != lost }.compactMap { index -> String? in
            if index > lost && index < healed { return index == lost + 1 ? "live_speakers_resync" : nil }
            let assignments = steps[index].expected["assignments"] as? [String: Any] ?? [:]
            return "\(steps[index].expected["session_id"] as? String ?? "")#\(assignments.count)"
        }
        XCTAssertEqual(delivered, expected)
    }

    func testHelloOptsInToDeltas() throws {
        let hello = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.hello()) as? [String: Any])
        XCTAssertEqual(hello["capabilities"] as? [String], ["live_speaker_deltas_v1"])
    }
}
