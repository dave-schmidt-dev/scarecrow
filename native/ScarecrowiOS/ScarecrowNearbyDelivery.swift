import Foundation
import ScarecrowShared

/// Nearby-only live composition cannot publish or fetch receipts through iCloud.
/// Legacy integrations opt into the existing direct-first cloud fallback.
public enum ScarecrowDeliveryPolicy: Sendable {
    case nearbyOnly
    case legacyCloudFallback

    var allowsCloud: Bool { self == .legacyCloudFallback }
}

final class ScarecrowProgressTracker: @unchecked Sendable {
    private let lock = NSLock()
    private var highestFraction = 0.0
    private var acceptsDirectProgress = true

    func observeAndForwardIfActive(
        _ progress: ScarecrowProgress,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)?
    ) {
        lock.withLock {
            guard acceptsDirectProgress else { return }
            highestFraction = max(highestFraction, progress.fraction)
            onProgress?(progress)
        }
    }

    func beginFallback() -> Double {
        lock.withLock {
            acceptsDirectProgress = false
            return highestFraction
        }
    }
}

