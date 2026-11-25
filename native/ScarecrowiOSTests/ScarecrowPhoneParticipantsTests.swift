import CryptoKit
import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import SwiftUI
import UIKit
import XCTest

@MainActor
final class ScarecrowPhoneParticipantsTests: XCTestCase {
    func testParticipantAndAssignmentRoundTripUsesPrivateBackupExcludedStorage() throws {
        let (root, detail) = try makeDetail(eventsSHA256: digest("events-v1"))
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)

        controller.beginAdd()
        controller.editorName = "  Jamie   Lee  "
        XCTAssertTrue(controller.saveEditor())
        let participant = try XCTUnwrap(controller.participants.first)
        XCTAssertEqual(participant.name, "Jamie Lee")
        controller.assign(participant.id, to: "line-1")
        XCTAssertEqual(controller.participant(for: "line-1"), participant)

        let directory = detail.audioURL.deletingLastPathComponent()
            .appendingPathComponent("PhoneParticipants", isDirectory: true)
        let file = directory.appendingPathComponent("participants.json")
        let directoryAttributes = try FileManager.default.attributesOfItem(atPath: directory.path)
        let fileAttributes = try FileManager.default.attributesOfItem(atPath: file.path)
        XCTAssertEqual((directoryAttributes[.posixPermissions] as? NSNumber)?.intValue, 0o700)
        XCTAssertEqual((fileAttributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        XCTAssertTrue(try directory.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true)
        XCTAssertTrue(try file.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true)

        let reopened = ScarecrowPhoneParticipantsController(detail: detail)
        XCTAssertEqual(reopened.participants, [participant])
        XCTAssertEqual(reopened.participant(for: "line-1"), participant)
    }

    func testChangedTranscriptKeepsRosterAndHidesPreviousAssignments() throws {
        let (root, detail) = try makeDetail(eventsSHA256: digest("events-v1"))
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)
        let participant = try add("Riley", to: controller)
        controller.assign(participant.id, to: "line-1")
        XCTAssertEqual(controller.participant(for: "line-1"), participant)

        let revised = replacingSource(detail, eventsSHA256: digest("events-v2"), derivedName: "events-v2.jsonl")
        controller.update(detail: revised)
        XCTAssertEqual(controller.participants, [participant])
        XCTAssertNil(controller.participant(for: "line-1"))

        controller.update(detail: detail)
        XCTAssertEqual(controller.participant(for: "line-1"), participant,
                       "An old source-bound assignment remains stored when a revision temporarily hides it")
    }

    func testNamesNormalizeAndFailedValidationKeepsEditorText() throws {
        let (root, detail) = try makeDetail(eventsSHA256: digest("events-v1"))
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)
        let first = try add("Jamie", to: controller)

        controller.beginAdd()
        controller.editorName = "  jamie  "
        XCTAssertFalse(controller.saveEditor())
        XCTAssertEqual(controller.editorName, "  jamie  ")
        XCTAssertTrue(controller.isEditorPresented)
        XCTAssertNotNil(controller.saveError)

        controller.editorName = " \n\t "
        XCTAssertFalse(controller.saveEditor())
        XCTAssertEqual(controller.editorName, " \n\t ")
        controller.editorName = String(repeating: "A", count: ScarecrowPhoneParticipantsController.maximumNameLength + 1)
        XCTAssertFalse(controller.saveEditor())
        XCTAssertEqual(controller.editorName.count, ScarecrowPhoneParticipantsController.maximumNameLength + 1)

