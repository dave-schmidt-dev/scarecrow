import Foundation
@testable import ScarecrowMac
import XCTest

@MainActor
private final class SavedAgendaFakeBridge: ScarecrowBridgeServing {
    struct Call {
        let name: String
        let payload: [String: Any]
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [Call] = []
    var response = ScarecrowRecordingDocumentResponse(
        requestID: "", command: "recording_agenda", ok: true, state: "stopped", payload: [:])

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any],
                             requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(.init(name: name, payload: payload))
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: response.command, ok: response.ok,
            state: response.state, payloadData: response.payloadData,
            errorCode: response.errorCode, error: response.error)
    }
}

/// Service whose replies the test releases by hand, so a reply can arrive late.
@MainActor
private final class SavedAgendaControlledService: ScarecrowSavedAgendaService {
    var isSupported = true
    var requested: [String] = []
    var failNext = false
    private var waiting: [CheckedContinuation<ScarecrowSavedAgenda, Error>] = []

    func load(address: String) async throws -> ScarecrowSavedAgenda {
        requested.append(address)
        if failNext {
            failNext = false
            throw ScarecrowSavedAgendaDecoder.invalidPayload()
        }
        return try await withCheckedThrowingContinuation { waiting.append($0) }
    }

    func reply(_ agenda: ScarecrowSavedAgenda) { waiting.removeFirst().resume(returning: agenda) }

    /// Yields until the model has issued `count` requests.
    func waitForRequests(_ count: Int) async {
        var spins = 0
        while requested.count < count, spins < 1000 {
            spins += 1
            await Task.yield()
        }
    }
}

@MainActor
final class ScarecrowSavedAgendaTests: XCTestCase {
    private func evidence(available: Bool = true) -> [String: Any] {
        ["entry_id": "e1", "elapsed": 75.5, "available": available,
         "text": available ? "We agreed the budget." : NSNull()]
    }

    private func item(id: String = "a1", evidence: [[String: Any]]? = nil) -> [String: Any] {
        ["id": id, "text": "Budget", "priority": true, "manual": "done", "state": "discussed",
         "seconds": 310.0, "cited_count": 2, "evidence": evidence ?? [self.evidence()]]
    }

    private func reply(present: Bool = true, coverage: Bool = true,
                       items: [[String: Any]]? = nil) -> [String: Any] {
        ["present": present, "coverage_available": coverage, "items": items ?? [item()]]
    }

