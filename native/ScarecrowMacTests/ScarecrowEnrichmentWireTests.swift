import Foundation
@testable import ScarecrowMac
import XCTest

@MainActor
final class EnrichmentTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [[String: Any]] = []
    var handler: @MainActor ([String: Any]) async throws -> [String: Any] = { _ in EnrichmentFixture.configuration() }
    var supported = true
    var epoch = 1
    var listeners: [UUID: @MainActor (ScarecrowEnrichmentTransportEvent) -> Void] = [:]
    func connect() async {}
    func disconnect() { connected(false) }
    func reconfigure(recordingsDirectory: URL) async { connected(false) }
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func subscribeEnrichmentEvents(_ handler: @escaping @MainActor (ScarecrowEnrichmentTransportEvent) -> Void) -> ScarecrowBridgeCancellable {
        let id = UUID(); listeners[id] = handler
        handler(.connection(supported ? .connected : .disconnected,
                            supported ? [ScarecrowEnrichmentClient.capability] : [], epoch))
        return ScarecrowBridgeAnyCancellable { [weak self] in Task { @MainActor in self?.listeners.removeValue(forKey: id) } }
    }
    func connected(_ value: Bool) {
        supported = value; epoch += 1
        for listener in Array(listeners.values) { listener(.connection(value ? .connected : .disconnected,
            value ? [ScarecrowEnrichmentClient.capability] : [], epoch)) }
    }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        XCTAssertEqual(name, "recording_enrichment")
        calls.append(payload)
        let result = try await handler(payload)
        return .init(requestID: requestID, command: name, ok: true, state: "stopped", payload: result)
    }
}

enum EnrichmentFixture {
    static let digest = String(repeating: "a", count: 64)
    static func configuration(mode: String = "local_catalog", revision: Int = 1, count: Int = 0) -> [String: Any] {
        ["schema": 1, "library_id": "/synthetic/recordings", "mode": mode,
         "settings_revision": revision, "settings_status": "valid", "settings_error": NSNull(),
         "catalog_status": "valid", "catalog_error": NSNull(), "catalog_id": "catalog",
         "catalog_revision": 1, "catalog_digest": digest, "catalog_count": count, "receipt": NSNull()]
    }
    static func item(state: String = "proposed", revision: Int = 0) -> [String: Any] {
        ["reference_id": "ref_one", "source_id": "line_1", "source_digest": digest,
         "span": ["entry_id": "line_1", "start": 4, "end": 10], "surface": "Straße",
         "display_name": "Owner street reference", "metadata": ["Detail": " Exact value "],
         "url": "https://example.test/street", "timestamp": "2026-10-20T12:00:00Z",
         "state": state, "decision_revision": revision, "mapping_status": "exact",
         "catalog_available": true, "warning": NSNull()]
    }
    static func snapshot(id: String = "recording", state: String = "proposed", revision: Int = 0) -> [String: Any] {
        ["recording_id": id, "address": id, "revision": revision, "transcript_revision": 0,
         "transcript_digest": digest, "projection_digest": digest,
         "items": [item(state: state, revision: revision)], "next_cursor": NSNull(), "total": 1,
         "complete": true, "status": "valid", "work_status": "idle", "incomplete_reason": NSNull(), "receipt": NSNull()]
    }
}

