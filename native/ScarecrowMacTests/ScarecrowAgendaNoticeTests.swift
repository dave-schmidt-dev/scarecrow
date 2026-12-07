import AppKit
import SwiftUI
import UserNotifications
import XCTest
@testable import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
private final class RecordingAgendaNotifier: ScarecrowAgendaNotifying {
    var authorizationRequestCount = 0
    var notifications: [ScarecrowAgendaNotification] = []

    func requestAuthorizationIfNeeded() {
        authorizationRequestCount += 1
    }

    func notifyWrapUp(_ notification: ScarecrowAgendaNotification) {
        notifications.append(notification)
    }
}

@MainActor
private final class MockUserNotificationCenter: ScarecrowUserNotificationCentering {
    var status: UNAuthorizationStatus
    var grantOnRequest: Bool
    var statusChecks = 0
    var authorizationRequests = 0
    var addedRequests: [UNNotificationRequest] = []

    init(status: UNAuthorizationStatus, grantOnRequest: Bool = true) {
        self.status = status
        self.grantOnRequest = grantOnRequest
    }

    func currentAuthorizationStatus() async -> UNAuthorizationStatus {
        statusChecks += 1
        return status
    }

    func requestNotificationAuthorization(options: UNAuthorizationOptions) async throws -> Bool {
        authorizationRequests += 1
        status = grantOnRequest ? .authorized : .denied
        return grantOnRequest
    }

    func addNotificationRequest(_ request: UNNotificationRequest) async throws {
        addedRequests.append(request)
    }
}

private final class NoticeFakePermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { .allowed }
    func requestRecordingPermission() async -> Bool { true }
}

