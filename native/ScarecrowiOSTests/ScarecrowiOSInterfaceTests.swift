import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@_spi(Testing) import ScarecrowiOS

@MainActor
extension ScarecrowiOSTests {
    func testNearbyRefreshExposesStoredPeerNameAndLegacyPairState() throws {
        let namedSuite = "scarecrow-ios-named-pair-\(UUID().uuidString)"
        let namedDefaults = try XCTUnwrap(UserDefaults(suiteName: namedSuite))
        defer { namedDefaults.removePersistentDomain(forName: namedSuite) }
        let namedKeychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: namedDefaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let namedPair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerDisplayName: "Studio Mac",
            peerPublicIdentity: identity.publicKeyRaw)
        try namedKeychain.savePair(namedPair)
        defer { try? namedKeychain.removePair(namedPair.pairID) }
        XCTAssertEqual(try namedKeychain.selectedPair(), namedPair)
        let namedModel = ScarecrowiOSNearbyViewModel(
            keychain: namedKeychain, defaults: namedDefaults, defaultDisplayName: "iPhone")
        XCTAssertEqual(namedModel.peerDisplayName, "Studio Mac")
        XCTAssertEqual(namedModel.peerInstallID, identity.installID)

        let legacySuite = "scarecrow-ios-legacy-pair-\(UUID().uuidString)"
        let legacyDefaults = try XCTUnwrap(UserDefaults(suiteName: legacySuite))
        defer { legacyDefaults.removePersistentDomain(forName: legacySuite) }
        let legacyKeychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: legacyDefaults,
            useVolatileStore: true)
        let legacyPair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        try legacyKeychain.savePair(legacyPair)
        defer { try? legacyKeychain.removePair(legacyPair.pairID) }
        let legacyModel = ScarecrowiOSNearbyViewModel(
            keychain: legacyKeychain, defaults: legacyDefaults, defaultDisplayName: "iPhone")
        XCTAssertNil(legacyModel.peerDisplayName)
        XCTAssertEqual(namedModel.state, .paired)
        XCTAssertEqual(legacyModel.state, .paired)
        XCTAssertEqual(namedModel.status, "Paired. Send recordings when your Mac is nearby.")
        XCTAssertEqual(legacyModel.status, namedModel.status)
    }

    func testLocalDisplayNamePersistsAndIsForwardedToPairing() async throws {
        let suiteName = "scarecrow-ios-local-name-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let keychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: defaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let pair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        let client = PairingClient(pair: pair)
        let model = ScarecrowiOSNearbyViewModel(
            keychain: keychain,
            defaults: defaults,
            client: client,
            defaultDisplayName: "iPhone")
        model.setLocalDisplayName("  Owner\u{202E}’s iPhone  ")
        XCTAssertEqual(model.localDisplayName, "Owner’s iPhone")
        XCTAssertEqual(
            defaults.string(forKey: ScarecrowiOSNearbyViewModel.localDisplayNameDefaultsKey),
            "Owner’s iPhone")

        let restored = ScarecrowiOSNearbyViewModel(
            keychain: keychain,
            defaults: defaults,
            client: client,
            defaultDisplayName: "Generic iPhone")
        XCTAssertEqual(restored.localDisplayName, "Owner’s iPhone")
        restored.startPairing()
        for _ in 0..<20 where client.receivedDisplayName == nil { await Task.yield() }
        XCTAssertEqual(client.receivedDisplayName, "Owner’s iPhone")
    }

    func testFieldSignalVisibleFixturesCoverEveryRequiredState() {
        let expected: [ScarecrowDesign.FieldSignalState] = [
            .idle, .recording, .paused, .processing,
            .pending, .degraded, .interrupted, .error,
        ]

        XCTAssertEqual(ScarecrowDesign.fieldSignalFixtures, expected)
        XCTAssertEqual(expected.map(\.label), [
            "IDLE", "RECORDING", "PAUSED", "PROCESSING",
            "PENDING", "DEGRADED", "INTERRUPTED", "ERROR",
        ])
        for state in ScarecrowDesign.fieldSignalFixtures {
            XCTAssertFalse(state.label.isEmpty)
            XCTAssertFalse(state.title.isEmpty)
            XCTAssertFalse(state.defaultDetail.isEmpty)
            XCTAssertEqual(state.label, state.rawValue.uppercased())
        }
    }

    func testIOSRootNavigationExposesOnlyCaptureRecordingsAndSettings() {
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases,
            [.capture, .recordings, .settings])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.sharedDestination),
            [.capture, .recordings, .settings])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.navigationIdentifier),
            ["scarecrow.nav.capture", "scarecrow.nav.recordings", "scarecrow.nav.settings"])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.pageIdentifier),
            ["scarecrow.page.capture", "scarecrow.page.recordings", "scarecrow.page.settings"])
        XCTAssertTrue(ScarecrowiOSRootDestination.allCases.allSatisfy { !$0.symbolName.isEmpty })
        XCTAssertEqual(
            ScarecrowiOSSettingsSurface.allCases.map(\.accessibilityIdentifier),
            ["scarecrow.settings.access", "scarecrow.settings.nearbyTransfer"])
    }

    func testSharedDestinationMetadataDescribesAllCrossPlatformSurfaces() {
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.title),
            ["Capture", "Recordings", "Settings"])
        XCTAssertTrue(ScarecrowDesign.Destination.allCases.allSatisfy { !$0.symbolName.isEmpty })
    }

    func testIOSSettingsRendersTheSharedThreeCardContractInOrder() {
        XCTAssertEqual(
            ScarecrowiOSContentView.settingsCards.map(\.title),
            ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowiOSContentView.settingsCards.count, 3)
    }

    func testIdleCaptureGuideLeavesTheViewportWhenCaptureStarts() {
        XCTAssertTrue(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .idle))
        XCTAssertFalse(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .recording))
        XCTAssertFalse(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .failure(message: "Capture failed")))
    }

    func testIdleCaptureGuideUsesViewportFillingResponsiveLargeType() throws {
        let sourceURL = try XCTUnwrap(
            Bundle(for: Self.self).url(forResource: "ScarecrowiOSContentView", withExtension: "swift"))
        let source = try String(contentsOf: sourceURL, encoding: .utf8)

        XCTAssertTrue(source.contains("@ScaledMetric(relativeTo: .largeTitle)"))
        XCTAssertTrue(source.contains("GeometryReader { geometry in"))
        XCTAssertTrue(source.contains("geometry.size.width * 0.16"))
        XCTAssertTrue(source.contains(".frame(maxWidth: .infinity, maxHeight: .infinity)"))
    }

    func testStartPolicyRejectsDuplicateStartsAndStaleAnimationCompletion() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)

        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline)), [
            .beginCollapseAnimation(attempt: 1),
            .scheduleWatchdog(attempt: 1),
        ])
        XCTAssertTrue(policy.isPending)
        XCTAssertEqual(policy.currentAttempt, 1)
        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline)), [])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 99)), [])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 1)), [
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 1)), [])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyReduceMotionHandsOffWithoutAnimation() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)

        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: true, watchdogDeadline: deadline)), [
            .collapseImmediately,
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyWatchdogOnlyRecoversItsCurrentAttemptBeforeDeadline() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)
        _ = policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline))

        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 0, now: deadline.addingTimeInterval(-1))), [])
        XCTAssertTrue(policy.isPending)
        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 1, now: deadline.addingTimeInterval(-1))), [
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)

        _ = policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline))
        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 2, now: deadline)), [])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyDoesNotStartWhenRecorderHandoffFindsCaptureActive() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)
        _ = policy.handle(.startTapped(reduceMotion: true, watchdogDeadline: deadline))

        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: false)), [])
        XCTAssertFalse(policy.isPending)
    }
}
