import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

private let installCommand =
    "~/.venvs/speech/bin/python -m speech_stack.model_assets install cohere-transcribe-2.0-nano-q4"

private func modelState(
    status: ScarecrowTranscriptionModelState.Status = .ok,
    revision: Int = 0,
    selected: ScarecrowTranscriptionModelChoice = .parakeet11B,
    active: ScarecrowTranscriptionModelChoice? = nil,
    cohere: ScarecrowCohereAvailability,
    failureCode: String? = nil
) -> ScarecrowTranscriptionModelState {
    let needsInstall = cohere != .ready && cohere != .updateRequired
    return .init(
        status: status, revision: revision, selected: selected, active: active, cohere: cohere,
        installCommand: needsInstall ? installCommand : nil, failureCode: failureCode)
}

@MainActor
private final class FakeTranscriptionModelService: ScarecrowTranscriptionModelServing {
    var state: ScarecrowTranscriptionModelState
    var loadCalls = 0
    var recheckCalls = 0
    var selectCalls: [(ScarecrowTranscriptionModelChoice, Int)] = []
    /// What a recheck reports, for example once the owner has installed the files.
    var stateAfterRecheck: ScarecrowTranscriptionModelState?

    init(state: ScarecrowTranscriptionModelState) {
        self.state = state
    }

    func load(completion: @escaping Completion) {
        loadCalls += 1
        completion(.success(state))
    }

    func recheck(completion: @escaping Completion) {
        recheckCalls += 1
        if let stateAfterRecheck { state = stateAfterRecheck }
        completion(.success(state))
    }

    func select(
        _ choice: ScarecrowTranscriptionModelChoice,
        expectedRevision: Int,
        completion: @escaping Completion
    ) {
        selectCalls.append((choice, expectedRevision))
        guard choice == .parakeet11B || state.cohere == .ready else {
            let recovery: ScarecrowTranscriptionRecoveryAction =
                state.cohere == .updateRequired ? .updateWorker : .installModel
            completion(.success(modelState(
                status: .refused(code: recovery.rawValue, recovery: recovery),
                revision: state.revision,
                selected: state.selected,
                active: state.active,
                cohere: state.cohere,
                failureCode: state.failureCode)))
            return
        }
        state = modelState(
            status: choice == state.selected ? .unchanged : .saved,
            revision: choice == state.selected ? state.revision : state.revision + 1,
            selected: choice,
            active: state.active,
            cohere: state.cohere)
        completion(.success(state))
    }
}

@MainActor
private final class OldWorkerTranscriptionBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    let transport = ScarecrowBridgeComponentTransportState()
    var writtenFrames: [Data] = []

    init(capabilities: Set<String>) {
        transport.negotiated(capabilities)
    }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func subscribeComponentConnectionStates(
        _ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable {
        transport.subscribe(handler)
    }

    func sendComponentCommand(
        name: String,
        payload: [String: Any],
        requestID: String,
        timeout: TimeInterval
    ) async throws -> ScarecrowRecordingDocumentResponse {
        try await transport.send(name: name, payload: payload, requestID: requestID, timeout: timeout) { frame in
            writtenFrames.append(frame)
        }
    }
}

@MainActor
final class ScarecrowTranscriptionModelTests: XCTestCase {
    private var windows: [NSWindow] = []

    override func tearDown() {
        for window in windows {
            window.contentView = nil
            window.close()
        }
        windows.removeAll()
        super.tearDown()
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    private func modelsViewModel(service: FakeTranscriptionModelService) -> ScarecrowModelsViewModel {
        let now = Date(timeIntervalSince1970: 1_000)
        let client = ScarecrowComponentClient { role, completion in
            let identity = ScarecrowComponentIdentity(modelID: "synthetic-\(role.rawValue)")
            let evidence = ScarecrowComponentEvidence(identity: identity, source: "fixture", observedAt: now)
            completion(.success(.init(
                role: role,
                state: .loaded,
                observedAt: now,
                source: "fixture",
                asset: evidence,
                runtime: evidence)))
            return {}
        }
        return ScarecrowModelsViewModel(
            client: client,
            selectionClient: ModelsRenderSelection(),
            transcriptionClient: service,
            clock: { now },
            draftStorage: nil)
    }

    private func renderSelector(
        _ service: FakeTranscriptionModelService,
        width: Int,
        height: Int = 620,
        expandDetails: Bool = false
    ) -> (NSHostingView<AnyView>, ScarecrowModelsViewModel) {
        let vm = modelsViewModel(service: service)
        vm.transcription?.load()
        vm.transcription?.isDetailsExpanded = expandDetails
        let host = NSHostingView(rootView: AnyView(
            ScarecrowMacContentView.modelsSettingsCard(model: vm, scrollsReadiness: false)))
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .darkAqua)
        window.contentView = host
        windows.append(window)
        host.layoutSubtreeIfNeeded()
        window.displayIfNeeded()
        return (host, vm)
    }

