import CryptoKit
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

/// In-memory mirror of the Python library actions; synthetic data only.
@MainActor
final class VoicesBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [(name: String, payload: [String: Any])] = []
    var enabled = true
    var rememberOn = true
    var names: [String: String] = ["S1": "Ada", "S2": "Bo", "S3": "Cy"]
    var colors: [String: String] = [:]
    var peopleRows: [[String: Any]]?
    var references: [String: [String: Any]] = [
        "S1": ["name": "Ada", "state": "pending", "provenance": ["calibration_receipt": ""]],
        "S2": ["name": "Bo", "state": "active", "provenance": ["calibration_receipt": "r"]],
    ]
    var removed: [String: [String: Any]] = [:]
    var failOpen = false
    var failRename = false
    var holdRename = false
    private var renameStarted = false
    private var renameStartedWaiter: CheckedContinuation<Void, Never>?
    private var renameRelease: CheckedContinuation<Void, Never>?
    /// Serve a page shorter than the manifest says, so the clip can never verify.
    var truncatePages = false
    private var activeClipRequestID: String?
    /// Answer import actions with a foreign schema to prove the client checks it.
    var importSchemaOverride: String?
    let pcm = Data((0..<160).flatMap { i in withUnsafeBytes(of: Float(i) / 160) { Array($0) } })
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    var mutatingCalls: [String] { calls.map { $0.payload["action"] as? String ?? $0.name }.filter { $0 != "library" } }

    func waitForRenameStart() async {
        guard !renameStarted else { return }
        await withCheckedContinuation { renameStartedWaiter = $0 }
    }

    func releaseRename() {
        renameRelease?.resume()
        renameRelease = nil
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append((name, payload))
        func fail(_ code: String, _ message: String) -> ScarecrowRecordingDocumentResponse {
            .init(requestID: requestID, command: name, ok: false, state: "idle", errorCode: code, error: message)
        }
        if name == ScarecrowVoiceWire.openCommand, failOpen { return fail("document_validation", "pcm incomplete") }
        if name == ScarecrowVoiceWire.openCommand {
            activeClipRequestID = requestID
            return ok(name, requestID, openBody(requestID, payload))
        }
        if name == ScarecrowVoiceWire.pageCommand { return ok(name, requestID, pageBody(payload)) }
        if name == ScarecrowVoiceWire.cancelCommand {
            let clipRequestID = payload["clip_request_id"] as? String ?? ""
            let cancelled = activeClipRequestID == clipRequestID
            if cancelled { activeClipRequestID = nil }
            return ok(name, requestID, ["clip_request_id": clipRequestID, "cancelled": cancelled])
        }
        guard name == ScarecrowVoiceWire.referenceCommand else { return fail("unavailable", "unsupported") }
        let action = payload["action"] as? String ?? ""
        let label = payload["label"] as? String ?? ""
        let confirmed = payload["confirmed"] as? Bool == true
        if action != "library", !enabled { return fail("unavailable", "Voices is disabled") }
        switch action {
        case "set_remember": rememberOn = payload["remember_on"] as? Bool ?? rememberOn
        case "people_list":
            guard let peopleRows else { return fail("unavailable", "people list not configured") }
            return ok(name, requestID, ["schema": "people_list_v1", "revision": 1, "people": peopleRows])
        case "rename":
            if holdRename {
                renameStarted = true
                renameStartedWaiter?.resume()
                renameStartedWaiter = nil
                await withCheckedContinuation { renameRelease = $0 }
            }
            if failRename { return fail("unavailable", "synthetic rename failure") }
            names[label] = payload["name"] as? String
            references[label]?["name"] = names[label]
        case "set_color": colors[label] = payload["color"] as? String
        case "remove":
            guard confirmed else { return fail("document_validation", "removal requires explicit confirmation") }
            let state = references[label]?["state"] as? String ?? ""
            references[label] = nil
            removed[label] = ["name": names[label] ?? "", "prior_state": state, "revision": 9]
        case "reassign":
            guard confirmed else { return fail("document_validation", "reassignment requires explicit confirmation") }
            references[payload["to_label"] as! String] = references.removeValue(forKey: label)
        case "import_preview":
            let entries = payload["entries"] as! [[String: String]]
            return ok(name, requestID, importPlan(entries))
        case "import_confirm":
            guard confirmed else { return fail("document_validation", "import requires explicit confirmation") }
            let plan = importPlan(payload["entries"] as! [[String: String]])
            let add = plan["add"] as! [[String: String]]
            for entry in add { names[entry["label"]!] = entry["name"]! }
            return ok(name, requestID, ["schema": importSchemaOverride ?? "voice_import_confirm_v1",
                                        "applied": add.count])
        case "library": break
        default: return fail("document_validation", "unknown action")
        }
        return ok(name, requestID, library())
    }

    private func hex(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    private var cursor: String { String(repeating: "c", count: 64) }

    private func openBody(_ id: String, _ payload: [String: Any]) -> [String: Any] {
        let pcmMeta: [String: Any] = [
            "source_start_frame": 0, "frame_count": 160, "sample_rate": 16_000, "channels": 1,
            "total_bytes": pcm.count, "sha256": hex(pcm), "format": "f32le_interleaved",
            "spec": "scarecrow.canonical_pcm.v1"]
        let manifest: [String: Any] = [
            "pcm": pcmMeta, "page_bytes": pcm.count, "spec": "scarecrow.pcm_pages.v1", "request_id": id,
            "source_digest": hex(Data("s".utf8)), "snapshot_digest": payload["snapshot_digest"] as? String ?? "",
            "request_digest": hex(Data("r".utf8))]
        return ["clip_request_id": id, "manifest": manifest, "manifest_id": "m1", "cursor": cursor, "offset": 0,
                "expires_in_seconds": 30.0]
    }

    private func pageBody(_ payload: [String: Any]) -> [String: Any] {
        let data = truncatePages ? pcm.prefix(pcm.count - 4) : pcm
        return ["clip_request_id": payload["clip_request_id"] as? String ?? "", "manifest_id": "m1", "index": 0,
                "offset": 0, "data": Data(data).base64EncodedString(), "sha256": hex(Data(data)),
                "cursor": cursor, "next_cursor": cursor, "complete": true]
    }

    private func importPlan(_ entries: [[String: String]]) -> [String: Any] {
        var add: [[String: String]] = [], same: [[String: String]] = [], conflicts: [[String: String]] = []
        for entry in entries {
            if let have = names[entry["label"]!] {
                if have == entry["name"] { same.append(entry) } else { conflicts.append(entry) }
            } else { add.append(entry) }
        }
        return ["schema": importSchemaOverride ?? "voice_import_preview_v1", "add": add, "unchanged": same, "conflicts": conflicts,
                "digest": String(repeating: "e", count: 64)]
    }

    private func library() -> [String: Any] {
        ["schema": "voice_library_v1", "enabled": enabled, "revision": 3, "remember_on": rememberOn,
         "names": names, "colors": colors, "references": references, "removed": removed]
    }

    private func ok(_ name: String, _ id: String, _ body: [String: Any]) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: id, command: name, ok: true, state: "idle",
              payloadData: (try? JSONSerialization.data(withJSONObject: body)) ?? Data())
    }
}

