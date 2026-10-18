import Darwin
import Foundation
import XCTest
@testable import ScarecrowMac

/// Frame bounds and peer authentication on the Mac side of the bridge socket.
@MainActor
final class ScarecrowBridgeTransportHardeningTests: XCTestCase {
    private static let limit = ScarecrowBridgeFrameAccumulator.maximumFrameBytes

    // MARK: D4: bounded receive buffer

    func testAccumulatorYieldsFramesUpToTheLimitIncludingNewline() throws {
        var frames = ScarecrowBridgeFrameAccumulator()
        let largest = Data(repeating: 0x61, count: Self.limit - 1)
        frames.append(largest + Data([0x0A]) + Data("{}\n{".utf8))
        XCTAssertEqual(try frames.nextFrame(), largest)
        XCTAssertEqual(try frames.nextFrame(), Data("{}".utf8))
        XCTAssertNil(try frames.nextFrame())
    }

    func testAccumulatorRejectsUnterminatedFrameAtTheLimit() throws {
        var frames = ScarecrowBridgeFrameAccumulator()
        frames.append(Data(repeating: 0x61, count: Self.limit - 1))
        XCTAssertNil(try frames.nextFrame())
        frames.append([0x61])
        XCTAssertThrowsError(try frames.nextFrame())
    }

    func testReadCapacityKeepsBufferWithinTheLimit() throws {
        var frames = ScarecrowBridgeFrameAccumulator()
        XCTAssertEqual(frames.readCapacity, Self.limit)
        frames.append(Data(repeating: 0x61, count: Self.limit - 10))
        XCTAssertEqual(frames.readCapacity, 10)
        frames.append(Data(repeating: 0x61, count: frames.readCapacity))
        XCTAssertEqual(frames.readCapacity, 0)
        XCTAssertThrowsError(try frames.nextFrame())
    }

    func testAccumulatorRejectsTerminatedFrameOverTheLimit() {
        var frames = ScarecrowBridgeFrameAccumulator()
        frames.append(Data(repeating: 0x61, count: Self.limit) + Data([0x0A]))
        XCTAssertThrowsError(try frames.nextFrame())
    }

