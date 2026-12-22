import Foundation
@testable import ScarecrowMac
import SwiftUI
import UniformTypeIdentifiers
import XCTest

@MainActor
final class ScarecrowRecordingAttachmentsTests: XCTestCase {
    private let address = "2026-12-22_09-00-00_review"
    private let firstID = String(repeating: "a", count: 32)
    private let secondID = String(repeating: "b", count: 32)

    private func attachment(id: String? = nil, name: String = "slides.pdf",
                            storedName: String = "stored-slides.pdf", bytes: Int = 1024,
                            available: Bool = true) -> ScarecrowRecordingAttachment {
        .init(id: id ?? firstID, name: name, storedName: storedName, bytes: bytes,
              addedAt: "2026-12-22T09:00:00Z", available: available)
    }

    private func wireItem(id: String? = nil, name: String = "slides.pdf",
                          storedName: String = "stored-slides.pdf", bytes: Any = 1024,
                          addedAt: Any = "2026-12-22T09:00:00Z", available: Any = true) -> [String: Any] {
        ["id": id ?? firstID, "name": name, "stored_name": storedName,
         "bytes": bytes, "added_at": addedAt, "available": available]
    }

    private func reply(_ payload: [String: Any]) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "", command: "recording_attachments", ok: true, state: "stopped", payload: payload)
    }

    private func refused(_ message: String) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "", command: "recording_attachments", ok: false, state: "stopped",
              payload: [:], error: message)
    }

    private func makeModel(service: FakeAttachmentService, files: FakeAttachmentFiles = FakeAttachmentFiles(),
                           address: String? = nil, root: URL = URL(fileURLWithPath: "/nonexistent/library"),
                           supported: Bool = true) -> ScarecrowRecordingAttachmentsModel {
        let model = ScarecrowRecordingAttachmentsModel(
            address: address ?? self.address, service: service, libraryRoot: root,
            isSupported: supported, fileSystem: files)
        model.configure(address: address ?? self.address, isSupported: supported, context: "1")
        return model
    }

    func testStrictDecodeAndCapabilityRouting() async throws {
        let bridge = AttachmentFakeBridge()
        let service = ScarecrowBridgeRecordingAttachmentsService(bridge: bridge, isSupported: true)
        XCTAssertEqual(ScarecrowBridgeRecordingAttachmentsService.capability, "recording_attachments_v1")
        XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains("recording_attachments"))

        let item = wireItem()
        bridge.response = reply(["revision": 2, "items": [item]])
        let listed = try await service.list(address: address)
        XCTAssertEqual(listed.revision, 2)
        XCTAssertEqual(listed.items, [attachment()])
        XCTAssertEqual(bridge.calls[0].name, "recording_attachments")
        XCTAssertEqual(bridge.calls[0].payload["action"] as? String, "list")
        XCTAssertEqual(bridge.calls[0].payload["address"] as? String, address)
        XCTAssertNil(bridge.calls[0].timeout)

        bridge.response = reply([
            "revision": 3, "items": [item], "attachment_id": firstID, "duplicate": true,
        ])
        let added = try await service.add(address: address, sourcePath: "/tmp/slides.pdf")
        XCTAssertEqual(added.attachmentID, firstID)
        XCTAssertTrue(added.duplicate)
        XCTAssertEqual(bridge.calls[1].payload["action"] as? String, "add")
        XCTAssertEqual(bridge.calls[1].payload["source_path"] as? String, "/tmp/slides.pdf")
        XCTAssertEqual(bridge.calls[1].timeout, 120)

        bridge.response = reply(["revision": 4, "items": []])
        let removed = try await service.remove(address: address, attachmentID: firstID)
        XCTAssertEqual(removed.revision, 4)
        XCTAssertEqual(bridge.calls[2].payload["action"] as? String, "remove")
        XCTAssertEqual(bridge.calls[2].payload["attachment_id"] as? String, firstID)
        XCTAssertNil(bridge.calls[2].timeout)

        bridge.response = refused("That file type is not allowed.")
        do {
            _ = try await service.add(address: address, sourcePath: "/tmp/notes.exe")
            XCTFail("A refusal must throw")
        } catch {
            XCTAssertEqual(error.localizedDescription, "That file type is not allowed.")
        }
        XCTAssertEqual(bridge.calls.count, 4)
    }

    func testStrictDecodeRejectsHostileStoredNamesAndUnknownShapes() async {
        let bridge = AttachmentFakeBridge()
        let service = ScarecrowBridgeRecordingAttachmentsService(bridge: bridge, isSupported: true)
        for hostile in ["../x", "a/b", ".x", "", "a\\b", "a\0b"] {
            bridge.response = reply(["revision": 1, "items": [wireItem(storedName: hostile)]])
            do {
                _ = try await service.list(address: address)
                XCTFail("stored_name \(hostile.debugDescription) must be rejected")
            } catch { }
        }
        let malformed: [[String: Any]] = [
            ["revision": -1, "items": []],
            ["revision": 1, "items": [], "extra": true],
            ["revision": 1, "items": [wireItem(available: "yes")]],
            ["revision": 1, "items": [wireItem(bytes: -1)]],
            ["revision": 1, "items": [wireItem(addedAt: "yesterday")]],
            ["revision": 1, "items": [wireItem(id: String(repeating: "z", count: 32))]],
            ["revision": 1, "items": [wireItem(), wireItem()]],
            ["revision": true, "items": []],
        ]
        for payload in malformed {
            bridge.response = reply(payload)
            do {
                _ = try await service.list(address: address)
                XCTFail("Malformed payload must be rejected: \(payload.keys)")
            } catch { }
        }
        bridge.response = reply([
            "revision": 1, "items": [], "attachment_id": firstID, "duplicate": 1,
        ])
        do {
            _ = try await service.add(address: address, sourcePath: "/tmp/slides.pdf")
            XCTFail("A non-boolean duplicate must be rejected")
        } catch { }
        bridge.response = reply(["revision": 1, "items": [], "unexpected": true])
        do {
            _ = try await service.remove(address: address, attachmentID: firstID)
            XCTFail("Unexpected keys must be rejected")
        } catch { }
    }

    func testMissingCapabilitySendsNothing() async {
        let bridge = AttachmentFakeBridge()
        let service = ScarecrowBridgeRecordingAttachmentsService(bridge: bridge, isSupported: false)
        do {
            _ = try await service.list(address: address)
            XCTFail("Unsupported capability must fail closed")
        } catch { }
        XCTAssertTrue(bridge.calls.isEmpty)

        let fakeService = FakeAttachmentService()
        let model = makeModel(service: fakeService, supported: false)
        await model.load()
        await model.addFiles([URL(fileURLWithPath: "/tmp/slides.pdf")])
        XCTAssertTrue(fakeService.calls.isEmpty)
        XCTAssertTrue(model.items.isEmpty)

        let unsupportedModel = makeModel(service: fakeService, supported: true)
        unsupportedModel.configure(address: address, isSupported: false, context: "2")
        await unsupportedModel.load()
        await unsupportedModel.addFiles([URL(fileURLWithPath: "/tmp/slides.pdf")])
        XCTAssertTrue(fakeService.calls.isEmpty)
    }

    func testMultiFileAddContinuesAfterRefusalAndReportsEachFailure() async {
        let service = FakeAttachmentService()
        let model = makeModel(service: service)
        let second = attachment(id: secondID, name: "second.pdf", storedName: "stored-second.pdf")
        service.addResults = [
            .failure(ScarecrowBridgeClientError.commandFailed("That file type is not allowed.")),
            .success(.init(revision: 1, items: [second], attachmentID: secondID, duplicate: false)),
            .failure(ScarecrowBridgeClientError.commandFailed("The file is larger than 100 MB.")),
        ]
        let urls = ["/tmp/first.exe", "/tmp/second.pdf", "/tmp/third.pdf"].map { URL(fileURLWithPath: $0) }
        await model.addFiles(urls)

        XCTAssertEqual(service.calls, [
            .add(address, "/tmp/first.exe"), .add(address, "/tmp/second.pdf"), .add(address, "/tmp/third.pdf"),
        ])
        XCTAssertEqual(model.items, [second])
        XCTAssertEqual(model.notices.map(\.text), [
            "first.exe: That file type is not allowed.",
            "third.pdf: The file is larger than 100 MB.",
        ])
        XCTAssertTrue(model.notices.allSatisfy(\.isFailure))
        XCTAssertFalse(model.isAdding)
        XCTAssertNil(model.addingName)

        model.dismissNotices()
        XCTAssertTrue(model.notices.isEmpty)
    }

    func testDuplicateReportsMessageAndNextAddClearsFailures() async {
        let service = FakeAttachmentService()
        let model = makeModel(service: service)
        let existing = attachment(name: "slides.pdf", storedName: "stored-slides.pdf")
        service.addResults = [
            .success(.init(revision: 1, items: [existing], attachmentID: firstID, duplicate: true)),
        ]
        await model.addFiles([URL(fileURLWithPath: "/tmp/slides.pdf")])
        XCTAssertEqual(model.notices, [
            .init(text: "slides.pdf is already attached.", isFailure: false),
        ])

        let added = attachment(id: secondID, name: "notes.txt", storedName: "stored-notes.txt")
        service.addResults = [
            .success(.init(revision: 2, items: [existing, added], attachmentID: secondID, duplicate: false)),
        ]
        await model.addFiles([URL(fileURLWithPath: "/tmp/notes.txt")])
        XCTAssertTrue(model.notices.isEmpty)
        XCTAssertEqual(model.items, [existing, added])
    }

    func testNoSecondAddWhileBusy() async {
        let service = FakeAttachmentService()
        let model = makeModel(service: service)
        service.holdNextAdd = true
        let firstAdd = Task { await model.addFiles([URL(fileURLWithPath: "/tmp/first.pdf")]) }
        for _ in 0..<100 where !service.hasHeldAdd { await Task.yield() }
        XCTAssertTrue(service.hasHeldAdd)
        XCTAssertTrue(model.isAdding)
        XCTAssertEqual(model.addingName, "first.pdf")

        await model.addFiles([URL(fileURLWithPath: "/tmp/second.pdf")])
        XCTAssertEqual(service.calls, [.add(address, "/tmp/first.pdf")])

        let added = attachment(name: "first.pdf", storedName: "stored-first.pdf")
        service.completeHeldAdd(.success(.init(
            revision: 1, items: [added], attachmentID: firstID, duplicate: false)))
        await firstAdd.value
        XCTAssertFalse(model.isAdding)
        XCTAssertNil(model.addingName)
        XCTAssertEqual(model.items, [added])
    }

    func testMoveToTrashTrashesThenRemoves() async {
        let log = AttachmentEventLog()
        let service = FakeAttachmentService(log: log)
        let files = FakeAttachmentFiles(log: log)
        let model = makeModel(service: service, files: files)
        let existing = attachment()
        let remaining = attachment(id: secondID, name: "notes.txt", storedName: "stored-notes.txt")
        service.removeResult = .success(.init(revision: 2, items: [remaining]))

        await model.moveToTrash(existing)
        XCTAssertEqual(log.entries, ["verify", "trash", "remove:\(firstID)"])
        XCTAssertEqual(model.items, [remaining])
        XCTAssertNil(model.actionError)
    }

    func testNothingIsTrashedWhileAnAddHoldsTheRecording() async {
        let service = FakeAttachmentService()
        let files = FakeAttachmentFiles(log: service.log)
        let model = makeModel(service: service, files: files)
        service.holdNextAdd = true
        let add = Task { await model.addFiles([URL(fileURLWithPath: "/tmp/large.pdf")]) }
        for _ in 0..<100 where !service.hasHeldAdd { await Task.yield() }
        XCTAssertFalse(model.canRemove(attachment()))

        await model.moveToTrash(attachment())
        await model.removeFromList(attachment(available: false))
        XCTAssertEqual(service.log.entries, ["add:/tmp/large.pdf"])

        service.completeHeldAdd(.success(.init(
            revision: 1, items: [attachment()], attachmentID: firstID, duplicate: false)))
        await add.value
        XCTAssertTrue(model.canRemove(attachment()))
    }

    func testTrashFailureSendsNoRemoveAndShowsError() async {
        let log = AttachmentEventLog()
        let service = FakeAttachmentService(log: log)
        let files = FakeAttachmentFiles(log: log)
        files.trashError = NSError(
            domain: "test", code: 1, userInfo: [NSLocalizedDescriptionKey: "The Trash is unavailable."])
        let model = makeModel(service: service, files: files)
        await model.moveToTrash(attachment())

        XCTAssertEqual(log.entries, ["verify", "trash"])
        XCTAssertTrue(service.calls.isEmpty)
        XCTAssertEqual(model.actionError, "The Trash is unavailable.")
    }

    func testRemoveFailureAfterTrashReloadsMissingRow() async {
        let log = AttachmentEventLog()
        let service = FakeAttachmentService(log: log)
        let files = FakeAttachmentFiles(log: log)
        let model = makeModel(service: service, files: files)
        let missing = attachment(available: false)
        service.removeResult = .failure(
            ScarecrowBridgeClientError.commandFailed("The recorder could not remove the attachment."))
        service.listResult = .init(revision: 3, items: [missing])

        await model.moveToTrash(attachment(available: true))
        XCTAssertEqual(log.entries, ["verify", "trash", "remove:\(firstID)", "list:\(address)"])
        XCTAssertEqual(service.calls, [.remove(address, firstID), .list(address)])
        XCTAssertEqual(model.items, [missing])
        XCTAssertFalse(model.items[0].available)
        XCTAssertEqual(model.actionError, "The recorder could not remove the attachment.")
    }

    func testSymlinkedFileOrFolderIsRefusedBeforeTrash() async throws {
        let root = try temporaryDirectory(for: self)
        let manager = ScarecrowRecordingAttachmentFileManager()
        let realAddress = "2026-12-22_09-00-00_real"
        let folder = root.appendingPathComponent(realAddress, isDirectory: true)
            .appendingPathComponent("attachments", isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let realFile = folder.appendingPathComponent("real.pdf")
        try Data([1]).write(to: realFile)
        let linkFile = folder.appendingPathComponent("link.pdf")
        try FileManager.default.createSymbolicLink(at: linkFile, withDestinationURL: realFile)

        XCTAssertNoThrow(try manager.verifiedURL(
            libraryRoot: root, address: realAddress, storedName: "real.pdf"))
        XCTAssertThrowsError(try manager.verifiedURL(
            libraryRoot: root, address: realAddress, storedName: "link.pdf"))

        let linkAddress = "2026-12-22_09-00-01_link"
        let linkSession = root.appendingPathComponent(linkAddress, isDirectory: true)
        try FileManager.default.createDirectory(at: linkSession, withIntermediateDirectories: true)
        let outside = root.appendingPathComponent("outside", isDirectory: true)
        try FileManager.default.createDirectory(at: outside, withIntermediateDirectories: true)
        try Data([1]).write(to: outside.appendingPathComponent("real.pdf"))
        try FileManager.default.createSymbolicLink(
            at: linkSession.appendingPathComponent("attachments"), withDestinationURL: outside)
        XCTAssertThrowsError(try manager.verifiedURL(
            libraryRoot: root, address: linkAddress, storedName: "real.pdf"))

        let linkedRecording = "2026-12-22_09-00-02_linked"
        try FileManager.default.createSymbolicLink(
            at: root.appendingPathComponent(linkedRecording),
            withDestinationURL: root.appendingPathComponent(realAddress))
        XCTAssertThrowsError(try manager.verifiedURL(
            libraryRoot: root, address: linkedRecording, storedName: "real.pdf"))

        let log = AttachmentEventLog()
        let service = FakeAttachmentService(log: log)
        let files = FakeAttachmentFiles(log: log)
        files.verify = { libraryRoot, address, storedName in
            try manager.verifiedURL(libraryRoot: libraryRoot, address: address, storedName: storedName)
        }
        let model = makeModel(service: service, files: files, address: realAddress, root: root)
        await model.moveToTrash(attachment(name: "link.pdf", storedName: "link.pdf"))
        XCTAssertEqual(log.entries, ["verify", "list:\(realAddress)"], "nothing trashed or removed")
        XCTAssertEqual(service.calls, [.list(realAddress)])
        await model.open(attachment(name: "link.pdf", storedName: "link.pdf"))
        await model.reveal(attachment(name: "link.pdf", storedName: "link.pdf"))
        XCTAssertFalse(log.entries.contains { ["open", "reveal", "trash"].contains($0) })
        XCTAssertEqual(model.actionError,
                       ScarecrowRecordingAttachmentFileError.fileUnavailable.errorDescription)
    }

    func testLateReplyForPreviousRecordingIsIgnored() async {
        let service = FakeAttachmentService()
        let model = makeModel(service: service)
        let oldItem = attachment(name: "old.pdf", storedName: "old.pdf")
        let nextItem = attachment(id: secondID, name: "next.pdf", storedName: "next.pdf")
        service.holdNextList = true
        let staleLoad = Task { await model.load() }
        for _ in 0..<100 where !service.hasHeldList { await Task.yield() }
        XCTAssertTrue(service.hasHeldList)

        model.configure(address: "2026-12-22_10-00-00_next", isSupported: true, context: "2")
        service.listResult = .init(revision: 2, items: [nextItem])
        await model.load()
        XCTAssertEqual(model.items, [nextItem])
        XCTAssertEqual(model.address, "2026-12-22_10-00-00_next")

        service.completeHeldList(.success(.init(revision: 1, items: [oldItem])))
        await staleLoad.value
        XCTAssertEqual(model.address, "2026-12-22_10-00-00_next")
        XCTAssertEqual(model.items, [nextItem])
        XCTAssertEqual(service.calls, [.list(address), .list("2026-12-22_10-00-00_next")])
    }

    func testRuntimeShapedRowsDecodeAtTheirLimits() async throws {
        let bridge = AttachmentFakeBridge()
        let service = ScarecrowBridgeRecordingAttachmentsService(bridge: bridge, isSupported: true)
        // The runtime bounds names by code points and writes microsecond UTC stamps.
        let name = String(repeating: "\u{4F1A}", count: 196) + ".pdf"
        let rows = (0..<50).map { index in
            wireItem(id: String(format: "%032x", index), name: name, storedName: "\(index)-s.pdf",
                     bytes: 100 * 1024 * 1024, addedAt: "2026-12-22T09:00:00.123456Z", available: false)
        }
        bridge.response = reply(["revision": 50, "items": rows])
        let listed = try await service.list(address: address)
        XCTAssertEqual(listed.items.count, 50)
        XCTAssertEqual(listed.items.first?.name, name)
        for payload in [rows + [wireItem()], [wireItem(name: name + "x")], [wireItem(name: "a/b")]] {
            bridge.response = reply(["revision": 1, "items": payload])
            do {
                _ = try await service.list(address: address)
                XCTFail("Out of bounds rows must be rejected")
            } catch { }
        }
    }

    func testEveryAllowedExtensionIsSelectableInThePanel() throws {
        let expected = "pdf png jpg jpeg heic gif webp tiff txt md csv tsv json rtf doc docx xls xlsx ppt pptx "
            + "key pages numbers odt ods odp eml ics"
        XCTAssertEqual(ScarecrowRecordingAttachmentTypes.allowedExtensions, expected.split(separator: " ").map(String.init))
        let allowed = Set(ScarecrowRecordingAttachmentTypes.allowedContentTypes)
        for name in ScarecrowRecordingAttachmentTypes.allowedExtensions {
            let type = try XCTUnwrap(UTType(filenameExtension: name), name)
            XCTAssertTrue(allowed.contains(type), name)
        }
    }

    func testDroppedFileURLsBecomePathURLs() throws {
        let file = try temporaryDirectory(for: self).appendingPathComponent("a b.pdf")
        try Data([1]).write(to: file)
        let reference = try XCTUnwrap((file as NSURL).fileReferenceURL())
        let web = try XCTUnwrap(URL(string: "https://example.invalid/x.pdf"))
        let dropped = ScarecrowRecordingAttachmentTypes.droppedFiles([reference, web])
        XCTAssertEqual(dropped.map(\.lastPathComponent), ["a b.pdf"])
        XCTAssertFalse(dropped[0].path.hasPrefix("/.file"))
    }

    func testRepeatedContextKeepsFailuresAndOlderListIsIgnored() async {
        let service = FakeAttachmentService()
        let model = makeModel(service: service)
        service.listResult = .init(revision: 1, items: [])
        service.holdNextList = true
        let slowLoad = Task { await model.load() }
        for _ in 0..<100 where !service.hasHeldList { await Task.yield() }
        service.addResults = [
            .success(.init(revision: 2, items: [attachment()], attachmentID: firstID, duplicate: false)),
            .failure(ScarecrowBridgeClientError.commandFailed("This file type can't be attached.")),
        ]
        await model.addFiles(["/tmp/slides.pdf", "/tmp/a.exe"].map { URL(fileURLWithPath: $0) })
        service.completeHeldList(.success(.init(revision: 1, items: [])))
        await slowLoad.value
        model.configure(address: address, isSupported: true, context: "1")
        XCTAssertEqual(model.items, [attachment()])
        XCTAssertEqual(model.notices.map(\.text), ["a.exe: This file type can't be attached."])
    }

    func testListFailureShowsRuntimeTextAndRemoveFromListTouchesNoFile() async {
        let log = AttachmentEventLog()
        let service = FakeAttachmentService(log: log)
        let model = makeModel(service: service, files: FakeAttachmentFiles(log: log))
        service.failList = ScarecrowBridgeClientError.commandFailed("That recording isn't available.")
        await model.load()
        XCTAssertEqual(model.loadError, "That recording isn't available.")

        await model.removeFromList(attachment(available: false))
        XCTAssertEqual(log.entries, ["list:\(address)", "remove:\(firstID)"])
    }

    func testSectionLoadsAndDrawsAlthoughItStartsUnsupported() async {
        let service = FakeAttachmentService()
        service.listResult = .init(revision: 1, items: [attachment()])
        let model = ScarecrowRecordingAttachmentsModel(
            address: address, service: service, libraryRoot: URL(fileURLWithPath: "/nonexistent/library"),
            isSupported: false, fileSystem: FakeAttachmentFiles())
        let host = NSHostingView(rootView: VStack(spacing: 0) {
            ScarecrowRecordingAttachmentsLoader(model: model, address: address, isSupported: true, context: "1")
        }.frame(width: 400))
        let window = NSWindow(contentRect: .init(x: 0, y: 0, width: 400, height: 300),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        host.layoutSubtreeIfNeeded()
        for _ in 0..<200 where host.fittingSize.height == 0 || model.items.isEmpty {
            try? await Task.sleep(for: .milliseconds(10))
        }
        host.layoutSubtreeIfNeeded()
        XCTAssertEqual(service.calls, [.list(address)])
        XCTAssertEqual(model.items, [attachment()])
        XCTAssertGreaterThan(host.fittingSize.height, 40, "header and one row are drawn")
        window.contentView = nil
    }
}
