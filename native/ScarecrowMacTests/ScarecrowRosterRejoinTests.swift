import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRosterRejoinTests: XCTestCase {
    func testRosterSplitPartCanRejoinButManualSplitsStayDisabled() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let model = editor(id: "line_0~2", parentID: "line_0", onOp: { sent.append($0) })

        XCTAssertTrue(model.isRosterMode)
        XCTAssertTrue(model.canJoinWithLineAbove)
        await model.joinWithLineAbove()
        XCTAssertEqual(sent, [.unsplit(entryID: "line_0")])

        await model.splitTurn()
        await model.splitFollowing()
        XCTAssertEqual(sent, [.unsplit(entryID: "line_0")])
    }

    func testFirstPartAndUnsplitRosterParentCannotRejoin() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let firstPart = editor(id: "line_0~1", parentID: "line_0", onOp: { sent.append($0) })
        XCTAssertFalse(firstPart.canJoinWithLineAbove)

        let parent = editor(id: "line_0", parentID: nil, onOp: { sent.append($0) })
        XCTAssertFalse(parent.canJoinWithLineAbove)
        await parent.joinWithLineAbove()
        XCTAssertTrue(sent.isEmpty)
    }

    private func editor(
        id: String, parentID: String?, onOp: @escaping ScarecrowSpeakerOpHandler
    ) -> ScarecrowSpeakerPopoverViewModel {
        let member = ScarecrowAddPersonTestSupport.members[0].asSpeaker
        return ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(
                id: id, elapsed: 1, source: "mic", text: "Synthetic line",
                speakerID: member.id, speakerName: member.name, parentEntryID: parentID),
            otherSpeakers: [member], onOp: onOp)
    }
}
