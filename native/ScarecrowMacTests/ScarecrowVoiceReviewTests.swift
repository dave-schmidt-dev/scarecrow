import XCTest
@testable import ScarecrowMac

@MainActor
private final class ReviewBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [(name: String, payload: [String: Any])] = []
    var failure: (code: String, message: String)?
    var references: [String: Any] = [:]
    var names: [String: String] = [:]
    var artifactAvailable = true
    var unavailableReason: String?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append((name, payload))
        if let failure {
            return ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: false, state: "idle",
                                                      errorCode: failure.code, error: failure.message)
        }
        let body: [String: Any]
        switch name {
        case ScarecrowVoiceWire.submitCommand: body = ["job_id": "job-1", "artifact_sha256": String(repeating: "a", count: 64)]
        case ScarecrowVoiceWire.statusCommand:
            body = ["started": true, "stopped": false,
                    "jobs": ["job-1": ["state": "running", "progress": 0.5, "attempts": 1, "error": NSNull()]]]
        case ScarecrowVoiceWire.inferenceCancelCommand: body = ["job_id": payload["job_id"] ?? "", "cancelled": true]
        case ScarecrowVoiceWire.stopCommand: body = ["stopped": true]
        default: body = reference(payload)
        }
        return ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: true, state: "idle",
                                                  payloadData: try JSONSerialization.data(withJSONObject: body))
    }

    private func reference(_ payload: [String: Any]) -> [String: Any] {
        if payload["action"] as? String == "read" {
            return ["schema": "voice_references_v1", "names": names, "references": references]
        }
        let label = payload["label"] as! String
        names[label] = payload["name"] as? String
        var status = "names_only", reason = "remember_off_or_unconfirmed", created = false
        if payload["remember_on"] as? Bool == true, payload["confirmed"] as? Bool == true {
            if !artifactAvailable { status = "unavailable"; reason = "missing_artifact" }
            else if let unavailableReason { status = "unavailable"; reason = unavailableReason }
            else if references[label] != nil { status = "pending"; reason = "already_pending" }
            else {
                status = "pending"; reason = "created"; created = true
                references[label] = ["name": payload["name"] as Any, "state": "pending",
                                     "provenance": ["model_id": "m", "extraction_kind": "excerpt",
                                                    "calibration_receipt": "", "unknown": 3]]
            }
        }
        return ["schema": "voice_reference_confirm_v1", "label": label, "status": status, "reason": reason,
                "name_persisted": true, "reference_created": created]
    }
}

@MainActor
final class ScarecrowVoiceReviewTests: XCTestCase {
    private func make() -> (ReviewBridge, ScarecrowVoiceClient) {
        let bridge = ReviewBridge()
        return (bridge, ScarecrowVoiceClient(transport: bridge, requestDeadline: 5))
    }

