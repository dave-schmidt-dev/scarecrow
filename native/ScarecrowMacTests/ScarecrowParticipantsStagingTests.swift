import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class DeferredRecordingPermission: ScarecrowMacMicrophonePermissionProviding {
    private(set) var recordingPermission: ScarecrowMacMicrophonePermissionState = .notRequested
    private(set) var didRequest = false
    private var continuation: CheckedContinuation<Bool, Never>?

    func requestRecordingPermission() async -> Bool {
        didRequest = true
        return await withCheckedContinuation { continuation = $0 }
    }

    func allow() {
        recordingPermission = .allowed
        let pending = continuation
        continuation = nil
        pending?.resume(returning: true)
    }
}

/// Participants typed before Record, the over-limit warning, recall, and the new summary warnings.
/// Synthetic participants only.
@MainActor
final class ScarecrowParticipantsStagingTests: XCTestCase {
    private let roster = "mic: A\nsys: B, C"

    private func idleModel(_ bridge: FakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        return model
    }

    private func report(_ state: ScarecrowBridgeRuntimeState, on bridge: FakeBridge) {
        bridge.emit(.init(name: "meter", state: state, text: nil, source: nil,
                          micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
    }

    private func speakerCommands(_ bridge: FakeBridge) -> [FakeBridge.SentCommand] {
        bridge.commands.filter { $0.name == "speaker" }
    }

    /// Polls with real time so a resend delayed by a sleep is also observed.
    private func waitUntil(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<200 {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(20))
        }
    }

    private func reply(_ command: String, warnings: [String] = [], ok: Bool = true, on bridge: FakeBridge) {
        bridge.emit(.init(name: ok ? "command_response" : "command_error", state: .recording, text: nil,
                          source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                          success: ok, responseCommand: command, responseWarnings: warnings))
    }

    // MARK: Staging before Record

    func testParticipantsAreEditableWhileIdleAndStagedNotSent() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        XCTAssertEqual(model.runtimeState, .idle)
        XCTAssertFalse(model.canAnnotate)
        XCTAssertTrue(model.canStageParticipants)
        XCTAssertTrue(model.canEditParticipants)

        model.stageParticipants("  \(roster)  \n")
        XCTAssertEqual(model.stagedParticipants, roster, "The draft is trimmed")
        XCTAssertTrue(bridge.commands.allSatisfy { $0.name != "speaker" }, "Nothing is sent before Record")

        model.stageParticipants("   ")
        XCTAssertNil(model.stagedParticipants, "An empty draft clears the staged list")
    }

    func testEditableStatesFollowTheRuntimeState() {
        let model = idleModel(FakeBridge())
        for state in [ScarecrowBridgeRuntimeState.idle, .stopped, .discarded, .recording, .paused] {
            model.runtimeState = state
            XCTAssertTrue(model.canEditParticipants, "\(state)")
        }
        model.runtimeState = .processing
        XCTAssertFalse(model.canEditParticipants)
        model.stageParticipants("ignored")
        XCTAssertNil(model.stagedParticipants, "Nothing is staged while a session is processing")
        model.runtimeState = .recording
        model.stageParticipants("ignored")
        XCTAssertNil(model.stagedParticipants, "A live session takes Participants directly, not staged")
    }

    func testStagedParticipantsAreSentOnceOnTheFirstRecordingState() async {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.stageParticipants(roster)

        report(.recording, on: bridge)
        await waitUntil { model.stagedParticipants == nil }

        XCTAssertEqual(speakerCommands(bridge).count, 1)
        XCTAssertEqual(speakerCommands(bridge)[0].payload["text"], roster)
        XCTAssertEqual(speakerCommands(bridge)[0].payload["source"], "mac")
        XCTAssertEqual(model.savedAnnotations.map(\.command), ["speaker"])

        report(.paused, on: bridge)
        report(.recording, on: bridge)
        report(.recording, on: bridge)
        try? await Task.sleep(for: .milliseconds(60))
        XCTAssertEqual(speakerCommands(bridge).count, 1, "Pause and resume never resend")
    }