@MainActor
final class ScarecrowVoicesTests: XCTestCase {
    private let receipt = ScarecrowVoicePlayback.realWireReceiptPrefix + String(repeating: "a", count: 64)

    private func make(receipt: String? = nil) async -> (VoicesBridge, ScarecrowVoicesViewModel) {
        let bridge = VoicesBridge()
        let model = ScarecrowVoicesViewModel(client: ScarecrowVoiceClient(transport: bridge, requestDeadline: 5),
                                             realWireReceipt: receipt)
        await model.refresh()
        return (bridge, model)
    }

    func testSiblingCompositionLeavesSharedSettingsCardsUnchanged() {
        XCTAssertEqual(ScarecrowMacSettings.siblings, [.voices])
        XCTAssertEqual(ScarecrowMacSettingsSibling.voices.requiredCapability, "voice_inference_v1")
        XCTAssertEqual(ScarecrowMacSettingsSibling.voices.pageIdentifier, "scarecrow.settings.voices")
        XCTAssertEqual(ScarecrowDesign.SettingsCard.allCases.map(\.title), ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowMacContentView.settingsCards.count, 3)
        XCTAssertTrue(ScarecrowMacSettings.identityColors.allSatisfy { $0.count == 7 && $0.hasPrefix("#") })
    }

    func testRememberDefaultsOnAndExplicitOffPersistsInLibrary() async {
        let (bridge, model) = await make()
        XCTAssertTrue(model.rememberOn)
        await model.setRemember(false)
        XCTAssertFalse(bridge.rememberOn)
        XCTAssertFalse(model.rememberOn)
        await model.refresh()
        XCTAssertFalse(model.rememberOn)
    }

    func testPendingActiveAndNameOnlyStatesAreVisibleAndNeverImplyMatching() async {
        let (_, model) = await make()
        let text = Dictionary(uniqueKeysWithValues: model.rows.map { ($0.label, model.statusText(for: $0)) })
        XCTAssertEqual(text["S1"], ScarecrowVoiceReviewViewModel.pendingNotice)
        XCTAssertEqual(text["S2"], ScarecrowVoicesViewModel.activeNotice)
        XCTAssertEqual(text["S3"], ScarecrowVoicesViewModel.nameOnlyNotice)
        XCTAssertEqual(model.tentativeRows.map(\.label), ["S1"])
    }

