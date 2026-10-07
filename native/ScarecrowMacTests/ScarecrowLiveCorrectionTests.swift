import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowLiveCorrectionTests: XCTestCase {
    private let rid = "rec-1"

    private func entry(_ id: String, _ text: String, speaker: String? = nil) -> [String: Any] {
        var value: [String: Any] = ["entry_id": id, "entry_type": "transcript", "text": text, "is_deleted": false]
        if let speaker { value["speaker"] = speaker }
        return value
    }

    private func delta(
        seq: Int, generation: Int = 0, count: Int, prefix: String, baseCount: Int, basePrefix: String,
        baseProjection: String?, projection: String, changed: [[String: Any]], truncated: Bool = false,
        address: String = "a1"
    ) throws -> ScarecrowLiveUpdate {
        try ScarecrowLiveUpdate.decode([
            "kind": "delta", "recording_id": rid, "address": address, "seq": seq, "generation": generation,
            "count": count, "prefix_digest": prefix, "base_count": baseCount, "base_prefix_digest": basePrefix,
            "status": "accepted", "suppressed": [],
            "delta": [
                "base_projection_digest": baseProjection as Any? ?? NSNull(), "projection_digest": projection,
                "changed": changed, "removed": [], "truncated": truncated,
            ] as [String: Any],
        ])
    }

    private func first() throws -> ScarecrowLiveUpdate {
        try delta(seq: 1, count: 1, prefix: "p1", baseCount: 0, basePrefix: "p0", baseProjection: nil,
                  projection: "d1", changed: [entry("t0", "hello")])
    }

    private func second() throws -> ScarecrowLiveUpdate {
        try delta(seq: 2, count: 2, prefix: "p2", baseCount: 1, basePrefix: "p1", baseProjection: "d1",
                  projection: "d2", changed: [entry("t1", "world")])
    }

    private func resync(seq: Int, generation: Int = 0, address: String = "a1") throws -> ScarecrowLiveUpdate {
        try ScarecrowLiveUpdate.decode([
            "kind": "resync", "recording_id": rid, "address": address, "seq": seq, "generation": generation,
            "reason": "requested", "count": 2, "prefix_digest": "p2", "projection_digest": "d2",
        ])
    }

    private func mirror() -> ScarecrowLiveMirror { .init(recordingID: rid, address: "a1") }

    func testAppendAppliesInOrder() throws {
        var m = mirror()
        XCTAssertEqual(m.apply(try first()), .applied)
        XCTAssertEqual(m.apply(try second()), .applied)
        XCTAssertEqual(m.orderedEntries.map(\.text), ["hello", "world"])
        XCTAssertEqual(m.lastSeq, 2)
        XCTAssertEqual(m.state, .live)
    }

    func testHumanFieldsComeFromCanonicalEntry() throws {
        var m = mirror()
        _ = m.apply(try first())
        let corrected = try delta(seq: 2, count: 1, prefix: "p1", baseCount: 1, basePrefix: "p1",
                                  baseProjection: "d1", projection: "d2",
                                  changed: [entry("t0", "hello (human)", speaker: "Dana")])
        XCTAssertEqual(m.apply(corrected), .applied)
        XCTAssertEqual(m.entries["t0"]?.text, "hello (human)")
        XCTAssertEqual(m.entries["t0"]?.speaker, "Dana")
    }

    func testDuplicateIgnored() throws {
        var m = mirror()
        _ = m.apply(try first())
        XCTAssertEqual(m.apply(try first()), .duplicate)
        XCTAssertEqual(m.orderedEntries.count, 1)
        XCTAssertEqual(m.state, .live)
    }

    func testOutOfOrderRequiresResyncWithoutMerge() throws {
        var m = mirror()
        _ = m.apply(try first())
        let gap = try delta(seq: 3, count: 3, prefix: "p3", baseCount: 2, basePrefix: "p2", baseProjection: "d2",
                            projection: "d3", changed: [entry("t2", "late")])
        XCTAssertEqual(m.apply(gap), .needsResync(reason: "gap"))
        XCTAssertEqual(m.state, .resyncRequired(reason: "gap"))
        XCTAssertNil(m.entries["t2"])
        // Held back until a baseline: even an in-order delta is not merged.
        XCTAssertEqual(m.apply(try second()), .needsResync(reason: "awaiting_resync"))
        XCTAssertNil(m.entries["t1"])
        XCTAssertEqual(m.apply(try resync(seq: 4)), .applied)
        XCTAssertEqual(m.state, .live)
        XCTAssertEqual(m.count, 2)
    }

    func testStaleGenerationIgnored() throws {
        var m = mirror()
        _ = m.apply(try first())
        XCTAssertEqual(m.apply(try resync(seq: 2, generation: 2)), .applied)
        let old = try delta(seq: 3, generation: 1, count: 3, prefix: "x", baseCount: 2, basePrefix: "p2",
                            baseProjection: "d2", projection: "d9", changed: [entry("t9", "stale")])
        XCTAssertEqual(m.apply(old), .stale)
        XCTAssertEqual(m.lastSeq, 2)
        XCTAssertEqual(m.state, .live)
    }

    func testNewerGenerationRequiresResync() throws {
        var m = mirror()
        _ = m.apply(try first())
        let newer = try delta(seq: 2, generation: 3, count: 2, prefix: "p2", baseCount: 1, basePrefix: "p1",
                              baseProjection: "d1", projection: "d2", changed: [entry("t1", "x")])
        XCTAssertEqual(m.apply(newer), .needsResync(reason: "generation"))
        XCTAssertNil(m.entries["t1"])
    }

    func testPrefixMismatchRequiresResync() throws {
        var m = mirror()
        _ = m.apply(try first())
        let bad = try delta(seq: 2, count: 2, prefix: "p2", baseCount: 1, basePrefix: "WRONG", baseProjection: "d1",
                            projection: "d2", changed: [entry("t1", "x")])
        XCTAssertEqual(m.apply(bad), .needsResync(reason: "prefix_mismatch"))
        XCTAssertEqual(m.orderedEntries.count, 1)
    }

    func testTruncatedDeltaRequiresResync() throws {
        var m = mirror()
        _ = m.apply(try first())
        let cut = try delta(seq: 2, count: 2, prefix: "p2", baseCount: 1, basePrefix: "p1", baseProjection: "d1",
                            projection: "d2", changed: [entry("t1", "x")], truncated: true)
        XCTAssertEqual(m.apply(cut), .needsResync(reason: "truncated"))
    }

    func testRebindMarksOldAddressStale() throws {
        var m = mirror()
        _ = m.apply(try first())
        let rebind = try ScarecrowLiveUpdate.decode([
            "kind": "rebind", "recording_id": rid, "address": "a2", "seq": 2, "generation": 0,
        ])
        XCTAssertEqual(m.apply(rebind), .addressRebound)
        XCTAssertEqual(m.address, "a2")
        XCTAssertTrue(m.isStale(address: "a1"))
        XCTAssertFalse(m.isStale(address: "a2"))
        XCTAssertEqual(m.state, .live)
    }

    func testRejectedChangesNothing() throws {
        var m = mirror()
        _ = m.apply(try first())
        let rejected = try ScarecrowLiveUpdate.decode(["kind": "rejected", "recording_id": rid, "reason": "changed_prefix"])
        XCTAssertEqual(m.apply(rejected), .rejected(reason: "changed_prefix"))
        XCTAssertEqual(m.lastSeq, 1)
        XCTAssertEqual(m.state, .live)
    }

    func testMalformedPayloadIsInvalidFrame() {
        XCTAssertThrowsError(try ScarecrowLiveUpdate.decode(["kind": "delta", "recording_id": rid]))
        XCTAssertThrowsError(try ScarecrowLiveUpdate.decode(["kind": "bogus", "recording_id": rid]))
    }

    func testEventParserDecodesRecordingLive() throws {
        let frame: [String: Any] = [
            "type": "event", "event": "recording_live",
            "payload": ["kind": "rebind", "recording_id": rid, "address": "a2", "seq": 2, "generation": 0],
        ]
        let data = try JSONSerialization.data(withJSONObject: frame)
        let event = try XCTUnwrap(try ScarecrowBridgeFrameParser.parse(data))
        XCTAssertEqual(event.liveUpdate?.kind, .rebind)
        XCTAssertEqual(event.liveUpdate?.address, "a2")
    }

    func testViewModelAppliesAndReconnectRequestsResync() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: try first()))
        XCTAssertEqual(model.liveEntries(for: rid).map(\.text), ["hello"])
        XCTAssertNil(model.liveSyncNotice)
        model.apply(connection: .connected)
        XCTAssertEqual(model.liveMirrors[rid]?.state, .resyncRequired(reason: "reconnect"))
        XCTAssertEqual(model.liveResyncRequestLog, [rid])
        XCTAssertEqual(model.liveSyncNotice, "Live transcript is resyncing")
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: try resync(seq: 2)))
        XCTAssertEqual(model.liveMirrors[rid]?.state, .live)
        XCTAssertNil(model.liveSyncNotice)
    }
    func testResyncKeepsAcceptedEntriesUntilADocumentReplacesThem() throws {
        var m = mirror()
        _ = m.apply(try first())
        m.markReconnected()
        XCTAssertEqual(m.apply(try resync(seq: 2)), .applied)
        XCTAssertEqual(m.orderedEntries.map(\.text), ["hello"])
    }

    func testViewModelAdoptsTheResyncDocumentAsTheNewBaseline() async throws {
        let bridge = LiveDocumentFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: try first()))
        let resyncEvent = try resync(seq: 2)
        bridge.beforeReply = { [weak bridge] in
            bridge?.onEvent?(.init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                   systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: resyncEvent))
        }
        bridge.payload = [
            "session_id": "a1", "projection_digest": "d2", "has_more": false,
            "entries": [entry("t0", "hello"), entry("t1", "world")],
        ]
        model.apply(connection: .connected)
        for _ in 0..<500 where !model.liveResyncInFlight.isEmpty || bridge.requests.isEmpty {
            try await Task.sleep(nanoseconds: 2_000_000)
        }
        XCTAssertEqual(bridge.requests, ["recording_document"])
        XCTAssertEqual(model.liveMirrors[rid]?.state, .live)
        XCTAssertEqual(model.liveEntries(for: rid).map(\.text), ["hello", "world"])
    }

    func testDocumentArrivingBeforeItsResyncEventBecomesTheBaseline() async throws {
        let bridge = LiveDocumentFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: try first()))
        bridge.payload = [
            "session_id": "a1", "projection_digest": "d2", "has_more": false,
            "entries": [entry("t0", "hello"), entry("t1", "world")],
        ]
        model.apply(connection: .connected)
        for _ in 0..<500 where !model.liveResyncInFlight.isEmpty || bridge.requests.isEmpty {
            try await Task.sleep(nanoseconds: 2_000_000)
        }
        XCTAssertEqual(model.liveEntries(for: rid).map(\.text), ["hello"])
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: try resync(seq: 2)))
        XCTAssertEqual(model.liveMirrors[rid]?.state, .live)
        XCTAssertEqual(model.liveEntries(for: rid).map(\.text), ["hello", "world"])
    }

    func testChangedEntryWithoutBooleanIsDeletedIsInvalidFrame() throws {
        var missing = entry("t0", "hello")
        missing["is_deleted"] = nil
        for bad in [missing, entry("t0", "hello").merging(["is_deleted": "false"]) { $1 },
                    entry("t0", "hello").merging(["is_deleted": 0]) { $1 }] {
            XCTAssertThrowsError(try delta(seq: 1, count: 1, prefix: "p1", baseCount: 0, basePrefix: "p0",
                                           baseProjection: nil, projection: "d1", changed: [bad]))
        }
    }

    // MARK: read-only shadow suggestions

    private func suggestion(kind: String = "speaker", status: String = "suggested", reason: String = "reference_match",
                            applied: Any = false, visibility: String = "visible") -> [String: Any] {
        ["schema": "live_suggestion_v1", "kind": kind, "status": status, "reason": reason, "label": "Pat",
         "score": 0.93, "applied": applied, "visibility": visibility, "history": []]
    }

    func testShadowSuggestionsDecodeReadOnlyAndNeverChangeTheEntry() throws {
        var value = entry("t0", "hello", speaker: "Human")
        value["suggestion"] = suggestion()
        value["echo_suggestion"] = suggestion(kind: "echo", status: "suggested", reason: "possible_echo_duplicate")
        let live = try ScarecrowLiveUpdate.decodeEntry(value)
        XCTAssertEqual(live.speaker, "Human")
        XCTAssertFalse(live.isDeleted)
        let found = live.shadowSuggestions
        XCTAssertEqual(found.map(\.kind), [.speaker, .echo])
        XCTAssertEqual(found[0].headline, "Suggestion: Pat")
        XCTAssertEqual(found[1].headline, "Suggestion: possible echo")
        XCTAssertEqual(ScarecrowShadowSuggestion.notApplied, "not applied")
    }

    func testShadowSuggestionClaimingAppliedHiddenOrWrongKindIsIgnored() throws {
        for bad in [suggestion(applied: true), suggestion(applied: "false"), suggestion(visibility: "hidden"),
                    suggestion(status: "applied"), suggestion(kind: "echo")] {
            var value = entry("t0", "hello")
            value["suggestion"] = bad
            XCTAssertEqual(try ScarecrowLiveUpdate.decodeEntry(value).shadowSuggestions, [])
        }
        XCTAssertEqual(try ScarecrowLiveUpdate.decodeEntry(entry("t0", "hello")).shadowSuggestions, [])
    }

    func testViewModelExposesLiveSuggestionsByAddressWithoutTouchingTheTranscript() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        var value = entry("t0", "hello")
        value["suggestion"] = suggestion(status: "withheld", reason: "overlap")
        let update = try delta(seq: 1, count: 1, prefix: "p1", baseCount: 0, basePrefix: "p0", baseProjection: nil,
                               projection: "d1", changed: [value])
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: update))
        XCTAssertEqual(model.liveEntries(for: rid).map(\.text), ["hello"])
        XCTAssertEqual(model.liveSuggestionCount, 1)
        for address in ["a1", rid] {
            let found = model.shadowSuggestions(recordingAddress: address, entryID: "t0")
            XCTAssertEqual(found.map(\.status), [.withheld])
            XCTAssertEqual(found.first?.reasonText, "People spoke at the same time, so nothing is suggested.")
        }
        XCTAssertEqual(model.shadowSuggestions(recordingAddress: "other", entryID: "t0"), [])
        XCTAssertEqual(model.shadowSuggestions(recordingAddress: "a1", entryID: "missing"), [])
    }
}

@MainActor
final class LiveDocumentFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var payload: [String: Any] = [:]
    var beforeReply: (() -> Void)?
    var requests: [String] = []
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws
        -> ScarecrowRecordingDocumentResponse {
        requests.append(name)
        beforeReply?()
        return .init(requestID: requestID, command: name, ok: true, state: "recording", payload: self.payload)
    }
}