    func testCommandNamesAndPayloadsMatchWire() {
        XCTAssertEqual(ScarecrowVoiceWire.inferenceCommands,
                       ["voice_inference_submit", "voice_inference_status", "voice_inference_cancel",
                        "voice_inference_stop", "recording_voice_reference"])
        XCTAssertEqual(ScarecrowVoiceWire.inferenceCapability, "voice_inference_v1")
        for name in ScarecrowVoiceWire.inferenceCommands {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(name))
        }
        let digest = String(repeating: "b", count: 64)
        let submit = ScarecrowVoiceWire.submitPayload(recordingID: "r", entryID: "e", expectedRevision: 2,
                                                      expectedSourceSHA256: digest, snapshotDigest: digest)
        XCTAssertEqual(Set(submit.keys), ["recording_id", "entry_id", "expected_revision",
                                          "expected_source_sha256", "snapshot_digest"])
        let confirm = ScarecrowVoiceWire.referenceConfirmPayload(label: "S1", name: "Ann", rememberOn: true,
                                                                 confirmed: true, jobID: "j")
        XCTAssertEqual(Set(confirm.keys), ["action", "label", "name", "remember_on", "confirmed", "job_id"])
        XCTAssertEqual(confirm["action"] as? String, "confirm")
        XCTAssertNil(ScarecrowVoiceWire.referenceConfirmPayload(label: "S1", name: "A", rememberOn: false,
                                                                confirmed: true, jobID: nil)["job_id"])
        XCTAssertEqual(ScarecrowVoiceWire.referenceReadPayload()["action"] as? String, "read")
    }

    func testWireDecodeSubmitStatusCancelStop() async throws {
        let (bridge, client) = make()
        let submitted = try await client.submitInference(recordingID: "r", entryID: "e", expectedRevision: 1,
                                                         expectedSourceSHA256: String(repeating: "c", count: 64),
                                                         snapshotDigest: String(repeating: "d", count: 64))
        XCTAssertEqual(submitted.jobID, "job-1")
        let status = try await client.inferenceStatus()
        XCTAssertEqual(status.jobs["job-1"]?.state, "running")
        XCTAssertEqual(status.jobs["job-1"]?.isTerminal, false)
        XCTAssertNil(status.jobs["job-1"]?.error)
        let cancelled = try await client.cancelInference(jobID: "job-1")
        XCTAssertTrue(cancelled.cancelled)
        let stopped = try await client.stopInference()
        XCTAssertTrue(stopped.stopped)
        XCTAssertEqual(bridge.calls.map(\.name), ["voice_inference_submit", "voice_inference_status",
                                                  "voice_inference_cancel", "voice_inference_stop"])
    }

    func testUnavailableIsAnErrorNeverSuccess() async {
        let (bridge, client) = make()
        bridge.failure = ("unavailable", "source artifact unavailable")
        do {
            _ = try await client.submitInference(recordingID: "r", entryID: "e", expectedRevision: 1,
                                                 expectedSourceSHA256: String(repeating: "c", count: 64),
                                                 snapshotDigest: String(repeating: "d", count: 64))
            XCTFail("unavailable must throw")
        } catch { XCTAssertEqual(error as? ScarecrowVoiceClipError, .unavailable("source artifact unavailable")) }
    }

    func testMissingArtifactKeepsNameAndShowsUnavailable() async throws {
        let (bridge, client) = make()
        bridge.artifactAvailable = false
        let model = ScarecrowVoiceReviewViewModel(client: client, label: "S1", name: " Ann ")
        model.rememberOn = true
        await model.confirm()
        XCTAssertEqual(model.phase, .unavailable("missing_artifact"))
        XCTAssertEqual(model.statusText, ScarecrowVoiceReviewViewModel.unavailableNotice)
        XCTAssertEqual(bridge.names["S1"], "Ann")
        XCTAssertNil(model.reference)
        let admission = try await client.confirmReference(label: "S1", name: "Ann", rememberOn: true,
                                                          confirmed: true, jobID: nil)
        XCTAssertEqual(admission, .unavailable("missing_artifact"))
    }

    func testAdmissionReasonsHaveAccurateActionableCopy() async {
        let cases = [
            (
                "duration_below_10s",
                "This clip is under 10 seconds. Your name is saved. Choose a longer passage to add a voice sample."
            ),
            (
                "invalid_source_duration",
                "The clip length could not be verified. Your name is saved. Choose another passage."
            ),
            (
                "capacity_full",
                "This person already has 10 saved voice clips. Your name is saved. Open Settings > Voices & People to remove a clip before adding another."
            ),
            (
                "capacity_unavailable",
                "Scarecrow could not verify this person's saved clip count. Your name is saved. Check Settings > Voices & People before trying again."
            ),
        ]

        for (reason, expectedCopy) in cases {
            let (bridge, client) = make()
            bridge.unavailableReason = reason
            let model = ScarecrowVoiceReviewViewModel(client: client, label: "S1", name: "Ann")
            model.rememberOn = true

            await model.confirm()

            XCTAssertEqual(model.phase, .unavailable(reason), reason)
            XCTAssertEqual(model.statusText, expectedCopy, reason)
            XCTAssertEqual(bridge.names["S1"], "Ann", reason)
            XCTAssertNil(model.reference, reason)
        }
    }

    func testPendingReferenceIsLabeledNotUsedForMatching() async throws {
        let (_, client) = make()
        let model = ScarecrowVoiceReviewViewModel(client: client, label: "S1", name: "Ann")
        model.rememberOn = true
        await model.confirm()
        XCTAssertEqual(model.phase, .pending(alreadyPending: false))
        XCTAssertEqual(model.reference?.isPending, true)
        XCTAssertEqual(model.reference?.isUsedForMatching, false)
        XCTAssertEqual(model.reference?.provenance?.modelID, "m")
        XCTAssertEqual(model.statusText, ScarecrowVoiceReviewViewModel.pendingNotice)
        XCTAssertTrue(ScarecrowVoiceReviewViewModel.pendingNotice.contains("not used for matching"))
    }

    func testExplicitRememberOffNeverEnrolls() async throws {
        let (bridge, client) = make()
        let model = ScarecrowVoiceReviewViewModel(client: client, label: "S1", name: "Ann")
        XCTAssertTrue(model.rememberOn, "default ON until the store preference loads")
        XCTAssertTrue(bridge.calls.isEmpty, "construction and toggling must not call the service")
        model.rememberOn = true
        XCTAssertTrue(bridge.calls.isEmpty)
        model.rememberOn = false
        await model.confirm()
        XCTAssertEqual(model.phase, .namesOnly)
        XCTAssertNil(model.reference)
        XCTAssertEqual(bridge.calls.first?.payload["remember_on"] as? Bool, false)
    }

    func testConfirmIsIdempotentAtClientLevel() async throws {
        let (bridge, client) = make()
        async let first = client.confirmReference(label: "S1", name: "Ann", rememberOn: true, confirmed: true, jobID: "j")
        async let second = client.confirmReference(label: "S1", name: "Ann", rememberOn: true, confirmed: true, jobID: "j")
        let both = try await [first, second]
        XCTAssertEqual(both[0], both[1])
        XCTAssertEqual(bridge.calls.count, 1, "concurrent identical confirms share one request")
        let again = try await client.confirmReference(label: "S1", name: "Ann", rememberOn: true,
                                                      confirmed: true, jobID: "j")
        XCTAssertEqual(again, .pending(alreadyPending: true))
        XCTAssertEqual(bridge.references.count, 1, "at most one pending reference")
    }

    func testEmptyNameCannotConfirm() async {
        let (bridge, client) = make()
        let model = ScarecrowVoiceReviewViewModel(client: client, label: "S1", name: "  ")
        XCTAssertFalse(model.canConfirm)
        await model.confirm()
        XCTAssertTrue(bridge.calls.isEmpty)
    }
}