    func testStagedParticipantsWaitForTheStartCommandToFinish() async {
        let bridge = FakeBridge()
        bridge.delaysCommands = true
        let model = idleModel(bridge)
        model.stageParticipants(roster)

        model.start()
        await waitUntil { bridge.commands.contains { $0.name == "start" } }
        report(.recording, on: bridge)
        try? await Task.sleep(for: .milliseconds(60))
        XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertTrue(speakerCommands(bridge).isEmpty, "The recorder is still answering Start; the list waits")

        bridge.delaysCommands = false
        bridge.resumeCommand()
        await waitUntil { !self.speakerCommands(bridge).isEmpty }
        XCTAssertEqual(speakerCommands(bridge).count, 1)
        XCTAssertEqual(speakerCommands(bridge)[0].payload["text"], roster)
    }

    func testMeetingTypeStageIsCapturedAtFreshStartAndRosterCanChangeDuringPermission() async throws {
        let suite = "ScarecrowMeetingTypeStart.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let saved = ScarecrowRecordingDefaults(defaults: defaults)
        try saved.saveMicSpeakers(["Ada Quill"])
        saved.saveMeetingType(.work)

        let bridge = FakeBridge()
        let permission = DeferredRecordingPermission()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission, recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        XCTAssertEqual(model.defaultMeetingType, .work)
        XCTAssertEqual(model.nextMeetingType, .work)
        XCTAssertTrue(model.canStageMeetingType)

        model.stageMeetingType(.classSession)
        XCTAssertEqual(model.nextMeetingType, .classSession)
        model.start()
        await waitUntil { permission.didRequest }
        XCTAssertFalse(model.canStageMeetingType, "The type choice is frozen for this start attempt")
        model.stageMeetingType(.general)
        model.clearStagedMeetingType()
        model.setDefaultMeetingType(.general)
        model.stageParticipants(#"sys:"Room Guest""#)
        try model.saveDefaultMicSpeakers(["Later Default"])
        XCTAssertEqual(model.nextMeetingType, .classSession)

        bridge.beforeCommandReturns = { name in
            if name == "start" { self.report(.recording, on: bridge) }
        }
        permission.allow()
        await waitUntil { bridge.commands.contains { $0.name == "start" } }
        await waitUntil { !self.speakerCommands(bridge).isEmpty }

        let start = try XCTUnwrap(bridge.commands.first { $0.name == "start" })
        XCTAssertEqual(start.payload["meeting_type"], "class")
        let encodedDefaults = try XCTUnwrap(start.payload["mic_speaker_defaults"])
        XCTAssertEqual(
            try JSONDecoder().decode([String].self, from: Data(encodedDefaults.utf8)),
            ["Ada Quill"], "The Mic preference is snapshotted before permission is requested")
        XCTAssertEqual(model.recordingMeetingType, .classSession)
        XCTAssertFalse(model.canStageMeetingType, "An active recording keeps its type fixed")
        XCTAssertEqual(model.defaultMeetingType, .general, "A setting change affects later starts only")
        XCTAssertEqual(model.defaultMicSpeakers, ["Later Default"], "The new saved default is for a later start")
        XCTAssertEqual(model.stagedParticipants, nil, "The in-flight stage flushes after Start completes")
        XCTAssertEqual(speakerCommands(bridge).first?.payload["text"], #"sys:"Room Guest""#)
    }

    func testManualMicStageDuringPermissionSuppressesSnapshottedDefault() async throws {
        let suite = "ScarecrowManualMicDuringPermission.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        try ScarecrowRecordingDefaults(defaults: defaults).saveMicSpeakers(["Saved Default"])

        let bridge = FakeBridge()
        let permission = DeferredRecordingPermission()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission, recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        model.start()
        await waitUntil { permission.didRequest }

        model.stageParticipants(#"mic:"Manual Choice" sys:"Room Guest""#)
        bridge.beforeCommandReturns = { name in
            if name == "start" { self.report(.recording, on: bridge) }
        }
        permission.allow()
        await waitUntil { bridge.commands.contains { $0.name == "start" } }
        await waitUntil { !self.speakerCommands(bridge).isEmpty }

        let start = try XCTUnwrap(bridge.commands.first { $0.name == "start" })
        XCTAssertNil(start.payload["mic_speaker_defaults"], "The current explicit Mic edit suppresses saved defaults")
        XCTAssertEqual(speakerCommands(bridge).first?.payload["text"], #"mic:"Manual Choice" sys:"Room Guest""#)
    }

    func testExplicitEmptyStageDuringPermissionSuppressesSavedMicDefaults() async throws {
        let suite = "ScarecrowEmptyMicStageDuringPermission.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        try ScarecrowRecordingDefaults(defaults: defaults).saveMicSpeakers(["Saved Default"])

        let bridge = FakeBridge()
        let permission = DeferredRecordingPermission()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission, recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        model.start()
        await waitUntil { permission.didRequest }
        model.stageParticipants("  ")
        permission.allow()
        await waitUntil { bridge.commands.contains { $0.name == "start" } }

        let start = try XCTUnwrap(bridge.commands.first { $0.name == "start" })
        XCTAssertNil(start.payload["mic_speaker_defaults"])
        XCTAssertTrue(speakerCommands(bridge).isEmpty, "An explicit empty stage does not become an annotation")
    }

    func testMeetingTypeStageResetsWithSessionDraftsAndRecoveryDoesNotReadDefaultsAsRecordingType() throws {
        let suite = "ScarecrowMeetingTypeRecovery.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true),
            recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        model.setDefaultMeetingType(.work)
        model.stageMeetingType(.classSession)

        report(.processing, on: bridge)
        XCTAssertEqual(model.defaultMeetingType, .work)
        XCTAssertNil(model.recordingMeetingType, "Recovered processing never inherits a future preference")
        XCTAssertFalse(model.canStageMeetingType)

        model.runtimeState = .recording
        model.stagedMeetingType = .classSession
        model.applyRuntimeState(.stopped)
        XCTAssertNil(model.stagedMeetingType, "A completed recording clears its per-recording choice")
        XCTAssertEqual(model.defaultMeetingType, .work, "The saved default survives session cleanup")
    }

    func testBusyRecorderGetsOneResendOfTheSameAnnotation() async {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        bridge.commandErrors["speaker"] = ScarecrowBridgeClientError.commandFailed(
            "command operation is active", code: "busy")
        var attempts = 0
        bridge.beforeCommandReturns = { name in
            guard name == "speaker" else { return }
            attempts += 1
            if attempts == 2 { bridge.commandErrors["speaker"] = nil }
        }
        model.stageParticipants(roster)

        report(.recording, on: bridge)
        await waitUntil { model.stagedParticipants == nil }

        let sent = speakerCommands(bridge)
        XCTAssertEqual(sent.count, 2)
        XCTAssertEqual(sent.map { $0.payload["annotation_id"] }.count, 2)
        XCTAssertEqual(sent[0].payload["annotation_id"], sent[1].payload["annotation_id"],
                       "The resend reuses the annotation id, so it cannot duplicate")
        XCTAssertNil(model.stagedParticipants)
    }

    func testFailedSendKeepsTheListStagedAndNeverRetriesOnItsOwn() async {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        bridge.commandErrors["speaker"] = ScarecrowBridgeClientError.commandFailed("recorder said no")
        model.stageParticipants(roster)

        report(.recording, on: bridge)
        await waitUntil { model.annotationNoticeIsError }

        XCTAssertEqual(model.stagedParticipants, roster, "A failed send keeps the text for the owner to save again")
        XCTAssertTrue(model.annotationNoticeIsError)
        report(.paused, on: bridge)
        report(.recording, on: bridge)
        try? await Task.sleep(for: .milliseconds(60))
        XCTAssertEqual(speakerCommands(bridge).count, 1)
    }

    func testAConfirmedLiveSaveSupersedesTheStagedList() async {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        bridge.commandErrors["speaker"] = ScarecrowBridgeClientError.commandFailed("recorder said no")
        model.stageParticipants(roster)
        report(.recording, on: bridge)
        await waitUntil { model.annotationNoticeIsError && !model.isAnnotationMutationInFlight }
        XCTAssertEqual(model.stagedParticipants, roster)

        // The owner saves the list from the rows editor: a create, since no note exists yet.
        bridge.commandErrors["speaker"] = nil
        let saved = #"sys:"Ada Quill""#
        XCTAssertTrue(model.createAnnotation(.speakers, text: saved))
        await waitUntil { model.stagedParticipants == nil && !model.isAnnotationMutationInFlight }
        XCTAssertNil(model.stagedParticipants, "The editor next opens on the saved note, not the stale list")
        try? await Task.sleep(for: .milliseconds(60))
        XCTAssertEqual(speakerCommands(bridge).count, 2, "The stale list is not sent over the saved one")

        // An update of the Participants note supersedes a staged list the same way.
        guard let note = model.savedAnnotations.last else { return XCTFail("The saved note is listed") }
        model.stagedParticipants = roster
        model.updateAnnotation(note, text: #"sys:"Ada Quill","Bo Reyes""#)
        await waitUntil { model.stagedParticipants == nil && !model.isAnnotationMutationInFlight }
        XCTAssertNil(model.stagedParticipants)
        let update = bridge.commands.last { $0.name == "annotation_update" }
        XCTAssertEqual(update?.payload["annotation_id"], note.id.uuidString)
        XCTAssertTrue(model.speakersMutationAwaitingReply, "The reply re-evaluates the Participants warnings")
    }

    func testStagedListSurvivesIdleButNotAnEndedSession() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .stopped
        model.stageParticipants(roster)
        model.applyRuntimeState(.idle)
        XCTAssertEqual(model.stagedParticipants, roster, "Staging between sessions is not a session boundary")

        model.stagedParticipants = roster
        model.runtimeState = .recording
        model.applyRuntimeState(.stopped)
        XCTAssertNil(model.stagedParticipants, "A leftover list never leaks into the next session")
    }

    // MARK: Recall

    func testRecallNeverReplacesStagedParticipants() async {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.stageParticipants(roster)

        bridge.emit(.init(name: "speaker_recall", state: nil, text: nil, source: nil, micLevel: nil,
                          systemLevel: nil, elapsed: nil, decision: nil,
                          recallHint: "mic:B", recallPriorSession: "earlier"))

        XCTAssertEqual(model.stagedParticipants, roster)
        XCTAssertEqual(model.speakerHints, "mic:B", "Recall only fills the offer, not the staged list")
        XCTAssertEqual(model.speakerRecallNotice, "Recalled from earlier")
        XCTAssertTrue(speakerCommands(bridge).isEmpty)
    }

    func testRecalledNamesAreOnlyOfferedIntoAnEmptyEditor() {
        typealias Model = ScarecrowLocalRecorderViewModel
        XCTAssertEqual(Model.recalledNamesOffer(notice: "Recalled from earlier", hints: "mic:B", draft: ""), .use)
        XCTAssertEqual(Model.recalledNamesOffer(notice: "Recalled from earlier", hints: "mic:B", draft: " \n"), .use)
        XCTAssertEqual(Model.recalledNamesOffer(notice: "Recalled from earlier", hints: "mic:B", draft: "mic: A"),
                       .keptForReading, "A typed draft is never replaced")
        XCTAssertEqual(Model.recalledNamesOffer(notice: "No prior speakers found", hints: "", draft: ""), .none)
        XCTAssertEqual(Model.recalledNamesOffer(notice: "Speaker recall timed out — try again", hints: "", draft: "x"), .none)
        XCTAssertEqual(Model.recalledNamesOffer(notice: "Recalled from earlier", hints: "", draft: ""), .none)
    }

    // MARK: Over-limit warning

    func testOverLimitCopyIsPlain() {
        XCTAssertEqual(ScarecrowLocalRecorderViewModel.participantsOverLimitCopy,
                       "More than 12 participants. Scarecrow will not limit speakers to this list.")
    }

    func testReplyFramesCarryOnlyKnownWarnings() throws {
        let frame = #"{"type":"response","command":"speaker","ok":true,"state":"recording","payload":{"annotation_id":"a1","warnings":["roster_made_up","participants_over_limit"]}}"#
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(frame.utf8)))
        XCTAssertEqual(event.responseCommand, "speaker")
        XCTAssertEqual(event.responseWarnings, ["participants_over_limit"], "Unknown codes are dropped")

        let clean = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"speaker","ok":true,"state":"recording","payload":{"annotation_id":"a1"}}"#.utf8)))
        XCTAssertEqual(clean.responseWarnings, [])
    }

    func testOverLimitWarningFollowsTheParticipantsNote() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .recording

        reply("speaker", warnings: ["participants_over_limit"], on: bridge)
        XCTAssertTrue(model.participantsOverLimit)
        reply("speaker", on: bridge)
        XCTAssertFalse(model.participantsOverLimit, "A fresh note without the warning clears it")

        reply("speaker", warnings: ["participants_over_limit"], on: bridge)
        reply("annotation_update", warnings: ["participants_over_limit"], on: bridge)
        XCTAssertTrue(model.participantsOverLimit)
        reply("annotation_update", on: bridge)
        XCTAssertTrue(model.participantsOverLimit, "Editing a different note leaves the warning alone")

        model.speakersMutationAwaitingReply = true
        reply("annotation_update", on: bridge)
        XCTAssertFalse(model.participantsOverLimit, "Editing the Participants note re-evaluates it")

        reply("speaker", warnings: ["participants_over_limit"], on: bridge)
        model.speakersMutationAwaitingReply = true
        reply("annotation_delete", on: bridge)
        XCTAssertFalse(model.participantsOverLimit, "Deleting the Participants note clears it")

        reply("speaker", warnings: ["participants_over_limit"], on: bridge)
        reply("speaker", warnings: [], ok: false, on: bridge)
        XCTAssertTrue(model.participantsOverLimit, "A refused reply changes nothing")
    }

