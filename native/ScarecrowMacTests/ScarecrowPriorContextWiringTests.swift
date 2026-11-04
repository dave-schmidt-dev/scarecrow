import AppKit
import Foundation
@testable import ScarecrowMac
import SwiftUI
import XCTest

@MainActor
private final class PriorContextWiringFakeService: ScarecrowPriorContextService {
    var recordingKey = "rk:" + String(repeating: "a", count: 64)
    var isSupported: Bool
    var catalog = ScarecrowPriorContextSeriesCatalog(
        status: "absent", revision: 1, defaultSeriesID: nil, series: [])
    var failCatalog = false
    var failStage = false
    var effectiveLinks: [ScarecrowPriorContextLink] = []
    var listComplete = true
    var suggested: [ScarecrowPriorContextCandidate] = []
    var decideCalls = 0
    var failAfterDecide = false
    var failAfterRemove = false
    var failAfterInheritedUndo = false
    var holdNextList = false
    fileprivate var heldList: CheckedContinuation<ScarecrowPriorContextLinks, Error>?
    var inheritedAfterDecision: [ScarecrowPriorContextLink] = []
    var inheritedUndoReceipts: [(String, String, String)] = []

    init(isSupported: Bool = true) { self.isSupported = isSupported }

    func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions {
        .init(recordingKey: recordingKey, suggestions: Array(suggested.prefix(limit)), complete: true)
    }

    func decide(address: String?, expectedRecordingKey: String,
                candidate: ScarecrowPriorContextCandidate,
                state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextMutation {
        decideCalls += 1
        let link = ScarecrowPriorContextLink(
            targetKey: candidate.targetKey, state: state, title: candidate.title,
            date: candidate.date, address: candidate.address, decidedAt: "2026-10-20T14:03:11Z")
        effectiveLinks = [link] + inheritedAfterDecision
        if failAfterDecide {
            failAfterDecide = false
            throw ScarecrowBridgeClientError.responseTimeout
        }
        return .init(recordingKey: recordingKey, link: link)
    }

    func list(address: String?) async throws -> ScarecrowPriorContextLinks {
        if holdNextList {
            holdNextList = false
            return try await withCheckedThrowingContinuation { heldList = $0 }
        }
        return .init(recordingKey: recordingKey, links: effectiveLinks, complete: listComplete)
    }

    func completeHeldList(recordingKey: String, links: [ScarecrowPriorContextLink]) {
        let continuation = heldList
        heldList = nil
        continuation?.resume(returning: .init(recordingKey: recordingKey, links: links))
    }

    func remove(address: String?, expectedRecordingKey: String,
                targetKey: String) async throws -> ScarecrowPriorContextMutation {
        let original = effectiveLinks.first { $0.targetKey == targetKey }
        let link = ScarecrowPriorContextLink(
            targetKey: targetKey, state: .removed, title: original?.title ?? "Earlier review",
            date: original?.date ?? "2026-10-10", address: original?.address ?? "earlier",
            decidedAt: "2026-10-20T14:03:11.123456Z")
        effectiveLinks = [link]
        if failAfterRemove {
            failAfterRemove = false
            throw ScarecrowBridgeClientError.responseTimeout
        }
        return .init(recordingKey: recordingKey, link: link)
    }

    func undoInheritedRemove(address: String?, expectedRecordingKey: String,
                             targetKey: String, expectedDecidedAt: String) async throws {
        inheritedUndoReceipts.append((expectedRecordingKey, targetKey, expectedDecidedAt))
        effectiveLinks = [ScarecrowPriorContextLink(
            targetKey: targetKey, state: .confirmed, title: "Earlier review", date: "2026-10-10",
            address: "earlier", decidedAt: "2026-10-19T14:03:11Z", inherited: true,
            viaTitle: "Launch budget review")]
        if failAfterInheritedUndo {
            failAfterInheritedUndo = false
            throw ScarecrowBridgeClientError.responseTimeout
        }
    }

    func listSeries() async throws -> ScarecrowPriorContextSeriesCatalog {
        if failCatalog { throw ScarecrowBridgeClientError.responseTimeout }
        return catalog
    }

    func stageSeries(seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesStage {
        if failStage { throw ScarecrowBridgeClientError.responseTimeout }
        return .init(seriesID: seriesID, revision: expectedRevision, members: [],
                     complete: true, pending: 0, ineligible: 0)
    }
}

@MainActor
final class ScarecrowPriorContextWiringTests: XCTestCase {
    func testSettingsToggleMountsOnlyAfterPriorContextCapability() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        let host = NSHostingView(rootView: ScarecrowRecordingDefaultsSettingsCard(model: model))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 640, height: 820),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.contentView = nil; window.close() }
        window.contentView = host
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertFalse(hasToggle(in: host))
        model.connectionState = .connected
        model.capabilities = [ScarecrowBridgeFrameParser.priorContextCapability]
        model.priorContextCapabilitiesChanged(model.capabilities)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(hasToggle(in: host))

