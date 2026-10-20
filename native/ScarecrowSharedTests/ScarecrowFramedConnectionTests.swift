import Foundation
import Network
import XCTest
@testable import ScarecrowShared

/// Exercises the shared Nearby frame transport over a real loopback TCP pair
/// (127.0.0.1, ephemeral port). Every test cancels its connections and listener.
final class ScarecrowFramedConnectionTests: XCTestCase {
    private enum Mapped: Error, Equatable {
        case closed, empty, sendFailed, timeout
    }

    private struct Loopback {
        let client: ScarecrowFramedConnection
        let server: ScarecrowFramedConnection
    }

    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.tests.framed-connection")

    private func policy(deadline: TimeInterval? = nil) -> ScarecrowFramedPolicy {
        ScarecrowFramedPolicy(
            deadline: deadline.map { seconds in .init(delay: { seconds }, error: Mapped.timeout) },
            closedError: Mapped.closed,
            emptyReadError: Mapped.empty,
            sendFailedError: Mapped.sendFailed)
    }

    private func frame(sequence: Int = 0, payload: Data) throws -> ScarecrowNearbyFrame {
        try ScarecrowNearbyFrame(kind: .audio, sequence: sequence, payload: payload)
    }

    private static func awaitReady(_ connection: NWConnection, queue: DispatchQueue) async throws {
        let (states, continuation) = AsyncStream.makeStream(of: NWConnection.State.self)
        connection.stateUpdateHandler = { continuation.yield($0) }
        connection.start(queue: queue)
        for await state in states {
            switch state {
            case .ready: return
            case .failed(let error): throw error
            case .cancelled: throw Mapped.closed
            default: continue
            }
        }
        throw Mapped.closed
    }

    private func makeLoopback() async throws -> Loopback {
        let parameters = NWParameters.tcp
        parameters.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any)
        let listener = try NWListener(using: parameters)
        addTeardownBlock { listener.cancel() }

        let (accepted, acceptedContinuation) = AsyncStream.makeStream(of: NWConnection.self)
        listener.newConnectionHandler = { acceptedContinuation.yield($0) }
        let (listenerStates, listenerContinuation) = AsyncStream.makeStream(of: NWListener.State.self)
        listener.stateUpdateHandler = { listenerContinuation.yield($0) }
        listener.start(queue: queue)
        wait: for await state in listenerStates {
            switch state {
            case .ready: break wait
            case .failed(let error): throw error
            case .cancelled: throw Mapped.closed
            default: continue
            }
        }
        let port = try XCTUnwrap(listener.port)

        let client = NWConnection(host: "127.0.0.1", port: port, using: .tcp)
        addTeardownBlock { client.cancel() }
        let queue = queue
        async let clientReady: Void = Self.awaitReady(client, queue: queue)
        var acceptedIterator = accepted.makeAsyncIterator()
        let acceptedConnection = await acceptedIterator.next()
        let server = try XCTUnwrap(acceptedConnection)
        addTeardownBlock { server.cancel() }
        try await Self.awaitReady(server, queue: queue)
        try await clientReady
        return Loopback(
            client: ScarecrowFramedConnection(connection: client, queue: queue),
            server: ScarecrowFramedConnection(connection: server, queue: queue))
    }

    private static func sendRaw(_ data: Data, on connection: NWConnection) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            connection.send(content: data, completion: .contentProcessed { error in
                if let error { continuation.resume(throwing: error) } else { continuation.resume() }
            })
        }
    }

    func testFrameRoundTripsInBothDirections() async throws {
        let pair = try await makeLoopback()
        let outbound = try frame(sequence: 3, payload: Data((0 ..< 200_000).map { UInt8($0 % 251) }))
        let reply = try frame(sequence: 4, payload: Data("receipt".utf8))

        try await pair.client.send(outbound, policy: policy(deadline: 5))
        let received = try await pair.server.receive(policy: policy(deadline: 5))
        XCTAssertEqual(received, outbound)

        try await pair.server.send(reply, policy: policy(deadline: 5))
        let echoed = try await pair.client.receive(policy: policy(deadline: 5))
        XCTAssertEqual(echoed, reply)
    }

    func testBodyDeliveredInSmallChunksIsReassembled() async throws {
        let pair = try await makeLoopback()
        let expected = try frame(sequence: 9, payload: Data("chunked body".utf8))
        let wire = try ScarecrowNearbyFrameCodec.encode(expected)
        let serverConnection = pair.server.connection

        let writer = Task {
            var offset = 0
            while offset < wire.count {
                let end = min(offset + 7, wire.count)
                try await Self.sendRaw(wire.subdata(in: offset ..< end), on: serverConnection)
                try await Task.sleep(nanoseconds: 5_000_000)
                offset = end
            }
        }
        let received = try await pair.client.receive(policy: policy(deadline: 5))
        try await writer.value
        XCTAssertEqual(received, expected)
    }

    func testEndOfStreamInsideBodyMapsToClosedError() async throws {
        let pair = try await makeLoopback()
        let wire = try ScarecrowNearbyFrameCodec.encode(try frame(payload: Data(repeating: 7, count: 64)))
        try await Self.sendRaw(wire.prefix(wire.count - 10), on: pair.server.connection)
        pair.server.connection.cancel()

        do {
            _ = try await pair.client.receive(policy: policy(deadline: 5))
            XCTFail("expected the truncated body to fail")
        } catch {
            XCTAssertEqual(error as? Mapped, .closed)
        }
    }

    func testOversizedLengthHeaderIsRejectedBeforeTheBodyIsRead() async throws {
        let pair = try await makeLoopback()
        let oversized = UInt32(ScarecrowNearbyConstants.maximumFrameBytes + 1)
        var header = oversized.bigEndian
        // The server never sends a body and keeps the connection open, so a
        // reader that waited for the body would hit the 5 s deadline instead.
        try await Self.sendRaw(Data(bytes: &header, count: 4), on: pair.server.connection)

        let started = Date()
        do {
            _ = try await pair.client.receive(policy: policy(deadline: 5))
            XCTFail("expected an oversized header to fail")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyError, .frameTooLarge(Int(oversized)))
        }
        XCTAssertLessThan(Date().timeIntervalSince(started), 3)
    }

    func testDeadlineCancelsTheConnectionAndMapsToTheTimeoutError() async throws {
        let pair = try await makeLoopback()
        do {
            _ = try await pair.client.receive(policy: policy(deadline: 0.2))
            XCTFail("expected the idle read to time out")
        } catch {
            XCTAssertEqual(error as? Mapped, .timeout)
        }
    }
}
