import AppKit
import Foundation
import XCTest
@testable import ScarecrowMac

/// Escape, Undo and the extra seal triggers (selection, resign-active, idle) for inline edits.
@MainActor
final class ScarecrowRecordingInlineSealTests: XCTestCase {
    typealias Store = ScarecrowRecordingInlineEditingTests.Store

    private func operations(_ store: Store) -> [String] {
        store.requests.compactMap { ($0["human_draft"] as? [String: Any])?["operation"] as? String }
    }

    private func waitUntil(_ condition: () -> Bool) async {
        for _ in 0..<400 where !condition() { try? await Task.sleep(for: .milliseconds(10)) }
    }

    private func waitForHeld(_ store: Store) async {
        for _ in 0..<200 where store.held == nil { await Task.yield() }
        XCTAssertNotNil(store.held)
    }

    private func open(_ kind: String, _ store: Store, _ model: ScarecrowRecordingDetailViewModel) async {
        await model.select(store.row)
        model.beginInline(kind: kind, text: "Original", entry: kind == "transcript" ? model.entries[0] : nil)
    }

    func testEscapeAfterDebounceCancelsWithoutReceiptOrHistoryRevision() async throws {
        for kind in ["summary", "tasks", "transcript"] {
            let store = Store(), model = store.model()
            await open(kind, store, model)
            model.setInlineText("Typed past the debounce"); await model.flushInline()
            XCTAssertEqual(model.inlineStatus, "Saved")
            await model.escapeInline()
            XCTAssertEqual(operations(store), ["save", "cancel"], kind)
            XCTAssertNil(model.inlineDraft, kind)
            XCTAssertTrue(store.receipts.isEmpty, kind)
            XCTAssertEqual(store.revision, 0, kind)
            XCTAssertEqual(model.document?.revision, 0, kind)
            XCTAssertEqual(model.document?.summaryText, store.summary, kind)
            XCTAssertEqual(model.entries.first?.text, "Original words", kind)
            XCTAssertNil(model.document?.selectedSummaryVersionID, kind)
            // A reread finds no durable draft to restore.
            let reopened = store.model(); await reopened.select(store.row)
            XCTAssertNil(reopened.inlineDraft, kind)
        }
    }

