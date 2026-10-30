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
                "families": ["participants", "title", "context", "transcript"],
            ]],
            "complete": false,
        ])
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        let result = try await service.suggest(address: "current", limit: 3)
        XCTAssertEqual(result.recordingKey, recordingKey)
        XCTAssertEqual(result.suggestions.map(\.targetKey), [targetKey])
        XCTAssertEqual(result.suggestions[0].families, ["participants", "title", "context", "transcript"])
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

    func testStartWireDecodesAndStrictlyValidatesFrozenSeriesSettings() throws {
        let seriesID = String(repeating: "d", count: 32)
        let targetKey = "rk:" + String(repeating: "e", count: 64)
        let settings: [String: Any] = [
            "series_id": seriesID,
            "registry_revision": 7,
            "start_token": String(repeating: "f", count: 32),
            "members": [[
                "recording_key": targetKey,
                "address_hint": "2026-10-10_09-00-00_review",
                "date_hint": "2026-10-10T09:00:00Z",
                "title": "Earlier review",
                "verified": true,
            ]],
        ]
        let encoded = try XCTUnwrap(
            String(data: JSONSerialization.data(withJSONObject: settings), encoding: .utf8))

        let frame = try ScarecrowBridgeFrameParser.command(
            "start", payload: ["prior_context_series": encoded], requestID: "series-start-test")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: frame) as? [String: Any])
        let payload = try XCTUnwrap(object["payload"] as? [String: Any])
        let decoded = try XCTUnwrap(payload["prior_context_series"] as? [String: Any])
        let members = try XCTUnwrap(decoded["members"] as? [[String: Any]])
        XCTAssertEqual(decoded["series_id"] as? String, seriesID)
        XCTAssertEqual(decoded["registry_revision"] as? Int, 7)
        XCTAssertEqual(members.first?["recording_key"] as? String, targetKey)
        XCTAssertEqual(members.first?["verified"] as? Bool, true)
    }

    func testStartWireAcceptsMaximumBoundedUnicodeSeriesSettings() throws {
        let settings: [String: Any] = [
            "series_id": String(repeating: "d", count: 32),
            "registry_revision": 9,
            "start_token": String(repeating: "f", count: 32),
            "members": (1...3).map { index in
                [
                    "recording_key": "rk:" + String(format: "%064x", index),
                    "address_hint": String(repeating: "🦉", count: 255),
                    "date_hint": String(repeating: "🗓", count: 40),
                    "title": String(repeating: "🧭", count: 200),
                    "verified": true,
                ] as [String: Any]
            },
        ]
        let encoded = try XCTUnwrap(
            String(data: JSONSerialization.data(withJSONObject: settings), encoding: .utf8))

        XCTAssertGreaterThan(encoded.utf8.count, 4_096)
        XCTAssertLessThanOrEqual(
            encoded.utf8.count, ScarecrowPriorContextSeriesValidation.maxStartPayloadBytes)
        let frame = try ScarecrowBridgeFrameParser.command(
            "start", payload: ["prior_context_series": encoded], requestID: "unicode-series-start")
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: frame) as? [String: Any])
        let payload = try XCTUnwrap(object["payload"] as? [String: Any])
        let decoded = try XCTUnwrap(payload["prior_context_series"] as? [String: Any])
        XCTAssertEqual((decoded["members"] as? [[String: Any]])?.count, 3)
    }

    func testStartWireRejectsExtraSeriesMemberFields() throws {
        let settings: [String: Any] = [
            "series_id": String(repeating: "d", count: 32),
            "registry_revision": 7,
            "start_token": String(repeating: "f", count: 32),
            "members": [[
                "recording_key": "rk:" + String(repeating: "e", count: 64),
                "address_hint": "earlier",
                "date_hint": "2026-10-10",
                "title": "Earlier review",
                "verified": true,
                "unexpected": "ignored is unsafe",
            ]],
        ]
        let encoded = try XCTUnwrap(
            String(data: JSONSerialization.data(withJSONObject: settings), encoding: .utf8))

        XCTAssertThrowsError(
            try ScarecrowBridgeFrameParser.command(
                "start", payload: ["prior_context_series": encoded], requestID: "series-start-test"))
    }

    func testRememberedSeriesCatalogAndStageDecodeValidatedRows() async throws {
        let bridge = PriorContextFakeBridge()
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        let seriesID = String(repeating: "d", count: 32)
        bridge.response = response(payload: [
            "status": "ok", "revision": 7, "default_series_id": seriesID,
            "series": [["series_id": seriesID, "name": "Quarterly review",
                        "enabled": true, "member_count": 4]],
        ])

        let catalog = try await service.listSeries()

        XCTAssertEqual(catalog.status, "ok")
        XCTAssertEqual(catalog.revision, 7)
        XCTAssertEqual(catalog.defaultSeriesID, seriesID)
        XCTAssertEqual(catalog.series.map(\.memberCount), [4])
        XCTAssertEqual(bridge.calls.last?.payload["action"] as? String, "series_list")

        bridge.response = response(payload: [
            "series_id": seriesID, "revision": 7, "complete": false,
            "pending": 1, "ineligible": 2,
            "members": [[
                "recording_key": targetKey,
                "address_hint": "2026-10-10_09-00-00_review",
                "date_hint": "2026-10-10T09:00:00Z",
                "title": "Earlier review", "verified": false,
            ]],
        ])
        let stage = try await service.stageSeries(seriesID: seriesID, expectedRevision: 7)
        XCTAssertEqual(stage.seriesID, seriesID)
        XCTAssertFalse(stage.complete)
        XCTAssertEqual(stage.pending, 1)
        XCTAssertEqual(stage.ineligible, 2)
        XCTAssertEqual(stage.members.first?.targetKey, targetKey)
        XCTAssertEqual(bridge.calls.last?.payload["expected_revision"] as? Int, 7)
    }

    func testStageRejectsTitleAndAddressThatCannotBeFrozenAtStart() async {
        let bridge = PriorContextFakeBridge()
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: true)
        let seriesID = String(repeating: "d", count: 32)
        let baseMember: [String: Any] = [
            "recording_key": targetKey,
            "address_hint": "2026-10-10_09-00-00_review",
            "date_hint": "2026-10-10T09:00:00Z",
            "title": "Earlier review",
            "verified": true,
        ]
        let invalidMembers: [[String: Any]] = [
            baseMember.merging(["title": String(repeating: "T", count: 201)]) { _, new in new },
            baseMember.merging(["address_hint": "earlier\u{200B}"]) { _, new in new },
        ]

        for member in invalidMembers {
            bridge.response = response(payload: [
                "series_id": seriesID, "revision": 7, "complete": true,
                "pending": 0, "ineligible": 0, "members": [member],
            ])
            do {
                _ = try await service.stageSeries(seriesID: seriesID, expectedRevision: 7)
                XCTFail("Start-incompatible staged member must be rejected")
            } catch let error as ScarecrowBridgeClientError {
                XCTAssertEqual(error, .commandFailed(
                    "The recorder returned an invalid connected-recording response.",
                    code: "invalid_frame"))
            } catch {
                XCTFail("Unexpected error: \(error)")
            }
        }
    }

    private func response(payload: [String: Any]) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "", command: "prior_context", ok: true, state: "stopped", payload: payload)
    }
}
