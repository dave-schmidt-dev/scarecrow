import Foundation
import XCTest
@testable import ScarecrowMac

/// Saved recording defaults are local, isolated preferences; Mic suggestions travel separately
/// from the manually staged Participants annotation.
final class ScarecrowRecordingDefaultsTests: XCTestCase {
    private func makeDefaults() throws -> (UserDefaults, String) {
        let suite = "ScarecrowRecordingDefaults.\(UUID().uuidString)"
        return (try XCTUnwrap(UserDefaults(suiteName: suite)), suite)
    }

    func testAutomaticTitlesDefaultOnAndUseOnlyInjectedSuite() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        XCTAssertTrue(store.automaticTitles)
        store.saveAutomaticTitles(false)
        XCTAssertFalse(ScarecrowRecordingDefaults(defaults: defaults).automaticTitles)
        store.saveAutomaticTitles(true)
        XCTAssertTrue(store.automaticTitles)
    }

    func testAutomaticReportSettingsPersistTemplateChoice() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)

        XCTAssertFalse(store.automaticReports)
        XCTAssertEqual(store.automaticReportTemplate, "meeting-report")
        store.saveAutomaticReportTemplate("one-on-one")
        store.saveAutomaticReports(true)

        let restored = ScarecrowRecordingDefaults(defaults: defaults)
        XCTAssertTrue(restored.automaticReports)
        XCTAssertEqual(restored.automaticReportTemplate, "one-on-one")
        restored.saveAutomaticReports(false)
        XCTAssertEqual(ScarecrowRecordingDefaults(defaults: defaults).automaticReportTemplate, "one-on-one")
    }

    func testMicSpeakerPreferenceIsCanonicalMicOnlyAndEmptyClearsIt() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)

        try store.saveMicSpeakers([" Ada Quill ", "ADA QUILL", "Bo Reyes", "  "])

        XCTAssertEqual(store.micSpeakers, ["Ada Quill", "Bo Reyes"])
        XCTAssertEqual(defaults.string(forKey: ScarecrowRecordingDefaults.micSpeakersKey),
                       #"mic:"Ada Quill","Bo Reyes""#)
        try store.saveMicSpeakers([" \n\t"])
        XCTAssertNil(defaults.object(forKey: ScarecrowRecordingDefaults.micSpeakersKey))
        XCTAssertEqual(store.micSpeakers, [])
    }

    func testMicDefaultIdentityIsSeparateCanonicalSettingAndCanBeCleared() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)

        XCTAssertNil(store.micSpeakerDefaultIdentity)
        try store.saveMicSpeakerDefaultIdentity("  Dave   Schmidt ")

        XCTAssertEqual(store.micSpeakerDefaultIdentity, "Dave Schmidt")
        XCTAssertEqual(defaults.string(forKey: ScarecrowRecordingDefaults.micSpeakerDefaultIdentityKey),
                       "Dave Schmidt")
        XCTAssertEqual(store.micSpeakers, [], "The identity does not rewrite the legacy soft preference")
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
                defaultIdentity: store.micSpeakerDefaultIdentity, staged: nil,
                wasExplicitlyStaged: false),
            "Dave Schmidt")

        XCTAssertThrowsError(try store.saveMicSpeakerDefaultIdentity("bad\u{0001}name"))
        XCTAssertEqual(store.micSpeakerDefaultIdentity, "Dave Schmidt")
        try store.saveMicSpeakerDefaultIdentity(nil)
        XCTAssertNil(defaults.object(forKey: ScarecrowRecordingDefaults.micSpeakerDefaultIdentityKey))
        XCTAssertNil(store.micSpeakerDefaultIdentity)
    }

    func testStoredMeetingTypeRoundTripsAndUnknownValuesUseGeneral() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)

        XCTAssertEqual(store.meetingType, .general)
        store.saveMeetingType(.classSession)
        XCTAssertEqual(defaults.string(forKey: ScarecrowRecordingDefaults.meetingTypeKey), "class")
        XCTAssertEqual(store.meetingType, .classSession)
        store.saveMeetingType(.work)
        XCTAssertEqual(store.meetingType, .work)
        defaults.set("future-value", forKey: ScarecrowRecordingDefaults.meetingTypeKey)
        XCTAssertEqual(store.meetingType, .general)
    }

    func testInvalidStorageDoesNotLeakAcrossUnconfiguredFixtures() throws {
        let store = ScarecrowRecordingDefaults(defaults: nil)
        XCTAssertEqual(store.micSpeakers, [])
        XCTAssertEqual(store.meetingType, .general)
        XCTAssertThrowsError(try store.saveMicSpeakers(["Ada"])) {
            XCTAssertEqual($0 as? ScarecrowRecordingDefaults.StoreError, .unavailable)
        }
    }

    func testInvalidPersistedMicNamesAreDroppedBeforeAStartPayload() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        let compatibilityExpansion = String(repeating: "\u{FDFA}", count: 5)
        let malformed = "mic:\"Valid\",\"bad\u{0001}\",\"\(compatibilityExpansion)\""
        defaults.set(malformed, forKey: ScarecrowRecordingDefaults.micSpeakersKey)

        let names = store.micSpeakers
        XCTAssertEqual(names, ["Valid"])
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: names, staged: nil, wasExplicitlyStaged: false),
            ["Valid"])
    }

    func testSavingInvalidMicNamesStoresOnlyWireSafeNames() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        let compatibilityExpansion = String(repeating: "\u{FDFA}", count: 5)

        try store.saveMicSpeakers(["Valid", "bad\u{0001}", compatibilityExpansion])

        XCTAssertEqual(store.micSpeakers, ["Valid"])
        XCTAssertEqual(
            defaults.string(forKey: ScarecrowRecordingDefaults.micSpeakersKey),
            #"mic:"Valid""#)
    }

    func testSavingMoreThanTwelveUniqueMicNamesFailsWithoutReplacingTheSavedValue() throws {
        let (defaults, suite) = try makeDefaults()
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        try store.saveMicSpeakers(["Ada"])
        let tooMany = (1...13).map { "Guest \($0)" }

        XCTAssertThrowsError(try store.saveMicSpeakers(tooMany)) {
            XCTAssertEqual($0 as? ScarecrowRecordingDefaults.StoreError, .tooManyMicSpeakers)
        }
        XCTAssertEqual(store.micSpeakers, ["Ada"])
    }

    func testSystemOnlyStageKeepsDefaultMicPreferenceIndependent() {
        let staged = #"sys:"Room Guest""#
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: ["Ada"], staged: staged, wasExplicitlyStaged: true),
            ["Ada"])
        XCTAssertEqual(staged, #"sys:"Room Guest""#, "The staged annotation remains unchanged")
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
                defaultIdentity: "Dave", staged: staged, wasExplicitlyStaged: true),
            "Dave")
    }

    func testManualMicRowsSuppressDefaultWhileSystemRowsStayInManualStage() {
        let staged = #"mic:"Bea" sys:"Room Guest""#
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: ["Ada"], staged: staged, wasExplicitlyStaged: true),
            [])
        XCTAssertEqual(staged, #"mic:"Bea" sys:"Room Guest""#)
    }

    func testExplicitEmptyOrAnyManualStageSuppressesSavedMicNamesForThisRecording() {
        XCTAssertEqual(ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
            defaultMicSpeakers: ["Ada"], staged: nil, wasExplicitlyStaged: true), [])
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: ["Ada"], staged: "Manual Speaker", wasExplicitlyStaged: true),
            [], "A bare/Any name suppresses the preference")
        XCTAssertEqual(
            ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: ["Ada"],
                staged: #"sys:"Room Guest" Manual Speaker"#,
                wasExplicitlyStaged: true),
            [], "A bare/Any name suppresses the preference even beside System rows")
        XCTAssertEqual(ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
            defaultMicSpeakers: ["Ada"], staged: nil, wasExplicitlyStaged: false), ["Ada"],
            "An untouched stage uses the saved preference")
        XCTAssertNil(ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
            defaultIdentity: "Dave", staged: nil, wasExplicitlyStaged: true),
            "An explicit empty stage suppresses the source identity")
        XCTAssertNil(ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
            defaultIdentity: "Dave", staged: "Manual Speaker", wasExplicitlyStaged: true),
            "An explicit Any row suppresses the source identity")
        XCTAssertNil(ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
            defaultIdentity: "Dave", staged: #"sys:"Room Guest" Manual Speaker"#,
            wasExplicitlyStaged: true),
            "A bare row beside System participants suppresses the source identity")
    }

    func testMicPreferenceLimitIsIndependentOfStagedSystemRows() {
        let defaults = (1...12).map { "Mic \($0)" }
        let systems = (1...2).map { "sys:\"Guest \($0)\"" }.joined(separator: " ")
        XCTAssertEqual(ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
            defaultMicSpeakers: defaults, staged: systems, wasExplicitlyStaged: true), defaults)
    }
}