@MainActor
final class ScarecrowEnrichmentWireTests: XCTestCase {
    func testCatalogReceiptUsesCodepointSortedUnicodeMetadata() throws {
        let entry: [String: Any] = ["entry_id": "unicode", "display_name": "Straße😀",
            "aliases": ["Straße😀"], "metadata": ["😀": "face", "\u{f8ff}": "privateuse"], "url": NSNull()]
        let digest = try ScarecrowEnrichmentConfigurationModel.intentDigest("catalog_upsert",
            ["entry": entry, "expected_catalog_revision": 0])
        XCTAssertEqual(digest, "dfd9f788d1e67484fe01f94cb63682b5496ad69172754c841ce0d266591f99dd")
    }
    func testStrictConfigurationRejectsBooleanRevisionAndUnknownSchema() throws {
        var raw = EnrichmentFixture.configuration()
        _ = try ScarecrowEnrichmentConfiguration.decode(raw)
        raw["settings_revision"] = true
        XCTAssertThrowsError(try ScarecrowEnrichmentConfiguration.decode(raw))
        raw = EnrichmentFixture.configuration(); raw["schema"] = 2
        XCTAssertThrowsError(try ScarecrowEnrichmentConfiguration.decode(raw))
    }
    func testUnicodeCodepointSurfaceAndBoundsRemainExact() throws {
        let row = try ScarecrowReference.decode(EnrichmentFixture.item())
        XCTAssertEqual(row.surface, "Straße"); XCTAssertEqual(row.end-row.start, 6)
        XCTAssertEqual(row.metadata["Detail"], " Exact value ")
        var invalid = EnrichmentFixture.item()
        invalid["span"] = ["entry_id": "line_1", "start": 4, "end": 11]
        XCTAssertThrowsError(try ScarecrowReference.decode(invalid))
        invalid = EnrichmentFixture.item(); invalid["url"] = "http://example.test"
        XCTAssertThrowsError(try ScarecrowReference.decode(invalid))
    }
    func testTypedTransportConsumesRealEventNameAndResetsCapability() throws {
        let transport = ScarecrowBridgeEnrichmentTransport()
        var events: [ScarecrowEnrichmentTransportEvent] = []
        let subscription = transport.subscribe { events.append($0) }
        transport.connection(.connected, capabilities: [ScarecrowEnrichmentClient.capability])
        let data = try JSONSerialization.data(withJSONObject: ["type": "event", "event": "enrichment",
            "sequence": 1, "payload": ["recording_id": "recording", "operation_id": "start",
                "generation": 2, "status": "incomplete"]])
        XCTAssertTrue(try transport.consume(data))
        XCTAssertEqual(events.count, 3)
        transport.connection(.disconnected, capabilities: [])
        XCTAssertTrue(try transport.consume(data)); XCTAssertEqual(events.count, 4)
        withExtendedLifetime(subscription) {}
    }
    func testURLValidationMatchesBackendAndPreservesOwnerSpelling() throws {
        XCTAssertEqual(try ScarecrowEnrichmentWire.url("HTTPS://example.test/Exact?x=One"), "HTTPS://example.test/Exact?x=One")
        for invalid in ["https://example.test/a b", "https://user:pass@example.test", "https://example.test:0", "https://example.test:65536"] {
            XCTAssertThrowsError(try ScarecrowEnrichmentWire.url(invalid))
        }
    }
    func testCommandRoutesThroughNegotiatedDocumentEpoch() throws {
        let data = try ScarecrowBridgeFrameParser.documentCommand("recording_enrichment",
            payload: ["action": "settings_read"], requestID: "request",
            negotiation: (3, String(repeating: "a", count: 32)))
        let raw = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(raw["recording_document_epoch"] as? String, String(repeating: "a", count: 32))
        XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains("recording_enrichment"))
    }
    func testUnsupportedClientDoesNotSendAndReconnectIsFenced() async throws {
        let bridge = EnrichmentTestBridge(); bridge.supported = false
        let client = ScarecrowEnrichmentClient(bridge: bridge)
        do { _ = try await client.configuration(); XCTFail("unsupported request") } catch {}
        XCTAssertTrue(bridge.calls.isEmpty)
        bridge.connected(true)
        _ = try await client.configuration()
        XCTAssertEqual(client.libraryID, "/synthetic/recordings")
        bridge.connected(false)
        XCTAssertNil(client.libraryID); XCTAssertFalse(client.isSupported)
    }
    func testCatalogPageIdentityDriftIsRefused() async throws {
        let bridge = EnrichmentTestBridge()
        let client = ScarecrowEnrichmentClient(bridge: bridge)
        let state = try await client.configuration()
        bridge.handler = { _ in
            var raw = EnrichmentFixture.configuration()
            raw["catalog_revision"] = 2; raw["entries"] = []; raw["next_cursor"] = NSNull()
            return raw
        }
        do { _ = try await client.catalog(configuration: state); XCTFail("drift accepted") } catch {}
    }
}
