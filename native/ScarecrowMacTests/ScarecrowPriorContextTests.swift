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
        case decide(String?, String, ScarecrowPriorContextLink.State)
        case list(String?)
        case remove(String?, String)
    }

    var calls: [Call] = []
    var candidates: [ScarecrowPriorContextCandidate] = []
    var links: [ScarecrowPriorContextLink] = []
    var failDecide = false

    func suggest(address: String?, limit: Int) async throws -> [ScarecrowPriorContextCandidate] {
        calls.append(.suggest(address))
        let decided = Set(links.map(\.targetKey))
        return Array(candidates.filter { !decided.contains($0.targetKey) }.prefix(limit))
    }

    func decide(address: String?, candidate: ScarecrowPriorContextCandidate,
                state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextLink {
        calls.append(.decide(address, candidate.targetKey, state))
        if failDecide { throw ScarecrowBridgeClientError.commandFailed("synthetic") }
        let link = ScarecrowPriorContextLink(targetKey: candidate.targetKey, state: state,
                                             title: candidate.title, date: candidate.date,
                                             address: candidate.address)
        links.removeAll { $0.targetKey == link.targetKey }
        links.append(link)
        return link
    }

    func list(address: String?) async throws -> [ScarecrowPriorContextLink] {
        calls.append(.list(address))
        return links
    }

    func remove(address: String?, targetKey: String) async throws -> ScarecrowPriorContextLink {
        calls.append(.remove(address, targetKey))
        guard let index = links.firstIndex(where: { $0.targetKey == targetKey }) else {
            throw ScarecrowBridgeClientError.commandFailed("not linked")
        }
        let old = links[index]
        links[index] = ScarecrowPriorContextLink(targetKey: old.targetKey, state: .removed,
                                                 title: old.title, date: old.date, address: old.address)
        return links[index]
    }
}

@MainActor
final class ScarecrowPriorContextTests: XCTestCase {
    private func defaults(suggest: Bool? = nil) -> UserDefaults {
        let suite = "scarecrow.tests.priorContext.\(UUID().uuidString)"
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        let defaults = UserDefaults(suiteName: suite)!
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
        XCTAssertEqual(service.calls.last, .decide(nil, second.targetKey, .confirmed))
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
}