    private func data(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object)
    }

    private func assertRejected(_ object: [String: Any], _ message: String = "", line: UInt = #line) {
        XCTAssertThrowsError(try ScarecrowSavedAgendaDecoder.decode(data(object)), message, line: line)
    }

    private func agenda(_ id: String = "a1", coverage: Bool = true) -> ScarecrowSavedAgenda {
        .init(present: true, coverageAvailable: coverage, items: [.init(id: id, text: "Topic")])
    }

    // MARK: Strict decode

    func testValidReplyDecodesIntoValueTypes() throws {
        let unavailable = evidence(available: false)
        let decoded = try ScarecrowSavedAgendaDecoder.decode(
            data(reply(items: [item(evidence: [evidence(), unavailable])])))
        XCTAssertTrue(decoded.present)
        XCTAssertTrue(decoded.coverageAvailable)
        let first = try XCTUnwrap(decoded.items.first)
        XCTAssertEqual(first.id, "a1")
        XCTAssertTrue(first.priority)
        XCTAssertEqual(first.manual, .done)
        XCTAssertEqual(first.state, .discussed)
        XCTAssertEqual(first.seconds, 310)
        XCTAssertEqual(first.citedCount, 2)
        XCTAssertEqual(first.evidence.map(\.available), [true, false])
        XCTAssertEqual(first.evidence[0].text, "We agreed the budget.")
        XCTAssertNil(first.evidence[1].text)
        var open = item()
        open["manual"] = NSNull()
        XCTAssertNil(try ScarecrowSavedAgendaDecoder.decode(data(reply(items: [open]))).items[0].manual)
        let absent = try ScarecrowSavedAgendaDecoder.decode(data(reply(present: false, coverage: false, items: [])))
        XCTAssertFalse(absent.present)
    }

    func testExtraKeyIsRejectedAtEveryLevel() {
        var top = reply(); top["extra"] = 1
        assertRejected(top, "top level")
        var row = item(); row["extra"] = 1
        assertRejected(reply(items: [row]), "item")
        var line = evidence(); line["extra"] = 1
        assertRejected(reply(items: [item(evidence: [line])]), "evidence")
    }

    func testMissingKeyIsRejectedAtEveryLevel() {
        for key in ["present", "coverage_available", "items"] {
            var top = reply(); top.removeValue(forKey: key)
            assertRejected(top, key)
        }
        for key in ["id", "text", "priority", "manual", "state", "seconds", "cited_count", "evidence"] {
            var row = item(); row.removeValue(forKey: key)
            assertRejected(reply(items: [row]), key)
        }
        for key in ["entry_id", "elapsed", "available", "text"] {
            var line = evidence(); line.removeValue(forKey: key)
            assertRejected(reply(items: [item(evidence: [line])]), key)
        }
    }

    func testBooleanGivenAsNumberIsRejected() {
        var top = reply(); top["present"] = 1
        assertRejected(top, "present")
        top = reply(); top["coverage_available"] = 0
        assertRejected(top, "coverage_available")
        var row = item(); row["priority"] = 1
        assertRejected(reply(items: [row]), "priority")
        var line = evidence(); line["available"] = 1
        assertRejected(reply(items: [item(evidence: [line])]), "available")
        row = item(); row["cited_count"] = true
        assertRejected(reply(items: [row]), "cited_count as bool")
    }

    func testTextMustBeNullExactlyWhenUnavailable() {
        var unavailable = evidence(available: false)
        unavailable["text"] = "leaked"
        assertRejected(reply(items: [item(evidence: [unavailable])]), "text on unavailable line")
        var available = evidence()
        available["text"] = NSNull()
        assertRejected(reply(items: [item(evidence: [available])]), "null text on available line")
    }

    func testValuesAndLimitsAreEnforced() {
        let many = (0..<41).map { item(id: "i\($0)") }
        assertRejected(reply(items: many), "41 items")
        XCTAssertNoThrow(try ScarecrowSavedAgendaDecoder.decode(data(reply(items: Array(many.prefix(40))))))
        let lines = (0..<51).map { _ in evidence() }
        assertRejected(reply(items: [item(evidence: lines)]), "51 evidence rows")
        XCTAssertNoThrow(try ScarecrowSavedAgendaDecoder.decode(
            data(reply(items: [item(evidence: Array(lines.prefix(50)))]))))
        assertRejected(reply(items: [item(id: "dup"), item(id: "dup")]), "duplicate ids")
        assertRejected(reply(present: false, items: [item()]), "items on an absent agenda")
        var row = item(); row["state"] = "done"
        assertRejected(reply(items: [row]), "unknown state")
        row = item(); row["seconds"] = -1
        assertRejected(reply(items: [row]), "negative seconds")
        row = item(); row["cited_count"] = 1.5
        assertRejected(reply(items: [row]), "fractional count")
        row = item(); row["manual"] = "maybe"
        assertRejected(reply(items: [row]), "unknown manual mark")
        row = item(); row["text"] = String(repeating: "x", count: 201)
        assertRejected(reply(items: [row]), "long text")
        XCTAssertThrowsError(try ScarecrowSavedAgendaDecoder.decode(Data("[]".utf8)))
    }

    // MARK: Transport

    func testSupportedServiceSendsOnlyTheAddressAndDecodes() async throws {
        let bridge = SavedAgendaFakeBridge()
        bridge.response = .init(requestID: "", command: "recording_agenda", ok: true,
                                state: "stopped", payload: reply())
        let service = ScarecrowBridgeSavedAgendaService(bridge: bridge, isSupported: true)
        let result = try await service.load(address: "2026-10-10_09-00-00_budget")
        XCTAssertEqual(result.items.count, 1)
        XCTAssertEqual(bridge.calls.count, 1)
        XCTAssertEqual(bridge.calls[0].name, "recording_agenda")
        XCTAssertEqual(Set(bridge.calls[0].payload.keys), ["address"])
        XCTAssertEqual(bridge.calls[0].payload["address"] as? String, "2026-10-10_09-00-00_budget")
        XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains("recording_agenda"))
    }

    func testCapabilityMissingSendsNothing() async {
        let bridge = SavedAgendaFakeBridge()
        let service = ScarecrowBridgeSavedAgendaService(bridge: bridge, isSupported: false)
        do {
            _ = try await service.load(address: "recording")
            XCTFail("An unsupported peer must fail closed")
        } catch {}
        let model = ScarecrowSavedAgendaModel(address: "recording", service: service, isSupported: false)
        await model.load()
        XCTAssertTrue(bridge.calls.isEmpty)
        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.visibleAgenda)
        XCTAssertFalse(model.hasFailed)
    }

    func testRefusedOrMismatchedReplyThrows() async {
        let bridge = SavedAgendaFakeBridge()
        let service = ScarecrowBridgeSavedAgendaService(bridge: bridge, isSupported: true)
        bridge.response = .init(requestID: "", command: "recording_agenda", ok: false,
                                state: "stopped", payload: [:], errorCode: "not_found", error: "gone")
        do { _ = try await service.load(address: "recording"); XCTFail("refused") } catch {}
        bridge.response = .init(requestID: "", command: "prior_context", ok: true,
                                state: "stopped", payload: reply())
        do { _ = try await service.load(address: "recording"); XCTFail("wrong command") } catch {}
    }

    // MARK: Model

    func testAbsentAgendaRendersNothing() async {
        let service = SavedAgendaControlledService()
        let model = ScarecrowSavedAgendaModel(address: "a", service: service, isSupported: true)
        let load = Task { await model.load() }
        await service.waitForRequests(1)
        XCTAssertNil(model.visibleAgenda, "nothing while the first load runs")
        XCTAssertFalse(model.hasFailed)
        service.reply(.init(present: false, coverageAvailable: false, items: []))
        await load.value
        XCTAssertNil(model.visibleAgenda)
        XCTAssertFalse(model.hasFailed)
    }

    func testPresentAgendaIsVisibleInOrder() async {
        let service = SavedAgendaControlledService()
        let model = ScarecrowSavedAgendaModel(address: "a", service: service, isSupported: true)
        let load = Task { await model.load() }
        await service.waitForRequests(1)
        service.reply(.init(present: true, coverageAvailable: true,
                            items: [.init(id: "b", text: "Second"), .init(id: "a", text: "First")]))
        await load.value
        XCTAssertEqual(model.visibleAgenda?.items.map(\.id), ["b", "a"])
    }

    func testLateReplyForAnotherRecordingIsIgnored() async {
        let service = SavedAgendaControlledService()
        let model = ScarecrowSavedAgendaModel(address: "first", service: service, isSupported: true)
        let stale = Task { await model.load() }
        await service.waitForRequests(1)
        model.configure(address: "second", isSupported: true)
        let current = Task { await model.load() }
        await service.waitForRequests(2)
        XCTAssertEqual(service.requested, ["first", "second"])
        service.reply(agenda("first-item"))
        await stale.value
        XCTAssertNil(model.visibleAgenda, "a reply for the previous recording must not show")
        service.reply(agenda("second-item"))
        await current.value
        XCTAssertEqual(model.visibleAgenda?.items.map(\.id), ["second-item"])
    }

    func testReplyAfterSupportIsLostIsIgnored() async {
        let service = SavedAgendaControlledService()
        let model = ScarecrowSavedAgendaModel(address: "a", service: service, isSupported: true)
        let load = Task { await model.load() }
        await service.waitForRequests(1)
        model.configure(address: "a", isSupported: false)
        service.reply(agenda())
        await load.value
        XCTAssertNil(model.visibleAgenda)
        XCTAssertEqual(model.phase, .idle)
    }

    func testErrorThenRetry() async {
        let service = SavedAgendaControlledService()
        service.failNext = true
        let model = ScarecrowSavedAgendaModel(address: "a", service: service, isSupported: true)
        await model.load()
        XCTAssertTrue(model.hasFailed)
        XCTAssertNil(model.visibleAgenda)
        let retry = Task { await model.retry() }
        await service.waitForRequests(2)
        XCTAssertFalse(model.hasFailed, "no error line while retrying")
        service.reply(agenda())
        await retry.value
        XCTAssertFalse(model.hasFailed)
        XCTAssertNotNil(model.visibleAgenda)
        XCTAssertEqual(service.requested, ["a", "a"])
    }

    // MARK: Presentation

    func testCoverageUnavailableHidesStatesAndTimes() {
        let done = ScarecrowSavedAgendaItem(
            id: "d", text: "Done", manual: .done, state: .discussed, seconds: 600, citedCount: 3)
        let other = ScarecrowSavedAgendaItem(
            id: "o", text: "Open", manual: nil, state: .discussed, seconds: 600, citedCount: 3)
        let reopened = ScarecrowSavedAgendaItem(
            id: "r", text: "Reopened", manual: .open, state: .mentioned, seconds: 60)
        XCTAssertEqual(ScarecrowSavedAgendaPresentation.visualState(for: done, coverageAvailable: false), .checkedOff)
        XCTAssertNil(ScarecrowSavedAgendaPresentation.visualState(for: other, coverageAvailable: false))
        XCTAssertNil(ScarecrowSavedAgendaPresentation.visualState(for: reopened, coverageAvailable: false))
        XCTAssertNil(ScarecrowSavedAgendaPresentation.duration(for: done, coverageAvailable: false))

        XCTAssertEqual(ScarecrowSavedAgendaPresentation.visualState(for: other, coverageAvailable: true), .discussed)
        XCTAssertEqual(ScarecrowSavedAgendaPresentation.visualState(for: reopened, coverageAvailable: true), .notStarted)
        XCTAssertEqual(ScarecrowSavedAgendaPresentation.duration(for: other, coverageAvailable: true), "about 10 min")
    }
}
