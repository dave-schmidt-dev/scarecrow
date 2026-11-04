import AppKit
import Combine
import Foundation
@testable import ScarecrowMac
import SwiftUI
import XCTest

/// Records every `prior_context` action; never touches a runtime.
@MainActor
final class FakePriorContextService: ScarecrowPriorContextService {
    enum Call: Equatable {
        case suggest(String?)
        case decide(String?, String, String, ScarecrowPriorContextLink.State)
        case list(String?)
        case remove(String?, String, String)
        case setSeriesEnabled(Bool, String, Int)
        case browse(String?, Int)
        case materialize(String)
    }

    var isSupported = true
    var calls: [Call] = []
    var recordingKey = "rk:" + String(repeating: "c", count: 64)
    var candidates: [ScarecrowPriorContextCandidate] = []
    var links: [ScarecrowPriorContextLink] = []
    var failDecide = false
    var holdNextSuggest = false
    var holdNextDecide = false
    var holdNextRemove = false
    fileprivate var heldSuggest: CheckedContinuation<ScarecrowPriorContextSuggestions, Error>?
    fileprivate var heldDecide: CheckedContinuation<ScarecrowPriorContextMutation, Error>?
    fileprivate var heldRemove: CheckedContinuation<ScarecrowPriorContextMutation, Error>?
    var seriesCatalog = ScarecrowPriorContextSeriesCatalog(
        status: "absent", revision: 0, defaultSeriesID: nil, series: [])
    var failListSeries = false
    var stagedSeries: ScarecrowPriorContextSeriesStage?
    var materializedStartToken: String?
    var materializedStartTokens: [String] = []
    var materializationResponses: [ScarecrowPriorContextMaterialization] = []
    var holdNextSeriesEnabled = false
    var holdNextBrowse = false
    var holdNextMaterialization = false
    fileprivate var heldSeriesEnabled: CheckedContinuation<ScarecrowPriorContextSeriesCatalog, Never>?
    fileprivate var heldBrowse: CheckedContinuation<ScarecrowPriorContextBrowse, Never>?
    fileprivate var heldMaterialization: CheckedContinuation<ScarecrowPriorContextMaterialization, Never>?

    func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions {
        calls.append(.suggest(address))
        let decided = Set(links.map(\.targetKey))
        let response = ScarecrowPriorContextSuggestions(
            recordingKey: recordingKey,
            suggestions: Array(candidates.filter { !decided.contains($0.targetKey) }.prefix(limit)),
            complete: true)
        if holdNextSuggest {
            holdNextSuggest = false
            return try await withCheckedThrowingContinuation { heldSuggest = $0 }
        }
        return response
    }

