import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowSpeakerSuggestionTests: XCTestCase {

    func testVoiceSuggestionReplyDecodesUncertaintyAndBounds() throws {
        let reply = try ScarecrowVoiceSuggestionReply.decode([
            "session_id": "sess", "entry_id": "line_1", "source": "sys",
            "cluster_key": "cluster-a", "library_fingerprint": "fingerprint-a", "status": "ok",
            "suggestions": [
                ["name": "Ada", "score": 0.82, "tier": "high", "speaker_id": "ls:2"],
                ["name": "  Bo   Smith  ", "score": 0.61, "tier": "low"],
                ["name": "", "score": 0.5, "tier": "high"],
                ["name": "Cleo", "score": true, "tier": "high"],
                ["name": "Missing tier", "score": 0.5],
            ],
            "saved_names": [["name": "Dana"], ["name": ""], ["name": "Ada"]],
        ])
        XCTAssertEqual(reply.sessionID, "sess")
        XCTAssertEqual(reply.entryID, "line_1")
        XCTAssertEqual(reply.source, "sys")
        XCTAssertEqual(reply.clusterKey, "cluster-a")
        XCTAssertEqual(reply.libraryFingerprint, "fingerprint-a")
        XCTAssertEqual(reply.status, .ok)
        XCTAssertEqual(reply.suggestions.map(\.name), ["Ada", "Bo Smith"])
        XCTAssertEqual(reply.suggestions[0].speakerID, "ls:2")
        XCTAssertEqual(reply.suggestions[0].displayLabel, "Likely Ada")
        XCTAssertEqual(reply.suggestions[1].displayLabel, "Possibly Bo Smith")
        XCTAssertEqual(reply.suggestions[1].detailLabel, "0.61")
        XCTAssertEqual(reply.savedNames.map(\.name), ["Dana", "Ada"])

        XCTAssertThrowsError(try ScarecrowVoiceSuggestionReply.decode([
            "library_fingerprint": "f", "status": "ok",
        ]))
        XCTAssertThrowsError(try ScarecrowVoiceSuggestionReply.decode([
            "entry_id": "line_1", "status": "ok",
        ]))
        XCTAssertEqual(ScarecrowVoiceSuggestionStatus(wireValue: "model_mismatch"), .modelMismatch)
        XCTAssertEqual(ScarecrowVoiceSuggestionStatus(wireValue: "new_status"), .unknown)
        let binding = ScarecrowVoiceSuggestionBinding(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: nil, libraryFingerprint: "fingerprint-a")
        let guarded = ScarecrowLiveSpeakerOp.assignSavedName(
            binding: binding, speakerID: nil, name: "Ada", createNew: true).encoded()
        XCTAssertEqual(guarded["op"] as? String, "assign_saved_name")
        XCTAssertTrue(guarded["cluster_key"] is NSNull)
        XCTAssertEqual(guarded["library_fingerprint"] as? String, "fingerprint-a")
    }

    func testSuggestionChoicesSeparateRecognitionFromManualSavedNames() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let speakers = [
            ScarecrowLiveSpeaker(id: "ls:sys", name: "System speaker", isHuman: false,
                                 colorIndex: 0, isDefault: true),
            ScarecrowLiveSpeaker(id: "ls:2", name: "Matt", isHuman: true, colorIndex: 1),
        ]
        var sent: [ScarecrowLiveSpeakerOp] = []
        var requests: [ScarecrowVoiceSuggestionRequest] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn, otherSpeakers: speakers,
            onOp: { sent.append($0) },
            onSuggestions: { request in
                requests.append(request)
                return ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    clusterKey: "cluster-a", libraryFingerprint: "fingerprint-a",
                    suggestions: [
                        ScarecrowVoiceSuggestion(name: "Ada", score: 0.82, tier: "high"),
                        ScarecrowVoiceSuggestion(name: "Matt", score: 0.70, tier: "high"),
                    ],
                    savedNames: [
                        ScarecrowSavedVoiceName(name: "Ada"),
                        ScarecrowSavedVoiceName(name: "Cleo"),
                        ScarecrowSavedVoiceName(name: "Matt"),
                    ],
                    status: .ok)
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        XCTAssertEqual(requests.count, 1)
        XCTAssertFalse(requests[0].refresh)
        XCTAssertEqual(viewModel.visibleSuggestions.map(\.name), ["Ada", "Matt"])
        XCTAssertEqual(viewModel.manualSavedNames.map(\.name), ["Cleo"],
                       "No name repeats a suggestion or a direct picker row")
        XCTAssertEqual(viewModel.filteredSavedNames.map(\.name), ["Cleo"])
        viewModel.savedNameQuery = "cl"
        XCTAssertEqual(viewModel.filteredSavedNames.map(\.name), ["Cleo"])
        XCTAssertNil(viewModel.suggestionNotice)

        await viewModel.chooseSavedName("Matt")
        await viewModel.chooseSavedName("Ada")
        await viewModel.chooseSavedName("Cleo")
        let binding = ScarecrowVoiceSuggestionBinding(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-a", libraryFingerprint: "fingerprint-a")
        XCTAssertEqual(sent, [
            .assignSavedName(binding: binding, speakerID: "ls:2", name: nil, createNew: false),
            .assignSavedName(binding: binding, speakerID: nil, name: "Ada", createNew: true),
            .assignSavedName(binding: binding, speakerID: nil, name: "Cleo", createNew: true),
        ], "A saved name never merges, enrolls, or renames another speaker")
    }

    func testStaleSuggestionRepliesNeverReplaceTheCurrentTurn() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let replies = [
            ScarecrowVoiceSuggestionReply(
                sessionID: "other-session", entryID: "line_1", source: "sys",
                libraryFingerprint: "f1",
                suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                savedNames: [ScarecrowSavedVoiceName(name: "Cleo")], status: .ok),
            ScarecrowVoiceSuggestionReply(
                sessionID: "sess", entryID: "line_2", source: "sys",
                libraryFingerprint: "f2",
                suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                savedNames: [ScarecrowSavedVoiceName(name: "Cleo")], status: .ok),
            ScarecrowVoiceSuggestionReply(
                sessionID: "sess", entryID: "line_1", source: "mic",
                libraryFingerprint: "f3",
                suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                savedNames: [ScarecrowSavedVoiceName(name: "Cleo")], status: .ok),
            ScarecrowVoiceSuggestionReply(
                entryID: "line_1", source: "sys", libraryFingerprint: "f4",
                suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                savedNames: [ScarecrowSavedVoiceName(name: "Cleo")], status: .ok),
        ]
        for reply in replies {
            let viewModel = ScarecrowSpeakerPopoverViewModel(
                turn: turn, onOp: { _ in }, onSuggestions: { _ in reply }, sessionID: "sess")
            await viewModel.loadSuggestions()
            XCTAssertTrue(viewModel.visibleSuggestions.isEmpty)
            XCTAssertTrue(viewModel.manualSavedNames.isEmpty)
            XCTAssertEqual(viewModel.suggestionNotice, "Saved voice names changed; refresh.")
        }
    }

    func testOlderSuggestionReplyCannotReplaceANewerRefresh() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let oldReply = ScarecrowVoiceSuggestionReply(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-a", libraryFingerprint: "old-fingerprint",
            suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
            status: .ok)
        let newReply = ScarecrowVoiceSuggestionReply(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-a", libraryFingerprint: "new-fingerprint",
            suggestions: [ScarecrowVoiceSuggestion(name: "Bo", score: 0.9, tier: "high")],
            status: .ok)
        var enteredFirst: CheckedContinuation<Void, Never>?
        var releaseFirst: CheckedContinuation<Void, Never>?
        var calls = 0
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn, onOp: { _ in },
            onSuggestions: { _ in
                let call = calls
                calls += 1
                if call == 0 {
                    enteredFirst?.resume()
                    await withCheckedContinuation { releaseFirst = $0 }
                    return oldReply
                }
                return newReply
            },
            sessionID: "sess")

        let first = Task { await viewModel.loadSuggestions() }
        await withCheckedContinuation { enteredFirst = $0 }
        let second = Task { await viewModel.loadSuggestions() }
        await second.value
        releaseFirst?.resume()
        await first.value

        XCTAssertEqual(viewModel.suggestionStatus, .ok)
        XCTAssertEqual(viewModel.visibleSuggestions.map(\.name), ["Bo"],
                       "A superseded library fingerprint must not replace the newer answer")
    }

    func testSuggestionReusesExistingNormalizedSessionIdentity() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let existing = ScarecrowLiveSpeaker(id: "ls:2", name: "Ada", isHuman: true, colorIndex: 2)
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:sys", name: "System speaker", isHuman: false,
                                                 colorIndex: 0, isDefault: true), existing],
            onOp: { sent.append($0) },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    libraryFingerprint: "f1",
                    suggestions: [ScarecrowVoiceSuggestion(
                        name: " ada ", score: 0.88, tier: "high", speakerID: "ls:2")],
                    status: .ok)
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        XCTAssertEqual(viewModel.nameChoice(for: "Ada"), .assign(speakerID: "ls:2"))
        await viewModel.chooseSavedName("Ada")
        XCTAssertEqual(sent, [
            .assignSavedName(
                binding: ScarecrowVoiceSuggestionBinding(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    clusterKey: nil, libraryFingerprint: "f1"),
                speakerID: "ls:2", name: nil, createNew: false),
        ])
    }

    func testNormalizedNameReusePrefersHumanIdentityOverAutomaticDuplicate() {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let automatic = ScarecrowLiveSpeaker(
            id: "ls:3", name: "Ada", isHuman: false, colorIndex: 3)
        let human = ScarecrowLiveSpeaker(
            id: "ls:2", name: "ada", isHuman: true, colorIndex: 2)
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [
                ScarecrowLiveSpeaker(id: "ls:sys", name: "System speaker", isHuman: false,
                                     colorIndex: 0, isDefault: true),
                automatic,
                human,
            ])

        XCTAssertEqual(viewModel.nameChoice(for: "Ada"), .assign(speakerID: "ls:2"))
    }

    func testRosterOutsiderRequiresExplicitParticipantAdd() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let member = ScarecrowRosterMember(id: "ls:1", name: "A", home: "sys", colorIndex: 0).asSpeaker
        var added: [(String, String?)] = []
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:sys", name: "System speaker", isHuman: false,
                                                 colorIndex: 0, isDefault: true), member],
            onOp: { sent.append($0) },
            onAddPerson: { name, source in
                added.append((name, source))
                return ScarecrowLiveSpeaker(id: "ls:2", name: name, isHuman: false,
                                            colorIndex: 2, isRoster: true)
            },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    clusterKey: "cluster-a", libraryFingerprint: "f1",
                    suggestions: [ScarecrowVoiceSuggestion(name: "Bo", score: 0.8, tier: "high")],
                    savedNames: [ScarecrowSavedVoiceName(name: "Cara")],
                    status: .ok)
            },
            sessionID: "sess")

        XCTAssertTrue(viewModel.isRosterMode)
        await viewModel.loadSuggestions()
        XCTAssertEqual(viewModel.nameChoice(for: "A"), .assign(speakerID: "ls:1"))
        XCTAssertEqual(viewModel.nameChoice(for: "Bo"), .addParticipant(name: "Bo"))
        if let suggestion = viewModel.visibleSuggestions.first {
            XCTAssertEqual(
                viewModel.choiceLabel(
                    for: suggestion,
                    choice: viewModel.nameChoice(for: suggestion.name)),
                "Likely Bo · Add to participants")
        }
        await viewModel.chooseSavedName("Bo")
        XCTAssertEqual(added.map { $0.0 }, ["Bo"])
        XCTAssertEqual(added.map { $0.1 }, ["sys"])
        let binding = ScarecrowVoiceSuggestionBinding(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-a", libraryFingerprint: "f1")
        XCTAssertEqual(sent, [
            .validateSuggestionBinding(binding),
            .assignSavedName(binding: binding, speakerID: "ls:2", name: nil, createNew: false),
        ])

        let full = (1...ScarecrowParticipantRows.maximumRows).map { index in
            ScarecrowRosterMember(id: "ls:\(index)", name: "Person \(index)",
                                  home: "any", colorIndex: index).asSpeaker
        }
        let fullEditor = ScarecrowSpeakerPopoverViewModel(
            turn: turn, otherSpeakers: full, onOp: { _ in })
        XCTAssertEqual(fullEditor.nameChoice(for: "Bo"),
                       .unavailable(reason: "Participants are full."))
    }

    func testStaleSavedNameGuardStopsBeforeParticipantCallback() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let member = ScarecrowRosterMember(id: "ls:1", name: "A", home: "sys", colorIndex: 0).asSpeaker
        var operations: [ScarecrowLiveSpeakerOp] = []
        var addCalls = 0
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [member],
            onOp: { operation in
                operations.append(operation)
                throw NSError(domain: "stale", code: 1,
                              userInfo: [NSLocalizedDescriptionKey: "Saved voice names changed."])
            },
            onAddPerson: { name, _ in
                addCalls += 1
                return ScarecrowLiveSpeaker(id: "ls:2", name: name, isHuman: false,
                                            colorIndex: 2, isRoster: true)
            },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    libraryFingerprint: "f1", savedNames: [ScarecrowSavedVoiceName(name: "Ada")],
                    status: .noEvidence)
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        await viewModel.chooseSavedName("Ada")

        XCTAssertEqual(addCalls, 0, "The participant annotation must not run after a stale guard")
        XCTAssertEqual(operations, [
            .validateSuggestionBinding(ScarecrowVoiceSuggestionBinding(
                sessionID: "sess", entryID: "line_1", source: "sys",
                clusterKey: nil, libraryFingerprint: "f1")),
        ])
        XCTAssertTrue(viewModel.errorText?.contains("Saved voice names changed") == true)
    }

    func testPostAddStaleAssignmentShowsParticipantPartialResult() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let member = ScarecrowRosterMember(id: "ls:1", name: "A", home: "sys", colorIndex: 0).asSpeaker
        var operations: [ScarecrowLiveSpeakerOp] = []
        var dismissals = 0
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [member],
            onOp: { operation in
                operations.append(operation)
                if case .assignSavedName = operation {
                    throw NSError(domain: "stale", code: 1,
                                  userInfo: [NSLocalizedDescriptionKey: "The voice changed."])
                }
            },
            onAddPerson: { name, _ in
                ScarecrowLiveSpeaker(id: "ls:2", name: name, isHuman: false,
                                     colorIndex: 2, isRoster: true)
            },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    libraryFingerprint: "f1", savedNames: [ScarecrowSavedVoiceName(name: "Ada")],
                    status: .noEvidence)
            },
            onDismiss: { dismissals += 1 },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        await viewModel.chooseSavedName("Ada")

        XCTAssertEqual(operations.count, 2)
        XCTAssertTrue(viewModel.otherSpeakers.contains(where: { $0.name == "Ada" }))
        XCTAssertTrue(viewModel.errorText?.contains("Added Ada to participants") == true)
        XCTAssertTrue(viewModel.errorText?.contains("not assigned") == true)
        XCTAssertEqual(dismissals, 0)
    }

    func testAmbiguousSuggestionsStayManualOnly() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn, onOp: { _ in },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    clusterKey: "cluster-a", libraryFingerprint: "f1",
                    suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                    savedNames: [ScarecrowSavedVoiceName(name: "Cleo")], status: .ambiguous)
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()

        XCTAssertTrue(viewModel.visibleSuggestions.isEmpty)
        XCTAssertEqual(viewModel.manualSavedNames.map(\.name), ["Cleo"])
        XCTAssertNotNil(viewModel.suggestionNotice)
    }

    func testMismatchedLibraryShowsManualOnlyNotice() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn, onOp: { _ in },
            onSuggestions: { _ in
                ScarecrowVoiceSuggestionReply(
                    sessionID: "sess", entryID: "line_1", source: "sys",
                    libraryFingerprint: "f1",
                    suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
                    savedNames: [ScarecrowSavedVoiceName(name: "Cleo")],
                    status: .modelMismatch)
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        XCTAssertTrue(viewModel.visibleSuggestions.isEmpty)
        XCTAssertEqual(viewModel.manualSavedNames.map(\.name), ["Cleo"])
        XCTAssertEqual(viewModel.nameChoice(for: "Cleo"), .createSpeaker(name: "Cleo"))
        XCTAssertEqual(viewModel.suggestionNotice,
                       "Saved voice names use a different voice model. Choose a speaker below.")
    }

    func testUnexpectedClusterOrLibraryReplyIsRejectedUntilRefresh() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: "sys", text: "Hi",
            speakerID: "ls:sys", speakerName: "System speaker")
        var requests: [ScarecrowVoiceSuggestionRequest] = []
        let first = ScarecrowVoiceSuggestionReply(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-a", libraryFingerprint: "fingerprint-a",
            suggestions: [ScarecrowVoiceSuggestion(name: "Ada", score: 0.9, tier: "high")],
            status: .ok)
        let changed = ScarecrowVoiceSuggestionReply(
            sessionID: "sess", entryID: "line_1", source: "sys",
            clusterKey: "cluster-b", libraryFingerprint: "fingerprint-b",
            suggestions: [ScarecrowVoiceSuggestion(name: "Bo", score: 0.9, tier: "high")],
            status: .ok)
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            onSuggestions: { request in
                requests.append(request)
                return requests.count == 1 ? first : changed
            },
            sessionID: "sess")

        await viewModel.loadSuggestions()
        XCTAssertEqual(viewModel.visibleSuggestions.map(\.name), ["Ada"])
        await viewModel.loadSuggestions()
        XCTAssertTrue(viewModel.visibleSuggestions.isEmpty)
        XCTAssertEqual(viewModel.suggestionNotice, "Saved voice names changed; refresh.")
        XCTAssertEqual(requests[1].clusterKey, "cluster-a")
        XCTAssertEqual(requests[1].libraryFingerprint, "fingerprint-a")

        await viewModel.loadSuggestions(force: true)
        XCTAssertTrue(requests[2].refresh)
        XCTAssertEqual(requests[2].clusterKey, "cluster-a")
        XCTAssertEqual(viewModel.visibleSuggestions.map(\.name), ["Bo"])
    }

    func testSuggestionRequestEncodesSessionTurnAndLibraryBindings() {
        let request = ScarecrowVoiceSuggestionRequest(
            entryID: "line_1", source: "sys", refresh: true,
            clusterKey: "cluster-a", libraryFingerprint: "fingerprint-a")
        XCTAssertEqual(NSDictionary(dictionary: request.encoded()), NSDictionary(dictionary: [
            "op": "suggestions", "entry_id": "line_1", "source": "sys", "refresh": true,
            "cluster_key": "cluster-a", "library_fingerprint": "fingerprint-a",
        ]))
    }
}
