import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class FakeComponentSource: ScarecrowComponentServing {
    var completions: [ScarecrowComponentRole: Completion] = [:]
    var calls = 0
    var cancellations = 0
    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel {
        calls += 1
        completions[role] = completion
        return { self.cancellations += 1 } // Deliberately does not acknowledge cancellation.
    }
    func finish(_ role: ScarecrowComponentRole, _ observation: ScarecrowComponentObservation) {
        completions.removeValue(forKey: role)?(.success(observation))
    }
}

@MainActor
private final class FakeComponentDeadlines {
    var actions: [@MainActor () -> Void] = []
    func schedule(_ seconds: TimeInterval, _ action: @escaping @MainActor () -> Void) -> ScarecrowComponentServing.Cancel {
        XCTAssertEqual(seconds, 1)
        actions.append(action)
        return {} // Old timer callbacks remain available to test generation fencing.
    }
    func fire() { let pending = actions; actions.removeAll(); pending.forEach { $0() } }
}

final class ScarecrowComponentReadinessTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 100)

    private func observation(_ role: ScarecrowComponentRole = .transcription,
                             _ state: ScarecrowComponentState = .loaded) -> ScarecrowComponentObservation {
        ScarecrowComponentObservation(role: role, state: state, observedAt: now, source: "fixture",
            asset: ScarecrowComponentEvidence(identity: .init(modelID: "asset-B"), source: "hash", observedAt: now),
            runtime: ScarecrowComponentEvidence(identity: .init(modelID: "runtime-C", runtime: "fake", format: "GGUF"),
                                                source: "explicit load receipt", observedAt: now))
    }

    func testConfiguredAssetAndRuntimeStayDistinct() {
        let row = ScarecrowComponentRow(role: .transcription, configured: .init(modelID: "configured-A"),
                                       observation: observation(), now: now, maxAge: 10)
        XCTAssertEqual(row.configured?.modelID, "configured-A")
        XCTAssertEqual(row.observation?.asset?.identity.modelID, "asset-B")
        XCTAssertEqual(row.loadedIdentity?.modelID, "runtime-C")
        XCTAssertEqual(row.observation?.runtime?.source, "explicit load receipt")
    }

    func testAssetAndConfigurationDoNotProveLoadedIdentity() {
        var evidence = observation()
        evidence.runtime = nil
        let row = ScarecrowComponentRow(role: .transcription, configured: .init(modelID: "configured-A"),
                                       observation: evidence, now: now, maxAge: 10)
        XCTAssertEqual(row.state, .unknown)
        XCTAssertNil(row.loadedIdentity)
        XCTAssertNotNil(row.observation?.asset)
    }

    func testAbsentDaemonMissingDependencyUnknownAndStaleHaveDistinctActions() {
        let states: [ScarecrowComponentState] = [.absentDaemon, .missingDependency, .unknown, .stale, .error, .timeout]
        XCTAssertEqual(Set(states.map(\.action)).count, states.count)
        for state in states {
            var evidence = observation(.transcription, state)
            evidence.dependency = state == .missingDependency ? "synthetic-package" : nil
            let row = ScarecrowComponentRow(role: .transcription, configured: nil,
                                           observation: evidence, now: now, maxAge: 10)
            XCTAssertEqual(row.state, state)
            XCTAssertNil(row.loadedIdentity)
        }
    }

    func testEvidenceTimestampsExpireIndependently() {
        for kind in 0..<3 {
            var evidence = observation()
            if kind == 0 { evidence.observedAt = now.addingTimeInterval(-11) }
            if kind == 1 { evidence.asset?.observedAt = now.addingTimeInterval(-11) }
            if kind == 2 { evidence.runtime?.observedAt = now.addingTimeInterval(-11) }
            let row = ScarecrowComponentRow(role: .transcription, configured: nil,
                                           observation: evidence, now: now, maxAge: 10)
            XCTAssertEqual(row.state, .stale)
            XCTAssertNil(row.loadedIdentity)
            XCTAssertNotNil(row.observation?.runtime)
        }
    }

    func testMalformedAndFutureEvidenceFailClosed() {
        var evidence = observation()
        evidence.source = String(repeating: "x", count: 513)
        XCTAssertEqual(ScarecrowComponentRow(role: .transcription, configured: nil,
            observation: evidence, now: now, maxAge: 10).state, .error)
        evidence = observation()
        evidence.runtime?.observedAt = now.addingTimeInterval(1)
        XCTAssertEqual(ScarecrowComponentRow(role: .transcription, configured: nil,
            observation: evidence, now: now, maxAge: 10).state, .error)
    }

    @MainActor
    func testDeadlinesReturnWithoutAcknowledgementAndKeepFourProbeBound() {
        let source = FakeComponentSource()
        let timers = FakeComponentDeadlines()
        let model = ScarecrowModelsViewModel(client: source, clock: { self.now }, schedule: timers.schedule)
        XCTAssertEqual(model.rows.count, 4)
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .unknown })
        model.refresh()
        XCTAssertTrue(model.isRefreshing)
        timers.fire()
        XCTAssertFalse(model.isRefreshing)
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .timeout })
        for _ in 0..<20 { model.refresh() }
        XCTAssertEqual(source.calls, 4)
        XCTAssertEqual(model.outstandingCount, 4)
        for role in ScarecrowComponentRole.allCases { source.finish(role, observation(role)) }
        XCTAssertTrue(model.rows.allSatisfy { $0.loadedIdentity == nil })
        model.refresh()
        XCTAssertEqual(source.calls, 8)
        for role in ScarecrowComponentRole.allCases { source.finish(role, observation(role)) }
        XCTAssertTrue(model.rows.allSatisfy { $0.loadedIdentity?.modelID == "runtime-C" })
        XCTAssertFalse(model.isRefreshing)
    }

    @MainActor
    func testOlderGenerationAndTimerCannotPublishAfterRefresh() {
        let source = FakeComponentSource()
        let timers = FakeComponentDeadlines()
        let model = ScarecrowModelsViewModel(client: source, clock: { self.now }, schedule: timers.schedule)
        model.refresh()
        model.refresh()
        XCTAssertEqual(model.generation, 2)
        for role in ScarecrowComponentRole.allCases { source.finish(role, observation(role)) }
        timers.fire()
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .timeout })
        XCTAssertFalse(model.isRefreshing)
    }

    @MainActor
    func testCancelRefreshRejectsLateCompletion() {
        let source = FakeComponentSource()
        let timers = FakeComponentDeadlines()
        let model = ScarecrowModelsViewModel(client: source, clock: { self.now }, schedule: timers.schedule)
        model.refresh()
        model.cancelRefresh()
        for role in ScarecrowComponentRole.allCases { source.finish(role, observation(role)) }
        timers.fire()
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .unknown })
        XCTAssertEqual(model.outstandingCount, 0)
    }

    @MainActor
    func testErrorsWrongRolesAndOversizedResultsAreVisibleErrors() {
        let source = FakeComponentSource()
        let timers = FakeComponentDeadlines()
        let model = ScarecrowModelsViewModel(client: source, clock: { self.now }, schedule: timers.schedule)
        model.refresh()
        source.completions.removeValue(forKey: .transcription)?(.failure(NSError(domain: "fixture", code: 1)))
        source.finish(.diarization, observation(.transcription))
        var oversized = observation(.voiceIdentification)
        oversized.runtime?.identity.modelID = String(repeating: "x", count: 513)
        source.finish(.voiceIdentification, oversized)
        var missing = observation(.summarization, .missingDependency)
        missing.runtime = nil
        missing.dependency = "synthetic-package"
        source.finish(.summarization, missing)
        XCTAssertEqual(model.rows.map(\.state), [.error, .error, .error, .missingDependency])
        XCTAssertFalse(model.isRefreshing)
    }

    @MainActor
    func testSynchronousFakeClientAndClockExpiry() {
        var clock = now
        let client = ScarecrowComponentClient { role, completion in
            completion(.success(self.observation(role)))
            return {}
        }
        let model = ScarecrowModelsViewModel(client: client, clock: { clock })
        model.refresh()
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .loaded })
        XCTAssertEqual(model.outstandingCount, 0)
        XCTAssertFalse(model.isRefreshing)
        clock = now.addingTimeInterval(31)
        model.expireEvidence()
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .stale && $0.loadedIdentity == nil })
    }
}
