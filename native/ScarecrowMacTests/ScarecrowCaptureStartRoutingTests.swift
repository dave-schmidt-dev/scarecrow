import Foundation
import XCTest
@testable import ScarecrowMac

/// Production VM and synthetic bridge only: no app, permission prompt, or capture runtime.
@MainActor
final class ScarecrowCaptureStartRoutingTests: XCTestCase {
    func testImmediateStartCannotOvertakeQueuedAllBeforeMetadataRuns() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "include")
        fixture.model.selectRoutingMode(.all)
        XCTAssertEqual(fixture.model.desiredRoutingMode, .all)
        XCTAssertEqual(fixture.model.queuedCaptureEdit?.routingMode, .all)
        XCTAssertFalse(fixture.model.canStart, "Explicit All is not yet acknowledged; Start must wait visibly")
        XCTAssertTrue(fixture.model.captureRoutingStartNotice?.contains("Updating") == true)
        fixture.model.start() // Same MainActor turn: the metadata task has not run.
        try await fixture.observeRoutingBeforeStart(at: 1, sessionStarted: true)
    }

    func testImmediateStartCannotOvertakeAllQueuedBehindInFlightSnapshot() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "include")
        fixture.model.requestCaptureSnapshot()
        try await fixture.wait { fixture.bridge.calls.count == 2 }
        XCTAssertEqual(fixture.bridge.calls[1].name, "capture_snapshot")
        fixture.model.selectRoutingMode(.all)
        XCTAssertFalse(fixture.model.canStart, "Pending All behind a read must gate Start")
        fixture.model.start()
        fixture.bridge.reply(try fixture.snapshot(mode: "include"), command: "capture_snapshot", state: .idle)
        fixture.finish(1)
        try await fixture.observeRoutingBeforeStart(at: 2, sessionStarted: false)
    }

    func testFailedOrStaleReadbackPreservesAllDraftAndDoesNotPermitStart() async throws {
        for failure in ["negative-event", "stale-generation"] {
            let fixture = Fixture()
            defer { fixture.cleanup() }
            try await fixture.hydrate(mode: "include")
            fixture.model.captureRefreshRequired = true
            fixture.model.selectRoutingMode(.all)
            try await fixture.wait { fixture.bridge.calls.count == 2 }
            if failure == "negative-event" {
                fixture.bridge.reply(nil, command: "capture_snapshot", ok: false, state: .idle)
            } else {
                fixture.bridge.reply(try fixture.snapshot(mode: "include", generation: 40), command: "capture_snapshot", state: .idle)
            }
            fixture.finish(1) // Negative event and successful send is a distinct failure path.
            try await fixture.settleMetadata()
            XCTAssertTrue(fixture.model.captureRefreshRequired, failure)
            XCTAssertEqual(fixture.model.desiredRoutingMode, .all, failure)
            XCTAssertEqual(fixture.model.queuedCaptureEdit?.routingMode, .all, failure)
            XCTAssertFalse(fixture.model.canStart, "Unknown routing readback must gate Start: \(failure)")
            XCTAssertTrue(fixture.model.captureRoutingStartNotice?.contains("unknown") == true)
            fixture.model.start()
            XCTAssertFalse(fixture.model.isStarting, "Rejected Start must not acquire its lifecycle lease: \(failure)")
            try await fixture.settleMetadata()
            XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "start" }, failure)
            XCTAssertEqual(fixture.model.desiredRoutingMode, .all, failure)
            XCTAssertEqual(fixture.model.queuedCaptureEdit?.routingMode, .all, failure)
        }
    }

    func testAcknowledgedAllStartsNormallyAndRetainsAllAfterGenerationReadback() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "all")
        XCTAssertTrue(fixture.model.canStart)
        fixture.model.start()
        try await fixture.wait { fixture.bridge.calls.count == 2 }
        XCTAssertEqual(fixture.bridge.calls[1].name, "start")
        fixture.emitSessionStarted()
        fixture.bridge.reply(nil, command: "start", state: .recording)
        fixture.finish(1)
        try await fixture.wait { fixture.bridge.calls.count == 3 }
        XCTAssertEqual(fixture.bridge.calls[2].name, "capture_snapshot")
        fixture.bridge.reply(try fixture.snapshot(mode: "all", generation: 42), command: "capture_snapshot")
        fixture.finish(2)
        try await fixture.settleMetadata()
        XCTAssertEqual(fixture.model.runtimeState, .recording)
        XCTAssertEqual(fixture.model.desiredRoutingMode, .all)
        XCTAssertNil(fixture.model.queuedCaptureEdit)
        XCTAssertEqual(fixture.bridge.calls.filter { $0.name != "annotations" }.map(\.name), ["capture_snapshot", "start", "capture_snapshot"])
    }

    func testRoutingChoicesDuringStartingCannotCreateLateDraft() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "all")
        fixture.model.start()
        XCTAssertTrue(fixture.model.isStarting)
        XCTAssertFalse(fixture.model.canSelectCaptureRoutingMode)
        fixture.model.selectRoutingMode(.include)
        if let app = fixture.model.captureApps.first(where: { $0.isSelectable }) {
            fixture.model.selectCaptureApp(app, selected: true)
        }
        XCTAssertNil(fixture.model.queuedCaptureEdit)
        XCTAssertNil(fixture.model.captureIntent.routingMode)
        XCTAssertNil(fixture.model.captureIntent.excludeBundleIDs)
        try await fixture.wait { fixture.bridge.calls.count == 2 }
        XCTAssertEqual(fixture.bridge.calls[1].name, "start")
        fixture.emitSessionStarted()
        fixture.bridge.reply(nil, command: "start", state: .recording)
        fixture.finish(1)
        try await fixture.wait { fixture.bridge.calls.count == 3 }
        fixture.bridge.reply(try fixture.snapshot(mode: "all", generation: 42), command: "capture_snapshot")
        fixture.finish(2)
        try await fixture.settleMetadata()
        XCTAssertEqual(fixture.model.desiredRoutingMode, .all)
        XCTAssertNil(fixture.model.queuedCaptureEdit)
        XCTAssertTrue(fixture.model.canSelectCaptureRoutingMode, "Routing remains selectable once Start settles")
    }

    func testAcknowledgedNonAllPolicyIsRetainedWithoutForcingAll() async throws {
        for mode in ["include", "exclude"] {
            let fixture = Fixture()
            defer { fixture.cleanup() }
            try await fixture.hydrate(mode: mode)
            XCTAssertTrue(fixture.model.canStart)
            XCTAssertNil(fixture.model.captureRoutingStartNotice)
            fixture.model.start()
            try await fixture.wait { fixture.bridge.calls.count == 2 }
            XCTAssertEqual(fixture.bridge.calls[1].name, "start")
            fixture.emitSessionStarted()
            fixture.bridge.reply(nil, command: "start", state: .recording)
            fixture.finish(1)
            try await fixture.wait { fixture.bridge.calls.count == 3 }
            fixture.bridge.reply(try fixture.snapshot(mode: mode, generation: 42), command: "capture_snapshot")
            fixture.finish(2)
            try await fixture.settleMetadata()
            XCTAssertEqual(fixture.model.desiredRoutingMode.rawValue, mode)
            XCTAssertEqual(fixture.model.selectedCaptureApps(mode: .include), [])
            XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "capture_preferences_update" })
        }
    }

    func testCASFailureRequiresReadbackAndDisconnectCannotReleaseStart() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "include")
        fixture.model.selectRoutingMode(.all)
        try await fixture.wait { fixture.bridge.calls.count == 2 }
        XCTAssertFalse(fixture.model.canStart)
        fixture.bridge.reply(nil, command: "capture_preferences_update", ok: false, state: .idle)
        fixture.finish(1, error: ScarecrowBridgeClientError.commandFailed("stale preferences revision"))
        try await fixture.wait { fixture.bridge.calls.count == 3 }
        XCTAssertEqual(fixture.bridge.calls[2].name, "capture_snapshot")
        XCTAssertTrue(fixture.model.captureRefreshRequired)
        XCTAssertFalse(fixture.model.canStart)
        XCTAssertTrue(fixture.model.captureRoutingStartNotice?.contains("unknown") == true)
        fixture.model.start()
        XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "start" })
        fixture.bridge.reply(try fixture.snapshot(mode: "include", revision: 8), command: "capture_snapshot", state: .idle)
        fixture.finish(2)
        try await fixture.settleMetadata()
        XCTAssertTrue(fixture.model.canStart, "Fresh authoritative saved policy releases the gate; failure does not auto-start")
        XCTAssertEqual(fixture.model.desiredRoutingMode, .include)
        XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "start" })
        fixture.bridge.disconnect()
        XCTAssertFalse(fixture.model.canStart)
        fixture.model.start()
        XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "start" })
    }

    func testStartReReadsTheWholeGateAfterTheMicrophonePrompt() async throws {
        let permission = PromptHookPermission()
        let fixture = Fixture(permission: permission)
        defer { fixture.cleanup() }
        try await fixture.hydrate(mode: "all")
        XCTAssertTrue(fixture.model.canStart)
        // Routing readback is lost while the prompt is up: connection and runtime are still fine.
        permission.duringPrompt = { fixture.model.captureRefreshRequired = true }
        fixture.model.start()
        // The lost readback triggers a re-read; it fails too, so the selection stays unknown.
        try await fixture.wait { fixture.bridge.calls.count == 2 }
        fixture.bridge.reply(nil, command: "capture_snapshot", ok: false, state: .idle)
        fixture.finish(1)
        try await fixture.wait { !fixture.model.isStarting }
        try await fixture.settleMetadata()
        XCTAssertFalse(fixture.bridge.calls.contains { $0.name == "start" },
                       "A gate that closed during the prompt must stop Start; calls: \(fixture.bridge.calls.map(\.name))")
        XCTAssertFalse(fixture.model.canStart)
        XCTAssertEqual(fixture.model.recorderAccess.label, "CHECK AUDIO")
    }

    func testLegacyPeerStartDoesNotRequireCapturePreferenceReadback() async throws {
        let fixture = Fixture()
        defer { fixture.cleanup() }
        fixture.model.capabilities = []
        XCTAssertTrue(fixture.model.canStart)
        XCTAssertNil(fixture.model.captureRoutingStartNotice)
        fixture.model.start()
        try await fixture.wait { fixture.bridge.calls.count == 1 }
        XCTAssertEqual(fixture.bridge.calls[0].name, "start")
        fixture.finish(0)
    }

    @MainActor
    private final class Fixture {
        let bridge = CaptureFakeBridge()
        let model: ScarecrowLocalRecorderViewModel
        private var finished = Set<Int>()

        init(permission: (any ScarecrowMacMicrophonePermissionProviding)? = nil) {
            if let permission {
                model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: permission)
                model.connectionState = .connected
            } else {
                model = CaptureFakeBridge.model(bridge)
            }
            model.runtimeState = .idle
            model.capabilities = ["capture_snapshot", "capture_preferences_update"]
        }

        func snapshot(mode: String, revision: Int = 7, generation: Int = 41) throws -> ScarecrowCaptureSnapshot {
            let original = try CaptureFakeBridge.snapshot(revision: revision, generation: generation, routingMode: mode)
            var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
            var preferences = try XCTUnwrap(payload["preferences"] as? [String: Any])
            preferences["include_bundle_ids"] = [String]()
            payload["preferences"] = preferences
            return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
        }

        func hydrate(mode: String) async throws {
            model.requestCaptureSnapshot()
            try await wait { self.bridge.calls.count == 1 }
            bridge.reply(try snapshot(mode: mode), command: "capture_snapshot", state: .idle)
            finish(0)
            try await settleMetadata()
            XCTAssertEqual(model.captureGenerationFloor, 41)
            XCTAssertEqual(model.selectedCaptureApps(mode: .include), [])
        }

        func observeRoutingBeforeStart(at index: Int, sessionStarted: Bool) async throws {
            try await wait { self.bridge.calls.count > index }
            let next = bridge.calls[index]
            XCTAssertEqual(next.name, "capture_preferences_update", "Routing CAS must settle before Start; actual command order: \(bridge.calls.map(\.name))")
            if next.name == "capture_preferences_update" {
                XCTAssertEqual(next.payload["expected_revision"], "7")
                XCTAssertTrue(next.payload["changes"]?.contains("all") == true)
                bridge.reply(try snapshot(mode: "all", revision: 8), command: next.name, state: .idle)
                finish(index)
                try await settleMetadata()
                XCTAssertEqual(model.desiredRoutingMode, .all)
                XCTAssertNil(model.queuedCaptureEdit)
                XCTAssertTrue(model.canStart)
                XCTAssertFalse(bridge.calls.contains { $0.name == "start" })
                let startIndex = bridge.calls.count
                model.start() // A new explicit press, after the routing acknowledgment.
                try await wait { self.bridge.calls.count > startIndex }
                XCTAssertEqual(bridge.calls[startIndex].name, "start")
                XCTAssertEqual(bridge.calls.filter { $0.name == "start" }.count, 1)
                emitSessionStarted()
                bridge.reply(nil, command: "start", state: .recording)
                finish(startIndex)
                try await wait { self.bridge.calls.count > startIndex + 1 }
                XCTAssertEqual(bridge.calls[startIndex + 1].name, "capture_snapshot")
                bridge.reply(try snapshot(mode: "all", revision: 8, generation: 42), command: "capture_snapshot")
                finish(startIndex + 1)
                try await settleMetadata()
                XCTAssertEqual(model.runtimeState, .recording)
                XCTAssertEqual(model.captureGenerationFloor, 42)
                XCTAssertEqual(model.captureSnapshot?.preferences?.routingMode, .all)
                XCTAssertEqual(model.desiredRoutingMode, .all)
                XCTAssertNil(model.queuedCaptureEdit)
                XCTAssertNil(model.captureIntent.routingMode)
                XCTAssertEqual(bridge.calls.filter { $0.name == "start" }.count, 1)
                XCTAssertEqual(bridge.calls.filter { $0.name == "capture_preferences_update" }.count, 1)
                return
            }
            guard next.name == "start" else { return }
            // Drive the original bug through a legitimate new-generation response,
            // rather than inferring draft loss merely from the command-order failure.
            if sessionStarted {
                emitSessionStarted()
                XCTAssertEqual(model.desiredRoutingMode, .all, "session_started must not erase the unsent explicit All choice")
                XCTAssertEqual(model.queuedCaptureEdit?.routingMode, .all, "Session telemetry reset must not drop pending routing")
            }
            bridge.reply(nil, command: "start", state: sessionStarted ? .recording : .idle)
            finish(index)
            try await wait { self.bridge.calls.count > index + 1 }
            XCTAssertEqual(bridge.calls[index + 1].name, "capture_snapshot")
            bridge.reply(try snapshot(mode: "include", generation: 42), command: "capture_snapshot", state: sessionStarted ? .recording : .idle)
            finish(index + 1)
            try await settleMetadata()
            XCTAssertEqual(model.captureSnapshot?.preferences?.routingMode, .include)
            XCTAssertEqual(model.captureGenerationFloor, 42)
            XCTAssertEqual(model.desiredRoutingMode, .all, "New-generation readback must not erase the user's unsent explicit All")
            XCTAssertEqual(model.queuedCaptureEdit?.routingMode, .all, "Unsent routing intent must survive or block Start")
            XCTAssertFalse(bridge.calls.contains { $0.name == "capture_preferences_update" }, "Reproduction records that no update ever reached the bridge")
        }

        func emitSessionStarted() {
            bridge.onEvent?(.init(name: "session_started", state: .recording, text: nil, source: nil,
                                  micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        }

        func settleMetadata() async throws {
            try await wait {
                for index in self.bridge.calls.indices where !self.finished.contains(index)
                    && self.bridge.calls[index].name == "annotations" {
                    self.finish(index)
                }
                return self.model.automaticMetadataRefreshTask == nil
            }
        }

        func finish(_ index: Int, error: Error? = nil) {
            guard finished.insert(index).inserted else { return }
            bridge.finish(index, error: error)
        }

        func cleanup() {
            // Disconnect first so resumed command callbacks cannot schedule more work.
            bridge.disconnect()
            model.automaticMetadataRefreshTask?.cancel()
            for index in bridge.calls.indices where !finished.contains(index) {
                finished.insert(index)
                bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic fixture cleanup"))
            }
        }

        func wait(_ condition: () -> Bool, file: StaticString = #filePath, line: UInt = #line) async throws {
            let deadline = Date().addingTimeInterval(2)
            while !condition(), Date() < deadline {
                try await Task.sleep(for: .milliseconds(2))
            }
            guard condition() else {
                XCTFail("Synthetic bridge dispatch did not reach expected state within 2s; calls: \(bridge.calls.map(\.name))", file: file, line: line)
                throw WaitFailure.timeout
            }
        }
    }

    private enum WaitFailure: Error { case timeout }

    /// Grants access, running a hook first to change readiness while the prompt is up.
    private final class PromptHookPermission: ScarecrowMacMicrophonePermissionProviding {
        var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
        var duringPrompt: (@MainActor () -> Void)?

        func requestRecordingPermission() async -> Bool {
            await duringPrompt?()
            return true
        }
    }
}
