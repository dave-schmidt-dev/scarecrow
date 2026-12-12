import Foundation
import Network
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

/// A send blocked inside a network wait must end promptly when its background
/// task expires, so the delivery lease is not held until a timeout.
@MainActor
final class ScarecrowNearbySenderCancellationTests: XCTestCase {
    private struct FixedDiscovery: ScarecrowNearbyEndpointDiscovering {
        let endpoint: NWEndpoint
        func discoverTransferEndpoint(
            timeout: TimeInterval,
            onStatus: @Sendable @escaping (String) -> Void
        ) async throws -> NWEndpoint { endpoint }
    }

    /// Accepts loopback TCP and never answers, so the TLS handshake blocks.
    private final class SilentListener: @unchecked Sendable {
        let listener: NWListener
        private let queue = DispatchQueue(label: "scarecrow.tests.silent-listener")
        private let lock = NSLock()
        private var held: [NWConnection] = []
        private var onAccept: (@Sendable () -> Void)?

        init() throws { listener = try NWListener(using: .tcp, on: .any) }

        func start(onAccept: @escaping @Sendable () -> Void) async throws -> NWEndpoint.Port {
            self.onAccept = onAccept
            listener.newConnectionHandler = { [self] connection in
                lock.withLock { held.append(connection) }
                connection.start(queue: queue)
                self.onAccept?()
            }
            return try await withCheckedThrowingContinuation { continuation in
                listener.stateUpdateHandler = { [listener] state in
                    switch state {
                    case .ready:
                        listener.stateUpdateHandler = nil
                        continuation.resume(returning: listener.port!)
                    case .failed(let error):
                        listener.stateUpdateHandler = nil
                        continuation.resume(throwing: error)
                    default: break
                    }
                }
                listener.start(queue: queue)
            }
        }

        var acceptedConnections: Int { lock.withLock { held.count } }

        func stop() {
            listener.cancel()
            lock.withLock { held.forEach { $0.cancel() }; held.removeAll() }
        }
    }

    func testExpirationEndsASendBlockedInTheHandshakePromptly() async throws {
        let silent = try SilentListener()
        let accepted = expectation(description: "the phone reached the handshake wait")
        accepted.assertForOverFulfill = false
        let port = try await silent.start { accepted.fulfill() }
        defer { silent.stop() }

        let mac = ScarecrowInstallIdentity.make()
        let pair = try ScarecrowNearbyPairRecord(
            pairID: "pair-1",
            peerInstallID: mac.installID,
            peerPublicIdentity: mac.publicKeyRaw,
            psk: Data(repeating: 1, count: 32),
            pskIdentity: Data(repeating: 2, count: 24))
        let sender = ScarecrowNearbySender(
            pair: pair,
            identity: .make(),
            discovery: FixedDiscovery(endpoint: .hostPort(host: "127.0.0.1", port: port)),
            transferIdleTimeout: 120,
            transferOverallTimeout: 120)
        let record = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-0000000000f3",
            createdAt: Date(),
            audioByteCount: 1,
            audioSHA256: String(repeating: "a", count: 64),
            destinationPairID: pair.pairID)
        let mismatchedSender = ScarecrowNearbySender(
            pair: pair,
            identity: .make(),
            discovery: FixedDiscovery(endpoint: .hostPort(host: "127.0.0.1", port: port)),
            timeout: 0.5,
            transferIdleTimeout: 0.5,
            transferOverallTimeout: 0.5)
        var mismatched = record
        mismatched.destinationPairID = "another-pair"
        do {
            _ = try await mismatchedSender.send(
                record: mismatched,
                packageDirectory: FileManager.default.temporaryDirectory,
                onProgress: { _ in })
            XCTFail("the pair-backed sender must reject mismatch before connecting")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .destinationPairChanged)
        }
        XCTAssertEqual(silent.acceptedConnections, 0)

        let packageDirectory = FileManager.default.temporaryDirectory
        let tasks = ScarecrowPendingDeliveryTests.RecordingBackgroundTasks()
        let started = Date()
        let run = Task { @MainActor in
            try await tasks.runDelivery(named: "test") {
                try await sender.send(record: record, packageDirectory: packageDirectory, onProgress: { _ in })
            }
        }

        await fulfillment(of: [accepted], timeout: 20)
        XCTAssertEqual(tasks.begun, [1])
        tasks.expire(1)
        do {
            _ = try await run.value
            XCTFail("expiration must cancel the blocked send")
        } catch {
            XCTAssertTrue(error is CancellationError, "\(error)")
        }
        XCTAssertLessThan(Date().timeIntervalSince(started), 60, "the wait ended well before its 120 s timeout")
        XCTAssertEqual(tasks.ended, [1], "the background task ends exactly once")
    }

    func testCancellationRegisteredLateRunsImmediately() {
        let cancellation = ScarecrowNearbyCancellation()
        cancellation.cancel()
        let ran = expectation(description: "late action runs")
        cancellation.onCancel { ran.fulfill() }
        wait(for: [ran], timeout: 1)
    }
}
