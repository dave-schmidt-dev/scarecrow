import Darwin
import Foundation

enum ScarecrowBridgeSocketAddress {
    static let pathCapacity = MemoryLayout.size(ofValue: sockaddr_un().sun_path)
    static let headerLength = MemoryLayout<UInt8>.size + MemoryLayout<sa_family_t>.size

    static func length(pathByteCount: Int) -> socklen_t? {
        guard pathByteCount > 0, pathByteCount <= pathCapacity else { return nil }
        let length = headerLength + pathByteCount
        guard length <= MemoryLayout<sockaddr_un>.size, length <= Int(UInt8.max) else { return nil }
        return socklen_t(length)
    }
}

/// Splits the bridge byte stream into newline-delimited frames, bounded by the
/// same limit the Python bridge enforces: `MAX_FRAME_BYTES`, newline included.
struct ScarecrowBridgeFrameAccumulator {
    static let maximumFrameBytes = 256 * 1024

    private var buffer = Data()

    /// Bytes that may be read before the pending frame would exceed the limit.
    /// Reads are capped here so the buffer itself never grows past it.
    var readCapacity: Int { max(0, Self.maximumFrameBytes - buffer.count) }

    mutating func append(_ bytes: some Sequence<UInt8>) { buffer.append(contentsOf: bytes) }

    /// Returns the next complete frame, nil when one is still arriving, or
    /// throws once the pending frame can no longer fit within the limit.
    mutating func nextFrame() throws -> Data? {
        if let newline = buffer.firstIndex(of: 0x0A) {
            guard buffer.distance(from: buffer.startIndex, to: newline) < Self.maximumFrameBytes else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let frame = Data(buffer[..<newline])
            buffer.removeSubrange(...newline)
            return frame
        }
        guard buffer.count < Self.maximumFrameBytes else { throw ScarecrowBridgeClientError.invalidFrame }
        return nil
    }

    mutating func removeAll() { buffer.removeAll() }
}

/// Kernel-reported identity of the process on the other end of a Unix socket.
public enum ScarecrowBridgePeer {
    struct Credentials: Equatable {
        let uid: uid_t
        let pid: pid_t
    }

    static func credentials(of descriptor: Int32) -> Credentials? {
        var uid = uid_t(0)
        var gid = gid_t(0)
        guard getpeereid(descriptor, &uid, &gid) == 0 else { return nil }
        var pid = pid_t(0)
        var length = socklen_t(MemoryLayout<pid_t>.size)
        guard getsockopt(descriptor, SOL_LOCAL, LOCAL_PEERPID, &pid, &length) == 0, pid > 0 else { return nil }
        return Credentials(uid: uid, pid: pid)
    }

    /// The bridge must run as this user; anything else is not ours to talk to.
    static func acceptsServer(_ credentials: Credentials?, expectedUID: uid_t = geteuid()) -> Bool {
        credentials?.uid == expectedUID
    }

    /// Whether `peer` is `ancestor` or descends from it within `maximumDepth`
    /// generations. The launcher may exec through a shell and `arch`, or an
    /// override launcher may fork, so the depth is bounded rather than fixed.
    static func descends(
        _ peer: pid_t,
        from ancestor: pid_t,
        parentOf: (pid_t) -> pid_t?,
        maximumDepth: Int = 4
    ) -> Bool {
        var current = peer
        for _ in 0...maximumDepth {
            if current == ancestor { return true }
            guard current > 1, let parent = parentOf(current), parent != current else { return false }
            current = parent
        }
        return false
    }

    public static func parentProcess(of pid: pid_t) -> pid_t? {
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        guard sysctl(&mib, u_int(mib.count), &info, &size, nil, 0) == 0, size > 0 else { return nil }
        return info.kp_eproc.e_ppid
    }
}

@MainActor
final class ScarecrowBridgeSocketTransport: ScarecrowBridgeTransport {
    private final class State: @unchecked Sendable {
        private let lock = NSLock()
        private var descriptor: Int32
        private var frames = ScarecrowBridgeFrameAccumulator()
        private var activeReads = 0
        private var closing = false

        init(descriptor: Int32) { self.descriptor = descriptor }

        func write(_ data: Data) throws {
            lock.lock()
            defer { lock.unlock() }
            guard descriptor >= 0, !closing else { throw ScarecrowBridgeClientError.invalidFrame }
            try data.withUnsafeBytes { bytes in
                var offset = 0
                while offset < bytes.count {
                    let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                    guard count > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
                    offset += count
                }
            }
        }

