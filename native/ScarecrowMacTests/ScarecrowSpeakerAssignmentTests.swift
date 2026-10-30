import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowSpeakerAssignmentTests: XCTestCase {
    func testDuplicateNamesIncludeVoiceNumberWhenCurrentSpeakerIsFilteredOut() {
        let current = turn(id: "line-1", speakerID: "ls:3", name: "Dave")
        let voices = [
            ScarecrowLiveSpeaker(id: "ls:4", name: "Dave", isHuman: false, colorIndex: 1),
            ScarecrowLiveSpeaker(id: "ls:5", name: "Alex", isHuman: false, colorIndex: 2),
        ]
        let model = ScarecrowSpeakerPopoverViewModel(turn: current, otherSpeakers: voices)

        XCTAssertEqual(model.assignableSpeakers.map(\.id), ["ls:4", "ls:5"])
        XCTAssertEqual(model.assignmentDisplayName(for: voices[0]), "Dave · Voice 4")
        XCTAssertEqual(model.assignmentDisplayName(for: voices[1]), "Alex")
    }

    func testSameNameVoicesKeepSeparatePerTurnAndMergeTargets() {
        let speakers = [
            ScarecrowLiveSpeaker(id: "ls:3", name: "Dave", isHuman: true, colorIndex: 0),
            ScarecrowLiveSpeaker(id: "ls:4", name: "Dave", isHuman: false, colorIndex: 1),
            ScarecrowLiveSpeaker(id: "ls:5", name: "Dave", isHuman: false, colorIndex: 2),
        ]
        let model = ScarecrowSpeakerPopoverViewModel(
            turn: turn(id: "line-1", speakerID: "ls:3", name: "Dave"), otherSpeakers: speakers)

        XCTAssertTrue(model.canMergeSpeakerGlobally)
        XCTAssertEqual(model.assignableSpeakers.map(\.id), ["ls:4", "ls:5"])
        XCTAssertEqual(model.mergeTargets.map(\.id), ["ls:4", "ls:5"])
        XCTAssertEqual(model.assignableSpeakers.map(model.assignmentDisplayName(for:)), [
            "Dave · Voice 4", "Dave · Voice 5",
        ])
    }

    func testConfiguredMicIdentityIsAssignableAndGenericDefaultIsNot() {
        let configuredMic = ScarecrowLiveSpeaker(
            id: "ls:mic", name: "Dave", isHuman: false, colorIndex: 0,
            isDefault: true, isConfigured: true)
        let genericMic = ScarecrowLiveSpeaker(
            id: "ls:sys", name: "Mic speaker", isHuman: false, colorIndex: 1,
            isDefault: true)
        let matchingVoice = ScarecrowLiveSpeaker(
            id: "ls:2", name: "Dave", isHuman: false, colorIndex: 2)
        let model = ScarecrowSpeakerPopoverViewModel(
            turn: turn(id: "line-1", speakerID: "ls:sys", name: "System speaker"),
            otherSpeakers: [genericMic, configuredMic, matchingVoice])

        XCTAssertEqual(model.assignableSpeakers.map(\.id), ["ls:mic", "ls:2"])
        XCTAssertEqual(model.assignmentDisplayName(for: configuredMic), "Dave · Mic")
        XCTAssertEqual(model.assignmentDisplayName(for: matchingVoice), "Dave · Voice 2")
    }

    func testConfiguredMicCanCorrectSystemTurnWithoutJoiningClosedRoster() async {
        let participant = ScarecrowLiveSpeaker(
            id: "ls:1", name: "Jordan", isHuman: false, colorIndex: 0, isRoster: true)
        let configuredMic = ScarecrowLiveSpeaker(
            id: "ls:mic", name: "Dave", isHuman: false, colorIndex: 1,
            isDefault: true, isConfigured: true)
        let genericSystem = ScarecrowLiveSpeaker(
            id: "ls:sys", name: "System speaker", isHuman: false, colorIndex: 2, isDefault: true)
        var sent: [ScarecrowLiveSpeakerOp] = []
        let model = ScarecrowSpeakerPopoverViewModel(
            turn: turn(id: "system-line", speakerID: participant.id, name: participant.name),
            otherSpeakers: [participant, configuredMic, genericSystem],
            onOp: { sent.append($0) })

        XCTAssertTrue(model.isRosterMode)
        XCTAssertEqual(model.rosterMembers.map(\.id), [participant.id])
        XCTAssertEqual(model.assignableSpeakers.map(\.id), [configuredMic.id])
        XCTAssertEqual(model.assignmentDisplayName(for: configuredMic), "Dave")
        await model.assignTurn(to: configuredMic.id)

        XCTAssertEqual(sent, [.assign(entryID: "system-line", speakerID: "ls:mic", scope: .turn)])
        XCTAssertEqual(model.rosterMembers.map(\.id), [participant.id])
    }

    func testDirectAssignmentUsesExplicitlySelectedOriginalTurnAndVoiceID() async {
        let speakers = [
            ScarecrowLiveSpeaker(id: "ls:1", name: "Pat", isHuman: false, colorIndex: 0),
            ScarecrowLiveSpeaker(id: "ls:2", name: "Lee", isHuman: false, colorIndex: 1),
        ]
        let first = turn(id: "line-1", speakerID: "ls:1", name: "Pat")
        let second = turn(id: "line-2", speakerID: "ls:2", name: "Lee")
        var sent: [ScarecrowLiveSpeakerOp] = []
        let model = ScarecrowSpeakerPopoverViewModel(
            turn: first,
            otherSpeakers: speakers,
            onOp: { sent.append($0) },
            originalTurns: [first, second])

        model.selectTurn(second.id)
        await model.assignTurn(to: "ls:1")

        XCTAssertEqual(sent, [.assign(entryID: "line-2", speakerID: "ls:1", scope: .turn)])
    }

    func testAssignmentChoicesRenderWithinBoundsAtStandardAndExtraLargeText() throws {
        let current = ScarecrowLiveSpeaker(
            id: "ls:3", name: "Dave", isHuman: false, colorIndex: 0)
        let numberedVoice = ScarecrowLiveSpeaker(
            id: "ls:4", name: "Dave", isHuman: false, colorIndex: 1)
        let configuredMic = ScarecrowLiveSpeaker(
            id: "ls:mic", name: "Dave", isHuman: false, colorIndex: 2,
            isDefault: true, isConfigured: true)
        let speakers = [current, numberedVoice, configuredMic]
        let model = ScarecrowSpeakerPopoverViewModel(
            turn: turn(id: "assignment-render", speakerID: current.id, name: current.name),
            otherSpeakers: speakers)

        XCTAssertEqual(model.assignableSpeakers.map(\.id), [numberedVoice.id, configuredMic.id])
        XCTAssertEqual(model.assignableSpeakers.map(model.assignmentDisplayName(for:)), [
            "Dave · Voice 4", "Dave · Mic",
        ])

        let standardSize = try renderAssignmentChoices(
            speakers: speakers, scale: ScarecrowMacTextSize.standard.scaleFactor,
            filename: "assignment-standard.png")
        let extraLargeSize = try renderAssignmentChoices(
            speakers: speakers, scale: ScarecrowMacTextSize.extraLarge.scaleFactor,
            filename: "assignment-extra-large.png")
        XCTAssertGreaterThan(extraLargeSize.width, standardSize.width,
                             "Extra-large text expands the actual popover width")
        XCTAssertGreaterThan(extraLargeSize.height, standardSize.height,
                             "Extra-large text expands the actual popover height")
    }

    private func renderAssignmentChoices(
        speakers: [ScarecrowLiveSpeaker], scale: CGFloat, filename: String
    ) throws -> CGSize {
        let root = ScarecrowSpeakerPopover(
            turn: turn(id: "assignment-render", speakerID: "ls:3", name: "Dave"),
            otherSpeakers: speakers)
            .foregroundStyle(Color.scarecrowTextPrimary)
            .background(Color.scarecrowBackground)
            .environment(\.colorScheme, .dark)
            .environment(\.scarecrowTextScale, scale)
        let host = NSHostingView(rootView: root)
        host.appearance = NSAppearance(named: .darkAqua)
        host.wantsLayer = true
        host.layoutSubtreeIfNeeded()

        let size = host.fittingSize
        let widthLimit = ScarecrowSpeakerPopover.rosterMaximumWidth * scale
            + 2 * CGFloat(ScarecrowDesign.Spacing.m)
        let heightLimit = 600 * scale // bounded full popover, including the capped assignment list
        XCTAssertGreaterThan(size.width, 0)
        XCTAssertGreaterThan(size.height, 0)
        XCTAssertLessThanOrEqual(size.width, widthLimit + 1)
        XCTAssertLessThanOrEqual(size.height, heightLimit + 1)

        host.setFrameSize(size)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        XCTAssertGreaterThan(bitmap.pixelsWide, 1)
        XCTAssertGreaterThan(bitmap.pixelsHigh, 1)
        var sampledColors = Set<String>()
        for x in stride(from: 0, to: bitmap.pixelsWide, by: 3) {
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 3) {
                if let color = bitmap.colorAt(x: x, y: y) {
                    sampledColors.insert(color.description)
                }
            }
        }
        XCTAssertGreaterThan(sampledColors.count, 4, "The assignment choices render visible content")
        let png = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        XCTAssertGreaterThan(png.count, 1_000, "The offscreen render is not empty")

        let source = URL(fileURLWithPath: #filePath)
        XCTAssertTrue(source.path.hasPrefix("/"), "The render artifact path resolves from this worktree")
        let repository = source.deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let directory = repository.appendingPathComponent(".logs/speaker-assignment-render", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try png.write(to: directory.appendingPathComponent(filename), options: .atomic)
        return size
    }

    private func turn(id: String, speakerID: String, name: String) -> ScarecrowSpeakerTurn {
        ScarecrowSpeakerTurn(
            id: id, elapsed: 1, source: "sys", text: "Test line",
            speakerID: speakerID, speakerName: name)
    }
}