@MainActor
final class ScarecrowAgendaNoticeTests: XCTestCase {
    private func makeModel(
        notifier: RecordingAgendaNotifier = RecordingAgendaNotifier(),
        recording: Bool = true,
        sessionID: String? = "sess_notice_1"
    ) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: AgendaTestBridge(),
            microphonePermission: NoticeFakePermission(),
            agendaStagingDirectory: nil,
            agendaNotifier: notifier
        )
        model.announce = { _ in }
        model.connectionState = .connected
        if recording {
            model.runtimeState = .recording
            if let sessionID { model.annotationSessionID = sessionID }
        }
        return model
    }

    private func makeState(
        sessionID: String = "sess_notice_1",
        revision: Int = 1,
        coverage: String = "on",
        horizonElapsed: Double = 195,
        horizonLagSeconds: Double = 120,
        reasonsFired: [String] = ["time"],
        uncovered: [String]? = nil,
        items: [[String: Any]]? = nil
    ) throws -> ScarecrowAgendaState {
        let resolvedItems = items ?? [[
            "id": "p1",
            "text": "Synthetic priority one",
            "priority": true,
            "manual": NSNull(),
            "state": "not_started",
            "seconds": 0.0,
            "cited_count": 0,
            "evidence": [] as [Any],
        ]]
        let resolvedUncovered = uncovered ?? resolvedItems.compactMap { $0["id"] as? String }
        let payload: [String: Any] = [
            "session_id": sessionID,
            "schema": 1,
            "revision": revision,
            "planned_end": 1800.0,
            "coverage": coverage,
            "horizon_elapsed": horizonElapsed,
            "current_item_id": NSNull(),
            "items": resolvedItems,
            "wrap_up": [
                "reasons_fired": reasonsFired,
                "uncovered": resolvedUncovered,
                "horizon_lag_seconds": horizonLagSeconds,
            ],
        ]
        return try XCTUnwrap(ScarecrowAgendaState.decode(payload))
    }

    private func mountRoot(
        _ model: ScarecrowLocalRecorderViewModel,
        trailingPane: ScarecrowTrailingPane = .summary
    ) throws -> (root: ScarecrowMacContentView, host: NSView, defaults: UserDefaults) {
        let suite = "ScarecrowAgendaNotice.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(trailingPane.rawValue, forKey: ScarecrowTrailingPane.storageKey)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let nearby = ScarecrowMacNearbyViewModel(
            keychain: ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true),
            recordingsDirectory: directory
        )
        let root = ScarecrowMacContentView(
            model: model,
            recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic")))
                return {}
            },
            componentDraftStorage: defaults,
            nearbyModel: nearby,
            initialDestination: .capture
        )
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return (root, host, defaults)
    }

    private func mountView<V: View>(_ view: V, width: CGFloat = 320, height: CGFloat = 520) -> NSView {
        let host = NSHostingView(rootView: AnyView(view))
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }
        return host
    }

    func testFirstEventWithHiddenAgendaCreatesOneBannerOneNotificationAndAnnouncement() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier)
        var announcements: [String] = []
        model.announce = { announcements.append($0) }

        let (_, host, _) = try mountRoot(model, trailingPane: .summary)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(model.isAgendaPaneVisible)

        model.applyAgenda(try makeState())
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertEqual(notifier.notifications.count, 1)
        XCTAssertEqual(model.recorderNotice?.kind, .agendaWrapUp)
        XCTAssertEqual(announcements.count, 1)
        XCTAssertTrue(announcements[0].contains("Synthetic priority one"))

        let banner = await ScarecrowHostingAccessibility.element("scarecrow.agenda.wrapUpBanner", in: host)
        XCTAssertNotNil(banner)
        let genericError = await ScarecrowHostingAccessibility.element(
            "scarecrow.recorder.action-error",
            in: host,
            timeout: 0.2
        )
        XCTAssertNil(genericError)
    }

    func testBannerShowAgendaButtonSelectsAgendaPaneAndClearsBanner() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel()
        let (root, host, defaults) = try mountRoot(model, trailingPane: .summary)
        await ScarecrowHostingAccessibility.drain(host)

        model.applyAgenda(try makeState())
        await ScarecrowHostingAccessibility.drain(host)

        let showAgendaElement = await ScarecrowHostingAccessibility.element(
            "scarecrow.agenda.wrapUpBanner.showAgenda",
            in: host
        )
        let showAgenda = try XCTUnwrap(showAgendaElement)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(showAgenda), true)
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertEqual(defaults.string(forKey: ScarecrowTrailingPane.storageKey), ScarecrowTrailingPane.agenda.rawValue)
        XCTAssertNil(model.recorderNotice)
        XCTAssertNotNil(model.agendaWrapUpWarning)
        XCTAssertEqual(root.selectAgendaFromWrapUpBanner(), .agenda)
    }

    func testSecondEventAndSnapshotWithSameReasonDoNotDuplicateNotification() throws {
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier)
        var announcements: [String] = []
        model.announce = { announcements.append($0) }
        model.setAgendaPaneVisible(false)

        model.applyAgenda(try makeState(revision: 1, reasonsFired: ["time"]))
        model.applyAgenda(try makeState(revision: 2, reasonsFired: ["time"]))
        model.applyAgenda(try makeState(revision: 3, reasonsFired: ["time"]))

        XCTAssertEqual(notifier.notifications.count, 1)
        XCTAssertEqual(announcements.count, 1)
    }

    func testDismissalSuppressesSubsequentSnapshotsForSameSessionAndReason() throws {
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier)
        model.setAgendaPaneVisible(false)

        model.applyAgenda(try makeState(revision: 1, reasonsFired: ["time"]))
        XCTAssertNotNil(model.recorderNotice)
        XCTAssertNotNil(model.agendaWrapUpWarning)

        model.dismissAgendaWrapUpNotice()
        XCTAssertNil(model.recorderNotice)
        XCTAssertNil(model.agendaWrapUpWarning)

        model.applyAgenda(try makeState(revision: 2, reasonsFired: ["time"]))
        XCTAssertNil(model.recorderNotice)
        XCTAssertNil(model.agendaWrapUpWarning)
        XCTAssertEqual(notifier.notifications.count, 1)
    }

    func testSameReasonInNewSessionCreatesNewNoticeAndNotification() throws {
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier, sessionID: "sess_1")
        model.setAgendaPaneVisible(false)

        model.applyAgenda(try makeState(sessionID: "sess_1", revision: 1, reasonsFired: ["time"]))
        XCTAssertEqual(notifier.notifications.count, 1)

        model.annotationSessionID = "sess_2"
        model.agendaSessionChanged(to: "sess_2")
        model.applyAgenda(try makeState(sessionID: "sess_2", revision: 1, reasonsFired: ["time"]))

        XCTAssertEqual(notifier.notifications.count, 2)
        XCTAssertEqual(notifier.notifications.map(\.sessionID), ["sess_1", "sess_2"])
        XCTAssertEqual(model.recorderNotice?.kind, .agendaWrapUp)
        XCTAssertNotNil(model.agendaWrapUpWarning)
    }

    func testAgendaSelectedWithUncomposedTrailingColumnCreatesOneBanner() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier)
        model.reviewTimedOut = true

        let (_, host, _) = try mountRoot(model, trailingPane: .agenda)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(model.isAgendaPaneVisible)

        model.applyAgenda(try makeState(reasonsFired: ["time"]))
        await ScarecrowHostingAccessibility.drain(host)

        let banner = await ScarecrowHostingAccessibility.element("scarecrow.agenda.wrapUpBanner", in: host)
        let genericError = await ScarecrowHostingAccessibility.element(
            "scarecrow.recorder.action-error",
            in: host,
            timeout: 0.2
        )
        XCTAssertEqual(model.recorderNotice?.kind, .agendaWrapUp)
        XCTAssertNotNil(banner)
        XCTAssertNil(genericError)
    }

    func testNotificationBodyContainsItemNamesAndNoTranscriptText() async throws {
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier)
        let secretTranscript = "Synthetic confidential transcript line never notify"
        model.apply(event: ScarecrowBridgeEvent(
            name: "transcript",
            state: nil,
            text: secretTranscript,
            source: "mic",
            micLevel: nil,
            systemLevel: nil,
            elapsed: 45,
            decision: nil
        ))
        model.applyAgenda(try makeState(reasonsFired: ["time"]))

        XCTAssertEqual(notifier.notifications.count, 1)
        let payload = try XCTUnwrap(notifier.notifications.first)
        XCTAssertEqual(payload.title, "Priority agenda items not covered")
        XCTAssertTrue(payload.body.contains("Synthetic priority one"))
        XCTAssertFalse(payload.body.contains(secretTranscript))

        let center = MockUserNotificationCenter(status: .authorized)
        var frontmost = true
        let liveNotifier = LiveScarecrowAgendaNotifier(
            centerProvider: { center },
            isAppFrontmost: { frontmost }
        )
        await liveNotifier.performNotifyWrapUp(payload, wasFrontmostAtFire: true)
        XCTAssertTrue(center.addedRequests.isEmpty)

        frontmost = false
        let backgroundPayload = ScarecrowAgendaNotification(
            sessionID: "sess_bg",
            reason: "time",
            body: payload.body
        )
        await liveNotifier.performNotifyWrapUp(backgroundPayload, wasFrontmostAtFire: false)
        await liveNotifier.performNotifyWrapUp(backgroundPayload, wasFrontmostAtFire: false)
        XCTAssertEqual(center.addedRequests.count, 1)
        XCTAssertEqual(center.addedRequests[0].content.title, "Priority agenda items not covered")
        XCTAssertEqual(center.addedRequests[0].content.body, "Synthetic priority one")
    }

    func testAuthorizationRequestedOnceWithPriorityItemAndDeniedStillShowsPaneWarning() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let notifier = RecordingAgendaNotifier()
        let model = makeModel(notifier: notifier, recording: false, sessionID: nil)

        XCTAssertNotNil(model.addAgendaItem("Non-priority topic", priority: false, id: "np1"))
        model.runtimeState = .recording
        XCTAssertEqual(notifier.authorizationRequestCount, 0)

        model.runtimeState = .idle
        XCTAssertNotNil(model.addAgendaItem("Priority topic", priority: true, id: "p1"))
        model.runtimeState = .recording
        XCTAssertEqual(notifier.authorizationRequestCount, 1)

        model.runtimeState = .idle
        model.runtimeState = .recording
        XCTAssertEqual(notifier.authorizationRequestCount, 1)

        let deniedCenter = MockUserNotificationCenter(status: .notDetermined, grantOnRequest: false)
        let liveNotifier = LiveScarecrowAgendaNotifier(centerProvider: { deniedCenter }, isAppFrontmost: { false })
        let firstGranted = await liveNotifier.performRequestAuthorizationIfNeeded()
        let secondGranted = await liveNotifier.performRequestAuthorizationIfNeeded()
        XCTAssertFalse(firstGranted)
        XCTAssertFalse(secondGranted)
        XCTAssertEqual(deniedCenter.authorizationRequests, 1)

        model.annotationSessionID = "sess_denied"
        model.applyAgenda(try makeState(sessionID: "sess_denied", reasonsFired: ["time"]))
        let host = mountView(ScarecrowAgendaPanel(model: model).background(Color.scarecrowSurface))
        await ScarecrowHostingAccessibility.drain(host)

        let warning = await ScarecrowHostingAccessibility.element("scarecrow.agenda.wrapUpWarning", in: host)
        XCTAssertNotNil(warning)
    }

    func testCoverageOffCopyAndOverThreeItemsAndCollapsedRailWarningGlyph() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel()
        model.applyAgenda(try makeState(
            coverage: "off",
            horizonElapsed: 0,
            horizonLagSeconds: 1500,
            reasonsFired: ["time"],
            uncovered: ["p1"],
            items: [[
                "id": "p1",
                "text": "Synthetic off topic",
                "priority": true,
                "manual": NSNull(),
                "state": "not_started",
                "seconds": 0.0,
                "cited_count": 0,
                "evidence": [] as [Any],
            ]]
        ))

        let paneHost = mountView(ScarecrowAgendaPanel(model: model).background(Color.scarecrowSurface))
        await ScarecrowHostingAccessibility.drain(paneHost)
        let paneStrings = ScarecrowCaptureAXText.strings(in: paneHost).joined(separator: " ")
        XCTAssertTrue(paneStrings.contains("not checked off"), paneStrings)
        XCTAssertFalse(paneStrings.contains("checked through"), paneStrings)

        let fiveItems: [[String: Any]] = (1...5).map { idx in
            [
                "id": "p\(idx)",
                "text": "Topic \(idx)",
                "priority": true,
                "manual": NSNull(),
                "state": "not_started",
                "seconds": 0.0,
                "cited_count": 0,
                "evidence": [] as [Any],
            ]
        }
        let fiveState = try makeState(
            revision: 2,
            coverage: "on",
            horizonElapsed: 195,
            horizonLagSeconds: 120,
            reasonsFired: ["time"],
            uncovered: (1...5).map { "p\($0)" },
            items: fiveItems
        )
        XCTAssertEqual(
            ScarecrowLocalRecorderViewModel.formatAgendaWrapUpWarning(for: fiveState),
            "Topic 1, Topic 2, Topic 3, and 2 more: not discussed, checked through 3:15"
        )

        model.liveSummary = ScarecrowLiveSummary(
            sessionID: "sess_notice_1",
            revision: 2,
            updatedAt: Date(),
            overview: "Synthetic summary"
        )
        model.applyAgenda(fiveState)
        let railHost = mountView(
            ScarecrowLiveSummaryPanel(
                model: model,
                width: ScarecrowMacContentView.liveSummaryRailWidth,
                isCollapsed: true,
                maximumWidth: 520,
                storedWidth: .constant(320),
                captureFocusTarget: FocusState<ScarecrowMacContentView.CaptureFocusTarget?>().projectedValue,
                trailingPaneRawValue: .constant(ScarecrowTrailingPane.summary.rawValue),
                onToggle: {}
            ),
            width: ScarecrowMacContentView.liveSummaryRailWidth
        )
        await ScarecrowHostingAccessibility.drain(railHost)

        let summaryDot = await ScarecrowHostingAccessibility.element(
            "scarecrow.liveSummary.collapsedUpdate",
            in: railHost
        )
        let agendaWarningGlyph = await ScarecrowHostingAccessibility.element(
            "scarecrow.agenda.collapsedWarning",
            in: railHost
        )
        XCTAssertNotNil(summaryDot)
        XCTAssertNotNil(agendaWarningGlyph)
        XCTAssertEqual(
            ScarecrowHostingAccessibility.value(agendaWarningGlyph!, "accessibilityLabel") as? String,
            "Priority agenda items not covered"
        )
    }
}
