import AppKit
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
    fileprivate var heldSuggest: CheckedContinuation<ScarecrowPriorContextSuggestions, Never>?
    fileprivate var heldDecide: CheckedContinuation<ScarecrowPriorContextMutation, Error>?
    fileprivate var heldRemove: CheckedContinuation<ScarecrowPriorContextMutation, Error>?

    func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions {
        calls.append(.suggest(address))
        let decided = Set(links.map(\.targetKey))
        let response = ScarecrowPriorContextSuggestions(
            recordingKey: recordingKey,
            suggestions: Array(candidates.filter { !decided.contains($0.targetKey) }.prefix(limit)),
            complete: true)
        if holdNextSuggest {
            holdNextSuggest = false
            return await withCheckedContinuation { heldSuggest = $0 }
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

    func completeHeldSuggest(recordingKey: String, suggestions: [ScarecrowPriorContextCandidate]) {
        heldSuggest?.resume(returning: .init(recordingKey: recordingKey, suggestions: suggestions, complete: true))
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
