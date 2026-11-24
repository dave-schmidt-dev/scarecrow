import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import XCTest

/// Completed audio transitions remain visible on the active capture card.
@MainActor
final class ScarecrowCaptureTransitionPresentationTests: XCTestCase {
    private let directory = FileManager.default.temporaryDirectory
        .appendingPathComponent("scarecrow-transition-presentation-\(UUID().uuidString)", isDirectory: true)

    private func makeDirectory() throws {
        let directory = directory
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }
    }

    func testCompletedTransitionsKeepGapTimingAndActualRouteDetails() throws {
        let start = Date(timeIntervalSince1970: 100)
        let routeDetails = "Input changed: Built-in microphone -> Bluetooth microphone"
        let records = [
            ScarecrowCaptureTransitionRecord(
                id: "gap-one-began", kind: .interruption, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start, phase: .began),
            ScarecrowCaptureTransitionRecord(
                id: "route-began", kind: .routeChange, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(0.5),
                details: routeDetails, phase: .routeChanged),
            ScarecrowCaptureTransitionRecord(
                id: "route-ended", kind: .routeChange, sampleFrame: 32_000,
                elapsedGapSeconds: 0.26, timestamp: start.addingTimeInterval(0.75),
                details: routeDetails, phase: .ended),
            ScarecrowCaptureTransitionRecord(
                id: "gap-one-ended", kind: .interruption, sampleFrame: 32_000,
                elapsedGapSeconds: 1.5, timestamp: start.addingTimeInterval(1.5), phase: .ended),
            ScarecrowCaptureTransitionRecord(
                id: "gap-two-began", kind: .interruption, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(2), phase: .began),
            ScarecrowCaptureTransitionRecord(
                id: "gap-two-ended", kind: .interruption, sampleFrame: 32_000,
                elapsedGapSeconds: 0.5, timestamp: start.addingTimeInterval(2.5), phase: .ended),
            ScarecrowCaptureTransitionRecord(
                id: "live-gap-began", kind: .interruption, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(3), phase: .began)
        ]

        let summaries = ScarecrowCaptureTransitionSummary.completed(from: records)

        XCTAssertEqual(summaries.count, 3, "Only completed transitions enter history.")
        XCTAssertEqual(summaries.map(\.id), ["gap-one-ended", "route-ended", "gap-two-ended"])
        let route = try XCTUnwrap(summaries.first { $0.kind == .routeChange })
        XCTAssertEqual(route.routeDetails, routeDetails)
        XCTAssertTrue(route.detail.contains(routeDetails))
        XCTAssertTrue(route.detail.contains("WAV frame"))
        XCTAssertTrue(route.detail.contains(32_000.formatted()))
        XCTAssertTrue(route.detail.contains("elapsed 0.3 seconds"))

        let gaps = summaries.filter { $0.kind == .interruption }
        XCTAssertEqual(gaps.map(\.sampleFrame), [32_000, 32_000])
        XCTAssertEqual(gaps.map(\.elapsedGapSeconds), [1.5, 0.5])
        XCTAssertTrue(gaps.allSatisfy { $0.detail.contains("Started at") })
        XCTAssertTrue(gaps.allSatisfy { $0.detail.contains("WAV frame") })
    }

    func testInstantPausedRouteHistoryDoesNotCloseAnExistingRouteTransition() throws {
        let start = Date(timeIntervalSince1970: 200)
        let routeDetails = "Input changed: Built-in microphone -> Bluetooth microphone"
        let records = [
            ScarecrowCaptureTransitionRecord(
                id: "still-open-route", kind: .routeChange, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start, details: "Input route changed", phase: .routeChanged),
            ScarecrowCaptureTransitionRecord(
                id: "paused-route", kind: .routeChange, sampleFrame: 32_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(0.5),
                details: routeDetails, phase: .ended)
        ]

        let summaries = ScarecrowCaptureTransitionSummary.completed(from: records)

        XCTAssertEqual(summaries.map(\.id), ["paused-route"])
        XCTAssertEqual(summaries[0].startedAt, start.addingTimeInterval(0.5))
        XCTAssertEqual(summaries[0].elapsedGapSeconds, 0)
        XCTAssertEqual(summaries[0].routeDetails, routeDetails)
    }

    func testForegroundLoadsBackgroundedTransitionsOnceIntoCaptureHistory() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var now = Date(timeIntervalSince1970: 100)
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "background-transitions" },
            dateProvider: { now })
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)
        recorder.recordAudioProgress(frame: 16_000, at: now)
        model.handleSceneDidEnterBackground()
        let recordingURL = try XCTUnwrap(model.recordingURL)
        let journal = ScarecrowCaptureTransitionJournal(
            url: recordingURL.appendingPathExtension("continuity"))
        let start = now.addingTimeInterval(0.2)
        let routeDetails = "Input changed: Built-in microphone -> Bluetooth microphone"
        for record in [
            ScarecrowCaptureTransitionRecord(
                id: "background-gap-one-began", kind: .interruption, sampleFrame: 16_000,
                elapsedGapSeconds: 0, timestamp: start, phase: .began),
            ScarecrowCaptureTransitionRecord(
                id: "background-gap-one-ended", kind: .interruption, sampleFrame: 16_000,
                elapsedGapSeconds: 0.8, timestamp: start.addingTimeInterval(0.8), phase: .ended),
            ScarecrowCaptureTransitionRecord(
                id: "background-route-began", kind: .routeChange, sampleFrame: 16_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(1),
                details: routeDetails, phase: .routeChanged),
            ScarecrowCaptureTransitionRecord(
                id: "background-route-ended", kind: .routeChange, sampleFrame: 16_000,
                elapsedGapSeconds: 0.3, timestamp: start.addingTimeInterval(1.3),
                details: routeDetails, phase: .ended),
            ScarecrowCaptureTransitionRecord(
                id: "background-gap-two-began", kind: .interruption, sampleFrame: 16_000,
                elapsedGapSeconds: 0, timestamp: start.addingTimeInterval(1.5), phase: .began),
            ScarecrowCaptureTransitionRecord(
                id: "background-gap-two-ended", kind: .interruption, sampleFrame: 16_000,
                elapsedGapSeconds: 0.4, timestamp: start.addingTimeInterval(1.9), phase: .ended)
        ] {
            try journal.append(record)
        }
        now = Date(timeIntervalSince1970: 102)
        recorder.recordAudioProgress(frame: 32_000, at: now)

        model.handleSceneBecameActive()
        model.handleSceneBecameActive()

        XCTAssertEqual(model.captureTransitionRecords.count, 6)
        XCTAssertEqual(model.captureTransitionSummaries.count, 3)
        XCTAssertEqual(model.captureTransitionSummaries.filter { $0.kind == .interruption }.count, 2)
        XCTAssertEqual(
            model.captureTransitionSummaries.first { $0.kind == .routeChange }?.routeDetails,
            routeDetails)
        XCTAssertTrue(model.captureTransitionSummaries.allSatisfy { $0.sampleFrame == 16_000 })
        XCTAssertNil(model.captureNotice, "Successful transitions belong in history, not duplicate warnings.")
        XCTAssertEqual(model.captureState, .recording, "The event history leaves Stop available.")
        await model.stopRecordingAndUpload()
    }
}