    func testEscapeBeforeAnySendStaysLocal() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        model.setInlineText("Never sent"); await model.escapeInline()
        XCTAssertNil(model.inlineDraft)
        XCTAssertTrue(store.requests.isEmpty)
    }

    func testEscapeWhileASaveIsInFlightWaitsInsteadOfCancellingOrSealing() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        model.setInlineText("First"); store.holdNext = true
        let save = Task { await model.flushInline() }
        await waitForHeld(store)
        await model.escapeInline()
        XCTAssertEqual(operations(store), ["save"])
        XCTAssertNotNil(model.inlineDraft)
        XCTAssertTrue(model.inlineStatus?.contains("Escape") == true)
        store.release(); await save.value
        XCTAssertEqual(model.inlineStatus, "Saved")
        await model.escapeInline()
        XCTAssertEqual(operations(store), ["save", "cancel"])
        XCTAssertNil(model.inlineDraft)
    }

    func testTypingDuringAHeldCancelReplyStartsAFreshDraftNotALostEdit() async {
        let store = Store(), model = store.model()
        await open("transcript", store, model)
        model.setInlineText("Durable"); await model.flushInline()
        store.holdNext = true
        let escape = Task { await model.escapeInline() }
        await waitForHeld(store)
        model.setInlineText("Typed while cancelling")
        store.release(); await escape.value
        XCTAssertEqual(model.inlineDraft?.text, "Typed while cancelling")
        XCTAssertTrue(store.receipts.isEmpty)
        XCTAssertEqual(store.revision, 0)
    }

    func testIdleSealFiresAfterQuietTimeAndSealsOnce() async {
        let store = Store(), model = store.model()
        model.inlineIdle.delay = .milliseconds(40)
        await open("summary", store, model)
        model.setInlineText("Quiet edit")
        await waitUntil { store.receipts.count == 1 }
        XCTAssertEqual(store.receipts.count, 1)
        XCTAssertEqual(operations(store).filter { $0 == "seal" }.count, 1)
        XCTAssertNil(model.inlineDraft)
        XCTAssertEqual(store.selectedVersion != nil, true)
    }

    func testSuspendingEditingCancelsTheIdleSeal() async throws {
        let store = Store(), model = store.model()
        model.inlineIdle.delay = .milliseconds(30)
        await open("summary", store, model)
        model.setInlineText("Will not seal"); model.suspendInlineEditing()
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertTrue(store.requests.isEmpty)
        XCTAssertTrue(store.receipts.isEmpty)
    }

    func testIdleSealSkipsADraftWhoseSaveIsStillInFlight() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        model.setInlineText("Held"); store.holdNext = true
        let save = Task { await model.flushInline() }
        await waitForHeld(store)
        await model.sealOpenInlineDraft()
        XCTAssertEqual(operations(store), ["save"])
        store.release(); await save.value
        XCTAssertNotNil(model.inlineDraft)
        XCTAssertTrue(store.receipts.isEmpty)
    }

    func testResignActiveSealsAnOpenEdit() async {
        let store = Store(), model = store.model()
        await open("tasks", store, model)
        model.setInlineText("Owner task"); await model.flushInline()
        await model.sealInlineOnResign()
        XCTAssertEqual(operations(store), ["save", "seal"])
        XCTAssertEqual(store.receipts.count, 1)
        XCTAssertNil(model.inlineDraft)
    }

    func testSelectingAnotherRecordingSealsTheOpenEditFirst() async {
        let store = Store(), model = store.model()
        await open("transcript", store, model)
        model.setInlineText("Sealed on leaving")
        let other = ScarecrowRecordingDetailTests.row("2026-10-02_09-00-00")
        await model.select(other)
        XCTAssertEqual(store.receipts.count, 1)
        XCTAssertEqual(store.transcript, "Sealed on leaving")
        XCTAssertEqual(model.row?.id, other.id)
        XCTAssertNil(model.inlineDraft)
    }

    func testRereadingTheSameRecordingDoesNotSeal() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        model.setInlineText("Still editing"); await model.flushInline()
        await model.select(store.row)
        XCTAssertTrue(store.receipts.isEmpty)
        XCTAssertNotNil(model.inlineDraft)
    }

    func testUndoOfASealedSummaryOrTaskEditRevertsTheSummarySelection() async throws {
        for kind in ["summary", "tasks"] {
            let store = Store(), model = store.model()
            let original = store.summary
            await open(kind, store, model)
            model.setInlineText("Edited \(kind)"); await model.flushInline(seal: true)
            XCTAssertNotNil(model.document?.selectedSummaryVersionID, kind)
            XCTAssertNotEqual(model.document?.summaryText, original, kind)
            XCTAssertTrue(model.canUndo, kind)
            await model.undo()
            XCTAssertNil(model.document?.selectedSummaryVersionID, kind)
            XCTAssertEqual(model.document?.summaryText, original, kind)
            XCTAssertEqual(store.revision, 2, kind)
        }
    }

    func testUndoWhileAnEditIsOpenRevertsTheDraftNotHistory() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        model.setInlineText("Saved but not sealed"); await model.flushInline()
        XCTAssertNotNil(model.inlineDraft)
        XCTAssertFalse(model.canEdit)
        XCTAssertTrue(model.canUndo)
        await model.undo()
        XCTAssertNil(model.inlineDraft)
        XCTAssertEqual(operations(store), ["save", "cancel"])
        XCTAssertEqual(store.revision, 0)
        XCTAssertTrue(store.receipts.isEmpty)
    }

    func testUndoIsOffWhileSavingAndForABlockedOrUntouchedDraftWithNoHistory() async {
        let store = Store(), model = store.model()
        await open("summary", store, model)
        XCTAssertFalse(model.canUndo)
        model.setInlineText("Held"); store.holdNext = true
        let save = Task { await model.flushInline() }
        await waitForHeld(store)
        XCTAssertFalse(model.canUndo)
        store.release(); await save.value
        XCTAssertTrue(model.canUndo)
    }

    func testUntouchedOpenDraftClosesThenUndoRevertsLastSealedChange() async {
        let store = Store(), model = store.model()
        await open("transcript", store, model)
        model.setInlineText("Sealed edit"); await model.flushInline(seal: true)
        XCTAssertEqual(store.revision, 1)
        model.beginInline(kind: "transcript", text: "Sealed edit", entry: model.entries[0])
        XCTAssertNotNil(model.inlineDraft)
        XCTAssertTrue(model.canUndo)
        await model.undo()
        XCTAssertNil(model.inlineDraft)
        XCTAssertEqual(store.revision, 2)
        XCTAssertEqual(model.entries.first?.text, "Original words")
    }

    func testTypingDuringAHeldIdleOrResignSealKeepsTheNewText() async {
        for (kind, trigger) in [("summary", "idle"), ("tasks", "resign"), ("transcript", "resign")] {
            let store = Store(), model = store.model()
            model.inlineIdle.delay = .milliseconds(30)
            await open(kind, store, model)
            model.setInlineText("Sealed part"); await model.flushInline()
            store.holdNext = true
            let seal = Task { if trigger == "resign" { await model.sealInlineOnResign() } }
            await waitUntil { store.held != nil }
            XCTAssertNotNil(store.held, kind)
            // Keep the follow-up draft open: only the held seal may publish here.
            model.inlineIdle.delay = .seconds(60)
            model.setInlineText("Sealed part plus typing")
            store.release(); await seal.value
            await waitUntil { store.receipts.count == 1 && model.inlineDraft != nil }
            XCTAssertEqual(store.receipts.count, 1, kind)
            XCTAssertEqual(model.inlineDraft?.text, "Sealed part plus typing", kind)
            XCTAssertNotEqual(model.inlineDraft?.initialText, "Sealed part plus typing", kind)
            if kind == "tasks" {
                XCTAssertEqual(model.inlineDraft?.initialText, ScarecrowTaskRows.draftText([ScarecrowTaskRow(text: "Sealed part")]), kind)
            }
            model.suspendInlineEditing()
        }
    }

    func testFocusMovingToAChildPopoverOrSheetIsNotLeavingTheWindow() {
        let frame = NSRect(x: 0, y: 0, width: 200, height: 120)
        let main = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: true)
        let child = NSWindow(contentRect: frame, styleMask: [.borderless], backing: .buffered, defer: true)
        let other = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: true)
        main.addChildWindow(child, ordered: .above)
        defer { main.removeChildWindow(child) }
        XCTAssertFalse(ScarecrowRecordingInlineSealObserver.focusLeft(main, for: main))
        XCTAssertFalse(ScarecrowRecordingInlineSealObserver.focusLeft(main, for: child))
        XCTAssertFalse(ScarecrowRecordingInlineSealObserver.focusLeft(main, for: nil))
        XCTAssertTrue(ScarecrowRecordingInlineSealObserver.focusLeft(main, for: other))
    }
}