    private func field(_ id: String, in host: NSView) throws -> NSTextField {
        try XCTUnwrap(
            descendants(host).compactMap { $0 as? NSTextField }
                .first { $0.accessibilityIdentifier() == id },
            "Missing NSTextField \(id)")
    }

    private func radio(_ choice: ScarecrowTranscriptionModelChoice, in host: NSView) throws -> ScarecrowTranscriptionRadioControl.RadioButton {
        let id = "scarecrow.settings.models.transcription.option.\(choice.rawValue)"
        return try XCTUnwrap(
            descendants(host).compactMap { $0 as? ScarecrowTranscriptionRadioControl.RadioButton }
                .first { $0.accessibilityIdentifier() == id },
            "Missing radio \(id)")
    }

    private func actionButton(_ suffix: String, in host: NSView) throws -> ScarecrowTranscriptionActionButton.ActionButton {
        let id = "scarecrow.settings.models.transcription.\(suffix)"
        return try XCTUnwrap(
            descendants(host).compactMap { $0 as? ScarecrowTranscriptionActionButton.ActionButton }
                .first { $0.accessibilityIdentifier() == id },
            "Missing action button \(id)")
    }

    private func assertContained(_ view: NSView, in host: NSView, width: Int, label: String) {
        let rect = host.convert(view.bounds, from: view)
        XCTAssertGreaterThanOrEqual(rect.minX, 0, label)
        XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width) + 0.5, label)
        XCTAssertGreaterThan(rect.height, 10, label)
    }

    func testOldWorkerWithoutTranscriptionCapabilityReportsUpdateRequiredAndKeepsParakeet() async {
        let bridge = OldWorkerTranscriptionBridge(capabilities: ["component_settings_v1"])
        let client = ScarecrowBridgeTranscriptionModelClient(bridge: bridge)
        var loaded: ScarecrowTranscriptionModelState?
        client.load { result in
            if case .success(let state) = result { loaded = state }
        }
        for _ in 0..<100 where loaded == nil { await Task.yield() }
        XCTAssertEqual(loaded?.selected, .parakeet11B)
        XCTAssertEqual(loaded?.cohere, .updateRequired)
        XCTAssertTrue(bridge.writtenFrames.isEmpty)

        var refused: ScarecrowTranscriptionModelState?
        client.select(.cohereNanoQ4, expectedRevision: 0) { result in
            if case .success(let state) = result { refused = state }
        }
        for _ in 0..<100 where refused == nil { await Task.yield() }
        XCTAssertEqual(refused?.selected, .parakeet11B)
        XCTAssertEqual(refused?.status, .refused(code: "update_worker", recovery: .updateWorker))
    }

    private func negotiatedReply(
        selected: Any = "parakeet-1.1b",
        availability: String = "not_installed",
        extras: [String: Any] = [:],
        cohereExtras: [String: Any] = [:]
    ) -> [String: Any] {
        var model: [String: Any] = [
            "status": "ok",
            "code": NSNull(),
            "recovery_action": NSNull(),
            "revision": 3,
            "selected": selected,
            "cohere": ["availability": availability].merging(cohereExtras) { $1 },
        ]
        model.merge(extras) { $1 }
        return ["transcription_model": model]
    }

    func testNegotiatedReplyDecodesSelectionActiveModelAndInstallCommand() throws {
        let state = try ScarecrowBridgeTranscriptionModelClient.decode(negotiatedReply(
            selected: "parakeet-1.1b",
            availability: "invalid",
            extras: ["active": ["key": "cohere-nano-q4", "title": "Cohere Nano Q4"]],
            cohereExtras: ["install_command": installCommand, "failure_code": "cohere_assets_invalid"]))
        XCTAssertEqual(state.selected, .parakeet11B)
        XCTAssertEqual(state.active, .cohereNanoQ4)
        XCTAssertEqual(state.cohere, .invalid)
        XCTAssertEqual(state.installCommand, installCommand)
        XCTAssertEqual(state.failureCode, "cohere_assets_invalid")
    }

    func testNegotiatedReplyWithoutOptionalFieldsDecodesForAnOlderRuntime() throws {
        let state = try ScarecrowBridgeTranscriptionModelClient.decode(negotiatedReply(availability: "ready"))
        XCTAssertNil(state.active)
        XCTAssertNil(state.installCommand)
        XCTAssertNil(state.failureCode)
        XCTAssertEqual(state.cohere, .ready)
    }

    func testNegotiatedReplyWithUnknownSelectedKeyIsADecodeErrorNotParakeet() {
        XCTAssertThrowsError(try ScarecrowBridgeTranscriptionModelClient.decode(
            negotiatedReply(selected: "whisper-large"))) { error in
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame)
        }
    }

    func testNegotiatedReplyWithUnknownActiveOrAvailabilityIsADecodeError() {
        let bad: [(String, [String: Any])] = [
            ("unknown active key", negotiatedReply(extras: ["active": ["key": "whisper-large"]])),
            ("active is not an object", negotiatedReply(extras: ["active": "cohere-nano-q4"])),
            ("unknown availability", negotiatedReply(availability: "downloading")),
        ]
        for (label, body) in bad {
            XCTAssertThrowsError(try ScarecrowBridgeTranscriptionModelClient.decode(body), label) { error in
                XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame, label)
            }
        }
    }

    func testNegotiatedReplyWithUnknownRecoveryActionIsADecodeError() {
        var body = negotiatedReply()
        var model = body["transcription_model"] as! [String: Any]
        model["status"] = "refused"
        model["recovery_action"] = "download_model"
        body["transcription_model"] = model
        XCTAssertThrowsError(try ScarecrowBridgeTranscriptionModelClient.decode(body)) { error in
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame)
        }
    }

    func testNegotiatedReplyWithAWrongTypedOptionalFieldIsADecodeError() {
        let bad: [(String, [String: Any])] = [
            ("numeric install_command",
             negotiatedReply(availability: "not_installed", cohereExtras: ["install_command": 7])),
            ("object failure_code",
             negotiatedReply(availability: "invalid", cohereExtras: ["failure_code": ["x": 1]])),
            ("numeric code", negotiatedReply(extras: ["status": "refused", "code": 3])),
            ("numeric recovery_action", negotiatedReply(extras: ["status": "refused", "recovery_action": 3])),
            ("string active", negotiatedReply(extras: ["active": "cohere-nano-q4"])),
        ]
        for (label, body) in bad {
            XCTAssertThrowsError(try ScarecrowBridgeTranscriptionModelClient.decode(body), label) { error in
                XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame, label)
            }
        }
    }

    func testNegotiatedReplyWithNullOptionalFieldsDecodesAsAbsent() throws {
        let state = try ScarecrowBridgeTranscriptionModelClient.decode(negotiatedReply(
            availability: "ready",
            extras: ["active": NSNull(), "code": NSNull(), "recovery_action": NSNull()],
            cohereExtras: ["install_command": NSNull(), "failure_code": NSNull(), "error": NSNull()]))
        XCTAssertNil(state.active)
        XCTAssertNil(state.installCommand)
        XCTAssertNil(state.failureCode)
    }

    func testARefreshRequestedDuringARequestRunsAfterItAndShowsTheCurrentState() {
        final class DeferredService: ScarecrowTranscriptionModelServing {
            var state: ScarecrowTranscriptionModelState
            var pending: [(ScarecrowTranscriptionModelState, Completion)] = []
            init(state: ScarecrowTranscriptionModelState) { self.state = state }
            func load(completion: @escaping Completion) {
                pending.append((state, completion))  // the reply captures the state now
            }
            func recheck(completion: @escaping Completion) {}
            func select(_ choice: ScarecrowTranscriptionModelChoice, expectedRevision: Int, completion: @escaping Completion) {}
        }
        // Recording on Cohere; the saved choice is Parakeet.
        let service = DeferredService(state: modelState(
            revision: 1, selected: .parakeet11B, active: .cohereNanoQ4, cohere: .ready))
        let vm = ScarecrowTranscriptionModelViewModel(client: service)
        vm.load()
        XCTAssertEqual(service.pending.count, 1)

        // Stop finishes while that response is in flight: the lifecycle refresh is queued.
        service.state = modelState(revision: 1, selected: .parakeet11B, active: nil, cohere: .ready)
        vm.load()
        XCTAssertEqual(service.pending.count, 1, "no second request while one is in flight")

        let (stale, completeStale) = service.pending.removeFirst()
        completeStale(.success(stale))
        XCTAssertEqual(service.pending.count, 1, "the queued refresh runs after the response")
        let (current, completeCurrent) = service.pending.removeFirst()
        completeCurrent(.success(current))

        XCTAssertEqual(vm.activeChoice, .parakeet11B)
        XCTAssertNil(vm.recordingModel)
        XCTAssertNil(vm.nextRecordingChoice)
        XCTAssertFalse(vm.isBusy)
    }

    func testDecodeErrorSurfacesAsAnErrorNoticeAndKeepsThePreviousSelection() {
        final class FailingService: ScarecrowTranscriptionModelServing {
            func load(completion: @escaping Completion) { completion(.failure(ScarecrowBridgeClientError.invalidFrame)) }
            func recheck(completion: @escaping Completion) {}
            func select(_ choice: ScarecrowTranscriptionModelChoice, expectedRevision: Int, completion: @escaping Completion) {}
        }
        let vm = ScarecrowTranscriptionModelViewModel(client: FailingService())
        vm.load()
        XCTAssertEqual(vm.selected, .parakeet11B)
        XCTAssertFalse((vm.statusNotice ?? "").isEmpty)
    }

    func testCohereIsNotSelectableBeforeTheFirstAvailabilityResultArrives() {
        final class DeferredService: ScarecrowTranscriptionModelServing {
            var pending: [Completion] = []
            func load(completion: @escaping Completion) { pending.append(completion) }
            func recheck(completion: @escaping Completion) {}
            func select(_ choice: ScarecrowTranscriptionModelChoice, expectedRevision: Int, completion: @escaping Completion) {
                XCTFail("no save before availability is known")
            }
        }
        let service = DeferredService()
        let vm = ScarecrowTranscriptionModelViewModel(client: service)
        XCTAssertFalse(vm.isLoaded)
        XCTAssertFalse(vm.canSelect(.cohereNanoQ4), "before the first load")
        XCTAssertTrue(vm.canSelect(.parakeet11B))

        vm.load()  // the reply is still in flight, as right after launch
        XCTAssertFalse(vm.canSelect(.cohereNanoQ4), "while the first load is in flight")
        vm.select(.cohereNanoQ4)  // a click in that window saves nothing
        XCTAssertEqual(vm.selected, .parakeet11B)

        service.pending.removeFirst()(.success(modelState(revision: 1, cohere: .ready)))
        XCTAssertTrue(vm.canSelect(.cohereNanoQ4), "enabled once availability says ready")
    }

    func testCohereIsRefusedUntilInstalledAndRecheckEnablesIt() {
        let service = FakeTranscriptionModelService(state: modelState(revision: 2, cohere: .partial))
        let vm = ScarecrowTranscriptionModelViewModel(client: service)
        vm.load()
        XCTAssertFalse(vm.canSelect(.cohereNanoQ4))
        XCTAssertEqual(vm.installCommand, installCommand)

        vm.select(.cohereNanoQ4)  // a refusal from the runtime keeps the previous selection
        XCTAssertEqual(vm.selected, .parakeet11B)
        XCTAssertEqual(vm.statusNotice, "Install Cohere Nano Q4 from Terminal before selecting it.")

        service.stateAfterRecheck = modelState(revision: 2, cohere: .ready)  // installed from Terminal
        vm.recheck()
        XCTAssertEqual(service.recheckCalls, 1)
        XCTAssertTrue(vm.canSelect(.cohereNanoQ4))
        XCTAssertNil(vm.installCommand)
        XCTAssertNil(vm.statusNotice)
        vm.select(.cohereNanoQ4)
        XCTAssertEqual(vm.selected, .cohereNanoQ4)
    }

    func testAnInvalidLoadKeepsTheSelectionAndShowsTheTypedFailureAndCommand() {
        let service = FakeTranscriptionModelService(state: modelState(
            revision: 1, selected: .cohereNanoQ4, cohere: .invalid, failureCode: "cohere_assets_invalid"))
        let vm = ScarecrowTranscriptionModelViewModel(client: service)
        vm.load()
        XCTAssertEqual(vm.selected, .cohereNanoQ4)  // never silently changed
        XCTAssertEqual(vm.failureCode, "cohere_assets_invalid")
        XCTAssertEqual(vm.cohereStateText, "Cohere Nano Q4 failed to load (cohere_assets_invalid).")
        XCTAssertEqual(vm.installCommand, installCommand)
        XCTAssertTrue(service.selectCalls.isEmpty)
    }

    func testRecordingModelIsActiveAndTheSavedChoiceIsLabelledNextRecording() {
        let service = FakeTranscriptionModelService(state: modelState(
            revision: 1, selected: .parakeet11B, active: .cohereNanoQ4, cohere: .ready))
        let vm = ScarecrowTranscriptionModelViewModel(client: service)
        vm.load()
        XCTAssertEqual(vm.activeChoice, .cohereNanoQ4)
        XCTAssertEqual(vm.nextRecordingChoice, .parakeet11B)

        service.state = modelState(revision: 1, selected: .cohereNanoQ4, active: .cohereNanoQ4, cohere: .ready)
        vm.load()
        XCTAssertNil(vm.nextRecordingChoice)  // same model: no second label

        service.state = modelState(revision: 1, selected: .cohereNanoQ4, cohere: .ready)
        vm.load()
        XCTAssertEqual(vm.activeChoice, .cohereNanoQ4)  // nothing recording: the saved choice
        XCTAssertNil(vm.nextRecordingChoice)
    }

    func testSelectorRendersEveryStateAtNarrowAndWideWidths() throws {
        let states: [(String, ScarecrowTranscriptionModelState)] = [
            ("ready", modelState(revision: 1, selected: .cohereNanoQ4, cohere: .ready)),
            ("not_installed", modelState(cohere: .notInstalled)),
            ("partial", modelState(cohere: .partial)),
            ("invalid", modelState(revision: 1, selected: .cohereNanoQ4, cohere: .invalid,
                                   failureCode: "cohere_assets_invalid")),
            ("update_required", modelState(cohere: .updateRequired)),
        ]

        for width in [380, 660] {
            for (name, state) in states {
                let service = FakeTranscriptionModelService(state: state)
                let (host, _) = renderSelector(service, width: width, height: 900, expandDetails: true)

                // Existing GGUF action button count remains unchanged.
                XCTAssertEqual(
                    descendants(host).compactMap { $0 as? ScarecrowModelsAction.Button }.count,
                    6,
                    "\(name)-\(width)")

                let title = try field("scarecrow.settings.models.transcription.title", in: host)
                XCTAssertEqual(title.stringValue, "Transcription")
                assertContained(title, in: host, width: width, label: "title-\(name)-\(width)")

                let nextNote = try field("scarecrow.settings.models.transcription.next-session", in: host)
                XCTAssertEqual(nextNote.stringValue, "Changes apply to the next recording.")
                assertContained(nextNote, in: host, width: width, label: "next-\(name)-\(width)")

                let parakeetRadio = try radio(.parakeet11B, in: host)
                let cohereRadio = try radio(.cohereNanoQ4, in: host)
                XCTAssertEqual(parakeetRadio.title, "Parakeet 1.1B")
                XCTAssertEqual(cohereRadio.title, "Cohere Nano Q4")
                assertContained(parakeetRadio, in: host, width: width, label: "parakeet-radio-\(width)")
                assertContained(cohereRadio, in: host, width: width, label: "cohere-radio-\(width)")
                XCTAssertEqual(cohereRadio.isEnabled, state.cohere == .ready || state.selected == .cohereNanoQ4)

                XCTAssertEqual(
                    try field("scarecrow.settings.models.transcription.caption.parakeet-1.1b", in: host).stringValue,
                    "Recommended for limited RAM or lower resource use.")
                XCTAssertEqual(
                    try field("scarecrow.settings.models.transcription.caption.cohere-nano-q4", in: host).stringValue,
                    "Fewer errors on our meeting replay. Uses more memory.")

                let active = try field("scarecrow.settings.models.transcription.active", in: host)
                XCTAssertEqual(active.stringValue, "Active: \(state.selected.title)")
                let roleHeading = try field("models.role-heading.transcription", in: host)
                XCTAssertEqual(roleHeading.stringValue, "Transcription · \(state.selected.title)")

                let wer = try field("scarecrow.settings.models.transcription.details.wer", in: host)
                XCTAssertTrue(wer.stringValue.contains("30.34%"))
                XCTAssertTrue(wer.stringValue.contains("14.40%"))
                let latency = try field("scarecrow.settings.models.transcription.details.latency", in: host)
                XCTAssertTrue(latency.stringValue.contains("81 ms"))

                // The app never downloads: none of the old controls may exist.
                let removed = ["download", "retry", "cancel", "progress", "progress-text", "download-size", "error"]
                let ids = Set(descendants(host).map { $0.accessibilityIdentifier() })
                for suffix in removed {
                    XCTAssertFalse(ids.contains("scarecrow.settings.models.transcription.\(suffix)"), suffix)
                }
                XCTAssertTrue(descendants(host).compactMap { $0 as? NSProgressIndicator }.isEmpty)

                switch state.cohere {
                case .ready:
                    XCTAssertEqual(cohereRadio.state, .on)
                    XCTAssertFalse(ids.contains("scarecrow.settings.models.transcription.cohere-state"))
                    XCTAssertFalse(ids.contains("scarecrow.settings.models.transcription.install-command"))
                case .notInstalled, .partial, .invalid:
                    let stateText = try field("scarecrow.settings.models.transcription.cohere-state", in: host)
                    XCTAssertEqual(stateText.stringValue, ScarecrowTranscriptionModelViewModel.stateText(
                        for: state.cohere, failureCode: state.failureCode))
                    assertContained(stateText, in: host, width: width, label: "state-\(name)-\(width)")
                    let command = try field("scarecrow.settings.models.transcription.install-command", in: host)
                    XCTAssertEqual(command.stringValue, installCommand)
                    XCTAssertTrue(command.isSelectable, "the command must be selectable")
                    assertContained(command, in: host, width: width, label: "command-\(name)-\(width)")
                    let recheck = try actionButton("recheck", in: host)
                    XCTAssertTrue(recheck.isEnabled)
                    assertContained(recheck, in: host, width: width, label: "recheck-\(name)-\(width)")
                case .updateRequired:
                    let stateText = try field("scarecrow.settings.models.transcription.cohere-state", in: host)
                    XCTAssertEqual(stateText.stringValue, "Speech worker update required.")
                    XCTAssertFalse(ids.contains("scarecrow.settings.models.transcription.install-command"))
                }
            }
        }
    }

    func testActiveBadgeAndHeadingFollowTheRecordingAndTheSavedChoiceIsNextRecording() throws {
        let service = FakeTranscriptionModelService(state: modelState(
            revision: 1, selected: .parakeet11B, active: .cohereNanoQ4, cohere: .ready))
        let (host, _) = renderSelector(service, width: 660, height: 900)

        XCTAssertEqual(
            try field("scarecrow.settings.models.transcription.active", in: host).stringValue,
            "Active: Cohere Nano Q4")
        XCTAssertEqual(
            try field("scarecrow.settings.models.transcription.next-recording", in: host).stringValue,
            "Next recording: Parakeet 1.1B")
        XCTAssertEqual(
            try field("models.role-heading.transcription", in: host).stringValue,
            "Transcription · Cohere Nano Q4")
    }

    func testKeyboardSelectionUpdatesActiveModelAndRoleHeading() throws {
        let service = FakeTranscriptionModelService(state: modelState(cohere: .ready))
        let (host, vm) = renderSelector(service, width: 660, height: 900)
        let parakeetRadio = try radio(.parakeet11B, in: host)
        let window = try XCTUnwrap(host.window)
        XCTAssertTrue(window.makeFirstResponder(parakeetRadio))

        let downArrow = try XCTUnwrap(NSEvent.keyEvent(
            with: .keyDown,
            location: .zero,
            modifierFlags: [],
            timestamp: 1,
            windowNumber: window.windowNumber,
            context: nil,
            characters: "",
            charactersIgnoringModifiers: "",
            isARepeat: false,
            keyCode: 125))
        parakeetRadio.keyDown(with: downArrow)
        host.layoutSubtreeIfNeeded()

        XCTAssertEqual(vm.transcription?.selected, .cohereNanoQ4)
        XCTAssertEqual(
            try field("models.role-heading.transcription", in: host).stringValue,
            "Transcription · Cohere Nano Q4")
    }
}
