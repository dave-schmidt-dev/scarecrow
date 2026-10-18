import Foundation

/// Network callbacks ignore Swift cancellation, so a cancelled send would
/// hold its delivery lease until a timeout. This cancels the registered
/// network objects when the task is cancelled instead.
final class ScarecrowNearbyCancellation: @unchecked Sendable {
    private let lock = NSLock()
    private var isCancelled = false
    private var actions: [@Sendable () -> Void] = []

    /// Registers `action`, or runs it at once if cancellation already happened.
    func onCancel(_ action: @escaping @Sendable () -> Void) {
        let runNow = lock.withLock { () -> Bool in
            if isCancelled { return true }
            actions.append(action)
            return false
        }
        if runNow { action() }
    }

    func cancel() {
        let pending = lock.withLock { () -> [@Sendable () -> Void] in
            isCancelled = true
            defer { actions.removeAll() }
            return actions
        }
        pending.forEach { $0() }
    }

    /// Runs `operation` with cancellation wired to its network objects. A
    /// cancelled attempt reports CancellationError, not the network error the
    /// cancellation caused.
    static func run<T: Sendable>(
        _ operation: (ScarecrowNearbyCancellation) async throws -> T
    ) async throws -> T {
        let cancellation = ScarecrowNearbyCancellation()
        do {
            return try await withTaskCancellationHandler {
                try await operation(cancellation)
            } onCancel: {
                cancellation.cancel()
            }
        } catch {
            if Task.isCancelled { throw CancellationError() }
            throw error
        }
    }
}
