import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowAnnotationEditorTests: XCTestCase {
    func testPrecallEditorsStageOnlyNameContextAndParticipants() {
        let bridge = FakeBridge()
        let model = precallModel(bridge)
        let view = ScarecrowMacContentView(model: model)
        for state in [ScarecrowBridgeRuntimeState.idle, .stopped, .discarded] {
            model.runtimeState = state
            for category in [ScarecrowMacAnnotationCategory.name, .context, .speakers] {
                XCTAssertTrue(view.canEditAnnotation(category))
                XCTAssertTrue(view.canOpenAnnotationPane(category))
                XCTAssertEqual(view.annotationSaveRoute(category, selected: nil), .stage)
            }
            XCTAssertFalse(view.canEditAnnotation(.notes))
            XCTAssertFalse(view.canEditAnnotation(.task))
        }
        model.stagePrecallAnnotation(.name, text: "  Planning call  ")
        model.stagePrecallAnnotation(.context, text: "  Discuss the agenda.  ")
        model.stageParticipants("mic: Host\nsys: Guest")
        XCTAssertEqual(model.sessionName, "Planning call")
        XCTAssertEqual(model.stagedContext, "Discuss the agenda.")
        XCTAssertTrue(bridge.commands.isEmpty)
        model.isStarting = true
        XCTAssertFalse(view.canEditAnnotation(.name))
        XCTAssertFalse(view.canEditAnnotation(.context))
        model.stagePrecallAnnotation(.name, text: "Too late")
        XCTAssertEqual(model.sessionName, "Planning call")
        model.isStarting = false
        model.stagePrecallAnnotation(.name, text: " ")
        model.stagePrecallAnnotation(.context, text: " ")
        XCTAssertEqual(model.sessionName, "")
        XCTAssertNil(model.stagedContext)
        model.runtimeState = .processing
        XCTAssertFalse(view.canEditAnnotation(.name))
        XCTAssertFalse(view.canEditAnnotation(.context))
    }

    func testPrecallDetailsAttachOnceAndClearAfterTheCallOrNewAppInstance() async throws {
        let bridge = FakeBridge()
        let model = precallModel(bridge)
        model.stagePrecallAnnotation(.name, text: "Planning call")
        model.stagePrecallAnnotation(.context, text: "Discuss the agenda.")
        model.stageParticipants("mic: Host\nsys: Guest")
        bridge.beforeCommandReturns = { name in
            if name == "start" { self.emitState(.recording, on: bridge) }
        }
        model.start()
        await waitForPrecall { model.savedAnnotations.count == 2 }
        XCTAssertEqual(bridge.commands.first { $0.name == "start" }?.payload["session_name"], "Planning call")
        XCTAssertEqual(bridge.commands.filter { $0.name == "context" }.map { $0.payload["text"] }, ["Discuss the agenda."])
        XCTAssertEqual(bridge.commands.filter { $0.name == "speaker" }.count, 1)
        XCTAssertNil(model.stagedContext)
        self.emitState(.paused, on: bridge)
        self.emitState(.recording, on: bridge)
        await waitForPrecall { !model.isAnnotationMutationInFlight }
        XCTAssertEqual(bridge.commands.filter { $0.name == "context" }.count, 1)
        self.emitState(.stopped, on: bridge)
        XCTAssertEqual(model.sessionName, "")
        XCTAssertNil(model.stagedContext)
        XCTAssertNil(model.stagedParticipants)
        bridge.commands.removeAll()
        model.start()
        await waitForPrecall { bridge.commands.contains { $0.name == "start" } }
        XCTAssertNil(bridge.commands.first { $0.name == "start" }?.payload["session_name"])
        XCTAssertFalse(bridge.commands.contains { $0.name == "context" || $0.name == "speaker" })

        self.emitState(.stopped, on: bridge)
        model.stagePrecallAnnotation(.name, text: "Unstarted call")
        model.stagePrecallAnnotation(.context, text: "Unstarted context")
        let relaunched = precallModel(FakeBridge())
        XCTAssertEqual(relaunched.sessionName, "")
        XCTAssertNil(relaunched.stagedContext)
        XCTAssertNil(relaunched.stagedParticipants)
    }

    func testFailedStartRetainsPrecallDetailsForRetry() async {
        let bridge = FakeBridge()
        let model = precallModel(bridge)
        model.stagePrecallAnnotation(.name, text: "Planning call")
        model.stagePrecallAnnotation(.context, text: "Discuss the agenda.")
        model.stageParticipants("mic: Host")
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.commandFailed("Unavailable")
        model.start()
        await waitForPrecall { !model.isStarting }
        XCTAssertEqual(model.sessionName, "Planning call")
        XCTAssertEqual(model.stagedContext, "Discuss the agenda.")
        XCTAssertEqual(model.stagedParticipants, "mic: Host")
        XCTAssertFalse(bridge.commands.contains { $0.name == "context" || $0.name == "speaker" })
        bridge.commandErrors["start"] = nil
        bridge.beforeCommandReturns = { name in
            if name == "start" { model.applyRuntimeState(.recording) }
        }
        model.start()
        await waitForPrecall { model.stagedContext == nil && model.stagedParticipants == nil }
        XCTAssertEqual(bridge.commands.filter { $0.name == "start" }.count, 2)
        XCTAssertEqual(bridge.commands.filter { $0.name == "context" }.count, 1)
    }

    func testFailedPrecallContextWaitsForManualSaveWhileParticipantsProceed() async {
        let bridge = FakeBridge()
        let model = precallModel(bridge)
        model.stagePrecallAnnotation(.context, text: "Discuss the agenda.")
        model.stageParticipants("mic: Host")
        bridge.commandErrors["context"] = ScarecrowBridgeClientError.commandFailed("Unavailable")
        model.applyRuntimeState(.recording)
        await waitForPrecall { model.precallContextFlushFailed && model.stagedParticipants == nil }
        XCTAssertEqual(model.stagedContext, "Discuss the agenda.")
        model.applyRuntimeState(.paused)
        model.applyRuntimeState(.recording)
        XCTAssertEqual(bridge.commands.filter { $0.name == "context" }.count, 1)
        bridge.commandErrors["context"] = nil
        model.createAnnotation(.context, text: "Revised agenda.")
        await waitForPrecall { model.stagedContext == nil }
        XCTAssertTrue(model.savedAnnotations.contains { $0.command == "context" && $0.text == "Revised agenda." })
    }

    /// A runtime state arrives as the recorder's `state` event, the only frame that carries one.
    private func emitState(_ state: ScarecrowBridgeRuntimeState, on bridge: FakeBridge) {
        bridge.emit(.init(name: "state", state: state, text: nil, source: nil, micLevel: nil,
                          systemLevel: nil, elapsed: nil, decision: nil))
    }

    private func precallModel(_ bridge: FakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        return model
    }

    private func waitForPrecall(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<200 {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Precall metadata did not reach the expected state")
    }

    func testContextAndTaskHintsContainNoExampleMeetingOrPerson() {
        XCTAssertEqual(ScarecrowMacAnnotationCategory.context.prompt, "Add background for the summary…")
        XCTAssertEqual(ScarecrowMacAnnotationCategory.task.prompt, "Add an action item…")
    }

    func testReturnShiftReturnCompositionAndEmptyDraft() {
        typealias Action = ScarecrowAnnotationReturnAction
        XCTAssertEqual(Action.action(shift: false, markedText: false, busy: false, text: "Task"), .submit)
        XCTAssertEqual(Action.action(shift: true, markedText: false, busy: false, text: "Task"), .nativeEditing)
        XCTAssertEqual(Action.action(shift: false, markedText: true, busy: false, text: "Task"), .nativeEditing)
        XCTAssertEqual(Action.action(shift: false, markedText: false, busy: true, text: "Task"), .ignore)
        XCTAssertEqual(Action.action(shift: false, markedText: false, busy: false, text: " \n"), .ignore)
    }

    func testActualTextDelegateSubmitsOnceAndPreservesMarkedText() {
        var draft = "Draft"
        var submits = 0
        var editor = ScarecrowAnnotationTextEditor(
            text: Binding(get: { draft }, set: { draft = $0 }), enabled: true,
            onSubmit: { submits += 1 })
        let delegate = editor.makeCoordinator()
        let native = NSTextView()
        native.string = "Changed draft"
        XCTAssertTrue(delegate.textView(native, doCommandBy: #selector(NSResponder.insertNewline(_:))))
        XCTAssertEqual(submits, 1)
        XCTAssertEqual(draft, "Changed draft")
        editor = ScarecrowAnnotationTextEditor(text: editor.$text, enabled: false, onSubmit: { submits += 1 })
        delegate.parent = editor
        XCTAssertTrue(delegate.textView(native, doCommandBy: #selector(NSResponder.insertNewline(_:))))
        XCTAssertEqual(submits, 1)
        native.setMarkedText("composition", selectedRange: NSRange(location: 0, length: 1),
                             replacementRange: NSRange(location: 0, length: 0))
        XCTAssertFalse(delegate.textView(native, doCommandBy: #selector(NSResponder.insertNewline(_:))))
        XCTAssertEqual(submits, 1)
    }

    func testInvokedCategoryFailureBusyAndSuccessfulSaveKeepOrCloseDraft() async {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        var pane = ScarecrowMacAnnotationPaneState()
        pane.open(.task)
        var draft = "Material task"
        var closed = false
        model.createAnnotation(.task, text: draft) { _ in
            pane.close(); draft = ""; closed = true
        }
        await bridge.dispatched(0)
        XCTAssertEqual(bridge.calls[0].name, "task")
        XCTAssertEqual(pane.selectedCategory, .task)
        model.createAnnotation(.task, text: "Duplicate")
        XCTAssertEqual(bridge.calls.count, 1)
        struct FailedSave: Error {}
        bridge.finish(0, error: FailedSave())
        await bridge.completed(0)
        for _ in 0..<10 where model.isAnnotationMutationInFlight { await Task.yield() }
        XCTAssertFalse(closed)
        XCTAssertEqual(draft, "Material task")
        XCTAssertEqual(pane.selectedCategory, .task)
        XCTAssertTrue(model.annotationNoticeIsError)
        let saved = expectation(description: "successful save closes")
        model.createAnnotation(.task, text: draft) { _ in
            pane.close(); draft = ""; closed = true; saved.fulfill()
        }
        await bridge.dispatched(1)
        bridge.finish(1)
        await fulfillment(of: [saved], timeout: 2)
        XCTAssertTrue(closed)
        XCTAssertNil(pane.selectedCategory)
        XCTAssertEqual(draft, "")
    }
}
