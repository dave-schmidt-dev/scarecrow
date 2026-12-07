import AppKit
import CryptoKit
import Foundation
import UserNotifications

/// Unique key for a wrap-up reason fired within one recording session.
public struct ScarecrowAgendaWrapUpKey: Hashable, Sendable {
    public let sessionID: String
    public let reason: String

    public init(sessionID: String, reason: String) {
        self.sessionID = sessionID
        self.reason = reason
    }
}

/// Payload for a local macOS wrap-up notification.
public struct ScarecrowAgendaNotification: Equatable, Sendable {
    public static let defaultTitle = "Priority agenda items not covered"

    public let sessionID: String
    public let reason: String
    public let title: String
    public let body: String

    public init(
        sessionID: String,
        reason: String,
        title: String = ScarecrowAgendaNotification.defaultTitle,
        body: String
    ) {
        self.sessionID = sessionID
        self.reason = reason
        self.title = title
        self.body = body
    }
}

/// Requests notification authorization and posts wrap-up notifications.
@MainActor
public protocol ScarecrowAgendaNotifying: AnyObject {
    func requestAuthorizationIfNeeded()
    func notifyWrapUp(_ notification: ScarecrowAgendaNotification)
}

/// Thin wrapper over `UNUserNotificationCenter` for deterministic unit testing.
@MainActor
protocol ScarecrowUserNotificationCentering: AnyObject {
    func currentAuthorizationStatus() async -> UNAuthorizationStatus
    func requestNotificationAuthorization(options: UNAuthorizationOptions) async throws -> Bool
    func addNotificationRequest(_ request: UNNotificationRequest) async throws
}

extension UNUserNotificationCenter: ScarecrowUserNotificationCentering {
    func currentAuthorizationStatus() async -> UNAuthorizationStatus {
        await notificationSettings().authorizationStatus
    }

    func requestNotificationAuthorization(options: UNAuthorizationOptions) async throws -> Bool {
        try await requestAuthorization(options: options)
    }

    func addNotificationRequest(_ request: UNNotificationRequest) async throws {
        try await add(request)
    }
}

/// No-op notifier used by default under XCTest when no fake is injected.
@MainActor
public final class NoOpScarecrowAgendaNotifier: ScarecrowAgendaNotifying {
    public init() {}

    public func requestAuthorizationIfNeeded() {}

    public func notifyWrapUp(_ notification: ScarecrowAgendaNotification) {}
}

/// Posts at most one local macOS notification per `(session, reason)` when Scarecrow is not frontmost.
@MainActor
public final class LiveScarecrowAgendaNotifier: ScarecrowAgendaNotifying {
    private let centerProvider: @MainActor () -> (any ScarecrowUserNotificationCentering)?
    private let isAppFrontmost: @MainActor () -> Bool
    private(set) var hasRequestedAuthorization = false
    private(set) var isAuthorizationDenied = false
    private var postedKeys: Set<ScarecrowAgendaWrapUpKey> = []

    public convenience init() {
        self.init(
            centerProvider: {
                guard Bundle.main.bundleIdentifier != nil else { return nil }
                return UNUserNotificationCenter.current()
            },
            isAppFrontmost: { NSApp?.isActive == true }
        )
    }

    init(
        centerProvider: @escaping @MainActor () -> (any ScarecrowUserNotificationCentering)?,
        isAppFrontmost: @escaping @MainActor () -> Bool = { NSApp?.isActive == true }
    ) {
        self.centerProvider = centerProvider
        self.isAppFrontmost = isAppFrontmost
    }

    public func requestAuthorizationIfNeeded() {
        Task { @MainActor [weak self] in
            _ = await self?.performRequestAuthorizationIfNeeded()
        }
    }

    @discardableResult
    func performRequestAuthorizationIfNeeded() async -> Bool {
        guard !isAuthorizationDenied, !hasRequestedAuthorization else {
            return !isAuthorizationDenied
        }
        guard let center = centerProvider() else { return false }
        let status = await center.currentAuthorizationStatus()
        switch status {
        case .authorized, .provisional:
            hasRequestedAuthorization = true
            return true
        case .denied:
            hasRequestedAuthorization = true
            isAuthorizationDenied = true
            return false
        case .notDetermined:
            hasRequestedAuthorization = true
            let granted = (try? await center.requestNotificationAuthorization(options: [.alert, .sound])) ?? false
            isAuthorizationDenied = !granted
            return granted
        @unknown default:
            hasRequestedAuthorization = true
            isAuthorizationDenied = true
            return false
        }
    }

    public func notifyWrapUp(_ notification: ScarecrowAgendaNotification) {
        let frontmost = isAppFrontmost()
        Task { @MainActor [weak self] in
            await self?.performNotifyWrapUp(notification, wasFrontmostAtFire: frontmost)
        }
    }

    func performNotifyWrapUp(
        _ notification: ScarecrowAgendaNotification,
        wasFrontmostAtFire: Bool? = nil
    ) async {
        guard !notification.sessionID.isEmpty,
              !notification.reason.isEmpty,
              !notification.body.isEmpty else { return }

        let key = ScarecrowAgendaWrapUpKey(sessionID: notification.sessionID, reason: notification.reason)
        guard postedKeys.insert(key).inserted else { return }

        let frontmost = wasFrontmostAtFire ?? isAppFrontmost()
        guard !frontmost, !isAuthorizationDenied else { return }
        guard let center = centerProvider() else { return }

        let status = await center.currentAuthorizationStatus()
        switch status {
        case .authorized, .provisional:
            break
        case .denied:
            isAuthorizationDenied = true
            return
        case .notDetermined:
            // A priority item added mid-recording, or a start-time prompt left
            // unanswered, arrives here: ask now instead of dropping the notice.
            let granted = (try? await center.requestNotificationAuthorization(options: [.alert, .sound])) ?? false
            hasRequestedAuthorization = true
            isAuthorizationDenied = !granted
            guard granted else { return }
        @unknown default:
            return
        }

        let content = UNMutableNotificationContent()
        content.title = notification.title
        content.body = notification.body
        content.sound = .default

        let request = UNNotificationRequest(
            identifier: Self.requestIdentifier(sessionID: notification.sessionID, reason: notification.reason),
            content: content,
            trigger: nil
        )
        try? await center.addNotificationRequest(request)
    }

    static func requestIdentifier(sessionID: String, reason: String) -> String {
        let digest = SHA256.hash(data: Data("\(sessionID)\0\(reason)".utf8))
        let hex = digest.prefix(8).map { String(format: "%02x", $0) }.joined()
        return "scarecrow.agenda.wrapup.\(hex)"
    }
}
