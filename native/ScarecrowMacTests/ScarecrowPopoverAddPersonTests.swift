import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowPopoverAddPersonTests: XCTestCase {
    func testPlaceholderNameAndColorResolveWithoutBecomingPickerMember() throws {
        let snapshot = try ScarecrowAddPersonTestSupport.decodedSnapshot()
        let placeholder = try XCTUnwrap(snapshot.speakers.first(where: \.isPlaceholder))
        XCTAssertEqual(placeholder.name, "Speaker 3")
        XCTAssertEqual(snapshot.colorIndexes[placeholder.id], 7)
        XCTAssertEqual(snapshot.pickerSpeakers.map(\.id), ["ls:1", "ls:2"])

        let model = ScarecrowAddPersonTestSupport.model(FakeBridge())
        model.applyLiveSpeakers(snapshot)
        XCTAssertEqual(model.liveSpeakerTurnMap["line_0"]?.name, "Speaker 3")
        XCTAssertEqual(model.liveSpeakerColorIndexes[placeholder.id], 7)
    }

    func testAddPersonUpdatesExistingParticipantsAndWaitsForRoster() async throws {
        let bridge = FakeBridge()
        let model = ScarecrowAddPersonTestSupport.model(bridge, note: "mic:\"Avery\" sys:\"Blake\"")
        bridge.beforeCommandReturns = { command in
            if command == "annotation_update" {
                ScarecrowAddPersonTestSupport.updateRoster(model, adding: "Casey")
            }
        }

        let id = try await model.addParticipant(name: "Casey", source: "sys", rosterTimeout: .seconds(1))

        let update = try XCTUnwrap(bridge.commands.first { $0.name == "annotation_update" })
        XCTAssertEqual(update.payload["text"], "mic:\"Avery\" sys:\"Blake\",\"Casey\"")
        XCTAssertEqual(id, "ls:new")
        XCTAssertEqual(bridge.commands.filter { $0.name == "speaker" }.count, 0)
    }

    func testAddPersonCreatesParticipantsNoteWhenMissing() async throws {
        let bridge = FakeBridge()
        let model = ScarecrowAddPersonTestSupport.model(bridge)
        bridge.beforeCommandReturns = { command in
            if command == "speaker" {
                ScarecrowAddPersonTestSupport.updateRoster(model, adding: "Casey")
            }
        }

        let id = try await model.addParticipant(name: "Casey", source: nil, rosterTimeout: .seconds(1))

        let create = try XCTUnwrap(bridge.commands.first { $0.name == "speaker" })
        XCTAssertEqual(create.payload["text"], "mic:\"Casey\"")
        XCTAssertEqual(id, "ls:new")
    }

    func testAddPersonThrowsOnRosterTimeoutAndRecorderWarning() async throws {
        let timeoutBridge = FakeBridge()
        let timeoutModel = ScarecrowAddPersonTestSupport.model(timeoutBridge)
        do {
            _ = try await timeoutModel.addParticipant(name: "Casey", source: nil, rosterTimeout: .milliseconds(30))
            XCTFail("Expected missing roster acknowledgement to time out")
        } catch let error as ScarecrowBridgeClientError {
            guard case .commandFailed(_, code: "roster_unavailable") = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }

        let warningBridge = FakeBridge()
        let warningModel = ScarecrowAddPersonTestSupport.model(warningBridge, note: "mic:\"Avery\"")
        warningBridge.beforeCommandReturns = { command in
            if command == "annotation_update" {
                warningBridge.emit(.init(
                    name: "command_response", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    success: true, responseCommand: command, responseWarnings: ["roster_unavailable"]))
            }
        }
        do {
            _ = try await warningModel.addParticipant(name: "Casey", source: "mic", rosterTimeout: .seconds(1))
            XCTFail("Expected roster_unavailable warning to fail the add")
        } catch let error as ScarecrowBridgeClientError {
            guard case .commandFailed(_, code: "roster_unavailable") = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }

        let failedBridge = FakeBridge()
        failedBridge.commandErrors["annotation_update"] = ScarecrowBridgeClientError.commandFailed("refused")
        let failedModel = ScarecrowAddPersonTestSupport.model(failedBridge, note: "mic:\"Avery\"")
        do {
            _ = try await failedModel.addParticipant(name: "Casey", source: "mic", rosterTimeout: .seconds(1))
            XCTFail("Expected a failed Participants save")
        } catch let error as ScarecrowBridgeClientError {
            guard case .commandFailed(_, code: "save_failed") = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }
    }

    func testPopoverAddsThenAssignsOnceAndDuplicateOnlyAssigns() async {
        let member = ScarecrowRosterMember(id: "ls:new", name: "Casey", home: "mic", colorIndex: 3).asSpeaker
        var operations: [ScarecrowLiveSpeakerOp] = []
        var addCalls = 0
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(
                id: "line_0", elapsed: 1, source: "mic", text: "Hello",
                speakerID: ScarecrowAddPersonTestSupport.placeholder.id,
                speakerName: "Speaker 3", colorIndex: 7),
            otherSpeakers: ScarecrowAddPersonTestSupport.members.map(\.asSpeaker),
            onOp: { operations.append($0) },
            onAddPerson: { name, source in
                addCalls += 1
                XCTAssertEqual(name, "Casey")
                XCTAssertEqual(source, "mic")
                return member
            })
        viewModel.addPersonText = " Casey "

        await viewModel.addPerson()

        XCTAssertEqual(addCalls, 1)
        XCTAssertEqual(operations, [.assign(entryID: "line_0", speakerID: "ls:new", scope: .turn)])
        XCTAssertTrue(viewModel.otherSpeakers.contains(where: { $0.id == "ls:new" }))
        XCTAssertEqual(viewModel.addPersonText, "")

        let duplicate = ScarecrowSpeakerPopoverViewModel(
            turn: viewModel.turn,
            otherSpeakers: ScarecrowAddPersonTestSupport.members.map(\.asSpeaker) + [member],
            onOp: { operations.append($0) },
            onAddPerson: { _, _ in
                XCTFail("An existing name must not save Participants")
                return member
            })
        duplicate.addPersonText = "cAsEy"
        await duplicate.addPerson()
        XCTAssertEqual(operations.count, 2)
        XCTAssertEqual(operations.last, .assign(entryID: "line_0", speakerID: "ls:new", scope: .turn))

        let duplicateBridge = FakeBridge()
        let duplicateModel = ScarecrowAddPersonTestSupport.model(duplicateBridge)
        let existingID = try? await duplicateModel.addParticipant(
            name: "aVeRy", source: "sys", rosterTimeout: .seconds(1))
        XCTAssertEqual(existingID, "ls:1")
        XCTAssertTrue(duplicateBridge.commands.isEmpty, "A casefold match must not rewrite the Participants note")
    }

    func testSessionReplacementDuringHeldParticipantsSaveNeverAssignsOldEntry() async {
        let bridge = FakeBridge()
        bridge.delaysCommands = true
        let model = ScarecrowAddPersonTestSupport.model(bridge, note: "mic:\"Avery\"")
        let expectedSession = model.annotationSessionID
        var operations: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(
                id: "old-line", elapsed: 1, source: "mic", text: "Hello",
                speakerID: ScarecrowAddPersonTestSupport.placeholder.id,
                speakerName: "Speaker 3", colorIndex: 7),
            otherSpeakers: ScarecrowAddPersonTestSupport.members.map(\.asSpeaker),
            onOp: { operations.append($0) },
            onAddPerson: { name, source in
                guard model.annotationSessionID == expectedSession else {
                    throw ScarecrowBridgeClientError.commandFailed("Session changed", code: "invalid_state")
                }
                let id = try await model.addParticipant(name: name, source: source, rosterTimeout: .seconds(2))
                guard let member = model.liveSpeakers?.roster.first(where: { $0.id == id }) else {
                    throw ScarecrowBridgeClientError.commandFailed("Member missing", code: "invalid_state")
                }
                return member.asSpeaker
            })
        viewModel.addPersonText = "Casey"
        let task = Task { await viewModel.addPerson() }
        let held = await ScarecrowAddPersonTestSupport.waitUntil {
            bridge.commands.contains { $0.name == "annotation_update" }
        }
        XCTAssertTrue(held, "The fake recorder should hold the Participants update")

        model.applyRuntimeState(.stopped)
        model.annotationSessionID = "replacement-session"
        model.runtimeState = .recording
        await task.value
        XCTAssertTrue(operations.isEmpty)
        XCTAssertEqual(viewModel.addPersonText, "Casey", "A failed add retains the draft")

        bridge.resumeCommand()
        try? await Task.sleep(for: .milliseconds(40))
        XCTAssertTrue(operations.isEmpty)
    }

    func testSessionReplacementDoesNotRefreshOldAddOrAssignHandlers() async {
        let bridge = FakeBridge()
        let model = ScarecrowAddPersonTestSupport.model(bridge, note: "mic:\"Avery\"")
        let oldSession = model.annotationSessionID
        let oldEpoch = model.annotationEpoch
        let member = ScarecrowRosterMember(id: "ls:new", name: "Casey", home: "mic", colorIndex: 3).asSpeaker
        var refreshedAddCalls = 0
        var refreshedOpCalls = 0
        let oldEntry = ScarecrowSpeakerTurn(
            id: "old-line", elapsed: 1, source: "mic", text: "Old line",
            speakerID: ScarecrowAddPersonTestSupport.placeholder.id, speakerName: "Speaker 3")
        let oldAddView = ScarecrowSpeakerPopoverViewModel(
            turn: oldEntry, otherSpeakers: ScarecrowAddPersonTestSupport.members.map(\.asSpeaker),
            onOp: { _ in },
            onAddPerson: { name, source in
                guard model.annotationSessionID == oldSession, model.annotationEpoch == oldEpoch else {
                    throw ScarecrowBridgeClientError.commandFailed("Session changed", code: "invalid_state")
                }
                _ = try await model.addParticipant(name: name, source: source)
                return member
            })
        let oldOpView = ScarecrowSpeakerPopoverViewModel(
            turn: oldEntry, otherSpeakers: ScarecrowAddPersonTestSupport.members.map(\.asSpeaker),
            onOp: { operation in
                guard model.annotationSessionID == oldSession, model.annotationEpoch == oldEpoch else {
                    throw ScarecrowBridgeClientError.commandFailed("Session changed", code: "invalid_state")
                }
                _ = try await model.sendSpeakerOp(operation)
            },
            onAddPerson: { _, _ in member })

        model.applyRuntimeState(.stopped)
        model.annotationSessionID = "replacement-session"
        model.runtimeState = .recording
        let replacementEntry = ScarecrowSpeakerTurn(
            id: "new-line", elapsed: 1, source: "mic", text: "New line",
            speakerID: "ls:1", speakerName: "Avery")
        for viewModel in [oldAddView, oldOpView] {
            viewModel.update(
                turn: replacementEntry, otherSpeakers: [member], lastHumanOpID: nil, newSpeakerID: nil,
                onOp: { _ in refreshedOpCalls += 1 },
                onAddPerson: { _, _ in refreshedAddCalls += 1; return member }, onDismiss: nil)
            viewModel.addPersonText = "Casey"
            await viewModel.addPerson()
        }

        XCTAssertEqual(refreshedAddCalls, 0)
        XCTAssertEqual(refreshedOpCalls, 0)
        XCTAssertFalse(bridge.commands.contains { $0.name == "annotation_update" || $0.name == "speaker" })
        XCTAssertFalse(bridge.commands.contains { $0.name == "live_speaker_op" })
    }

    func testPopoverReportsRosterLimit() {
        let members = (0..<ScarecrowParticipantRows.maximumRows).map { index in
            ScarecrowLiveSpeaker(id: "ls:\(index)", name: "Person \(index)", isHuman: false,
                                 colorIndex: index, isRoster: true)
        }
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(id: "line_0", elapsed: 1, source: "mic", text: "Hi",
                                       speakerID: "other", speakerName: "Speaker 3"),
            otherSpeakers: members)
        XCTAssertTrue(viewModel.isRosterFull)
        XCTAssertEqual(viewModel.rosterMembers.count, ScarecrowParticipantRows.maximumRows)
    }
}

