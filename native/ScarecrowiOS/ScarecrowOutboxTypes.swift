import Combine
import Foundation
import Network

public enum ScarecrowOutboxError: Error, Equatable, LocalizedError, Sendable {
    case incompletePackage(String)
    case packageNotFound(String)
    case duplicatePublication(String)
    case receiptMismatch(expected: String, actual: String)
    case receiptValidationFailed(String)
    case invalidRecordType(String)
    case corruptPackage(String)
    case destinationPairChanged
    case ambiguousLegacyPackage
    case pairingRequired
    case offline
    case storage(String)

    public var errorDescription: String? {
        switch self {
        case .incompletePackage(let id): return "Package \(id) is marked incomplete and cannot be published."
        case .packageNotFound(let id): return "Package \(id) was not found in the outbox."
        case .duplicatePublication(let id): return "Package \(id) is already published."
        case .receiptMismatch(let expected, let actual): return "Receipt mismatch (expected \(expected), got \(actual))."
        case .receiptValidationFailed(let message): return "Receipt validation failed: \(message)"
        case .invalidRecordType(let type): return "Ignored record of type \(type)."
        case .corruptPackage(let message): return "Corrupt package: \(message)"
        case .destinationPairChanged:
            return "The original pairing is unavailable. Share Audio is available on this iPhone."
        case .ambiguousLegacyPackage:
            return "This recording has no saved Mac owner. Share Audio is available on this iPhone."
        case .pairingRequired: return "Pair a nearby Mac before sending."
        case .offline: return "Cannot publish while offline."
        case .storage(let message): return "Outbox storage error: \(message)"
        }
    }
}

public protocol ScarecrowConnectivityProviding: Sendable {
    var isConnected: Bool { get }
    func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable
}

public final class ScarecrowSimpleConnectivityProvider: ScarecrowConnectivityProviding, @unchecked Sendable {
    private let lock = NSLock()
    private var _isConnected: Bool
    private let subject: CurrentValueSubject<Bool, Never>

    public init(isConnected: Bool = true) {
        self._isConnected = isConnected
        self.subject = CurrentValueSubject(isConnected)
    }

    public var isConnected: Bool {
        lock.withLock { _isConnected }
    }

    public func setConnected(_ value: Bool) {
        lock.withLock { _isConnected = value }
        subject.send(value)
    }

    public func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable {
        subject.sink(receiveValue: observer)
    }
}

public final class ScarecrowNetworkConnectivityProvider: ScarecrowConnectivityProviding, @unchecked Sendable {
    private let lock = NSLock()
    private let monitor = NWPathMonitor()
    private let monitorQueue = DispatchQueue(label: "com.zerodelta.scarecrow.connectivity")
    private let subject = CurrentValueSubject<Bool, Never>(false)
    private var connected = false

    public init() {
        monitor.pathUpdateHandler = { [weak self] path in
            guard let self else { return }
            let value = path.status == .satisfied
            lock.withLock { connected = value }
            subject.send(value)
        }
        monitor.start(queue: monitorQueue)
    }

    deinit { monitor.cancel() }

    public var isConnected: Bool { lock.withLock { connected } }

    public func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable {
        subject.removeDuplicates().sink(receiveValue: observer)
    }
}

public struct ScarecrowOutboxStatus: Equatable, Sendable {
    public enum State: String, Equatable, Sendable {
        case idle
        case journaling
        case publishing
        case retrying
        case offline
        case error
    }

    public let state: State
    public let message: String
    public let pendingCount: Int
    public let publishedCount: Int
    public let acknowledgedCount: Int
    public let activeSessionID: String?

    public init(
        state: State = .idle,
        message: String = "Idle",
        pendingCount: Int = 0,
        publishedCount: Int = 0,
        acknowledgedCount: Int = 0,
        activeSessionID: String? = nil
    ) {
        self.state = state
        self.message = message
        self.pendingCount = pendingCount
        self.publishedCount = publishedCount
        self.acknowledgedCount = acknowledgedCount
        self.activeSessionID = activeSessionID
    }
}