        func readFrame(timeout: TimeInterval) throws -> Data? {
            lock.lock()
            guard descriptor >= 0, !closing else {
                lock.unlock()
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let readDescriptor = descriptor
            activeReads += 1
            lock.unlock()
            defer { finishRead() }

            let deadline = Date().addingTimeInterval(max(0.01, timeout))
            while Date() < deadline {
                lock.lock()
                let frame: Data?
                do {
                    frame = try frames.nextFrame()
                } catch {
                    // An oversized frame cannot be resynchronized: drop the connection.
                    beginClosing()
                    lock.unlock()
                    throw error
                }
                if let frame {
                    lock.unlock()
                    return frame
                }
                let unavailable = closing || descriptor != readDescriptor
                lock.unlock()
                if unavailable { throw ScarecrowBridgeClientError.invalidFrame }

                var descriptorPoll = pollfd(fd: readDescriptor, events: Int16(POLLIN), revents: 0)
                let remaining = max(1, min(50, Int32(deadline.timeIntervalSinceNow * 1_000)))
                let result = Darwin.poll(&descriptorPoll, 1, remaining)
                if result < 0 {
                    if errno == EINTR { continue }
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                if result == 0 { continue }

                lock.lock()
                guard !closing, descriptor == readDescriptor else {
                    lock.unlock()
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                var bytes = [UInt8](repeating: 0, count: min(4_096, frames.readCapacity))
                let count = Darwin.read(readDescriptor, &bytes, bytes.count)
                if count > 0 { frames.append(bytes.prefix(count)) }
                lock.unlock()
                guard count > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
            }
            return nil
        }

        func close() {
            lock.lock()
            guard descriptor >= 0, !closing else { lock.unlock(); return }
            beginClosing()
            if activeReads == 0 {
                Darwin.close(descriptor)
                descriptor = -1
                frames.removeAll()
            }
            lock.unlock()
        }

        /// Caller holds `lock`.
        private func beginClosing() {
            closing = true
            _ = Darwin.shutdown(descriptor, SHUT_RDWR)
        }

        private func finishRead() {
            lock.lock()
            activeReads -= 1
            if closing, activeReads == 0, descriptor >= 0 {
                Darwin.close(descriptor)
                descriptor = -1
                frames.removeAll()
            }
            lock.unlock()
        }

        deinit { close() }
    }

    private let state: State
    let peerProcessIdentifier: pid_t?

    init(descriptor: Int32, peerProcessIdentifier: pid_t? = nil) {
        state = State(descriptor: descriptor)
        self.peerProcessIdentifier = peerProcessIdentifier
    }

    static func connect(path: String) -> (any ScarecrowBridgeTransport)? {
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return nil }
        var noSignal = Int32(1)
        guard setsockopt(
            descriptor,
            SOL_SOCKET,
            SO_NOSIGPIPE,
            &noSignal,
            socklen_t(MemoryLayout<Int32>.size)) == 0 else {
            Darwin.close(descriptor)
            return nil
        }
        var address = sockaddr_un()
        let bytes = Array(path.utf8CString)
        guard let length = ScarecrowBridgeSocketAddress.length(pathByteCount: bytes.count) else {
            Darwin.close(descriptor)
            return nil
        }
        address.sun_len = UInt8(length)
        address.sun_family = sa_family_t(AF_UNIX)
        let pathCapacity = MemoryLayout.size(ofValue: address.sun_path)
        path.withCString { source in
            withUnsafeMutablePointer(to: &address.sun_path.0) { destination in
                _ = strlcpy(destination, source, pathCapacity)
            }
        }
        let result = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(descriptor, $0, length)
            }
        }
        // Authenticate the listener before any frame, including the hello
        // that carries the ownership token, is written to it.
        let peer = result == 0 ? ScarecrowBridgePeer.credentials(of: descriptor) : nil
        guard let peer, ScarecrowBridgePeer.acceptsServer(peer) else {
            Darwin.close(descriptor)
            return nil
        }
        return ScarecrowBridgeSocketTransport(descriptor: descriptor, peerProcessIdentifier: peer.pid)
    }

    func write(_ data: Data) throws {
        try state.write(data)
    }

    func readFrame(timeout: TimeInterval) async throws -> Data? {
        let state = state
        return try await Task.detached(priority: .userInitiated) {
            try state.readFrame(timeout: timeout)
        }.value
    }

    func close() { state.close() }
}

/// Hands the launched bridge its one-line ownership token over its stdin pipe.
enum ScarecrowBridgeLaunchInput {
    /// Writes `input` and closes the pipe. A child that already exited cannot
    /// raise SIGPIPE in the app; its exit is reported by the lifecycle instead.
    static func deliver(_ input: Data, to handle: FileHandle) {
        let descriptor = handle.fileDescriptor
        _ = fcntl(descriptor, F_SETNOSIGPIPE, 1)
        input.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                if count < 0, errno == EINTR { continue }
                guard count > 0 else { return }
                offset += count
            }
        }
        try? handle.close()
    }
}
