import Foundation
import FoundationModels
import SwiftUI
import UIKit
@_spi(Testing) @testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowPhoneDraftSummaryTests: XCTestCase {
    private enum SelectionAction {
        case values([Int])
        case contextWindowExceeded
        case cancellation
        case failure
    }

    private final class ScriptedSelector: ScarecrowPhoneDraftSummarySelecting {
        var actions: [SelectionAction]
        var resultDelay: Duration = .zero
        private(set) var receivedChunks: [[String]] = []
        var modelAvailability: ScarecrowDraftSummaryAvailability = .available

        init(actions: [SelectionAction] = [.values([1])]) {
            self.actions = actions
        }

        func availability() async -> ScarecrowDraftSummaryAvailability {
            modelAvailability
        }

        func selectOrdinals(in lines: [String]) async throws -> [Int] {
            receivedChunks.append(lines)
            if resultDelay > .zero { try await Task.sleep(for: resultDelay) }
            guard !actions.isEmpty else { return [1] }
            switch actions.removeFirst() {
            case .values(let values): return values
            case .contextWindowExceeded: throw ScarecrowDraftSelectorError.contextWindowExceeded
            case .cancellation: throw CancellationError()
            case .failure: throw ScarecrowPhoneDraftSummaryError.generationFailed
            }
        }
    }

    private var fixtureRoot = FileManager.default.temporaryDirectory
        .appendingPathComponent("ScarecrowPhoneDraftSummary-\(UUID().uuidString)", isDirectory: true)
    private var cleanupRegistered = false

    func testGenerationStoresOnlyEntryIDsAndReloadsVerifiedExactExcerpts() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector(actions: [.values([2, 1])])
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.load(detail: detail)

        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }

        XCTAssertEqual(controller.draft?.entryIDs, ["entry-1", "entry-2"])
        XCTAssertEqual(controller.draft?.excerpts(in: detail).map(\.text), ["Synthetic first passage.", "Synthetic second passage."])

        let storeURL = draftStoreURL(for: detail)
        let data = try Data(contentsOf: storeURL)
        let storedText = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertFalse(storedText.contains("Synthetic first passage."))
        XCTAssertFalse(storedText.contains("Synthetic second passage."))
        XCTAssertTrue(storedText.contains("entry-1"))

        let attributes = try FileManager.default.attributesOfItem(atPath: storeURL.path)
        XCTAssertEqual(((attributes[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o777, 0o600)
        let directoryValues = try storeURL.deletingLastPathComponent()
            .resourceValues(forKeys: [.isExcludedFromBackupKey])
        XCTAssertEqual(directoryValues.isExcludedFromBackup, true)

        let restored = ScarecrowPhoneDraftSummaryController(selector: ScriptedSelector())
        restored.load(detail: detail)
        XCTAssertEqual(restored.draft?.entryIDs, ["entry-1", "entry-2"])
    }

    func testSourceDriftHidesButKeepsThePriorDraftFile() async throws {
        let original = makeDetail()
        let selector = ScriptedSelector(actions: [.values([1])])
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.load(detail: original)
        controller.generate(detail: original, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }
        let storeURL = draftStoreURL(for: original)
        let bytesBeforeDrift = try Data(contentsOf: storeURL)

        let updated = makeDetail(eventsSHA256: String(repeating: "b", count: 64))
        let refreshed = ScarecrowPhoneDraftSummaryController(selector: ScriptedSelector())
        refreshed.load(detail: updated)

        XCTAssertNil(refreshed.draft)
        XCTAssertEqual(try Data(contentsOf: storeURL), bytesBeforeDrift)
    }

    func testRecoveredEligibilityLoadsTheDraftWithTheSameSourceHashes() async {
        let eligible = makeDetail()
        let controller = ScarecrowPhoneDraftSummaryController(selector: ScriptedSelector())
        controller.generate(detail: eligible, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }
        XCTAssertEqual(controller.draft?.entryIDs, ["entry-1"])

        controller.load(detail: makeDetail(isIncomplete: true))
        XCTAssertNil(controller.draft)
        controller.load(detail: eligible)
        XCTAssertEqual(controller.draft?.entryIDs, ["entry-1"])
    }

    func testModelCancellationClearsProgressAndAllowsRetry() async {
        let detail = makeDetail()
        let selector = ScriptedSelector(actions: [.cancellation, .values([1])])
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }
        XCTAssertNil(controller.progress)
        XCTAssertNil(controller.errorMessage)
        XCTAssertNil(controller.draft)

        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }
        XCTAssertEqual(controller.draft?.entryIDs, ["entry-1"])
    }

    func testContextWindowFailureSplitsChunksWithoutDroppingTranscriptLines() async throws {
        let detail = makeDetail(lines: [
            line("entry-1", "First synthetic passage."),
            line("entry-2", "Second synthetic passage."),
        ])
        let selector = ScriptedSelector(actions: [
            .contextWindowExceeded,
            .values([1]),
            .values([1]),
        ])

        let record = try await ScarecrowPhoneDraftSummaryEngine.generate(
            detail: detail,
            selector: selector,
            onProgress: { _ in })

        XCTAssertEqual(selector.receivedChunks.count, 3)
        XCTAssertEqual(selector.receivedChunks[0].count, 2)
        XCTAssertEqual(selector.receivedChunks[1], ["First synthetic passage."])
        XCTAssertEqual(selector.receivedChunks[2], ["Second synthetic passage."])
        XCTAssertEqual(record.entryIDs, ["entry-1", "entry-2"])
    }

    func testInvalidModelOrdinalsAreRejected() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector(actions: [.values([1, 1])])

        do {
            _ = try await ScarecrowPhoneDraftSummaryEngine.generate(
                detail: detail,
                selector: selector,
                onProgress: { _ in })
            XCTFail("Duplicate ordinals must not be saved")
        } catch let error as ScarecrowPhoneDraftSummaryError {
            XCTAssertEqual(error, .invalidSelection)
        }
    }

    func testUnavailableModelKeepsDraftActionableAndSkipsSelection() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector()
        selector.modelAvailability = .unavailable("The model is still preparing.")
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.load(detail: detail)

        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }

        XCTAssertEqual(controller.unavailableMessage, "The model is still preparing.")
        XCTAssertTrue(selector.receivedChunks.isEmpty)
        XCTAssertEqual(
            ScarecrowFoundationModelsDraftSelector.unavailableMessage(for: .modelNotReady),
            "The on-device model is still downloading or preparing.")
    }

    func testFailedRegenerationRetainsLastValidDraft() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector(actions: [.values([1]), .failure])
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.load(detail: detail)
        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }
        let original = try XCTUnwrap(controller.draft)

        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }

        XCTAssertEqual(controller.draft, original)
        XCTAssertNotNil(controller.errorMessage)
    }

    func testMalformedStoredFileIsNeverReplacedByRegeneration() async throws {
        let detail = makeDetail()
        let url = draftStoreURL(for: detail)
        try FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true)
        let malformed = Data("{invalid".utf8)
        try malformed.write(to: url)
        let controller = ScarecrowPhoneDraftSummaryController(
            selector: ScriptedSelector(actions: [.values([1])]))
        controller.load(detail: detail)
        controller.generate(detail: detail, isCaptureActive: false, shouldBlockGeneration: { false })
        await waitUntil { !controller.isGenerating }

        XCTAssertEqual(try Data(contentsOf: url), malformed)
        XCTAssertNil(controller.draft)
        XCTAssertNotNil(controller.errorMessage)
    }

    func testCancellationAndLiveCaptureCheckPreventLatePersistence() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector(actions: [.values([1])])
        selector.resultDelay = .milliseconds(100)
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        controller.load(detail: detail)
        var captureBecameActive = false
        controller.generate(
            detail: detail,
            isCaptureActive: false,
            shouldBlockGeneration: { captureBecameActive })
        await waitUntil { !selector.receivedChunks.isEmpty }
        captureBecameActive = true
        await waitUntil { !controller.isGenerating }

        XCTAssertNil(controller.draft)
        XCTAssertFalse(FileManager.default.fileExists(atPath: draftStoreURL(for: detail).path))

        captureBecameActive = false
        let previousChunkCount = selector.receivedChunks.count
        controller.generate(
            detail: detail,
            isCaptureActive: false,
            shouldBlockGeneration: { captureBecameActive })
        await waitUntil { selector.receivedChunks.count > previousChunkCount }
        controller.cancel()
        await Task.yield()
        XCTAssertFalse(controller.isGenerating)
        XCTAssertNil(controller.draft)
        XCTAssertFalse(FileManager.default.fileExists(atPath: draftStoreURL(for: detail).path))
    }

    func testMountedSectionRendersWhileCaptureBlocksGeneration() async throws {
        let detail = makeDetail()
        let selector = ScriptedSelector()
        let controller = ScarecrowPhoneDraftSummaryController(selector: selector)
        let section = ScarecrowPhoneDraftSummarySection(
            detail: detail,
            isCaptureActive: true,
            shouldBlockGeneration: { true },
            controller: controller)
        let host = UIHostingController(rootView: section.frame(width: 320, height: 568))
        host.loadViewIfNeeded()
        XCTAssertNotNil(ImageRenderer(content: host.rootView).uiImage)
        controller.generate(detail: detail, isCaptureActive: true, shouldBlockGeneration: { true })
        XCTAssertEqual(controller.errorMessage, ScarecrowPhoneDraftSummaryError.captureActive.localizedDescription)
        XCTAssertFalse(controller.isGenerating)
        XCTAssertTrue(selector.receivedChunks.isEmpty)
    }

    private func makeDetail(
        eventsSHA256: String = String(repeating: "a", count: 64),
        lines: [ScarecrowSavedTranscriptLine]? = nil,
        isIncomplete: Bool = false
    ) -> ScarecrowSavedRecordingDetail {
        if !cleanupRegistered {
            try? FileManager.default.createDirectory(at: fixtureRoot, withIntermediateDirectories: true)
            addTeardownBlock { [fixtureRoot] in try? FileManager.default.removeItem(at: fixtureRoot) }
            cleanupRegistered = true
        }
        let sessionID = "00000000-0000-4000-8000-0000000000d1"
        let audioURL = fixtureRoot
            .appendingPathComponent(sessionID, isDirectory: true)
            .appendingPathComponent("audio.wav")
        try? FileManager.default.createDirectory(
            at: audioURL.deletingLastPathComponent(),
            withIntermediateDirectories: true)
        return ScarecrowSavedRecordingDetail(
            sessionID: sessionID,
            audioURL: audioURL,
            audioSHA256: String(repeating: "c", count: 64),
            audioByteCount: 44,
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: "iphone_events.jsonl",
            wavFrameCount: 16_000,
            lines: lines ?? [
                line("entry-1", "Synthetic first passage."),
                line("entry-2", "Synthetic second passage."),
            ],
            isIncomplete: isIncomplete)
    }

    private func line(_ id: String, _ text: String) -> ScarecrowSavedTranscriptLine {
        ScarecrowSavedTranscriptLine(
            id: id,
            text: text,
            seekability: .seekable(.init(startFrame: 0, endFrame: 100)))
    }

    private func draftStoreURL(for detail: ScarecrowSavedRecordingDetail) -> URL {
        detail.audioURL.deletingLastPathComponent()
            .appendingPathComponent("PhoneDraftSummary", isDirectory: true)
            .appendingPathComponent("draft.json")
    }

    private func waitUntil(
        timeout: Duration = .seconds(2),
        condition: @MainActor () -> Bool
    ) async {
        let deadline = ContinuousClock.now + timeout
        while !condition(), ContinuousClock.now < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        XCTAssertTrue(condition(), "Timed out waiting for draft summary state")
    }

}
