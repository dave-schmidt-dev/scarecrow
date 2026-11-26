import Foundation
import ScarecrowShared
@_spi(Testing) @testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowPhoneResultsControllerTests: XCTestCase {
    private enum Outcome {
        case success(ScarecrowNearbyResultSnapshot)
        case failure(ScarecrowNearbyResultError)
    }

    @MainActor
    private final class ResultsUploader: ScarecrowiOSUploadProviding {
        var packages: [ScarecrowOutboxRecord]
        var outcomes: [String: [Outcome]]
        var cached: [String: ScarecrowNearbyResultSnapshot] = [:]
        var queryOrder: [String] = []
        var activeQueries = 0
        var maximumConcurrentQueries = 0
        var delayNanoseconds: UInt64 = 10_000_000
        private var connectivityObserver: (@MainActor @Sendable (Bool) -> Void)?

        init(packages: [ScarecrowOutboxRecord], outcomes: [String: [Outcome]]) {
            self.packages = packages
            self.outcomes = outcomes
        }

        func upload(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            manifestURL: URL,
            byteCount: Int64,
            audioSHA256: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult {
            throw ScarecrowNearbyResultError.unsupported
        }

        func recordingPackages() async throws -> [ScarecrowOutboxRecord] { packages }

        func storedPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot? {
            cached[sessionID]
        }

        func queryPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot {
            activeQueries += 1
            maximumConcurrentQueries = max(maximumConcurrentQueries, activeQueries)
            queryOrder.append(sessionID)
            let outcome = outcomes[sessionID]?.isEmpty == false
                ? outcomes[sessionID]?.removeFirst()
                : nil
            defer { activeQueries -= 1 }
            try await Task.sleep(nanoseconds: delayNanoseconds)
            switch outcome {
            case .success(let snapshot):
                cached[sessionID] = snapshot
                return snapshot
            case .failure(let error):
                throw error
            case nil:
                throw ScarecrowNearbyResultError.notReady
            }
        }

        func observeNearbyConnectivity(
            _ observer: @escaping @MainActor @Sendable (Bool) -> Void
        ) async {
            connectivityObserver = observer
            observer(true)
        }
    }

    private let pairID = "11111111-1111-4111-8111-111111111111"

    func testActivationSerializesAllResultsAndKeepsSpeakerIdentityDistinct() async throws {
        let firstID = "00000000-0000-4000-8000-0000000000a1"
        let secondID = "00000000-0000-4000-8000-0000000000a2"
        let first = try snapshot(sessionID: firstID, revision: 1, speaker: .recordingLocal(id: "speaker-1"))
        let second = try snapshot(sessionID: secondID, revision: 1, speaker: .confirmed(name: "Dana"))
        let uploader = ResultsUploader(
            packages: [package(firstID), package(secondID)],
            outcomes: [firstID: [.success(first)], secondID: [.success(second)]])
        let controller = ScarecrowPhoneResultsController(uploader: uploader)

        await controller.start(onReconnect: {})
        controller.setDeliveryPending(true)
        await controller.activate(deliveryPending: true)
        XCTAssertTrue(uploader.queryOrder.isEmpty, "Original recording delivery must have priority")

        controller.setDeliveryPending(false)
        await waitUntil { uploader.queryOrder.count == 2 && controller.refreshingSessionIDs.isEmpty }

        XCTAssertEqual(uploader.maximumConcurrentQueries, 1)
        XCTAssertEqual(Set(uploader.queryOrder), Set([firstID, secondID]))
        XCTAssertEqual(controller.snapshots[firstID]?.revision, 1)
        guard case .recordingLocal(let anonymousID)? = controller.speakerLabel(
            sessionID: firstID, entryID: "line-\(firstID)")?.speaker else {
            return XCTFail("Anonymous speaker identity must stay recording-local")
        }
        XCTAssertEqual(anonymousID, "speaker-1")
        guard case .confirmed(let name)? = controller.speakerLabel(
            sessionID: secondID, entryID: "line-\(secondID)")?.speaker else {
            return XCTFail("Confirmed speaker name must remain distinct")
        }
        XCTAssertEqual(name, "Dana")
    }

    func testFailedDeliveryDoesNotStarveAutomaticResultsForAcknowledgedRecording() async throws {
        let id = "00000000-0000-4000-8000-0000000000c1"
        var failed = package("00000000-0000-4000-8000-0000000000c2")
        failed.state = .failed
        let result = try snapshot(sessionID: id, revision: 1, speaker: .confirmed(name: "Dana"))
        let uploader = ResultsUploader(packages: [failed, package(id)], outcomes: [id: [.success(result)]])
        let controller = ScarecrowPhoneResultsController(uploader: uploader)
        await controller.activate(deliveryPending: true)
        XCTAssertTrue(uploader.queryOrder.isEmpty)
        controller.setDeliveryPending(false)
        await waitUntil { controller.snapshots[id] == result }
        XCTAssertEqual(uploader.queryOrder, [id])
    }

    func testLaterRevisionReplacesCachedResultAndFailedRefreshRetainsLastGoodSnapshot() async throws {
        let sessionID = "00000000-0000-4000-8000-0000000000b1"
        let first = try snapshot(sessionID: sessionID, revision: 1, speaker: .recordingLocal(id: "speaker-2"))
        let latest = try snapshot(sessionID: sessionID, revision: 2, speaker: .confirmed(name: "Ari"))
        let uploader = ResultsUploader(
            packages: [package(sessionID)],
            outcomes: [sessionID: [
                .success(first),
                .failure(.notReady),
                .success(latest),
            ]])
        let controller = ScarecrowPhoneResultsController(uploader: uploader)

        await controller.activate(deliveryPending: false)
        await waitUntil { uploader.queryOrder.count == 1 && controller.refreshingSessionIDs.isEmpty }
        XCTAssertEqual(controller.snapshots[sessionID]?.revision, 1)

        controller.retry(sessionID: sessionID)
        await waitUntil { uploader.queryOrder.count == 2 && controller.refreshingSessionIDs.isEmpty }
        XCTAssertEqual(controller.snapshots[sessionID], first, "A failed refresh must not erase saved results")

        await controller.open(sessionID: sessionID)
        await waitUntil { uploader.queryOrder.count == 3 && controller.refreshingSessionIDs.isEmpty }
        XCTAssertEqual(controller.snapshots[sessionID]?.revision, 2)
        guard case .confirmed(let name)? = controller.speakerLabel(
            sessionID: sessionID, entryID: "line-\(sessionID)")?.speaker else {
            return XCTFail("The newer Mac revision should replace prior speaker evidence")
        }
        XCTAssertEqual(name, "Ari")
    }

    func testAnonymousSpeakerNumbersFollowTranscriptOrderAndHideOpaqueIDs() throws {
        let lines = ["line-b", "line-a", "line-c"].map {
            ScarecrowSavedTranscriptLine(id: $0, text: "line", seekability: .untimed)
        }
        let labels = try [
            ScarecrowNearbyResultLabel(entryID: "line-a", speaker: .recordingLocal(id: "opaque-second")),
            ScarecrowNearbyResultLabel(entryID: "line-b", speaker: .recordingLocal(id: "opaque-first")),
            ScarecrowNearbyResultLabel(entryID: "line-c", speaker: .recordingLocal(id: "opaque-first")),
        ]
        let numbering = ScarecrowPhoneResultSpeakerDisplay.localSpeakerNumbers(
            lines: lines,
            labels: labels)

        XCTAssertEqual(numbering["opaque-first"], 1)
        XCTAssertEqual(numbering["opaque-second"], 2)
        let firstCaption = ScarecrowPhoneResultSpeakerDisplay.caption(
            for: .recordingLocal(id: "opaque-first"),
            localSpeakerNumbers: numbering)
        XCTAssertEqual(firstCaption, "Speaker 1 · anonymous")
        XCTAssertFalse(firstCaption.contains("opaque-first"))
        XCTAssertEqual(
            ScarecrowPhoneResultSpeakerDisplay.caption(
                for: .confirmed(name: "Dana"),
                localSpeakerNumbers: numbering),
            "Dana · confirmed")
    }

    private func package(_ sessionID: String) -> ScarecrowOutboxRecord {
        ScarecrowOutboxRecord(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1_700_000_000),
            audioByteCount: 1,
            audioSHA256: String(repeating: "a", count: 64),
            manifestDigest: manifestDigest(for: sessionID),
            state: .acknowledged,
            destinationPairID: pairID)
    }

    private func snapshot(
        sessionID: String,
        revision: Int,
        speaker: ScarecrowNearbyResultSpeaker
    ) throws -> ScarecrowNearbyResultSnapshot {
        let source = try ScarecrowNearbyResultSource(
            pairID: pairID,
            sessionID: sessionID,
            manifestDigest: manifestDigest(for: sessionID))
        let label = try ScarecrowNearbyResultLabel(entryID: "line-\(sessionID)", speaker: speaker)
        let content = try ScarecrowNearbyResultContent(
            source: source,
            summary: .init(text: "Summary revision \(revision)", currency: .current),
            labels: [label])
        return .init(revision: revision, contentDigest: try content.contentDigest(), content: content)
    }

    private func manifestDigest(for sessionID: String) -> String {
        String(repeating: sessionID.hasSuffix("1") ? "b" : "c", count: 64)
    }

    private func waitUntil(
        timeout: Duration = .seconds(2),
        condition: @MainActor () -> Bool
    ) async {
        let deadline = ContinuousClock.now + timeout
        while !condition(), ContinuousClock.now < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        XCTAssertTrue(condition(), "Timed out waiting for result delivery")
    }
}
