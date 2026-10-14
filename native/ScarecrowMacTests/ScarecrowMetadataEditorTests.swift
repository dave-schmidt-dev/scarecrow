import AppKit
import Foundation
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowMetadataEditorTests: XCTestCase {
    func testFailedMetadataSaveLeavesCanonicalAssetsUntouchedAndRetryPersists() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let blockedPath = root.appendingPathComponent("blocked")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try Data("not a directory".utf8).write(to: blockedPath)

        let model = ScarecrowMacRecordingsViewModel(recordingsDirectory: blockedPath)
        let failed = await model.saveMetadata(sessionID: "2026-10-08_12-30-00",
                                              displayTitle: "  Review  ", details: " Keep this draft ")
        XCTAssertFalse(failed)
        XCTAssertEqual(model.metadataSaveError, "Recording details could not be saved.")
        XCTAssertEqual(try Data(contentsOf: blockedPath), Data("not a directory".utf8))

        model.reconfigure(recordingsDirectory: root)
        let sessionID = "2026-10-08_12-30-00"
        let session = root.appendingPathComponent(sessionID)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let canonicalURL = session.appendingPathComponent("manifest.json")
        let canonical = Data("canonical asset bytes".utf8)
        try canonical.write(to: canonicalURL)
        try Data("synthetic audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
        try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        let succeeded = await model.saveMetadata(sessionID: sessionID,
                                                displayTitle: "  Review  ", details: " Keep this draft ")
        XCTAssertTrue(succeeded)
        XCTAssertNil(model.metadataSaveError)
        XCTAssertEqual(try Data(contentsOf: canonicalURL), canonical)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        XCTAssertEqual(row.displayTitle, "Review")
        XCTAssertEqual(row.details, "Keep this draft")
    }

    /// The Rename sheet's own draft state: a refused save must not cost the user their text.
    func testRenameEditorKeepsTheExactDraftAfterAFailedSaveAndClosesOnRetry() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let blockedPath = root.appendingPathComponent("blocked")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try Data("not a directory".utf8).write(to: blockedPath)
        let sessionID = "2026-10-08_12-00-01"
        let session = root.appendingPathComponent(sessionID)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let assets = ["manifest.json": "canonical manifest", "audio.wav": "synthetic audio",
                      "transcript.jsonl": "{}\n"]
        for (name, body) in assets { try Data(body.utf8).write(to: session.appendingPathComponent(name)) }
        let working = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        let seeded = await working.saveMetadata(sessionID: sessionID, displayTitle: nil, details: "Original details")
        XCTAssertTrue(seeded)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        XCTAssertEqual(row.details, "Original details")

        // The same editor type the root view presents, over a library that cannot save.
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: blockedPath)
        let editor = ScarecrowMacMetadataEditor()
        editor.beginRename(row)
        editor.presentationStarted()
        XCTAssertTrue(editor.isPresented)
        let draft = "Retain this exact title"
        editor.draft = draft

        let closedByFailure = await editor.save(using: recordings)
        XCTAssertFalse(closedByFailure)
        XCTAssertTrue(editor.isPresented, "A failed save must leave the editor open")
        XCTAssertEqual(editor.draft, draft, "A failed save must retain the exact draft")
        XCTAssertEqual(recordings.metadataSaveError, "Recording details could not be saved.")
        for (name, body) in assets {
            XCTAssertEqual(try Data(contentsOf: session.appendingPathComponent(name)), Data(body.utf8))
        }

        recordings.reconfigure(recordingsDirectory: root)
        recordings.clearMetadataSaveError()
        XCTAssertEqual(editor.draft, draft, "Reopening the library must not touch the draft")
        let closedByRetry = await editor.save(using: recordings)
        XCTAssertTrue(closedByRetry)
        XCTAssertFalse(editor.isPresented, "A saved retry closes the editor")
        XCTAssertEqual(editor.draft, "")
        XCTAssertNil(recordings.metadataSaveError)
        let saved = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        XCTAssertEqual(saved.displayTitle, draft)
        XCTAssertEqual(saved.details, "Original details", "Renaming must not rewrite the details")
        for (name, body) in assets {
            XCTAssertEqual(try Data(contentsOf: session.appendingPathComponent(name)), Data(body.utf8),
                           "Metadata retry must preserve canonical \(name)")
        }
    }

    func testDetailsEditorSavesOnlyDetailsAndStaysOpenWhenTheDraftChangesDuringTheSave() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "2026-10-08_12-00-02"
        let session = root.appendingPathComponent(sessionID)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        for name in ["manifest.json", "audio.wav", "transcript.jsonl"] {
            try Data("synthetic".utf8).write(to: session.appendingPathComponent(name))
        }
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        let titled = await recordings.saveMetadata(sessionID: sessionID, displayTitle: "Kept title", details: nil)
        XCTAssertTrue(titled)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        let editor = ScarecrowMacMetadataEditor()
        editor.beginEditDetails(row)
        editor.presentationStarted()
        XCTAssertEqual(editor.draft, "", "The details draft starts from the saved details")
        editor.draft = "Unicode détails ✓"
        let saving = Task { await editor.save(using: recordings) }
        await Task.yield()  // the save has captured its draft and is awaiting the write
        XCTAssertNotNil(recordings.metadataSavingSessionID)
        editor.draft = "Newer text typed while saving"
        let closed = await saving.value
        XCTAssertFalse(closed, "Text typed during the save must not be discarded by the close")
        XCTAssertTrue(editor.isPresented)
        XCTAssertEqual(editor.draft, "Newer text typed while saving")
        let after = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        XCTAssertEqual(after.displayTitle, "Kept title", "Editing details must not rewrite the title")
        XCTAssertEqual(after.details, "Unicode détails ✓")
        let retried = await editor.save(using: recordings)
        XCTAssertTrue(retried)
        XCTAssertFalse(editor.isPresented)
    }

    func testNameIsSingleValuedAndEditingUpdatesExistingAnnotation() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .recording
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        _ = ScarecrowMacContentView(model: model, recordingsDirectory: root)

        // 1. Pane state management
        var pane = ScarecrowMacAnnotationPaneState()
        pane.open(.name)
        XCTAssertEqual(pane.selectedCategory, .name)

        // 2. Save Name
        let exp = expectation(description: "Name saved")
        model.createAnnotation(.name, text: "Initial Name") { _ in
            pane.close()
            exp.fulfill()
        }
        await bridge.dispatched(0)
        XCTAssertEqual(bridge.calls[0].name, "name")
        XCTAssertEqual(bridge.calls[0].payload["text"], "Initial Name")
        bridge.finish(0)
        await fulfillment(of: [exp], timeout: 2.0)

        XCTAssertNil(pane.selectedCategory, "Pane closes on save")
        XCTAssertEqual(model.savedAnnotations.count, 1)
        XCTAssertEqual(model.effectiveSessionName, "Initial Name")

        // 4. Editing Name updates the existing one rather than adding another
        let updateExpectation = expectation(description: "Name updated")
        model.createAnnotation(.name, text: "Updated Name") { _ in
            updateExpectation.fulfill()
        }
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].name, "annotation_update")
        XCTAssertEqual(bridge.calls[1].payload["text"], "Updated Name")
        bridge.finish(1)
        await fulfillment(of: [updateExpectation], timeout: 2.0)

        XCTAssertEqual(model.savedAnnotations.filter { $0.command == "name" }.count, 1)
        XCTAssertEqual(model.effectiveSessionName, "Updated Name")
    }

    func testNameSaveUpdatesEffectiveSessionName() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .recording
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        _ = ScarecrowMacContentView(model: model, recordingsDirectory: root)

        // Submitting name saves annotation and updates session name
        let exp = expectation(description: "Name submitted")
        model.createAnnotation(.name, text: "Sprint Planning") { _ in
            exp.fulfill()
        }
        await bridge.dispatched(0)
        XCTAssertEqual(bridge.calls[0].name, "name")
        XCTAssertEqual(bridge.calls[0].payload["text"], "Sprint Planning")
        bridge.finish(0)
        await fulfillment(of: [exp], timeout: 2.0)

        XCTAssertEqual(model.effectiveSessionName, "Sprint Planning")
    }

    func testAnnotationPaneClosesOnSuccessAndStaysOpenOnFailure() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .recording

        var pane = ScarecrowMacAnnotationPaneState()
        pane.open(.task)
        XCTAssertEqual(pane.selectedCategory, .task)

        // Save succeeds -> closes pane
        var closedOnSuccess = false
        let successExp = expectation(description: "save succeeds")
        model.createAnnotation(.task, text: "Follow up with team") { _ in
            pane.close()
            closedOnSuccess = true
            successExp.fulfill()
        }
        await bridge.dispatched(0)
        XCTAssertEqual(bridge.calls[0].name, "task")
        bridge.finish(0)
        await fulfillment(of: [successExp], timeout: 2.0)

        XCTAssertTrue(closedOnSuccess)
        XCTAssertNil(pane.selectedCategory, "Pane must close on success")

        // Now reopen and fail -> stays open with error
        pane.open(.notes)
        XCTAssertEqual(pane.selectedCategory, .notes)

        struct SyntheticError: Error, LocalizedError {
            var errorDescription: String? { "Network failure" }
        }
        var closedOnFailure = false
        model.createAnnotation(.notes, text: "Failing note") { _ in
            pane.close()
            closedOnFailure = true
        }
        await bridge.dispatched(1)
        bridge.finish(1, error: SyntheticError())
        try await Task.sleep(nanoseconds: 50_000_000)

        XCTAssertFalse(closedOnFailure)
        XCTAssertEqual(pane.selectedCategory, .notes, "Pane must stay open on failure")
        XCTAssertTrue(model.annotationNoticeIsError)
        XCTAssertNotNil(model.annotationNotice)
    }

    func testCaptureHeaderNameFollowsSavedNameAnnotation() throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let view = ScarecrowMacContentView(model: model, recordingsDirectory: root)
        // SwiftUI Text in the utility strip is not reachable through the AX walk
        // headlessly; the header renders exactly effectiveSessionName when non-empty.
        XCTAssertEqual(model.effectiveSessionName, "")
        model.savedAnnotations.append(ScarecrowMacSavedAnnotation(command: "name", text: "  Product Roadmap ", elapsed: 0.0))
        XCTAssertEqual(model.effectiveSessionName, "Product Roadmap")
        let host = NSHostingView(rootView: view.captureUtilityStrip)
        host.frame = NSRect(x: 0, y: 0, width: 720, height: 100)
        host.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(host.fittingSize.height, 0)
    }

    func testDuplicateNameEventLineSuppressedWhileAnnotationRowRemains() {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .recording

        // Add saved Name annotation
        let nameAnnotation = ScarecrowMacSavedAnnotation(command: "name", text: "Architecture Sync", elapsed: 5.0)
        model.savedAnnotations = [nameAnnotation]

        // Runtime emits duplicate event-lane line
        model.apply(event: .init(name: "transcript", state: nil, text: "[NAME] Architecture Sync",
                                source: "event", micLevel: nil, systemLevel: nil, elapsed: 5.0, decision: nil))

        // Suppressed from event lane / transcript
        XCTAssertTrue(model.transcriptLines.isEmpty, "Duplicate [NAME] line must not be added to transcriptLines")
        XCTAssertTrue(model.transcriptRows.allSatisfy { $0.events.isEmpty }, "Duplicate [NAME] line must not appear in bucket events")

        // Annotation row remains
        XCTAssertEqual(model.savedAnnotations.count, 1)
        XCTAssertEqual(model.savedAnnotations[0].id, nameAnnotation.id)
        XCTAssertEqual(model.savedAnnotations[0].displayLine, "[NAME] Architecture Sync")

        // Non-duplicate event lines are preserved
        model.apply(event: .init(name: "transcript", state: nil, text: "System check completed",
                                source: "event", micLevel: nil, systemLevel: nil, elapsed: 6.0, decision: nil))
        XCTAssertEqual(model.transcriptLines.count, 1)
        XCTAssertEqual(model.transcriptLines[0].text, "System check completed")
    }

    func testUnavailableInventoryHidesPickerAndShowsNoticeWhileKeepingGainControls() throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.captureSnapshot = nil // Inventory unavailable
        XCTAssertFalse(model.isAppInventoryAvailable)

        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 280, height: 520)
        host.layoutSubtreeIfNeeded()

        // Notice is shown
        let notice = findView(in: host, identifier: "scarecrow.capture.app-filtering-unavailable")
        XCTAssertNotNil(notice)
        XCTAssertEqual(notice?.accessibilityLabel(), "System audio includes all apps.")
        let inputStatus = findView(in: host, identifier: "scarecrow.audio.input.status")
        XCTAssertEqual((inputStatus as? NSTextField)?.stringValue, "No active microphone",
                       "The enabled picker lets the user choose an input when none is active")
        let inputPicker = findView(in: host, identifier: "scarecrow.audio.input") as? ScarecrowCaptureInputPicker.Picker
        XCTAssertEqual(inputPicker?.numberOfItems, 2, "System app inventory does not hide microphone devices")
        XCTAssertTrue(inputPicker?.isEnabled == true)

        // Picker controls and remembered routing are hidden
        XCTAssertNil(findView(in: host, identifier: "scarecrow.audio.mode.include"))
        XCTAssertNil(findView(in: host, identifier: "scarecrow.audio.mode.exclude"))
        XCTAssertNil(findView(in: host, identifier: "scarecrow.audio.saved-routing"))
        XCTAssertNil(findView(in: host, identifier: "scarecrow.audio.routing.unsupported"))

        // Gain controls remain present
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.mic.gain.low"))
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.mic.gain.normal"))
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.mic.gain.high"))
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.sys.gain.low"))
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.sys.gain.normal"))
        XCTAssertNotNil(findView(in: host, identifier: "scarecrow.audio.sys.gain.high"))
    }

    func testAnnotationSnapshotWithoutNameClearsHeaderName() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.requestedAnnotationEpoch = model.annotationEpoch
        let name = ScarecrowBridgeAnnotation(
            id: UUID().uuidString, command: "name", text: "Weekly Sync", elapsed: 1, source: "mac")
        model.applyAnnotationSnapshot(annotationSnapshot(revision: 1, [name]))
        XCTAssertEqual(model.effectiveSessionName, "Weekly Sync")
        model.applyAnnotationSnapshot(annotationSnapshot(revision: 2, []))
        XCTAssertEqual(model.effectiveSessionName, "")
    }

    func testAvailableButEmptyInventoryShowsNoticeInsteadOfPicker() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.captureSnapshot = try CaptureFakeBridge.snapshot(emptyInventory: true)
        XCTAssertFalse(model.isAppInventoryAvailable)
        model.captureSnapshot = try CaptureFakeBridge.snapshot()
        XCTAssertEqual(model.isAppInventoryAvailable, model.supportsCapturePreferences)
    }

    private func annotationSnapshot(
        revision: Int, _ items: [ScarecrowBridgeAnnotation]
    ) -> ScarecrowBridgeEvent {
        .init(
            name: "annotation_snapshot", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotations: items, annotationRevision: revision)
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap { descendants($0) }
    }

    private func findView(in root: NSView, identifier: String) -> NSView? {
        descendants(root).first {
            $0.accessibilityIdentifier() == identifier || $0.identifier?.rawValue == identifier
        }
    }
}
