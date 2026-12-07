import UserNotifications
import XCTest
@testable import ScarecrowMac

@MainActor
private final class PermissionCenter: ScarecrowUserNotificationCentering {
    var status: UNAuthorizationStatus = .notDetermined
    let grant: Bool
    var authorizationRequests = 0
    var added: [UNNotificationRequest] = []

    init(grant: Bool) { self.grant = grant }

    func currentAuthorizationStatus() async -> UNAuthorizationStatus { status }

    func requestNotificationAuthorization(options: UNAuthorizationOptions) async throws -> Bool {
        authorizationRequests += 1
        status = grant ? .authorized : .denied
        return grant
    }

    func addNotificationRequest(_ request: UNNotificationRequest) async throws { added.append(request) }
}

/// A wrap-up that arrives before the owner was ever asked for permission (a
/// priority item added mid-recording) must ask then, not drop the notification.
@MainActor
final class ScarecrowAgendaNotifierPermissionTests: XCTestCase {
    private let payload = ScarecrowAgendaNotification(sessionID: "s1", reason: "planned_end", body: "Budget")

    func testUndeterminedPermissionIsRequestedAtWrapUpAndThenPosts() async {
        let center = PermissionCenter(grant: true)
        let notifier = LiveScarecrowAgendaNotifier(centerProvider: { center }, isAppFrontmost: { false })

        await notifier.performNotifyWrapUp(payload, wasFrontmostAtFire: false)

        XCTAssertEqual(center.authorizationRequests, 1)
        XCTAssertEqual(center.added.map(\.content.body), ["Budget"])
    }

    func testRefusedPermissionAtWrapUpPostsNothingAndStopsAsking() async {
        let center = PermissionCenter(grant: false)
        let notifier = LiveScarecrowAgendaNotifier(centerProvider: { center }, isAppFrontmost: { false })

        await notifier.performNotifyWrapUp(payload, wasFrontmostAtFire: false)
        await notifier.performNotifyWrapUp(
            ScarecrowAgendaNotification(sessionID: "s1", reason: "closing_cue", body: "Budget"),
            wasFrontmostAtFire: false
        )

        XCTAssertEqual(center.authorizationRequests, 1)
        XCTAssertTrue(center.added.isEmpty)
    }
}