    func decide(address: String?, expectedRecordingKey: String,
                candidate: ScarecrowPriorContextCandidate,
                state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextMutation {
        calls.append(.decide(address, expectedRecordingKey, candidate.targetKey, state))
        if failDecide { throw ScarecrowBridgeClientError.commandFailed("synthetic") }
        let link = ScarecrowPriorContextLink(targetKey: candidate.targetKey, state: state,
                                             title: candidate.title, date: candidate.date,
                                             address: candidate.address)
        links.removeAll { $0.targetKey == link.targetKey }
        links.append(link)
        if holdNextDecide {
            holdNextDecide = false
            return try await withCheckedThrowingContinuation { heldDecide = $0 }
        }
        return .init(recordingKey: recordingKey, link: link)
    }

    func list(address: String?) async throws -> ScarecrowPriorContextLinks {
        calls.append(.list(address))
        return .init(recordingKey: recordingKey, links: links)
    }

    func remove(address: String?, expectedRecordingKey: String,
                targetKey: String) async throws -> ScarecrowPriorContextMutation {
        calls.append(.remove(address, expectedRecordingKey, targetKey))
        guard let index = links.firstIndex(where: { $0.targetKey == targetKey }) else {
            throw ScarecrowBridgeClientError.commandFailed("not linked")
        }
        let old = links[index]
        links[index] = ScarecrowPriorContextLink(targetKey: old.targetKey, state: .removed,
                                                 title: old.title, date: old.date, address: old.address)
        if holdNextRemove {
            holdNextRemove = false
            return try await withCheckedThrowingContinuation { heldRemove = $0 }
        }
        return .init(recordingKey: recordingKey, link: links[index])
    }

    func listSeries() async throws -> ScarecrowPriorContextSeriesCatalog {
        if failListSeries { throw ScarecrowBridgeClientError.commandFailed("synthetic series refresh failure") }
        return seriesCatalog
    }

    func setSeriesEnabled(_ enabled: Bool, seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog {
        calls.append(.setSeriesEnabled(enabled, seriesID, expectedRevision))
        if holdNextSeriesEnabled {
            holdNextSeriesEnabled = false
            return await withCheckedContinuation { heldSeriesEnabled = $0 }
        }
        return seriesCatalog
    }

    func stageSeries(seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesStage {
        guard let stagedSeries, stagedSeries.seriesID == seriesID,
              stagedSeries.revision == expectedRevision else {
            throw ScarecrowBridgeClientError.commandFailed("series revision changed", code: "stale")
        }
        return stagedSeries
    }

    func browse(address: String?, limit: Int) async throws -> ScarecrowPriorContextBrowse {
        calls.append(.browse(address, limit))
        if holdNextBrowse {
            holdNextBrowse = false
            return await withCheckedContinuation { heldBrowse = $0 }
        }
        return .init(recordingKey: recordingKey, candidates: [], complete: true,
                     reason: "no_eligible_candidates", eligibleCount: 0)
    }

    func materializeSeries(startToken: String) async throws -> ScarecrowPriorContextMaterialization {
        materializedStartToken = startToken
        materializedStartTokens.append(startToken)
        calls.append(.materialize(startToken))
        if holdNextMaterialization {
            holdNextMaterialization = false
            return await withCheckedContinuation { heldMaterialization = $0 }
        }
        if !materializationResponses.isEmpty {
            return materializationResponses.removeFirst()
        }
        return .init(recordingKey: recordingKey, complete: true, linked: 1,
                     pending: 0, unavailable: 0)
    }

    func completeHeldSeriesEnabled(_ catalog: ScarecrowPriorContextSeriesCatalog) {
        heldSeriesEnabled?.resume(returning: catalog)
        heldSeriesEnabled = nil
    }

    func completeHeldBrowse() {
        heldBrowse?.resume(returning: .init(recordingKey: recordingKey, candidates: [],
                                            complete: true, reason: "no_eligible_candidates",
                                            eligibleCount: 0))
        heldBrowse = nil
    }

    func completeHeldMaterialization(_ response: ScarecrowPriorContextMaterialization) {
        heldMaterialization?.resume(returning: response)
        heldMaterialization = nil
    }

    func completeHeldSuggest(recordingKey: String, suggestions: [ScarecrowPriorContextCandidate]) {
        heldSuggest?.resume(returning: .init(recordingKey: recordingKey, suggestions: suggestions, complete: true))
        heldSuggest = nil
    }

    func failHeldSuggest() {
        heldSuggest?.resume(throwing: ScarecrowBridgeClientError.commandFailed("synthetic suggest failure"))
        heldSuggest = nil
    }

    func completeHeldDecide(recordingKey: String, link: ScarecrowPriorContextLink) {
        heldDecide?.resume(returning: .init(recordingKey: recordingKey, link: link))
        heldDecide = nil
    }

    func completeHeldRemove(recordingKey: String, link: ScarecrowPriorContextLink) {
        heldRemove?.resume(returning: .init(recordingKey: recordingKey, link: link))
        heldRemove = nil
    }
}

@MainActor
final class ScarecrowPriorContextTests: XCTestCase {
    private func defaults(suggest: Bool? = nil) -> UserDefaults {
        let suite = "scarecrow.tests.priorContext.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        addTeardownBlock { ScarecrowTestSuite.remove(defaults, suite: suite) }
        if let suggest { defaults.set(suggest, forKey: ScarecrowPriorContextPreference.key) }
        return defaults
    }

    private func candidate(_ key: String, _ title: String = "Launch budget review") -> ScarecrowPriorContextCandidate {
        .init(targetKey: "rk:" + String(repeating: key, count: 64), title: title, date: "2026-10-10",
              address: "2026-10-10_09-00-00_\(key)", score: 0.6, families: ["participants", "title"])
    }

    private func capture(_ service: FakePriorContextService, supported: Bool = true,
                         defaults: UserDefaults? = nil) -> ScarecrowPriorContextModel {
        let model = ScarecrowPriorContextModel(service: service, isSupported: supported,
                                               defaults: defaults ?? self.defaults())
        model.captureStarted()
        return model
    }

    private func preparedSeriesModel(
        _ service: FakePriorContextService
    ) async -> (ScarecrowPriorContextSeriesModel, String) {
        let seriesID = String(repeating: "d", count: 32)
        service.seriesCatalog = .init(
            status: "ok", revision: 7, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: true,
                           memberCount: 1)])
        service.stagedSeries = .init(
            seriesID: seriesID, revision: 7, members: [], complete: true,
            pending: 0, ineligible: 0)
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: true)
        await model.refresh()
        return (model, seriesID)
    }