@MainActor
final class ScarecrowVoiceReviewGatingTests: XCTestCase {
    func testCapabilityAbsentBuildsNoViewModel() {
        let cache = ScarecrowVoiceReviewCache()
        for caps: Set<String> in [[], ["recording_documents"]] {
            XCTAssertNil(cache.viewModel(capabilities: caps, bridge: ReviewBridge(), recordingID: "r", label: "S1"))
        }
    }

    func testCapabilityPresentBuildsOneCachedViewModelPerLabel() {
        let cache = ScarecrowVoiceReviewCache()
        let bridge = ReviewBridge()
        let caps: Set<String> = [ScarecrowVoiceWire.inferenceCapability]
        let a = cache.viewModel(capabilities: caps, bridge: bridge, recordingID: "r", label: "S1")
        XCTAssertNotNil(a)
        XCTAssertTrue(a === cache.viewModel(capabilities: caps, bridge: bridge, recordingID: "r", label: "S1"))
        XCTAssertFalse(a === cache.viewModel(capabilities: caps, bridge: bridge, recordingID: "r", label: "S2"))
        XCTAssertFalse(a === cache.viewModel(capabilities: caps, bridge: bridge, recordingID: "r2", label: "S1"))
        XCTAssertTrue(bridge.calls.isEmpty, "building a model must not call the service")
    }
}
