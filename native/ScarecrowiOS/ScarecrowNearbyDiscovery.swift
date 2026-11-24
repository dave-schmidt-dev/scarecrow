@preconcurrency import Foundation
import Network
import ScarecrowShared

public protocol ScarecrowNearbyEndpointDiscovering: Sendable {
    func discoverTransferEndpoint(
        timeout: TimeInterval,
        onStatus: @Sendable @escaping (String) -> Void
    ) async throws -> NWEndpoint
}

public final class ScarecrowBonjourTransferDiscovery: ScarecrowNearbyEndpointDiscovering, @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.discovery")

    public init() {}

    public func discoverTransferEndpoint(
        timeout: TimeInterval = 8,
        onStatus: @Sendable @escaping (String) -> Void
    ) async throws -> NWEndpoint {
        onStatus("Looking for the paired Mac on the local network")
        return try await ScarecrowNearbyCancellation.run { cancellation in
            try await withCheckedThrowingContinuation { continuation in
                    let browser = NWBrowser(
                        for: .bonjour(type: ScarecrowNearbyConstants.transferServiceType, domain: nil),
                        using: ScarecrowNearbyParameters.transfer())
                    final class State: @unchecked Sendable {
                        let lock = NSLock()
                        var finished = false
                        var browser: NWBrowser?
                    }
                    let state = State()
                    state.browser = browser
                    let deadline = DispatchWorkItem {
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            browser.cancel()
                            continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("discovery timed out"))
                        }
                    }
                    cancellation.onCancel {
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            deadline.cancel()
                            browser.cancel()
                            continuation.resume(throwing: CancellationError())
                        }
                    }
                    browser.stateUpdateHandler = { browserState in
                        if case .failed = browserState {
                            let shouldResume = state.lock.withLock {
                                guard !state.finished else { return false }
                                state.finished = true
                                return true
                            }
                            if shouldResume {
                                deadline.cancel()
                                browser.cancel()
                                continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("discovery failed"))
                            }
                        }
                    }
                    browser.browseResultsChangedHandler = { results, _ in
                        guard let endpoint = results.first?.endpoint else { return }
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            deadline.cancel()
                            browser.cancel()
                            continuation.resume(returning: endpoint)
                        }
                    }
                    browser.start(queue: queue)
                    queue.asyncAfter(deadline: .now() + max(1, timeout), execute: deadline)
            }
        }
    }
}
