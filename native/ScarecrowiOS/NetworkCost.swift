import Foundation
import Network

/// Whether the current path costs the user money.
///
/// Feeds `SessionUploader`'s cellular byte count, whose whole purpose is to let
/// a user see what a transfer spent.  `NWPathMonitor` delivers updates on its
/// own queue, so the answer is cached behind a lock and read synchronously —
/// the uploader asks in the middle of a transfer and cannot await.
///
/// **The default before any update arrives is `true`, and that direction is
/// chosen.**  A monitor that has not yet reported leaves the app not knowing
/// what it is on; assuming Wi-Fi would under-count cellular bytes, and an
/// under-count is invisible — the user sees a smaller number and has no way to
/// tell it is wrong.  An over-count is visible and can be questioned.  Between a
/// silent error and a loud one, this reports the loud one.
public final class NetworkCost: @unchecked Sendable {
    public static let shared = NetworkCost()

    /// Non-private so a test can hold one that no monitor has ever updated.
    init() {}

    private let lock = NSLock()
    private var expensive = true
    private let monitor = NWPathMonitor()
    private var started = false

    /// Idempotent: called from the composition root, and safe if that happens
    /// more than once.
    public func start(queue: DispatchQueue = DispatchQueue(label: "scarecrow.netcost")) {
        lock.lock()
        guard !started else { return lock.unlock() }
        started = true
        lock.unlock()

        monitor.pathUpdateHandler = { [weak self] path in
            self?.update(isExpensive: path.isExpensive || path.isConstrained)
        }
        monitor.start(queue: queue)
    }

    /// Separate from the handler so the caching, which is the part with a bug in
    /// it if there is one, can be driven without an `NWPath` — a type tests
    /// cannot construct.
    func update(isExpensive: Bool) {
        lock.lock()
        expensive = isExpensive
        lock.unlock()
    }

    public var isExpensive: Bool {
        lock.lock()
        defer { lock.unlock() }
        return expensive
    }
}