        model.connectionState = .disconnected
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(hasToggle(in: host))
    }

    func testNoSelectedSeriesDoesNotBlockStartOnUnavailableCatalog() async {
        let service = PriorContextWiringFakeService()
        service.failCatalog = true
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: true)

        XCTAssertFalse(model.requiresPreparation)
        await model.refresh()

        XCTAssertEqual(model.catalog.status, "unavailable")
        XCTAssertNil(model.selectedSeriesID)
        XCTAssertFalse(model.requiresPreparation)
    }

    func testSelectedSeriesStillWaitsForItsStage() async {
        let service = PriorContextWiringFakeService()
        let seriesID = String(repeating: "d", count: 32)
        service.catalog = .init(
            status: "ok", revision: 7, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: true, memberCount: 4)])
        service.failStage = true
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: true)

        await model.refresh()

        XCTAssertEqual(model.selectedSeriesID, seriesID)
        XCTAssertTrue(model.requiresPreparation)
        model.setStartsWithoutSeries(true)
        XCTAssertFalse(model.requiresPreparation)
        XCTAssertEqual(model.selectedSeriesID, seriesID)
    }

    func testUnavailableCatalogRetainsSelectedSeriesReadiness() async {
        let service = PriorContextWiringFakeService()
        let seriesID = String(repeating: "e", count: 32)
        service.catalog = .init(
            status: "ok", revision: 8, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: true, memberCount: 2)])
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: true)
        await model.refresh()
        XCTAssertEqual(model.selectedSeriesID, seriesID)

        service.failCatalog = true
        await model.refresh()

        XCTAssertEqual(model.catalog.status, "unavailable")
        XCTAssertEqual(model.selectedSeriesID, seriesID)
        XCTAssertNil(model.selectedSeries)
        XCTAssertTrue(model.requiresPreparation)
        XCTAssertEqual(model.contextSeriesCaption, "Series not ready")
        XCTAssertEqual(model.contextAccessibilityLabel, "Context, series not ready")

        model.setStartsWithoutSeries(true)
        XCTAssertNil(model.contextSeriesCaption)
        XCTAssertEqual(model.contextAccessibilityLabel, "Context")
        model.setStartsWithoutSeries(false)
        XCTAssertEqual(model.contextSeriesCaption, "Series not ready")
        model.captureStarted()
        XCTAssertNil(model.contextSeriesCaption)
        XCTAssertEqual(model.contextAccessibilityLabel, "Context")
    }

    func testNoMatchStaysQuietAndMeaningfulSuggestionsRemainVisible() async {
        let suiteName = "PriorContextWiring-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defaults.set(true, forKey: ScarecrowPriorContextPreference.key)
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let quietService = PriorContextWiringFakeService()
        let quietModel = ScarecrowPriorContextModel(
            service: quietService, isSupported: true, defaults: defaults)
        quietModel.captureStarted()
        await quietModel.transcriptGrew()
        XCTAssertNil(quietModel.suggestion)
        XCTAssertFalse(quietModel.showsLiveDiscovery)

        let visibleService = PriorContextWiringFakeService()
        visibleService.suggested = [ScarecrowPriorContextCandidate(
            targetKey: "rk:" + String(repeating: "b", count: 64), title: "Budget review",
            date: "2026-10-10", address: "earlier", score: 0.8, families: ["title"])]
        let visibleModel = ScarecrowPriorContextModel(
            service: visibleService, isSupported: true, defaults: defaults)
        visibleModel.captureStarted()
        await visibleModel.transcriptGrew()
        XCTAssertEqual(visibleModel.suggestion?.title, "Budget review")
        XCTAssertTrue(visibleModel.showsLiveDiscovery)
    }

    func testInheritedUndoUsesRemovalReceiptAndReloadsWithoutDirectConfirmation() async {
        let service = PriorContextWiringFakeService()
        let inherited = ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "b", count: 64), state: .confirmed,
            title: "Earlier review", date: "2026-10-10", address: "earlier",
            decidedAt: "2026-10-19T14:03:11Z", inherited: true, viaTitle: "Launch budget review")
        service.effectiveLinks = [inherited]
        service.listComplete = false
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true)

        await model.load()
        XCTAssertFalse(model.linksComplete)
        XCTAssertTrue(model.confirmed.first?.inherited == true)
        await model.remove(inherited)
        XCTAssertTrue(model.undoable?.inherited == true)
        await model.undoRemove()

        XCTAssertEqual(service.inheritedUndoReceipts.count, 1)
        XCTAssertEqual(service.inheritedUndoReceipts.first?.0, service.recordingKey)
        XCTAssertEqual(service.inheritedUndoReceipts.first?.1, inherited.targetKey)
        XCTAssertEqual(service.inheritedUndoReceipts.first?.2, "2026-10-20T14:03:11.123456Z")
        XCTAssertEqual(service.decideCalls, 0)
        XCTAssertTrue(model.confirmed.first?.inherited == true)
        XCTAssertFalse(model.linksComplete)
    }

    func testConfirmingOneLinkRemovesNewlyInheritedPendingSuggestions() async {
        let suiteName = "PriorContextPending-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defaults.set(true, forKey: ScarecrowPriorContextPreference.key)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let service = PriorContextWiringFakeService()
        let recent = ScarecrowPriorContextCandidate(
            targetKey: "rk:" + String(repeating: "b", count: 64), title: "Last week",
            date: "2026-10-20", address: "recent")
        let older = ScarecrowPriorContextCandidate(
            targetKey: "rk:" + String(repeating: "c", count: 64), title: "Older week",
            date: "2026-10-13", address: "older")
        service.suggested = [recent, older]
        service.inheritedAfterDecision = [.init(
            targetKey: older.targetKey, state: .confirmed, title: older.title,
            date: older.date, address: older.address, inherited: true, viaTitle: recent.title)]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true, defaults: defaults)
        await model.load()
        XCTAssertEqual(model.pending.count, 2)
        await model.connect(recent)
        XCTAssertTrue(model.pending.isEmpty)
        XCTAssertEqual(model.confirmed.count, 2)
        XCTAssertEqual(service.decideCalls, 1)
    }

    func testDirectUndoStillExplicitlyConfirmsTheLink() async {
        let service = PriorContextWiringFakeService()
        let direct = ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "c", count: 64), state: .confirmed,
            title: "Earlier review", date: "2026-10-10", address: "earlier",
            decidedAt: "2026-10-19T14:03:11Z")
        service.effectiveLinks = [direct]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true)

        await model.load()
        await model.remove(direct)
        await model.undoRemove()

        XCTAssertEqual(service.decideCalls, 1)
        XCTAssertTrue(service.inheritedUndoReceipts.isEmpty)
        XCTAssertEqual(model.confirmed.first?.targetKey, direct.targetKey)
        XCTAssertFalse(model.confirmed.first?.inherited ?? true)
    }

    func testAppliedMutationTimeoutReloadsCurrentListAndKeepsActionError() async {
        let service = PriorContextWiringFakeService()
        let link = ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "d", count: 64), state: .confirmed,
            title: "Earlier review", date: "2026-10-10", address: "earlier")
        service.effectiveLinks = [link]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true)
        await model.load()

        service.failAfterRemove = true
        await model.remove(link)

        XCTAssertEqual(model.links.first?.state, .removed)
        XCTAssertTrue(model.confirmed.isEmpty)
        XCTAssertEqual(model.errorMessage, "Couldn't remove the link.")
    }

    func testAppliedConnectTimeoutReloadsEffectiveLinksAndRemovesPendingRow() async {
        let suiteName = "PriorContextConnectTimeout-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defaults.set(true, forKey: ScarecrowPriorContextPreference.key)
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let service = PriorContextWiringFakeService()
        let candidate = ScarecrowPriorContextCandidate(
            targetKey: "rk:" + String(repeating: "f", count: 64), title: "Earlier review",
            date: "2026-10-10", address: "earlier")
        service.suggested = [candidate]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true, defaults: defaults)
        await model.load()

        service.failAfterDecide = true
        await model.connect(candidate)

        XCTAssertEqual(model.confirmed.map(\.targetKey), [candidate.targetKey])
        XCTAssertTrue(model.pending.isEmpty)
        XCTAssertEqual(model.errorMessage, "Couldn't save. Try again.")
    }

    func testAppliedInheritedUndoTimeoutReloadsRestoredConnection() async {
        let service = PriorContextWiringFakeService()
        let inherited = ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "9", count: 64), state: .confirmed,
            title: "Earlier review", date: "2026-10-10", address: "earlier",
            decidedAt: "2026-10-19T14:03:11Z", inherited: true, viaTitle: "Launch review")
        service.effectiveLinks = [inherited]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true)
        await model.load()
        await model.remove(inherited)

        service.failAfterInheritedUndo = true
        await model.undoRemove()

        XCTAssertTrue(model.confirmed.first?.inherited == true)
        XCTAssertEqual(model.errorMessage, "Couldn't restore the link.")
        XCTAssertEqual(service.decideCalls, 0)
    }

    func testLateMutationRefreshCannotReplaceCurrentRecording() async {
        let service = PriorContextWiringFakeService()
        let oldKey = service.recordingKey
        let link = ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "1", count: 64), state: .confirmed,
            title: "Earlier review", date: "2026-10-10", address: "earlier")
        service.effectiveLinks = [link]
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true)
        await model.load()

        service.failAfterRemove = true
        service.holdNextList = true
        let removal = Task { await model.remove(link) }
        for _ in 0..<100 where service.heldList == nil { await Task.yield() }
        XCTAssertNotNil(service.heldList)
        let staleList = service.effectiveLinks

        model.contextChanged(isSupported: false)
        service.recordingKey = "rk:" + String(repeating: "2", count: 64)
        service.effectiveLinks = []
        model.contextChanged(isSupported: true)
        await model.load()
        service.completeHeldList(recordingKey: oldKey, links: staleList)
        await removal.value

        XCTAssertNotEqual(model.recordingKey, oldKey)
        XCTAssertTrue(model.links.isEmpty)
        XCTAssertNil(model.errorMessage)
    }

    private func hasToggle(in host: NSHostingView<ScarecrowRecordingDefaultsSettingsCard>) -> Bool {
        ScarecrowHostingAccessibility.elements(in: host).contains { element in
            ScarecrowHostingAccessibility.value(element, "accessibilityIdentifier") as? String
                == "scarecrow.settings.priorContext.suggest"
        }
    }
}
