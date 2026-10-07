import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class RequestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var pages: [[String: Any]] = []
    var calls: [[String: Any]] = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(payload)
        guard !pages.isEmpty else { throw ScarecrowBridgeClientError.invalidFrame }
        return ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: true,
            state: "idle", payload: pages.removeFirst(), errorCode: nil, error: nil)
    }
}

@MainActor
final class ScarecrowSummaryRequestTests: XCTestCase {
    private let input = String(repeating: "a", count: 64)
    private let manifest = String(repeating: "c", count: 64)
    private let summary = String(repeating: "d", count: 64)
    private let requestDigest = String(repeating: "e", count: 64)

    private var list: ScarecrowSummaryVersionList {
        let version = ScarecrowSummaryVersion(versionID: "v1", manifestDigest: manifest,
            summaryDigest: summary, inputDigest: input, origin: "model", parent: nil,
            selected: false, stale: false, derivatives: [],
            qualification: .init(synthetic: nil, loaded: true))
        return .init(recordingID: "rec", revision: 3, inputDigest: input, selectedVersionID: nil,
                     listDigest: String(repeating: "b", count: 64), versions: [version],
                     legacyProvenanceUnknown: false)
    }

    private func page(count: Int = 1, index: Int = 0, chunk: String, cursor: Int, more: Bool,
                      digest: String? = nil, revision: Int = 3) -> [String: Any] {
        ["recording_id": "rec", "revision": revision, "input_digest": input,
         "selected_version_id": NSNull(), "version_id": "v1", "manifest_digest": manifest,
         "summary_digest": summary, "view": "request", "request_count": count,
         "request_index": index, "request_digest": digest ?? requestDigest, "phase": "initial",
         "request_chunk": chunk, "next_cursor": cursor + chunk.unicodeScalars.count,
         "has_more": more, "version_input_digest": input, "stale": false]
    }

    private func client(_ bridge: RequestBridge) -> ScarecrowRecordingDocumentClient {
        .init(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
    }

    func testOversizedUnicodeRequestPagesBindDigestAndReassembleExactly() async throws {
        let bridge = RequestBridge()
        let first = String(repeating: "😀", count: 4096)
        bridge.pages = [page(chunk: first, cursor: 0, more: true),
                        page(chunk: "終", cursor: 4096, more: false)]
        let inspection = try await client(bridge).inspectSummaryRequests(from: list, versionID: "v1")
        XCTAssertEqual(inspection.entries.map(\.text), [first + "終"])
        XCTAssertEqual(bridge.calls[1]["cursor"] as? Int, 4096)
        XCTAssertEqual(bridge.calls[1]["request_digest"] as? String, requestDigest)
        XCTAssertEqual(bridge.calls[1]["view"] as? String, "request")
    }

    func testRequestDigestDriftAcrossPagesFailsClosed() async throws {
        let bridge = RequestBridge()
        bridge.pages = [page(chunk: String(repeating: "x", count: 4096), cursor: 0, more: true),
                        page(chunk: "tail", cursor: 4096, more: false,
                             digest: String(repeating: "f", count: 64))]
        do {
            _ = try await client(bridge).inspectSummaryRequests(from: list, versionID: "v1")
            XCTFail("Digest drift must reject accumulated text")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
    }

    func testCursorDiscontinuityRevisionDriftAndOversizePagesFailClosed() async throws {
        let faults: [[String: Any]] = [
            page(chunk: "abc", cursor: 1, more: false),
            page(chunk: "abc", cursor: 0, more: false, revision: 4),
            page(chunk: String(repeating: "y", count: 4097), cursor: 0, more: false),
            page(chunk: "abc", cursor: 0, more: true),
        ]
        for fault in faults {
            let bridge = RequestBridge()
            bridge.pages = [fault]
            do {
                _ = try await client(bridge).inspectSummaryRequests(from: list, versionID: "v1")
                XCTFail("Invalid page must fail closed")
            } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        }
    }

    func testVersionWithoutRequestsIsEmptyAndMultipleRequestsAreEnumerated() async throws {
        let empty = RequestBridge()
        var none = page(count: 0, chunk: "", cursor: 0, more: false)
        none["request_digest"] = NSNull(); none["phase"] = NSNull()
        empty.pages = [none]
        let result = try await client(empty).inspectSummaryRequests(from: list, versionID: "v1")
        XCTAssertTrue(result.entries.isEmpty)

        let two = RequestBridge()
        two.pages = [page(count: 2, index: 0, chunk: "a", cursor: 0, more: false),
                     page(count: 2, index: 1, chunk: "b", cursor: 0, more: false)]
        let both = try await client(two).inspectSummaryRequests(from: list, versionID: "v1")
        XCTAssertEqual(both.entries.map(\.text), ["a", "b"])
        XCTAssertEqual(two.calls.map { $0["request_index"] as? Int }, [0, 1])
    }
}