        controller.beginRename(first)
        controller.editorName = "Jamie Smith"
        XCTAssertTrue(controller.saveEditor())
        XCTAssertEqual(controller.participants.first?.id, first.id)
        XCTAssertEqual(controller.participants.first?.name, "Jamie Smith")
    }

    func testClearAssignmentAndConfirmedRemovalClearPhoneAssignments() throws {
        let (root, detail) = try makeDetail(eventsSHA256: digest("events-v1"))
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)
        let participant = try add("Morgan", to: controller)
        controller.assign(participant.id, to: "line-1")
        controller.clearAssignment(for: "line-1")
        XCTAssertNil(controller.participant(for: "line-1"))

        controller.assign(participant.id, to: "line-1")
        controller.requestRemoval(participant)
        XCTAssertEqual(controller.removalParticipantID, participant.id)
        controller.confirmRemoval()
        XCTAssertTrue(controller.participants.isEmpty)
        XCTAssertNil(controller.participant(for: "line-1"))
    }

    func testAssignmentRequiresBothCurrentDigestAndSeekableLine() throws {
        let (root, detail) = try makeDetail(eventsSHA256: nil)
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)
        let participant = try add("Taylor", to: controller)
        XCTAssertFalse(controller.canAssign(lineID: "line-1"))
        controller.assign(participant.id, to: "line-1")
        XCTAssertNil(controller.participant(for: "line-1"))

        let untimed = replacingLine(detail, seekability: .untimed, eventsSHA256: digest("events-v1"))
        controller.update(detail: untimed)
        XCTAssertFalse(controller.canAssign(lineID: "line-1"))
        controller.assign(participant.id, to: "line-1")
        XCTAssertNil(controller.participant(for: "line-1"))
    }

    func testMacCaptionStaysPrimaryWhenPhoneAssignmentExists() {
        let captions = ScarecrowPhoneParticipantLineCaptions(
            macCaption: "Speaker 1 · confirmed",
            phoneParticipantName: "Morgan")
        XCTAssertEqual(captions.primary, "Speaker 1 · confirmed")
        XCTAssertEqual(captions.secondary, "iPhone · Morgan")

        let phoneOnly = ScarecrowPhoneParticipantLineCaptions(macCaption: nil, phoneParticipantName: "Morgan")
        XCTAssertEqual(phoneOnly.primary, "iPhone · Morgan")
        XCTAssertNil(phoneOnly.secondary)
    }

    func testRosterControlsMountWithSyntheticSavedDetail() throws {
        let (root, detail) = try makeDetail(eventsSHA256: nil)
        defer { try? FileManager.default.removeItem(at: root) }
        let controller = ScarecrowPhoneParticipantsController(detail: detail)
        let host = UIHostingController(
            rootView: ScarecrowPhoneParticipantRosterView(controller: controller)
                .frame(width: 360, height: 440))
        host.loadViewIfNeeded()
        let image = ImageRenderer(content: host.rootView).uiImage
        XCTAssertNotNil(image)
        XCTAssertGreaterThan(image?.size.width ?? 0, 0)
    }

    private func add(
        _ name: String,
        to controller: ScarecrowPhoneParticipantsController,
        file: StaticString = #filePath,
        line: UInt = #line
    ) throws -> ScarecrowPhoneParticipant {
        controller.beginAdd()
        controller.editorName = name
        XCTAssertTrue(controller.saveEditor(), file: file, line: line)
        return try XCTUnwrap(controller.participants.first(where: { $0.name == name }), file: file, line: line)
    }

    private func makeDetail(eventsSHA256: String?) throws -> (URL, ScarecrowSavedRecordingDetail) {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("phone-participants-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let audioURL = root.appendingPathComponent("audio.wav")
        let writer = ScarecrowWAVWriter(url: audioURL)
        try writer.open()
        let samples = (0..<3_200).map { Int16($0 % 200 - 100) }
        try samples.withUnsafeBufferPointer { try writer.append($0) }
        try writer.closeDurably()
        let bytes = try Data(contentsOf: audioURL)
        let line = ScarecrowSavedTranscriptLine(
            id: "line-1",
            text: "Synthetic transcript line",
            seekability: .seekable(.init(startFrame: 10, endFrame: 100)))
        let detail = ScarecrowSavedRecordingDetail(
            sessionID: "00000000-0000-4000-8000-0000000000e2",
            audioURL: audioURL,
            audioSHA256: digest(bytes),
            audioByteCount: Int64(bytes.count),
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: eventsSHA256 == nil ? nil : "iphone_events.jsonl",
            wavFrameCount: 3_200,
            lines: [line],
            isIncomplete: false)
        return (root, detail)
    }

    private func replacingSource(
        _ detail: ScarecrowSavedRecordingDetail,
        eventsSHA256: String,
        derivedName: String
    ) -> ScarecrowSavedRecordingDetail {
        .init(
            sessionID: detail.sessionID,
            audioURL: detail.audioURL,
            audioSHA256: detail.audioSHA256,
            audioByteCount: detail.audioByteCount,
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: derivedName,
            wavFrameCount: detail.wavFrameCount,
            lines: detail.lines,
            isIncomplete: detail.isIncomplete)
    }

    private func replacingLine(
        _ detail: ScarecrowSavedRecordingDetail,
        seekability: ScarecrowSavedLineSeekability,
        eventsSHA256: String?
    ) -> ScarecrowSavedRecordingDetail {
        let line = ScarecrowSavedTranscriptLine(id: "line-1", text: "Synthetic transcript line", seekability: seekability)
        return .init(
            sessionID: detail.sessionID,
            audioURL: detail.audioURL,
            audioSHA256: detail.audioSHA256,
            audioByteCount: detail.audioByteCount,
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: eventsSHA256 == nil ? nil : "iphone_events.jsonl",
            wavFrameCount: detail.wavFrameCount,
            lines: [line],
            isIncomplete: detail.isIncomplete)
    }

    private func digest(_ value: String) -> String { digest(Data(value.utf8)) }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
