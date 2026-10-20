@preconcurrency import Foundation
import Network

/// Lets exactly one of a completion and a deadline resume the continuation.
private final class OnceGuard: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false

    func claim() -> Bool {
        lock.withLock {
            guard !done else { return false }
            done = true
            return true
        }
    }
}

/// Per-call behavior for `ScarecrowFramedConnection`: which error each
/// transport outcome maps to, and the optional deadline that bounds the call.
/// Pairing and transfer callers differ only in this policy, so each keeps its
/// own error mapping and timeout semantics over one shared wire implementation.
public struct ScarecrowFramedPolicy: Sendable {
    /// Bounds one send or one receive chunk. `delay` is evaluated when the
    /// operation starts, so an absolute expiry shrinks across a multi-chunk read.
    public struct Deadline: Sendable {
        public let delay: @Sendable () -> TimeInterval
        public let error: any Error

        public init(delay: @escaping @Sendable () -> TimeInterval, error: any Error) {
            self.delay = delay
            self.error = error
        }
    }

    /// `nil` leaves the call unbounded (a caller-owned timer cancels the connection).
    public let deadline: Deadline?
    /// The peer closed the stream or the receive failed.
    public let closedError: any Error
    /// A read returned neither data, completion nor an error.
    public let emptyReadError: any Error
    public let sendFailedError: any Error

    public init(
        deadline: Deadline?,
        closedError: any Error,
        emptyReadError: any Error,
        sendFailedError: any Error
    ) {
        self.deadline = deadline
        self.closedError = closedError
        self.emptyReadError = emptyReadError
        self.sendFailedError = sendFailedError
    }
}

/// The Nearby wire transport over an `NWConnection`: a 4-byte big-endian body
/// length followed by a JSON `ScarecrowNearbyFrame` encoded and decoded by
/// `ScarecrowNearbyFrameCodec`. Connection setup (`ready`) stays with the
/// caller because its timeout and error semantics differ per call site.
public struct ScarecrowFramedConnection: Sendable {
    public let connection: NWConnection
    public let queue: DispatchQueue

    public init(connection: NWConnection, queue: DispatchQueue) {
        self.connection = connection
        self.queue = queue
    }

    public func send(_ frame: ScarecrowNearbyFrame, policy: ScarecrowFramedPolicy) async throws {
        let data = try ScarecrowNearbyFrameCodec.encode(frame)
        let connection = connection
        let failure = policy.sendFailedError
        try await Self.awaitBounded(
            queue: queue,
            deadline: policy.deadline,
            cancel: { connection.cancel() },
            start: { (complete: @escaping @Sendable (Result<Void, any Error>) -> Void) in
                connection.send(content: data, completion: .contentProcessed { error in
                    complete(error == nil ? .success(()) : .failure(failure))
                })
            })
    }

    public func receive(policy: ScarecrowFramedPolicy) async throws -> ScarecrowNearbyFrame {
        let prefix = try await receiveExact(4, policy: policy)
        let length = prefix.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        return try ScarecrowNearbyFrameCodec.decode(prefix + (try await receiveExact(Int(length), policy: policy)))
    }

    /// Reads exactly `count` bytes, reassembling across partial reads.
    public func receiveExact(_ count: Int, policy: ScarecrowFramedPolicy) async throws -> Data {
        let connection = connection
        var result = Data()
        while result.count < count {
            let remaining = count - result.count
            let closed = policy.closedError
            let empty = policy.emptyReadError
            let chunk: Data = try await Self.awaitBounded(
                queue: queue,
                deadline: policy.deadline,
                cancel: { connection.cancel() },
                start: { (complete: @escaping @Sendable (Result<Data, any Error>) -> Void) in
                    connection.receive(minimumIncompleteLength: 1, maximumLength: remaining) { data, _, isComplete, error in
                        if let data, !data.isEmpty { complete(.success(data)) }
                        else if isComplete || error != nil { complete(.failure(closed)) }
                        else { complete(.failure(empty)) }
                    }
                })
            result.append(chunk)
        }
        return result
    }

    /// Runs one callback-style operation under a once-only resume guard. The
    /// first of completion and deadline wins; a deadline cancels via `cancel`
    /// and throws `deadline.error`, and the loser is ignored.
    public static func awaitBounded<T: Sendable>(
        queue: DispatchQueue,
        deadline: ScarecrowFramedPolicy.Deadline?,
        cancel: @escaping @Sendable () -> Void,
        start: @escaping @Sendable (@escaping @Sendable (Result<T, any Error>) -> Void) -> Void
    ) async throws -> T {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<T, any Error>) in
            let state = OnceGuard()
            let timer = deadline.map { deadline in
                DispatchWorkItem {
                    if state.claim() {
                        cancel()
                        continuation.resume(throwing: deadline.error)
                    }
                }
            }
            start { result in
                guard state.claim() else { return }
                timer?.cancel()
                continuation.resume(with: result)
            }
            if let deadline, let timer {
                queue.asyncAfter(deadline: .now() + deadline.delay(), execute: timer)
            }
        }
    }
}