    func testVoiceScreenUsesHumanStatusAndColorNames() async throws {
        let (_, model) = await make()
        let rows = Dictionary(uniqueKeysWithValues: model.rows.map { ($0.label, $0) })
        XCTAssertEqual(ScarecrowVoicesView.statusText(for: try XCTUnwrap(rows["S1"])),
                       "Waiting for review before matching")
        XCTAssertEqual(ScarecrowVoicesView.statusText(for: try XCTUnwrap(rows["S2"])),
                       "Ready for voice matching")
        XCTAssertEqual(ScarecrowVoicesView.statusText(for: try XCTUnwrap(rows["S3"])),
                       "Name only · no voice sample saved")

        let names = ScarecrowMacSettings.identityColors.map(ScarecrowVoicesView.colorName(for:))
        XCTAssertEqual(names, ["Gold", "Blue", "Green", "Orange", "Coral", "Light gold"])
        XCTAssertEqual(ScarecrowVoicesView.colorName(for: nil), "Gray")
    }

    func testRenameAndColorChangeOnlyTheSelectedIdentity() async {
        let (bridge, model) = await make()
        await model.rename(label: "S1", to: "  Ada L. ")
        await model.setColor(label: "S1", hex: ScarecrowMacSettings.identityColors[1])
        await model.setColor(label: "S1", hex: "#123456")  // outside the palette: never sent
        XCTAssertEqual(bridge.names, ["S1": "Ada L.", "S2": "Bo", "S3": "Cy"])
        XCTAssertEqual(bridge.colors, ["S1": ScarecrowMacSettings.identityColors[1]])
        XCTAssertEqual(bridge.mutatingCalls, ["rename", "set_color"])
    }

    func testRenameFailureKeepsExactDraftAndRetryClearsOnlyThatDraft() async {
        let (bridge, model) = await make()
        bridge.failRename = true
        let draft = "  Ada revised  "
        model.setNameDraft(label: "S1", value: draft)
        let failed = await model.rename(label: "S1", to: draft)
        XCTAssertFalse(failed)
        XCTAssertEqual(model.nameDraft(for: "S1", savedName: "Ada"), draft)
        XCTAssertEqual(model.notice, "synthetic rename failure")
        XCTAssertEqual(bridge.names["S1"], "Ada")

        bridge.failRename = false
        let saved = await model.rename(label: "S1", to: model.nameDraft(for: "S1", savedName: "Ada"))
        XCTAssertTrue(saved)
        XCTAssertNil(model.nameDrafts["S1"])
        XCTAssertNil(model.notice)
        XCTAssertEqual(bridge.names["S1"], "Ada revised")
    }

    func testRenameSuccessDoesNotClearNewerInputEnteredWhileRequestIsInFlight() async {
        let (bridge, model) = await make()
        bridge.holdRename = true
        model.setNameDraft(label: "S1", value: "Ada next")
        let save = Task { await model.rename(label: "S1", to: "Ada next") }
        await bridge.waitForRenameStart()
        model.setNameDraft(label: "S1", value: "Ada newer")
        let duplicate = await model.rename(label: "S1", to: "Ada newer")
        XCTAssertFalse(duplicate)
        XCTAssertEqual(bridge.mutatingCalls, ["rename"], "in-flight duplicate must not reach the bridge")
        bridge.releaseRename()
        let saved = await save.value
        XCTAssertTrue(saved)
        XCTAssertEqual(bridge.names["S1"], "Ada next")
        XCTAssertEqual(model.nameDraft(for: "S1", savedName: "Ada next"), "Ada newer")
    }

    func testRemovalNeedsExplicitConfirmationAndKeepsNames() async throws {
        let (bridge, model) = await make()
        model.requestRemoval(label: "S1")
        XCTAssertEqual(model.pendingRemoval, "S1")
        XCTAssertTrue(bridge.mutatingCalls.isEmpty, "requesting removal sends nothing")
        model.cancelPending()
        await model.confirmRemoval()
        XCTAssertTrue(bridge.mutatingCalls.isEmpty)
        do {
            _ = try await ScarecrowVoiceClient(transport: bridge).remove(label: "S1", confirmed: false)
            XCTFail("unconfirmed removal must reject")
        } catch { XCTAssertEqual(error as? ScarecrowVoiceClipError, .remote("removal requires explicit confirmation")) }
        XCTAssertNotNil(bridge.references["S1"])
        model.requestRemoval(label: "S1")
        await model.confirmRemoval()
        XCTAssertNil(bridge.references["S1"])
        XCTAssertNotNil(bridge.references["S2"])
        XCTAssertEqual(bridge.names["S1"], "Ada")
        XCTAssertEqual(model.library?.removed["S1"]?.revision, 9)
    }