    func testOverLimitWarningDoesNotOutliveTheSession() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .recording
        reply("speaker", warnings: ["participants_over_limit"], on: bridge)
        XCTAssertTrue(model.participantsOverLimit)

        model.applyRuntimeState(.stopped)
        model.applyRuntimeState(.idle)
        model.applyRuntimeState(.recording)
        XCTAssertFalse(model.participantsOverLimit)
    }

    // MARK: Roster-unavailable warning

    func testRosterUnavailableCopyIsPlain() {
        XCTAssertEqual(ScarecrowLocalRecorderViewModel.participantsRosterUnavailableCopy,
                       "Participants were saved, but speaker labels could not switch to this list. Try saving again.")
    }

    func testReplyFramesCarryBothParticipantsWarnings() throws {
        let frame = #"{"type":"response","command":"speaker","ok":true,"state":"recording","payload":{"annotation_id":"a1","warnings":["roster_unavailable","roster_made_up","participants_over_limit"]}}"#
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(frame.utf8)))
        XCTAssertEqual(event.responseWarnings, ["participants_over_limit", "roster_unavailable"])
    }

    func testRosterUnavailableWarningFollowsTheParticipantsNote() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .recording

        reply("speaker", warnings: ["roster_unavailable"], on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable)
        XCTAssertFalse(model.participantsOverLimit, "The two warnings are independent")
        reply("speaker", on: bridge)
        XCTAssertFalse(model.participantsRosterUnavailable, "Saving again without the warning clears it")

        reply("speaker", warnings: ["roster_unavailable"], on: bridge)
        reply("annotation_update", on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable, "Editing a different note leaves the warning alone")
        reply("annotation_update", warnings: ["roster_unavailable"], on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable)

        model.speakersMutationAwaitingReply = true
        reply("annotation_update", on: bridge)
        XCTAssertFalse(model.participantsRosterUnavailable, "Editing the Participants note re-evaluates it")

        model.speakersMutationAwaitingReply = true
        reply("annotation_update", warnings: ["roster_unavailable"], on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable, "An edit can raise it too")
        model.speakersMutationAwaitingReply = true
        reply("annotation_delete", on: bridge)
        XCTAssertFalse(model.participantsRosterUnavailable, "Deleting the Participants note clears it")

        reply("speaker", warnings: ["roster_unavailable"], on: bridge)
        reply("speaker", warnings: [], ok: false, on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable, "A refused reply changes nothing")
    }

    func testBothWarningsCanShowAtOnceAndClearTogether() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .recording

        reply("speaker", warnings: ["participants_over_limit", "roster_unavailable"], on: bridge)
        XCTAssertTrue(model.participantsOverLimit)
        XCTAssertTrue(model.participantsRosterUnavailable)
        reply("speaker", warnings: ["roster_unavailable"], on: bridge)
        XCTAssertFalse(model.participantsOverLimit, "Each warning is judged on the new note")
        XCTAssertTrue(model.participantsRosterUnavailable)
    }

    func testRosterUnavailableWarningDoesNotOutliveTheSession() {
        let bridge = FakeBridge()
        let model = idleModel(bridge)
        model.runtimeState = .recording
        reply("speaker", warnings: ["roster_unavailable"], on: bridge)
        XCTAssertTrue(model.participantsRosterUnavailable)

        model.applyRuntimeState(.stopped)
        model.applyRuntimeState(.idle)
        model.applyRuntimeState(.recording)
        XCTAssertFalse(model.participantsRosterUnavailable)
    }

    func testMicIdentityStartSnapshotDoesNotAdoptASettingSavedDuringPermissionPrompt() async throws {
        let suite = "ScarecrowMicIdentityStartSnapshot.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let permission = DeferredRecordingPermission()
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission, recordingDefaults: defaults)
        bridge.emitConnection(.connected)

        model.start()
        await waitUntil { permission.didRequest }
        try model.saveDefaultMicSpeakerIdentity("Later Dave")
        permission.allow()
        await waitUntil { bridge.commands.contains { $0.name == "start" } }

        XCTAssertNil(bridge.commands.first { $0.name == "start" }?.payload["mic_speaker_default_identity"],
                     "A preference saved after Start cannot change the frozen session field")
        XCTAssertEqual(model.defaultMicSpeakerIdentity, "Later Dave")
    }

    // MARK: Copy

    func testParticipantsCopyReplacesSpeakersEverywhereOwnerFacing() {
        let category = ScarecrowMacAnnotationCategory.speakers
        XCTAssertEqual(category.title, "Participants")
        XCTAssertEqual(category.prompt, "Name", "Each row's name field")
        XCTAssertEqual(category.savedLabel, "Participants set this session")
        XCTAssertEqual(category.purpose,
                       "Who is in this meeting and on which side, so the transcript is attributed to them by name.")
        XCTAssertEqual(category.command, "speaker", "The wire command is unchanged")
    }

    // MARK: Summary warnings

    func testNewSummaryWarningsDecodeAndRenderTheirCopy() throws {
        let summary = try ScarecrowLiveSummary.decode([
            "session_id": "s1", "revision": 4, "updated_at": 100,
            "warnings": ["summary_child_unstable", "summary_validation_rejected", "not_a_warning"],
        ])
        XCTAssertEqual(summary.warnings, ["summary_child_unstable", "summary_validation_rejected"])
        XCTAssertEqual(
            ScarecrowLiveSummaryPanel.statusMessage("summary_validation_rejected"),
            "Some live notes were skipped because the model's reply could not be used.")
        XCTAssertEqual(
            ScarecrowLiveSummaryPanel.statusMessage("summary_child_unstable"),
            "Live notes paused: the summary model kept failing. The transcript is unaffected.")
        XCTAssertNil(ScarecrowLiveSummaryPanel.statusMessage("not_a_warning"))

        let model = idleModel(FakeBridge())
        model.annotationSessionID = "s1"
        model.applyLiveSummary(summary)
        XCTAssertEqual(model.liveSummary?.warnings, summary.warnings)
    }
}
