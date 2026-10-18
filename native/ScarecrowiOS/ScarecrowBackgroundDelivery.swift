import Foundation
import ScarecrowShared
import UIKit

/// Extra execution time for a send that is in flight when the app leaves the
/// foreground. Injected so tests can observe begin/end pairing.
@MainActor
public protocol ScarecrowBackgroundTasking: AnyObject {
    /// Returns nil when the system grants no extra time.
    func beginTask(named name: String, expirationHandler: @escaping @MainActor () -> Void) -> Int?
    func endTask(_ identifier: Int)
}

@MainActor
public final class LiveScarecrowBackgroundTasks: ScarecrowBackgroundTasking {
    public init() {}

    public func beginTask(named name: String, expirationHandler: @escaping @MainActor () -> Void) -> Int? {
        let identifier = UIApplication.shared.beginBackgroundTask(withName: name) {
            MainActor.assumeIsolated { expirationHandler() }
        }
        return identifier == .invalid ? nil : identifier.rawValue
    }

    public func endTask(_ identifier: Int) {
        UIApplication.shared.endBackgroundTask(UIBackgroundTaskIdentifier(rawValue: identifier))
    }
}

/// Inert stand-in for tests and the XCTest host.
@MainActor
public final class ScarecrowNoBackgroundTasks: ScarecrowBackgroundTasking {
    public init() {}
    public func beginTask(named name: String, expirationHandler: @escaping @MainActor () -> Void) -> Int? { nil }
    public func endTask(_ identifier: Int) {}
}

public extension ScarecrowBackgroundTasking {
    /// Runs one send under a background task. The task ends exactly once:
    /// after success, failure or cancellation, or at expiration, which also
    /// cancels the send. A cancelled send leaves the package retryable.
    func runDelivery<T: Sendable>(
        named name: String,
        _ work: @escaping @MainActor () async throws -> T
    ) async throws -> T {
        let operation = Task { @MainActor in try await work() }
        let ending = ScarecrowBackgroundTaskEnding()
        ending.identifier = beginTask(named: name) { [weak self] in
            operation.cancel()
            if let identifier = ending.identifier {
                ending.identifier = nil
                self?.endTask(identifier)
            }
        }
        defer {
            if let identifier = ending.identifier {
                ending.identifier = nil
                endTask(identifier)
            }
        }
        return try await withTaskCancellationHandler {
            try await operation.value
        } onCancel: {
            operation.cancel()
        }
    }
}

/// Holds the background task identifier until it is ended exactly once.
@MainActor
final class ScarecrowBackgroundTaskEnding {
    var identifier: Int?
}

/// Selection and stop rules for draining pending recordings to the Mac.
public enum ScarecrowPendingDelivery {
    /// Rows that can be sent now, oldest first so the queue drains in order.
    public static func eligibleSessionIDs(in recordings: [ScarecrowRecordingCatalogItem]) -> [String] {
        recordings
            .filter { $0.enabledActions.contains(.sendToMac) || $0.enabledActions.contains(.retryToMac) }
            .sorted { $0.createdAt < $1.createdAt }
            .map(\.sessionID)
    }

    /// A transport failure means the Mac is not reachable, so the rest of the
    /// queue would only time out the same way. Per-recording faults continue.
    public static func stopsDrain(after error: Error) -> Bool {
        if error is CancellationError { return true }
        guard let nearby = error as? ScarecrowNearbyError else { return false }
        return nearby.failureDisposition == .retryableIO
    }
}