    func testReassignMovesOnlySelectedReferenceAfterConfirmation() async {
        let (bridge, model) = await make()
        model.requestReassign(label: "S1", target: "S2")  // occupied target is not offered
        XCTAssertNil(model.pendingReassign)
        model.requestReassign(label: "S1", target: "S3")
        XCTAssertTrue(bridge.mutatingCalls.isEmpty)
        await model.confirmReassign()
        XCTAssertNil(bridge.references["S1"])
        XCTAssertNotNil(bridge.references["S3"])
        XCTAssertNotNil(bridge.references["S2"])
    }

    func testPlaybackDisabledVisiblyWithoutReceiptThenNeedsAudio() async {
        let (_, plain) = await make()
        XCTAssertEqual(plain.playbackDisabledReason(for: "S1"), ScarecrowVoicePlayback.missingReceipt)
        XCTAssertEqual(plain.play(label: "S1"), .unavailable(ScarecrowVoicePlayback.missingReceipt))
        let (_, bogus) = await make(receipt: "any-text")
        XCTAssertEqual(bogus.playbackDisabledReason(for: "S1"), ScarecrowVoicePlayback.missingReceipt)
        let (_, ready) = await make(receipt: receipt)
        XCTAssertEqual(ready.playbackDisabledReason(for: "S1"), ScarecrowVoicesViewModel.noClipReason)
        XCTAssertEqual(ready.playbackDisabledReason(for: "S3"), "no-reference")
    }

    func testIncompletePCMDisablesConfirm() async {
        let (bridge, model) = await make()
        XCTAssertNotNil(model.confirmDisabledReason(for: "S1"))
        bridge.failOpen = true
        await model.loadClip(label: "S1", recordingID: "r", entryID: "e", expectedRevision: 1,
                             expectedSourceSHA256: String(repeating: "c", count: 64),
                             snapshotDigest: String(repeating: "d", count: 64))
        XCTAssertEqual(model.clipStates["S1"], .incomplete("pcm incomplete"))
        XCTAssertTrue(model.confirmDisabledReason(for: "S1")?.contains(ScarecrowVoicesViewModel.incompleteReason) == true)
        await model.confirmTentative(label: "S1")
        XCTAssertFalse(bridge.mutatingCalls.contains("confirm"))
    }

    func testDisabledVoicesSendsNothingAndSaysSo() async {
        let bridge = VoicesBridge()
        bridge.enabled = false
        let model = ScarecrowVoicesViewModel(client: ScarecrowVoiceClient(transport: bridge, requestDeadline: 5))
        await model.refresh()
        XCTAssertFalse(model.isEnabled)
        await model.setRemember(false)
        await model.rename(label: "S1", to: "X")
        model.requestRemoval(label: "S1")
        await model.previewImport([.init(label: "H", name: "Q")])
        XCTAssertNil(model.pendingRemoval)
        XCTAssertTrue(bridge.mutatingCalls.isEmpty)
        XCTAssertNotNil(model.confirmDisabledReason(for: "S1"))
    }

    func testHistoricalImportPreviewThenConfirmNeverOverwrites() async {
        let (bridge, model) = await make()
        let entries: [ScarecrowVoiceImportEntry] = [.init(label: "H1", name: "Dee"), .init(label: "S2", name: "Other")]
        await model.previewImport(entries)
        XCTAssertEqual(model.importPlan?.add.map(\.label), ["H1"])
        XCTAssertEqual(model.importPlan?.conflicts.map(\.label), ["S2"])
        XCTAssertNil(bridge.names["H1"], "preview writes nothing")
        await model.confirmImport()
        XCTAssertEqual(bridge.names["H1"], "Dee")
        XCTAssertEqual(bridge.names["S2"], "Bo")
        XCTAssertNil(model.importPlan)
    }

    func testImportResponsesWithForeignSchemaAreRejected() async {
        let bridge = VoicesBridge()
        let client = ScarecrowVoiceClient(transport: bridge, requestDeadline: 5)
        let entries: [ScarecrowVoiceImportEntry] = [.init(label: "H1", name: "Dee")]
        for schema in ["voice_library_v1", "voice_import_preview_v2", ""] {
            bridge.importSchemaOverride = schema
            do {
                _ = try await client.previewImport(entries)
                XCTFail("preview accepted schema \(schema)")
            } catch {}
            do {
                _ = try await client.confirmImport(entries, digest: String(repeating: "e", count: 64), confirmed: true)
                XCTFail("confirm accepted schema \(schema)")
            } catch {}
        }
        bridge.importSchemaOverride = nil
        let plan = try? await client.previewImport([.init(label: "H2", name: "Eve")])
        XCTAssertEqual(plan?.add.map(\.label), ["H2"])
    }
}
