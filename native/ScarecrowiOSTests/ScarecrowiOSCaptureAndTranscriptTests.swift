import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@_spi(Testing) import ScarecrowiOS

@MainActor
extension ScarecrowiOSTests {
    func testDefaultCaptureDirectoryUsesApplicationSupportInsteadOfTemporaryStorage() async throws {
        let factory = RecorderFactory()
        let sessionID = UUID().uuidString.lowercased()
        let directory = ScarecrowiOSViewModel.activeCaptureDirectory
        let audioURL = directory.appendingPathComponent("scarecrow-\(sessionID).wav")
        defer {
            try? FileManager.default.removeItem(at: audioURL)
            try? FileManager.default.removeItem(at: audioURL.appendingPathExtension("incomplete"))
        }
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: Uploader(.succeed),
            sessionIDProvider: { sessionID })

        await model.refreshPreflight()
        model.startRecording()

        let recordedURL = try XCTUnwrap(factory.lastRecorder?.url)
        let applicationSupportDirectory = try XCTUnwrap(FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first)
        XCTAssertEqual(recordedURL.deletingLastPathComponent(), directory)
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertTrue(
            directory.standardizedFileURL.path.hasPrefix(applicationSupportDirectory.standardizedFileURL.path)
        )
        XCTAssertFalse(
            directory.standardizedFileURL.path.hasPrefix(
                FileManager.default.temporaryDirectory.standardizedFileURL.path
            )
        )
    }

    func testUnavailableAccountAndOfflineDeliveryDoNotBlockLocalRecording() async {
        let uploader = Uploader(.failOnce)
        let (model, _, directory) = makeModel(accountState: .unavailable, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        XCTAssertTrue(model.isReadyToRecord)
        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertTrue(uploader.calls.isEmpty)
    }

    func testUnavailableAccountRestoresLocalPreparationAndRecordings() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(accountState: .unavailable, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }

        await model.refreshPreflight()

        XCTAssertEqual(uploader.prepareCount, 1)
        XCTAssertEqual(uploader.recordingPackagesCount, 1)
    }

    func testRetryUploadUsesNearbyDeliveryWithoutAnAvailableAccount() async {
        let account = Account(.available)
        let uploader = Uploader(.failOnce)
        let factory = RecorderFactory()
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ScarecrowiOSViewModel(
            account: account,
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "stable-session" },
            dateProvider: { Date(timeIntervalSince1970: 100) })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        account.state = .unavailable
        await model.refreshPreflight()
        await model.retryUpload()
        await waitForDeliveryToFinish(on: model)

        XCTAssertEqual(uploader.calls.count, 2)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertFalse(model.canRetry)
    }

    func testDeniedMicrophoneBlocksRecording() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(microphoneState: .denied, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        XCTAssertEqual(model.captureState, .failure(message: "Microphone access is required. Use Allow Microphone, then try again."))
    }

    func testExplicitStopClosesBeforeHashAndUpload() async {
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 1)
        XCTAssertFalse(factory.lastRecorder?.isRecording ?? true)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertEqual(uploader.calls.count, 1)
        XCTAssertEqual(uploader.calls.first?.sessionID, "stable-session")
        XCTAssertEqual(model.progress?.message, "Transferred directly to the paired Mac")
    }

    func testIncompleteSpeechStopCommitsAudioAndPermitsAnotherRecording() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = IncompleteRecorderFactory()
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let sessionIDs = [
            "00000000-0000-4000-8000-000000000901",
            "00000000-0000-4000-8000-000000000902",
        ]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()

        let libraryRecords = try await uploader.recordingLibraryRecords()
        let records = try XCTUnwrap(libraryRecords)
        let committed = try XCTUnwrap(records.first { $0.sessionID == sessionIDs[0] })
        XCTAssertTrue(committed.isIncomplete)
        XCTAssertEqual(model.captureState, .idle)
        XCTAssertEqual(
            model.deliveryState,
            .failure(
                sessionID: sessionIDs[0],
                message: "Recording audio was saved locally, but transcription is incomplete: Analyzer unavailable"))
        XCTAssertFalse(model.canRetry)

        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(factory.recorders.count, 2)
    }

    func testNewRecordingCanStartWhilePriorUploadIsStalled() async {
        let uploader = Uploader(.succeed)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-overlap-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        XCTAssertEqual(uploader.calls.map(\.sessionID), ["session-a"])
        XCTAssertEqual(model.captureState, .idle)

        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        await uploader.releaseUpload(sessionID: "session-a")
    }

    func testLateSuccessfulUploadIsFencedFromNewCaptureState() async {
        let uploader = Uploader(.succeed)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-success-fence-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        model.startRecording()
        let refreshCountBeforeRelease = uploader.recordingPackagesCount
        await uploader.releaseUpload(sessionID: "session-a")
        await waitForStaleUploadResolution(
            sessionID: "session-a",
            uploader: uploader,
            refreshCountBeforeRelease: refreshCountBeforeRelease)

        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.deliveryState, .idle)
    }

    func testLateFailedUploadIsFencedFromNewCaptureState() async {
        let uploader = Uploader(.failOnce)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-failure-fence-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        model.startRecording()
        let refreshCountBeforeRelease = uploader.recordingPackagesCount
        await uploader.releaseUpload(sessionID: "session-a")
        await waitForStaleUploadResolution(
            sessionID: "session-a",
            uploader: uploader,
            refreshCountBeforeRelease: refreshCountBeforeRelease)

        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.deliveryState, .idle)
    }

    func testRefreshForNewCaptureResetsCaptureStateToIdle() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))

        model.refreshForNewCapture()

        XCTAssertEqual(model.captureState, .idle)
    }

    func testRetryUsesStableSessionIDAndSurfacesProgress() async {
        let uploader = Uploader(.failOnce)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertTrue(model.canRetry)
        XCTAssertEqual(model.progress?.phase, .complete)
        await model.retryUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertEqual(uploader.calls.map(\.sessionID), ["stable-session", "stable-session"])
        XCTAssertEqual(uploader.progressPhases, Self.expectedProgressPhases + Self.expectedProgressPhases)
    }

    func testElapsedTickerAdvancesDuringRecording() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(1.5)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertGreaterThanOrEqual(model.elapsedSeconds, 1.0)
        await model.stopRecordingAndUpload()
    }

    func testRecordingRemainsActiveBeyondThirtySeconds() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        now = now.addingTimeInterval(31.5)
        try await Task.sleep(for: .milliseconds(250))

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 0)
        XCTAssertTrue(uploader.calls.isEmpty)
        await model.stopRecordingAndUpload()
    }

    func testExplicitStopAfterThirtySecondsCompletesUploadWithoutCancellation() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(31.5)
        try await Task.sleep(for: .milliseconds(250))

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 1)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(uploader.calls.count, 1)
    }

    func testPauseResumeAndLocalLiveSignalsUseRecorderProtocol() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-live-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = RecorderWithPauseFactory()
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "live-session" })

        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)
        recorder.onPeak?(0.75)
        recorder.onTranscripts?([
            .init(text: "local words", startSeconds: 0, endSeconds: 1, isFinal: false),
        ])
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertEqual(model.audioLevelMeter, 0.75)
        XCTAssertEqual(model.liveTranscripts.map(\.text), ["local words"])

        model.pauseRecording()
        XCTAssertTrue(model.isRecordingPaused)
        XCTAssertTrue(recorder.isPaused)
        model.resumeRecording()
        XCTAssertFalse(model.isRecordingPaused)
        XCTAssertFalse(recorder.isPaused)
        await model.stopRecordingAndUpload()
    }

    func testElapsedTimeExcludesPauseAndResumesFromAccumulatedDuration() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-pause-time-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = RecorderWithPauseFactory()
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "pause-time-session" },
            dateProvider: { now })

        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(10.5)
        model.pauseRecording()
        XCTAssertEqual(model.elapsedSeconds, 10.5, accuracy: 0.001)

        now = now.addingTimeInterval(20)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.elapsedSeconds, 10.5, accuracy: 0.001)

        model.resumeRecording()
        now = now.addingTimeInterval(4.25)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.elapsedSeconds, 14.75, accuracy: 0.001)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "pause-time-session"))
    }

    func testFinalSpokenCommandsApplyOnceAndAreHiddenFromDisplay() async throws {
        let (model, _, directory) = makeModel(uploader: Uploader(.succeed))
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        let commands = [
            ("Scarecrow speakers: Dave and Sean", 1.0),
            ("Scarecrow, context: this is a client call", 2.0),
            ("Scarecrow task: Send summary", 3.0),
            ("Scarecrow note: Follow up", 4.0),
            ("Scarecrow title: Field interview", 5.0),
        ]
        for (text, start) in commands {
            let volatile = ScarecrowSpeechTranscript(
                text: text, startSeconds: start, endSeconds: start + 0.5, isFinal: false)
            let final = ScarecrowSpeechTranscript(
                text: text, startSeconds: start, endSeconds: start + 0.5, isFinal: true)
            model.receiveTranscripts([volatile])
            model.receiveTranscripts([final])
            model.receiveTranscripts([final])
        }

        XCTAssertEqual(model.annotationSpeakerHints, "Dave and Sean")
        XCTAssertEqual(model.annotationContext, "this is a client call")
        XCTAssertEqual(model.annotationTasks, "Send summary")
        XCTAssertEqual(model.annotationNotes, "Follow up")
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.liveTranscriptDisplayText, "")
        XCTAssertEqual(model.lastSpokenCommandConfirmation, "Captured title")

        for fragment in ["Scarecrow,", "Scarecrow, con", "Scarecrow context:"] {
            model.receiveTranscripts([
                .init(text: fragment, startSeconds: 5.5, endSeconds: 5.75, isFinal: false),
            ])
            XCTAssertEqual(model.liveTranscriptDisplayText, "")
        }
        model.receiveTranscripts([
            .init(text: "Scarecrow stood in the field", startSeconds: 5.5, endSeconds: 5.75, isFinal: false),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "Scarecrow stood in the field")
        model.receiveTranscripts([
            .init(text: "Scarecrow task", startSeconds: 5.5, endSeconds: 5.75, isFinal: true),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "Scarecrow task")

        model.receiveTranscripts([
            .init(text: "ordinary spoken words", startSeconds: 6, endSeconds: 7, isFinal: true),
            .init(text: "Scarecrow note hidden control", startSeconds: 7, endSeconds: 8, isFinal: true),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "ordinary spoken words")
        XCTAssertEqual(model.annotationNotes, "hidden control")
    }

    func testFinalTranscriptCorrectionsMaterializeOnlyTheLatestHalfOpenRange() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        model.receiveTranscripts([.init(text: "first", startSeconds: 1, endSeconds: 4, isFinal: true)])
        model.receiveTranscripts([.init(text: "second", startSeconds: 1, endSeconds: 4, isFinal: true)])
        model.receiveTranscripts([.init(text: "shifted", startSeconds: 2, endSeconds: 5, isFinal: true)])
        model.receiveTranscripts([.init(text: "shrunk", startSeconds: 2, endSeconds: 3, isFinal: true)])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        let transcripts = events.filter { $0.kind == .transcriptSegment }
        XCTAssertEqual(transcripts.map(\.text), ["shrunk"])
        XCTAssertEqual(
            transcripts.first?.metadata?[ScarecrowEventMetadataKey.captureOffsetMilliseconds],
            transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds])
        XCTAssertEqual(transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds], "2000")
        XCTAssertEqual(transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds], "3000")
    }

    func testNilCloseRetainsAcceptedFinalsAndStopsAfterEveryFrozenEvent() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        model.receiveTranscripts([.init(text: "durable final", startSeconds: 0, endSeconds: 1, isFinal: true)])
        model.receiveTranscripts([.init(text: "Scarecrow title: Accepted title", startSeconds: 1, endSeconds: 2, isFinal: true)])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.filter { $0.kind == .transcriptSegment }.map(\.text), [
            "durable final", "Scarecrow title: Accepted title",
        ])
        XCTAssertEqual(events.last?.lifecycleEvent, "recording_stopped")
        XCTAssertEqual(events.filter { $0.kind == .context }.compactMap(\.text), ["Accepted title"])
    }

    func testSpokenCommandDoesNotCreateDuplicateTerminalEditorEvent() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        let command = ScarecrowSpeechTranscript(
            text: "Scarecrow note: one durable note", startSeconds: 1, endSeconds: 2, isFinal: true)
        model.receiveTranscripts([command])
        model.receiveTranscripts([command])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.filter { $0.kind == .note }.compactMap(\.text), ["one durable note"])
        XCTAssertEqual(events.last?.lifecycleEvent, "recording_stopped")
    }

    func testAnnotationsAreAttachedToAutomaticUpload() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.recordingName = "Field interview"
        model.annotationNotes = "Follow up tomorrow"
        model.annotationContext = "Client site"
        model.annotationTasks = "Send summary\n\nArchive audio"
        model.annotationSpeakerHints = "Alice\nBob"
        model.startRecording()
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.annotationNotes, "Follow up tomorrow")
        XCTAssertEqual(model.annotationContext, "Client site")
        XCTAssertEqual(model.annotationTasks, "Send summary\n\nArchive audio")
        XCTAssertEqual(model.annotationSpeakerHints, "Alice\nBob")

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)

        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.map(\.kind), [
            .lifecycle, .context, .note, .context, .task, .task, .speakerHint, .speakerHint, .lifecycle,
        ])
        XCTAssertEqual(events.compactMap(\.text), [
            "Field interview", "Follow up tomorrow", "Client site", "Send summary", "Archive audio",
        ])
        XCTAssertEqual(events.compactMap(\.speakerName), ["Alice", "Bob"])
        XCTAssertEqual(events.compactMap(\.lifecycleEvent), ["recording_started", "recording_stopped"])
        XCTAssertEqual(model.recordingName, "")
        XCTAssertEqual(model.annotationNotes, "")
        XCTAssertEqual(model.annotationContext, "")
        XCTAssertEqual(model.annotationTasks, "")
        XCTAssertEqual(model.annotationSpeakerHints, "")
    }

    func testAnnotationDraftsAreRetainedAfterUploadFailure() async {
        let uploadFailure = Uploader(.failOnce)
        let (uploadModel, _, uploadDirectory) = makeModel(uploader: uploadFailure)
        defer { try? FileManager.default.removeItem(at: uploadDirectory) }
        await uploadModel.refreshPreflight()
        populateDrafts(on: uploadModel)
        uploadModel.startRecording()
        await uploadModel.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: uploadModel)
        assertDraftsAreRetained(on: uploadModel)
    }

    func testAnnotationDraftsAreRetainedAfterPreparationFailure() async {
        let preparationFailure = Uploader(.succeed)
        let emptyRecorderFactory = RecorderFactory(writesAudio: false)
        let (preparationModel, _, preparationDirectory) = makeModel(
            uploader: preparationFailure,
            factory: emptyRecorderFactory)
        defer { try? FileManager.default.removeItem(at: preparationDirectory) }
        await preparationModel.refreshPreflight()
        populateDrafts(on: preparationModel)
        preparationModel.startRecording()
        await preparationModel.stopRecordingAndUpload()
        assertDraftsAreRetained(on: preparationModel)
    }

    func testRetryingPersistedUploadDoesNotClearUnrelatedAnnotationDrafts() async {
        let uploader = Uploader(.succeed)
        let failed = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000099",
            createdAt: Date(timeIntervalSince1970: 30),
            audioByteCount: 800,
            audioSHA256: String(repeating: "b", count: 64),
            state: .failed,
            lastError: "Offline")
        uploader.packages = [failed]
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        populateDrafts(on: model)

        await model.retryUpload(sessionID: failed.sessionID)

        XCTAssertEqual(uploader.persistedRetrySessionIDs, [failed.sessionID])
        assertDraftsAreRetained(on: model)
    }

    private func populateDrafts(on model: ScarecrowiOSViewModel) {
        model.recordingName = "Field interview"
        model.annotationNotes = "Follow up tomorrow"
        model.annotationContext = "Client site"
        model.annotationTasks = "Send summary\n\nArchive audio"
        model.annotationSpeakerHints = "Alice\nBob"
    }

    private func assertDraftsAreRetained(on model: ScarecrowiOSViewModel) {
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.annotationNotes, "Follow up tomorrow")
        XCTAssertEqual(model.annotationContext, "Client site")
        XCTAssertEqual(model.annotationTasks, "Send summary\n\nArchive audio")
        XCTAssertEqual(model.annotationSpeakerHints, "Alice\nBob")
    }

    private func waitForDeliveryToFinish(on model: ScarecrowiOSViewModel) async {
        for _ in 0..<100 {
            guard case .uploading = model.deliveryState else { return }
            await Task.yield()
        }
    }

    private func waitForStaleUploadResolution(
        sessionID: String,
        uploader: Uploader,
        refreshCountBeforeRelease: Int
    ) async {
        for _ in 0..<100 where
            !uploader.completedUploadSessionIDs.contains(sessionID) ||
                uploader.recordingPackagesCount == refreshCountBeforeRelease {
            await Task.yield()
        }
    }

    func testDecibelMeterMakesSpeechVisibleWithoutInflatingSilence() {
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0), 0)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.001), 0, accuracy: 0.001)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.05), 0.566, accuracy: 0.01)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.10), 0.667, accuracy: 0.01)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 1), 1, accuracy: 0.001)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: .nan), 0)
    }
}