    func testWireShapesDecodeFrozenSchema() throws {
        let json = Data("""
        {"target_key":"rk:\(String(repeating: "a", count: 64))","state":"removed","title":"T",
         "date":"2026-10-10","address":"x","available":false,"decided_at":"2026-10-20T00:00:00Z"}
        """.utf8)
        let link = try JSONDecoder().decode(ScarecrowPriorContextLink.self, from: json)
        XCTAssertEqual(link.state, .removed)
        XCTAssertFalse(link.available)
        let suggestion = try JSONDecoder().decode(ScarecrowPriorContextCandidate.self, from: Data("""
        {"target_key":"rk:x","title":"T","date":"","address":"a","score":0.5,"families":["title"]}
        """.utf8))
        XCTAssertEqual(suggestion.families, ["title"])
    }

    func testRememberedSeriesSelectionFreezesRevisionAndStartToken() async {
        let service = FakePriorContextService()
        let seriesID = String(repeating: "d", count: 32)
        service.seriesCatalog = .init(
            status: "ok", revision: 7, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: true, memberCount: 2)])
        let member = ScarecrowPriorContextStagedMember(
            targetKey: "rk:" + String(repeating: "e", count: 64),
            address: "2026-10-10_09-00-00_review", date: "2026-10-10",
            title: "Earlier review", verified: true)
        service.stagedSeries = .init(
            seriesID: seriesID, revision: 7, members: [member], complete: true,
            pending: 0, ineligible: 0)
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: true)

        await model.refresh()
        XCTAssertFalse(model.requiresPreparation,
                       "state=\(model.capabilityState), loading=\(model.isLoading), saving=\(model.isSaving), catalog=\(model.catalog.status)/\(model.catalog.revision), selected=\(String(describing: model.selectedSeriesID)), stage=\(String(describing: model.stage))")
        let settings = model.prepareStartSettings()
        XCTAssertEqual(settings?["series_id"] as? String, seriesID)
        XCTAssertEqual(settings?["registry_revision"] as? Int, 7)
        let token = settings?["start_token"] as? String
        XCTAssertEqual(token?.count, 32)
        XCTAssertEqual((settings?["members"] as? [[String: Any]])?.count, 1)

        model.captureStarted()
        XCTAssertFalse(model.isPreStart)
        for _ in 0..<10 where service.materializedStartToken == nil { await Task.yield() }
        XCTAssertEqual(service.materializedStartToken, token)
    }

    func testFailedSeriesStartRefreshesAndRestagesBeforeRetry() async {
        let service = FakePriorContextService()
        let (model, seriesID) = await preparedSeriesModel(service)
        let oldSettings = model.prepareStartSettings()
        XCTAssertEqual(oldSettings?["registry_revision"] as? Int, 7)

        let newerMember = ScarecrowPriorContextStagedMember(
            targetKey: "rk:" + String(repeating: "f", count: 64),
            address: "2026-10-11_09-00-00_review", date: "2026-10-11",
            title: "Newer review", verified: true)
        service.seriesCatalog = .init(
            status: "ok", revision: 8, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: true,
                           memberCount: 2)])
        service.stagedSeries = .init(
            seriesID: seriesID, revision: 8, members: [newerMember], complete: true,
            pending: 0, ineligible: 0)

        model.startFailed()
        XCTAssertTrue(model.requiresPreparation)
        for _ in 0..<500 where model.requiresPreparation { await Task.yield() }

        XCTAssertFalse(model.requiresPreparation)
        let retrySettings = model.prepareStartSettings()
        XCTAssertEqual(retrySettings?["registry_revision"] as? Int, 8)
        XCTAssertEqual((retrySettings?["members"] as? [[String: Any]])?.first?["recording_key"] as? String,
                       newerMember.targetKey)
        XCTAssertNotEqual(retrySettings?["start_token"] as? String,
                          oldSettings?["start_token"] as? String)
    }

    func testSeriesChangesInvalidateParentObservation() {
        let service = FakePriorContextService()
        let model = ScarecrowPriorContextModel(
            service: service, isSupported: true, defaults: defaults())
        var notifications = 0
        let subscription = model.objectWillChange.sink { _ in notifications += 1 }
        defer { subscription.cancel() }

        model.seriesModel.setStartsWithoutSeries(true)
        XCTAssertGreaterThan(notifications, 0)
        XCTAssertTrue(model.seriesModel.startsWithoutSeries)
    }

    func testPriorContextBannerIsHiddenDuringProcessingAndAfterStopReview() {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.priorContextCapabilitiesConfirmed = true
        model.capabilities = [ScarecrowBridgePriorContextService.capability]

        for state in [ScarecrowBridgeRuntimeState.recording, .paused] {
            model.runtimeState = state
            XCTAssertTrue(model.shouldShowPriorContextBanner, "banner should show for \(state)")
        }
        for state in [ScarecrowBridgeRuntimeState.idle, .stopped, .discarded, .processing, .error] {
            model.runtimeState = state
            XCTAssertFalse(model.shouldShowPriorContextBanner, "banner should hide for \(state)")
        }

        model.runtimeState = .stopped
        model.pendingDecision = .init(id: "review", kind: "speaker_decision",
                                      prompt: "Review the speaker", options: ["a"])
        XCTAssertFalse(model.shouldShowPriorContextBanner)
        model.pendingDecision = nil
        model.reviewTimedOut = true
        XCTAssertFalse(model.shouldShowPriorContextBanner)
    }

    func testUnavailableSeriesCanBeSkippedForOneStartWithoutStaleInheritance() async {
        let service = FakePriorContextService()
        let (model, _) = await preparedSeriesModel(service)
        XCTAssertNotNil(model.prepareStartSettings())

        service.failListSeries = true
        await model.refresh()
        XCTAssertEqual(model.catalog.status, "unavailable")
        XCTAssertNotNil(model.selectedSeriesID)
        XCTAssertNil(model.stage)
        XCTAssertTrue(model.requiresPreparation)

        model.setStartsWithoutSeries(true)
        XCTAssertFalse(model.requiresPreparation)
        XCTAssertNil(model.prepareStartSettings())
        XCTAssertTrue(model.startsWithoutSeries)

        model.captureStarted()
        XCTAssertFalse(model.startsWithoutSeries)
        XCTAssertTrue(service.materializedStartTokens.isEmpty)
    }

    func testPendingSeriesMaterializationRetriesWithTheFrozenStartToken() async {
        let service = FakePriorContextService()
        let (model, seriesID) = await preparedSeriesModel(service)
        let key = "rk:" + String(repeating: "e", count: 64)
        service.stagedSeries = .init(
            seriesID: seriesID, revision: 7,
            members: [.init(targetKey: key, address: "older-call", date: "2026-10-10",
                            title: "Earlier review", verified: false)],
            complete: false, pending: 1, ineligible: 0)
        await model.refresh()
        let settings = model.prepareStartSettings()
        let token = settings?["start_token"] as? String
        XCTAssertNotNil(token)
        service.materializationResponses = [
            .init(recordingKey: service.recordingKey, complete: false,
                  linked: 0, pending: 1, unavailable: 0),
            .init(recordingKey: service.recordingKey, complete: true,
                  linked: 1, pending: 0, unavailable: 0),
        ]

        model.captureStarted()
        for _ in 0..<100 where model.isResolving {
            try? await Task.sleep(for: .milliseconds(10))
        }

        XCTAssertEqual(service.materializedStartTokens, [token, token].compactMap { $0 })
        XCTAssertFalse(model.isResolving)
        XCTAssertEqual(model.message, "Earlier recordings are linked to this capture.")
    }

    func testStaleEnableReplyCannotReplaceCatalogOrLeaveSavingStateSet() async {
        let service = FakePriorContextService()
        let (model, seriesID) = await preparedSeriesModel(service)
        service.holdNextSeriesEnabled = true
        model.setSelectedSeriesEnabled(false)
        for _ in 0..<100 where service.heldSeriesEnabled == nil { await Task.yield() }
        XCTAssertNotNil(service.heldSeriesEnabled)
        XCTAssertTrue(model.isSaving)

        model.contextChanged(isSupported: false, captureIsActive: false)
        XCTAssertFalse(model.isSaving)
        let stale = ScarecrowPriorContextSeriesCatalog(
            status: "ok", revision: 8, defaultSeriesID: seriesID,
            series: [.init(id: seriesID, name: "Quarterly review", enabled: false,
                           memberCount: 1)])
        service.completeHeldSeriesEnabled(stale)
        for _ in 0..<10 { await Task.yield() }

        XCTAssertEqual(model.catalog.status, "unsupported")
        XCTAssertFalse(model.isSaving)
    }

    func testInvalidatedBrowseAndMaterializationClearBusyStateAndIgnoreReplies() async {
        let browseService = FakePriorContextService()
        let browseModel = ScarecrowPriorContextSeriesModel(
            service: browseService, isSupported: false)
        browseModel.contextChanged(isSupported: true, captureIsActive: true)
        for _ in 0..<100 where browseModel.capabilityState != .supported {
            await Task.yield()
        }
        browseService.holdNextBrowse = true
        let browseTask = Task { await browseModel.browseEarlier() }
        for _ in 0..<100 where browseService.heldBrowse == nil { await Task.yield() }
        XCTAssertTrue(browseModel.isBrowsing)
        browseModel.contextChanged(isSupported: false, captureIsActive: false)
        XCTAssertFalse(browseModel.isBrowsing)
        browseService.completeHeldBrowse()
        await browseTask.value
        XCTAssertFalse(browseModel.isBrowsing)
        XCTAssertTrue(browseModel.browseCandidates.isEmpty)

        let materializeService = FakePriorContextService()
        let (materializeModel, _) = await preparedSeriesModel(materializeService)
        XCTAssertNotNil(materializeModel.prepareStartSettings())
        materializeService.holdNextMaterialization = true
        materializeModel.captureStarted()
        for _ in 0..<100 where materializeService.heldMaterialization == nil {
            await Task.yield()
        }
        XCTAssertTrue(materializeModel.isResolving)
        materializeModel.contextChanged(isSupported: false, captureIsActive: false)
        XCTAssertFalse(materializeModel.isResolving)
        materializeService.completeHeldMaterialization(
            .init(recordingKey: materializeService.recordingKey, complete: true,
                  linked: 1, pending: 0, unavailable: 0))
        for _ in 0..<10 { await Task.yield() }
        XCTAssertFalse(materializeModel.isResolving)
        XCTAssertNil(materializeModel.message)
        XCTAssertEqual(materializeModel.catalog.status, "unsupported")
    }

    func testOldPeerDoesNotReceiveRememberedSeriesStartSettings() {
        let service = FakePriorContextService()
        let model = ScarecrowPriorContextSeriesModel(service: service, isSupported: false)
        XCTAssertEqual(model.capabilityState, .unsupported)
        XCTAssertNil(model.prepareStartSettings())
        XCTAssertFalse(model.requiresPreparation)
    }

    func testHiddenWithoutCapabilityOrWhenTurnedOff() async {
        for (supported, suggest) in [(false, true), (true, false)] {
            let service = FakePriorContextService()
            service.candidates = [candidate("a")]
            let model = capture(service, supported: supported, defaults: defaults(suggest: suggest))
            await model.transcriptGrew()
            await model.refresh(token: 1)
            XCTAssertNil(model.suggestion)
            XCTAssertTrue(service.calls.isEmpty)
        }
    }

    func testCloseDecidesNothingAndIsNotReofferedThisCapture() async {
        let service = FakePriorContextService()
        service.candidates = [candidate("a")]
        var clock = Date(timeIntervalSince1970: 0)
        let model = ScarecrowPriorContextModel(service: service, isSupported: true,
                                               defaults: defaults(), now: { clock })
        model.captureStarted()
        await model.transcriptGrew()
        XCTAssertEqual(model.suggestion?.targetKey, service.candidates[0].targetKey)

        model.close()
        XCTAssertNil(model.suggestion)
        XCTAssertEqual(service.calls, [.suggest(nil)])  // nothing persisted
        clock += ScarecrowPriorContextModel.growthInterval
        await model.transcriptGrew()
        XCTAssertNil(model.suggestion)

        model.captureStarted()  // a new capture may offer it again
        await model.transcriptGrew()
        XCTAssertNotNil(model.suggestion)
    }

    func testEmptyDiscoveryRendersNothingUntilMeaningfulSuggestion() async {
        let service = FakePriorContextService()
        let model = capture(service)
        XCTAssertFalse(model.showsLiveDiscovery)
        await model.transcriptGrew()
        XCTAssertNil(model.discoveryMessage)
        XCTAssertFalse(model.showsLiveDiscovery)
        let empty = NSHostingView(rootView: ScarecrowPriorContextBanner(model: model).frame(width: 620))
        empty.layoutSubtreeIfNeeded()
        XCTAssertEqual(empty.fittingSize.height, 0, accuracy: 1)

        service.candidates = [candidate("a")]
        await model.refresh(token: 1)
        XCTAssertTrue(model.showsLiveDiscovery)
        let offered = NSHostingView(rootView: ScarecrowPriorContextBanner(model: model).frame(width: 620))
        offered.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(offered.fittingSize.height, 0)
        model.close()
        XCTAssertFalse(model.showsLiveDiscovery)
    }

    func testExplicitEmptyBrowseStillShowsFeedback() async {
        let model = capture(FakePriorContextService(), defaults: defaults(suggest: false))
        XCTAssertFalse(model.isEnabled)
        await model.seriesModel.browseEarlier()
        XCTAssertNotNil(model.seriesModel.message)
        XCTAssertTrue(model.showsLiveDiscovery)
        let banner = NSHostingView(rootView: ScarecrowPriorContextBanner(model: model).frame(width: 620))
        banner.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(banner.fittingSize.height, 0)
    }

    func testGrowthPollsAreSpacedBySixtySeconds() async {
        let service = FakePriorContextService()
        var clock = Date(timeIntervalSince1970: 0)
        let model = ScarecrowPriorContextModel(service: service, isSupported: true,
                                               defaults: defaults(), now: { clock })
        model.captureStarted()
        await model.transcriptGrew()
        clock += 59
        await model.transcriptGrew()
        XCTAssertEqual(service.calls.count, 1)
        clock += 1
        await model.transcriptGrew()
        XCTAssertEqual(service.calls.count, 2)
    }

    func testNotRelatedPersistsADenialAndConnectAConfirmedLink() async {
        let service = FakePriorContextService()
        let first = candidate("a"), second = candidate("b", "Vendor sync")
        service.candidates = [first, second]
        let model = capture(service)
        await model.refresh(token: 1)
        await model.notRelated()
        XCTAssertEqual(service.links.map(\.state), [.denied])
        XCTAssertNil(model.suggestion)

        await model.refresh(token: 1)
        XCTAssertEqual(model.suggestion?.targetKey, second.targetKey)
        await model.connect()
        XCTAssertEqual(service.calls.last, .decide(nil, service.recordingKey, second.targetKey, .confirmed))
        await model.refresh(token: 1)
        XCTAssertNil(model.suggestion)
    }

    func testFailedDecisionKeepsTheSuggestionAndSaysSo() async {
        let service = FakePriorContextService()
        service.candidates = [candidate("a")]
        service.failDecide = true
        let model = capture(service)
        await model.refresh(token: 1)
        await model.connect()
        XCTAssertNotNil(model.suggestion)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertFalse(model.isDeciding)
    }

    func testBannerNeverTakesFocus() async throws {
        let service = FakePriorContextService()
        service.candidates = [candidate("a")]
        let model = capture(service)
        let field = NSTextField(string: "typing a note")
        let banner = NSHostingView(rootView: ScarecrowPriorContextBanner(model: model).frame(width: 520))
        let stack = NSStackView(views: [field, banner])
        stack.orientation = .vertical
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 560, height: 200),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.contentView = nil; window.close() }
        window.contentView = stack
        XCTAssertTrue(window.makeFirstResponder(field))
        let responder = window.firstResponder

        await model.refresh(token: 1)
        stack.layoutSubtreeIfNeeded()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertNotNil(model.suggestion)
        XCTAssertTrue(window.firstResponder === responder)
        window.selectNextKeyView(nil)
        XCTAssertFalse((window.firstResponder as? NSView)?.isDescendant(of: banner) ?? false)
    }

    /// The flexible title must not squeeze the decision buttons to unlabeled slivers.
    func testBannerButtonsKeepTheirLabelsBesideALongTitle() async {
        let service = FakePriorContextService()
        service.candidates = [candidate("a", "IT530 Session with a long synthetic title that needs two lines")]
        let model = capture(service)
        await model.refresh(token: 1)
        XCTAssertNotNil(model.suggestion)
        let banner = NSHostingView(rootView: ScarecrowPriorContextBanner(model: model).frame(width: 620))
        banner.layoutSubtreeIfNeeded()
        let height = banner.fittingSize.height
        XCTAssertGreaterThan(height, 0)
        XCTAssertLessThanOrEqual(height, 90, "The buttons wrapped their labels into a tall banner")
    }

    func testRemoveIsADenialWithUndoAndIsNotResuggested() async {
        let service = FakePriorContextService()
        let linked = candidate("a")
        service.candidates = [linked]
        service.links = [ScarecrowPriorContextLink(targetKey: linked.targetKey, state: .confirmed,
                                                   title: linked.title, date: linked.date,
                                                   address: linked.address)]
        let model = ScarecrowRecordingLinksModel(address: "current", service: service,
                                                 isSupported: true, defaults: defaults())
        await model.load()
        XCTAssertEqual(model.confirmed.count, 1)
        XCTAssertTrue(model.pending.isEmpty)

        await model.remove(model.confirmed[0])
        XCTAssertTrue(model.confirmed.isEmpty)
        XCTAssertEqual(model.undoable?.targetKey, linked.targetKey)
        await model.load()
        XCTAssertTrue(model.pending.isEmpty)  // a removed pair is never re-suggested

        await model.undoRemove()
        XCTAssertEqual(model.confirmed.map(\.targetKey), [linked.targetKey])
        XCTAssertNil(model.undoable)
    }

    func testPendingRowsComeFromSuggestAfterStop() async {
        let service = FakePriorContextService()
        let first = candidate("a")
        service.candidates = [first]
        let model = ScarecrowRecordingLinksModel(address: "current", service: service,
                                                 isSupported: true, defaults: defaults())
        await model.load()
        XCTAssertEqual(service.calls, [.list("current"), .suggest("current")])
        XCTAssertEqual(model.pending.map(\.targetKey), [first.targetKey])
        await model.notRelated(first)
        XCTAssertTrue(model.pending.isEmpty)
        XCTAssertEqual(service.links.map(\.state), [.denied])
        XCTAssertTrue(model.confirmed.isEmpty)

        let unsupported = ScarecrowRecordingLinksModel(address: "current", service: service,
                                                       isSupported: false, defaults: defaults())
        service.calls.removeAll()
        await unsupported.load()
        XCTAssertTrue(service.calls.isEmpty)
    }

    func testStaleLiveSuggestionAndDecisionKeepTheirOriginalIdentity() async {
        let service = FakePriorContextService()
        let a = candidate("a"), b = candidate("b", "New capture")
        let keyA = service.recordingKey
        let keyB = "rk:" + String(repeating: "d", count: 64)
        service.candidates = [a]
        service.holdNextSuggest = true
        let model = capture(service)
        let staleSuggest = Task { await model.transcriptGrew() }
        await Task.yield()
        XCTAssertNotNil(service.heldSuggest)

        model.captureStarted()
        service.recordingKey = keyB
        service.candidates = [b]
        service.completeHeldSuggest(recordingKey: keyA, suggestions: [a])
        await staleSuggest.value
        XCTAssertNil(model.suggestion)
        XCTAssertNil(model.recordingKey)

        await model.transcriptGrew()
        XCTAssertEqual(model.recordingKey, keyB)
        XCTAssertEqual(model.suggestion?.targetKey, b.targetKey)

        service.holdNextDecide = true
        let staleDecision = Task { await model.connect() }
        await Task.yield()
        XCTAssertNotNil(service.heldDecide)
        model.captureStarted()
        let oldLink = ScarecrowPriorContextLink(targetKey: b.targetKey, state: .confirmed,
                                               title: b.title, date: b.date, address: b.address)
        service.completeHeldDecide(recordingKey: keyB, link: oldLink)
        await staleDecision.value
        XCTAssertEqual(service.calls.last, .decide(nil, keyB, b.targetKey, .confirmed))
        XCTAssertNil(model.recordingKey)
        XCTAssertNil(model.suggestion)
    }

    func testStaleSuggestFailureCannotOverwriteNewContextStatus() async {
        let service = FakePriorContextService()
        service.holdNextSuggest = true
        let model = capture(service)
        let staleSuggest = Task { await model.transcriptGrew() }
        for _ in 0..<100 where service.heldSuggest == nil { await Task.yield() }
        XCTAssertNotNil(service.heldSuggest)

        model.contextChanged(isSupported: true, captureIsActive: false)
        service.failHeldSuggest()
        await staleSuggest.value

        XCTAssertNil(model.discoveryMessage)
        XCTAssertNil(model.recordingKey)
    }

    func testStaleRemovalAndUndoRepliesCannotRepaintAnotherRecording() async {
        let service = FakePriorContextService()
        let linked = candidate("a")
        let keyA = service.recordingKey
        let keyB = "rk:" + String(repeating: "e", count: 64)
        let confirmed = ScarecrowPriorContextLink(targetKey: linked.targetKey, state: .confirmed,
                                                  title: linked.title, date: linked.date,
                                                  address: linked.address)
        service.links = [confirmed]
        let model = ScarecrowRecordingLinksModel(address: "current", service: service,
                                                 isSupported: true, defaults: defaults())
        await model.load()

        service.holdNextRemove = true
        let staleRemoval = Task { await model.remove(confirmed) }
        await Task.yield()
        XCTAssertNotNil(service.heldRemove)
        model.contextChanged(isSupported: false)
        service.recordingKey = keyB
        service.links = []
        model.contextChanged(isSupported: true)
        await model.load()
        let removed = ScarecrowPriorContextLink(targetKey: linked.targetKey, state: .removed,
                                                title: linked.title, date: linked.date,
                                                address: linked.address)
        service.completeHeldRemove(recordingKey: keyA, link: removed)
        await staleRemoval.value
        XCTAssertEqual(model.recordingKey, keyB)
        XCTAssertTrue(model.links.isEmpty)
        XCTAssertNil(model.undoable)
        XCTAssertTrue(service.calls.contains(.remove("current", keyA, linked.targetKey)))

        service.recordingKey = keyA
        service.links = [confirmed]
        model.contextChanged(isSupported: false)
        model.contextChanged(isSupported: true)
        await model.load()
        await model.remove(model.confirmed[0])
        XCTAssertEqual(model.undoable?.targetKey, linked.targetKey)

        service.holdNextDecide = true
        let staleUndo = Task { await model.undoRemove() }
        await Task.yield()
        XCTAssertNotNil(service.heldDecide)
        model.contextChanged(isSupported: false)
        service.recordingKey = keyB
        service.links = []
        model.contextChanged(isSupported: true)
        await model.load()
        let restored = ScarecrowPriorContextLink(targetKey: linked.targetKey, state: .confirmed,
                                                 title: linked.title, date: linked.date,
                                                 address: linked.address)
        service.completeHeldDecide(recordingKey: keyA, link: restored)
        await staleUndo.value
        XCTAssertEqual(model.recordingKey, keyB)
        XCTAssertTrue(model.links.isEmpty)
        XCTAssertNil(model.undoable)
        XCTAssertTrue(service.calls.contains(.decide("current", keyA, linked.targetKey, .confirmed)))
    }
}