@MainActor
final class ScarecrowRecordingDefaultsRetryTests: XCTestCase {
    private func waitUntil(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<200 {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(20))
        }
    }

    private func micDefaults(in command: FakeBridge.SentCommand) throws -> [String]? {
        guard let encoded = command.payload["mic_speaker_defaults"] else { return nil }
        return try JSONDecoder().decode([String].self, from: Data(encoded.utf8))
    }

    func testFailedStartRetryReappliesNewDefaultWithoutOverridingLaterManualMicEdit() async throws {
        let suite = "ScarecrowRecordingDefaultsRetry.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        try store.saveMicSpeakers(["Old Default"])

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true),
            recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        model.stageParticipants(#"sys:"Room Guest""#)
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.commandFailed("synthetic start failure")
        var startAttempts = 0
        bridge.beforeCommandReturns = { command in
            guard command == "start" else { return }
            startAttempts += 1
            if startAttempts > 1 {
                bridge.emit(.init(
                    name: "meter", state: .recording, text: nil, source: nil,
                    micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
            }
        }

        model.start()
        await waitUntil {
            bridge.commands.contains { $0.name == "start" }
                && !model.isStarting && model.errorMessage != nil
        }
        XCTAssertEqual(try micDefaults(in: XCTUnwrap(bridge.commands.first { $0.name == "start" })), ["Old Default"])
        XCTAssertEqual(model.stagedParticipants, #"sys:"Room Guest""#, "A failed start keeps the user's original stage")
        try model.saveDefaultMicSpeakers(["Updated Default"])
        bridge.commandErrors["start"] = nil

        model.start()
        await waitUntil { bridge.commands.filter { $0.name == "start" }.count == 2 }
        await waitUntil { bridge.commands.contains { $0.name == "speaker" } && model.stagedParticipants == nil }
        XCTAssertEqual(try micDefaults(in: XCTUnwrap(bridge.commands.filter { $0.name == "start" }.last)), ["Updated Default"])
        XCTAssertEqual(
            bridge.commands.first { $0.name == "speaker" }?.payload["text"],
            #"sys:"Room Guest""#,
            "Saved Mic names travel in Start and never become the Participants note")

        bridge.emit(.init(
            name: "meter", state: .stopped, text: nil, source: nil,
            micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
        model.stageParticipants(#"mic:"Manual Choice" sys:"Room Guest""#)
        model.start()
        await waitUntil { bridge.commands.filter { $0.name == "speaker" }.count == 2 }
        let finalStart = try XCTUnwrap(bridge.commands.filter { $0.name == "start" }.last)
        XCTAssertNil(finalStart.payload["mic_speaker_defaults"], "A manual Mic roster suppresses saved defaults")
        XCTAssertEqual(
            bridge.commands.filter { $0.name == "speaker" }.last?.payload["text"],
            #"mic:"Manual Choice" sys:"Room Guest""#,
            "An explicit mic row still overrides the saved default")
    }

    func testStartSendsAutomaticReportTemplateAsOptIn() async throws {
        let suite = "ScarecrowAutomaticReportStart.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        store.saveAutomaticReports(true)
        store.saveAutomaticReportTemplate("one-on-one")

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true),
            recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            if command == "start" {
                bridge.emit(.init(name: "meter", state: .recording, text: nil, source: nil,
                                  micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
            }
        }

        model.start()
        await waitUntil { bridge.commands.contains { $0.name == "start" } && !model.isStarting }

        let start = try XCTUnwrap(bridge.commands.last(where: { $0.name == "start" }))
        XCTAssertEqual(start.payload["automatic_report"], "true")
        XCTAssertEqual(start.payload["automatic_report_template"], "one-on-one")
    }

    func testStartCapturesMicIdentityOnceEvenIfSettingChangesDuringCapture() async throws {
        let suite = "ScarecrowMicIdentityFrozenSession.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        try store.saveMicSpeakerDefaultIdentity("Dave")

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true),
            recordingDefaults: defaults)
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            if command == "start" {
                bridge.emit(.init(name: "meter", state: .recording, text: nil, source: nil,
                                  micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
            }
        }

        model.start()
        await waitUntil { bridge.commands.contains { $0.name == "start" } && !model.isStarting }
        try model.saveDefaultMicSpeakerIdentity("Updated Dave")

        XCTAssertEqual(bridge.commands.first { $0.name == "start" }?.payload["mic_speaker_default_identity"], "Dave")
        XCTAssertEqual(model.defaultMicSpeakerIdentity, "Updated Dave")
    }

    func testChangingMeetingTypeWhileRecordingSendsBridgeCommandAndUpdatesModel() async throws {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true)
        )
        bridge.emitConnection(.connected)

        // 1. Before Start: choosing a type only stages it for the next recording
        XCTAssertTrue(model.canStageMeetingType)
        XCTAssertNil(model.recordingMeetingType)
        model.changeMeetingType(.work)
        XCTAssertEqual(model.stagedMeetingType, .work)
        XCTAssertEqual(model.nextMeetingType, .work)
        XCTAssertNil(model.recordingMeetingType)
        XCTAssertTrue(bridge.commands.isEmpty, "Staging before Start must not send bridge commands")

        // 2. Start recording
        bridge.beforeCommandReturns = { command in
            if command == "start" {
                bridge.emit(.init(
                    name: "meter", state: .recording, text: nil, source: nil,
                    micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
            }
        }
        model.start()
        await waitUntil { model.canAnnotate }
        XCTAssertEqual(model.recordingMeetingType, .work)

        // 3. While recording: choosing Class sends meeting_type command with payload class and updates recordingMeetingType
        model.changeMeetingType(.classSession)
        await waitUntil {
            bridge.commands.contains { $0.name == "meeting_type" } && model.recordingMeetingType == .classSession
        }
        let mtCommand = try XCTUnwrap(bridge.commands.first { $0.name == "meeting_type" })
        XCTAssertEqual(mtCommand.payload["meeting_type"], "class")
        XCTAssertEqual(model.recordingMeetingType, .classSession)
    }

    func testChangingMeetingTypeFailureKeepsOldValueAndSurfacesError() async throws {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true)
        )
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            if command == "start" {
                bridge.emit(.init(
                    name: "meter", state: .recording, text: nil, source: nil,
                    micLevel: 0.1, systemLevel: 0.1, elapsed: 1, decision: nil))
            }
        }
        model.start()
        await waitUntil { model.canAnnotate }
        model.recordingMeetingType = .general

        bridge.commandErrors["meeting_type"] = ScarecrowBridgeClientError.commandFailed("synthetic refusal")
        model.changeMeetingType(.classSession)
        await waitUntil { model.annotationNoticeIsError }

        XCTAssertEqual(model.recordingMeetingType, .general, "Failure must keep old meeting type")
        XCTAssertTrue(model.annotationNoticeIsError)
        XCTAssertNotNil(model.annotationNotice)
    }
}