    func testSocketTransportClosesOnOversizedFrame() async throws {
        let (local, remote) = try Self.socketPair()
        defer { Darwin.close(remote) }
        let transport = ScarecrowBridgeSocketTransport(descriptor: local)
        let writer = Task.detached {
            let chunk = [UInt8](repeating: 0x61, count: 64 * 1024)
            for _ in 0..<6 {
                guard chunk.withUnsafeBytes({ Darwin.write(remote, $0.baseAddress, $0.count) }) > 0 else { return }
            }
        }
        do {
            _ = try await transport.readFrame(timeout: 5)
            XCTFail("an oversized frame must not be delivered")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame)
        }
        await writer.value
        XCTAssertThrowsError(try transport.write(Data("{}\n".utf8)), "the connection is closed after overflow")
    }

    // MARK: D2: the token travels only on the child's stdin

    func testLaunchPassesTokenOnStdinNotArgvOrEnvironment() async {
        var launched: (arguments: [String], environment: [String: String], input: Data)?
        let launchedOnce = expectation(description: "bridge launched")
        let client = ScarecrowBridgeClient(
            socketPath: "/synthetic-unused.sock", bridgeCommand: ["synthetic"],
            environment: [:],
            maximumRestarts: 0, socketConnectTimeout: 0.05, ownerToken: PeerTransport.token,
            dependencies: .init(
                isExecutable: { _ in true }, endpointExists: { _ in false },
                launch: { _, arguments, environment, input in
                    launched = (arguments, environment, input)
                    launchedOnce.fulfill()
                    return PeerChild()
                },
                connect: { _ in nil }, sleep: { _ in await Task.yield() }))
        await client.connect()
        await fulfillment(of: [launchedOnce], timeout: 5)
        client.disconnect()
        let token = PeerTransport.token
        XCTAssertEqual(launched?.input, Data((token + "\n").utf8))
        XCTAssertEqual(launched?.arguments.contains("--owner-token-stdin"), true)
        XCTAssertFalse(launched?.arguments.contains { $0.contains(token) } ?? true)
        XCTAssertFalse(launched?.environment.values.contains { $0.contains(token) } ?? true)
    }

    func testLaunchInputIsWrittenAndClosed() throws {
        let pipe = Pipe()
        ScarecrowBridgeLaunchInput.deliver(Data("owner\n".utf8), to: pipe.fileHandleForWriting)
        XCTAssertEqual(try pipe.fileHandleForReading.readToEnd(), Data("owner\n".utf8))
    }

    func testLaunchInputToExitedChildDoesNotRaiseSIGPIPE() throws {
        let pipe = Pipe()
        try pipe.fileHandleForReading.close()
        ScarecrowBridgeLaunchInput.deliver(Data("owner\n".utf8), to: pipe.fileHandleForWriting)
    }

    // MARK: D2: the server is authenticated before the token is sent

    func testPeerCredentialsReportThisProcess() throws {
        let (local, remote) = try Self.socketPair()
        defer { Darwin.close(local); Darwin.close(remote) }
        let credentials = try XCTUnwrap(ScarecrowBridgePeer.credentials(of: local))
        XCTAssertEqual(credentials, .init(uid: geteuid(), pid: getpid()))
        XCTAssertTrue(ScarecrowBridgePeer.acceptsServer(credentials))
    }

    func testServerOwnedByAnotherUserIsRejected() {
        let foreign = ScarecrowBridgePeer.Credentials(uid: geteuid() &+ 1, pid: getpid())
        XCTAssertFalse(ScarecrowBridgePeer.acceptsServer(foreign))
        XCTAssertFalse(ScarecrowBridgePeer.acceptsServer(nil))
    }

    func testDescendantCheckWalksABoundedParentChain() {
        let parents: [pid_t: pid_t] = [300: 200, 200: 100, 100: 1, 999: 1, 50: 50]
        let parentOf = { (pid: pid_t) in parents[pid] }
        XCTAssertTrue(ScarecrowBridgePeer.descends(100, from: 100, parentOf: parentOf))
        XCTAssertTrue(ScarecrowBridgePeer.descends(300, from: 100, parentOf: parentOf))
        XCTAssertFalse(ScarecrowBridgePeer.descends(999, from: 100, parentOf: parentOf))
        XCTAssertFalse(ScarecrowBridgePeer.descends(50, from: 100, parentOf: parentOf))
        XCTAssertFalse(ScarecrowBridgePeer.descends(300, from: 100, parentOf: parentOf, maximumDepth: 1))
        XCTAssertEqual(ScarecrowBridgePeer.parentProcess(of: getpid()), getppid())
    }

    func testClientNeverSendsTokenToUnrelatedListener() async {
        var transports: [PeerTransport] = []
        let client = Self.client(parents: [999: 1]) {
            let transport = PeerTransport(peer: 999)
            transports.append(transport)
            return transport
        }
        let degraded = expectation(description: "unrelated listener refused")
        client.onConnectionState = { if case .degraded = $0 { degraded.fulfill() } }
        await client.connect()
        await fulfillment(of: [degraded], timeout: 5)
        client.disconnect()
        XCTAssertFalse(transports.isEmpty)
        XCTAssertTrue(transports.allSatisfy { $0.writes.isEmpty && $0.isClosed })
    }

    func testClientHandshakesWithLaunchedChildsDescendant() async {
        let transport = PeerTransport(peer: 300)
        let client = Self.client(parents: [300: 200, 200: 100]) { transport }
        let connected = expectation(description: "descendant listener accepted")
        client.onConnectionState = { if $0 == .connected { connected.fulfill() } }
        await client.connect()
        await fulfillment(of: [connected], timeout: 5)
        client.disconnect()
        XCTAssertFalse(transport.writes.isEmpty)
    }

    // MARK: Helpers

    private static func client(
        parents: [pid_t: pid_t],
        connect: @escaping () -> PeerTransport
    ) -> ScarecrowBridgeClient {
        let child = PeerChild()
        return ScarecrowBridgeClient(
            socketPath: "/synthetic-unused.sock", bridgeCommand: ["synthetic"],
            environment: [:], maximumRestarts: 0, heartbeatInterval: 3600,
            socketConnectTimeout: 0.2, ownerToken: PeerTransport.token,
            dependencies: .init(
                isExecutable: { _ in true }, endpointExists: { _ in true },
                launch: { _, _, _, _ in child }, connect: { _ in connect() },
                sleep: { _ in await Task.yield() },
                parentProcess: { parents[$0] }))
    }

    private static func socketPair() throws -> (Int32, Int32) {
        var descriptors: [Int32] = [-1, -1]
        guard socketpair(AF_UNIX, SOCK_STREAM, 0, &descriptors) == 0 else {
            throw POSIXError(.init(rawValue: errno) ?? .EIO)
        }
        var noSignal = Int32(1)
        for descriptor in descriptors {
            _ = setsockopt(descriptor, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout<Int32>.size))
        }
        return (descriptors[0], descriptors[1])
    }
}

@MainActor
private final class PeerChild: ScarecrowBridgeOwnedChild {
    var isRunning = true
    var exitStatus: Int32? { isRunning ? nil : 0 }
    var processIdentifier: pid_t? { 100 }
    func terminate() { isRunning = false }
    func forceKill() { isRunning = false }
}

@MainActor
private final class PeerTransport: ScarecrowBridgeTransport {
    static let token = "synthetic-peer-owner"
    let peerProcessIdentifier: pid_t?
    private(set) var writes: [Data] = []
    private(set) var isClosed = false
    private var acknowledged = false

    init(peer: pid_t) { peerProcessIdentifier = peer }

    func write(_ data: Data) throws {
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        writes.append(data)
    }

    func readFrame(timeout: TimeInterval) async throws -> Data? {
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        guard !acknowledged else {
            try await Task.sleep(for: .milliseconds(10))
            return nil
        }
        acknowledged = true
        return Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","owner_token":"synthetic-peer-owner"}"#.utf8)
    }

    func close() { isClosed = true }
}
