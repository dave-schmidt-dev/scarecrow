import Foundation
@testable import ScarecrowMac
import XCTest

@MainActor
private final class PriorContextFakeBridge: ScarecrowBridgeServing {
    struct Call {
        let name: String
        let payload: [String: Any]
        let requestID: String
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [Call] = []
    var response = ScarecrowRecordingDocumentResponse(
        requestID: "", command: "prior_context", ok: true, state: "stopped", payload: [:])

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any],
                             requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(.init(name: name, payload: payload, requestID: requestID))
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: response.command, ok: response.ok,
            state: response.state, payloadData: response.payloadData,
            errorCode: response.errorCode, error: response.error)
    }
}

@MainActor
final class ScarecrowBridgePriorContextTests: XCTestCase {
    private let recordingKey = "rk:" + String(repeating: "a", count: 64)
    private let targetKey = "rk:" + String(repeating: "b", count: 64)

    func testUnsupportedPeerReceivesNoRequestAndSupportedCallRetainsIdentity() async throws {
        let bridge = PriorContextFakeBridge()
        let unsupported = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: false)
        do {
            _ = try await unsupported.suggest(address: nil, limit: 3)
            XCTFail("Unsupported capability must fail closed")
        } catch { }
        XCTAssertTrue(bridge.calls.isEmpty)

        bridge.response = response(payload: [
            "recording_key": recordingKey,
            "suggestions": [[
                "target_key": targetKey, "title": "Launch budget review", "date": "2026-10-10",
                "address": "2026-10-10_09-00-00_launch-budget", "score": 0.62,
                "families": ["participants", "title", "transcript"],
            ]],
            "complete": false,
        ])
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        let result = try await service.suggest(address: "current", limit: 3)
        XCTAssertEqual(result.recordingKey, recordingKey)
        XCTAssertEqual(result.suggestions.map(\.targetKey), [targetKey])
        XCTAssertFalse(result.complete)
        XCTAssertEqual(bridge.calls.count, 1)
        XCTAssertEqual(bridge.calls[0].name, "prior_context")
        XCTAssertEqual(bridge.calls[0].payload["action"] as? String, "suggest")
        XCTAssertEqual(bridge.calls[0].payload["address"] as? String, "current")
    }

    func testMutationEchoesExpectedIdentityForLiveAndSavedActions() async throws {
        let bridge = PriorContextFakeBridge()
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        let candidate = ScarecrowPriorContextCandidate(
            targetKey: targetKey, title: "Launch budget review", date: "2026-10-10",
            address: "earlier", score: 0.62, families: ["title"])
        let wireLink: [String: Any] = [
            "target_key": targetKey, "state": "confirmed", "title": "Launch budget review",
            "date": "2026-10-10", "address": "earlier", "available": true,
            "decided_at": "2026-10-20T14:03:11Z",
        ]
        bridge.response = response(payload: ["recording_key": recordingKey, "links": [wireLink]])
        let listed = try await service.list(address: "current")
        XCTAssertEqual(listed.recordingKey, recordingKey)
        XCTAssertEqual(listed.links.first?.decidedAt, "2026-10-20T14:03:11Z")

        bridge.response = response(payload: [
            "recording_key": recordingKey,
            "link": wireLink,
        ])

        let live = try await service.decide(address: nil, expectedRecordingKey: recordingKey,
                                            candidate: candidate, state: .confirmed)
        XCTAssertEqual(live.recordingKey, recordingKey)
        XCTAssertNil(bridge.calls.last?.payload["address"])
        XCTAssertEqual(bridge.calls.last?.payload["expected_recording_key"] as? String, recordingKey)

        var removedLink = wireLink
        removedLink["state"] = "removed"
        bridge.response = response(payload: ["recording_key": recordingKey, "link": removedLink])
        let removed = try await service.remove(address: "current", expectedRecordingKey: recordingKey,
                                               targetKey: targetKey)
        XCTAssertEqual(removed.link.state, .removed)
        XCTAssertEqual(bridge.calls.last?.payload["address"] as? String, "current")
        XCTAssertEqual(bridge.calls.last?.payload["expected_recording_key"] as? String, recordingKey)
    }

    func testStrictPayloadShapeAndMutationIdentityMismatchAreRejected() async throws {
        let bridge = PriorContextFakeBridge()
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        bridge.response = response(payload: [
            "recording_key": recordingKey,
            "suggestions": [],
            "complete": true,
            "unexpected": "extra",
        ])
        do {
            _ = try await service.suggest(address: nil, limit: 3)
            XCTFail("Unexpected response fields must be rejected")
        } catch { }

        let candidate = ScarecrowPriorContextCandidate(
            targetKey: targetKey, title: "T", date: "", address: "earlier")
        bridge.response = response(payload: [
            "recording_key": "rk:" + String(repeating: "c", count: 64),
            "link": [
                "target_key": targetKey, "state": "confirmed", "title": "T", "date": "",
                "address": "earlier", "available": true, "decided_at": "2026-10-20T14:03:11Z",
            ],
        ])
        do {
            _ = try await service.decide(address: nil, expectedRecordingKey: recordingKey,
                                         candidate: candidate, state: .confirmed)
            XCTFail("A response for another identity must be rejected")
        } catch { }
        XCTAssertEqual(bridge.calls.count, 2)
    }

    func testPriorContextIsRoutedAsAnAllowlistedRequestResponseCommand() throws {
        XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains("prior_context"))
        let data = try ScarecrowBridgeFrameParser.documentCommand(
            "prior_context", payload: ["action": "suggest"], requestID: "prior-context-test")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(object["command"] as? String, "prior_context")
        XCTAssertNil(object["recording_document_epoch"])
    }

    private func response(payload: [String: Any]) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "", command: "prior_context", ok: true, state: "stopped", payload: payload)
    }
}
