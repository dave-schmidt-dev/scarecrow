import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowAnnotationEditorTests: XCTestCase {
    func testContextAndTaskHintsContainNoExampleMeetingOrPerson() {
        XCTAssertEqual(ScarecrowMacAnnotationCategory.context.prompt, "Add background for the summary…")
        XCTAssertEqual(ScarecrowMacAnnotationCategory.task.prompt, "Add an action item…")
        XCTAssertNil(ScarecrowMacAnnotationCategory.context.formatHint)
        XCTAssertNil(ScarecrowMacAnnotationCategory.task.formatHint)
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
