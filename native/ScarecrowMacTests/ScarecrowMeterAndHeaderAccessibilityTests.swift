import AppKit
import Foundation
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Never connects and never answers: the mounted tree is all these tests read.
@MainActor
private final class MeterHeaderBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
}

/// Audit round 2 section A leftovers: meters speak their level, section titles
/// are headings, and the gain gauge widens with larger text.
@MainActor
final class ScarecrowMeterAndHeaderAccessibilityTests: XCTestCase {
    private typealias AX = ScarecrowHostingAccessibility

    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let host: NSView
    }

    func testMeterValueNamesTheBandTheLadderShows() {
        typealias Meter = ScarecrowMacLevelMeterBehavior
        XCTAssertEqual(Meter.accessibilityValue(0.8, muted: true), "Muted")
        XCTAssertEqual(Meter.accessibilityValue(0), "Silent")
        XCTAssertEqual(Meter.accessibilityValue(0.06), "Normal")
        XCTAssertEqual(Meter.accessibilityValue(0.20), "Normal")
        XCTAssertEqual(Meter.accessibilityValue(0.55), "Loud")
        XCTAssertEqual(Meter.accessibilityValue(1), "Clipping")
        // The spoken band changes exactly where the segment colors change.
        for lit in 1...Meter.segmentCount {
            let top = Double(lit) / Double(Meter.segmentCount)
            let level = pow(top - 0.001, 2)
            XCTAssertEqual(Meter.litSegments(level), lit)
            let expected = top > Meter.clipFraction ? "Clipping"
                : top > Meter.cautionFraction ? "Loud" : "Normal"
            XCTAssertEqual(Meter.accessibilityValue(level), expected, "\(lit) lit")
        }
    }

    func testGaugeGrowsOnlyAboveTheDefaultTextSize() {
        typealias Meter = ScarecrowMacLevelMeterBehavior
        XCTAssertEqual(Meter.gaugeScale(textScale: ScarecrowMacTextSize.standard.scaleFactor), 1)
        XCTAssertEqual(Meter.gaugeScale(textScale: ScarecrowMacTextSize.defaultChoice.scaleFactor), 1)
        XCTAssertEqual(Meter.gaugeScale(textScale: ScarecrowMacTextSize.extraLarge.scaleFactor),
                       1.4 / 1.2, accuracy: 0.0001)
    }

    func testMountedMetersSpeakTheirLevelAndFitTheirLabelAtEveryTextSize() async throws {
        AX.enable(for: self)
        for choice in ScarecrowMacTextSize.allCases {
            let mounted = try mount(.capture, textSize: choice, width: 1280)
            mounted.model.telemetry.update(micLevel: 0.20, systemLevel: 1)
            await AX.drain(mounted.host)

            let micLevel = await AX.element("meter-mic-level", in: mounted.host)
            let systemLevel = await AX.element("meter-system-level", in: mounted.host)
            let mic = try XCTUnwrap(micLevel, "\(choice.title): mic level element")
            let system = try XCTUnwrap(systemLevel, "\(choice.title): system level element")
            XCTAssertEqual(AX.value(mic, "accessibilityLabel") as? String, "Mic level")
            // VoiceOver speaks an indicator's value description, not its number.
            for (element, band) in [(mic, "Normal"), (system, "Clipping")] {
                let role = AX.value(element, "accessibilityRole") as? String
                XCTAssertTrue(["AXProgressIndicator", "AXLevelIndicator"].contains(role ?? ""),
                              "\(choice.title): meter role \(role ?? "nil")")
                XCTAssertEqual(AX.value(element, "accessibilityValueDescription") as? String, band,
                               choice.title)
            }

            // The ladder shares its width with the gain label above it, so that
            // width is the room the widest label ("System · Normal" plus the
            // chevron) must fit in.
            let room = try XCTUnwrap(AX.frame(of: system, in: mounted.host)).width
            let scale = choice.scaleFactor
            let label = ("System · Normal" as NSString).size(withAttributes: [
                .font: ScarecrowFont.system(.body, design: .default, weight: .semibold).nsFont(scale: scale),
            ]).width
            let needed = ceil(label) + ScarecrowDesign.Spacing.xs + ScarecrowFont.caption2.pointSize(scale: scale)
            XCTAssertLessThanOrEqual(needed, room, "\(choice.title): gain label needs \(needed), has \(room)")
            let expected = ScarecrowMacLevelMeterBehavior.gaugeWidth
                * ScarecrowMacLevelMeterBehavior.gaugeScale(textScale: scale)
            XCTAssertEqual(room, expected, accuracy: 1, choice.title)
        }
    }

    /// The widened gauges must not push Start or a meter out of a narrow window.
    func testExtraLargeGaugesKeepRingAndMetersInsideANarrowHost() async throws {
        AX.enable(for: self)
        let mounted = try mount(.capture, textSize: .extraLarge, width: 760, summaryCollapsed: true)
        await AX.drain(mounted.host)
        for identifier in ["scarecrow.captureRing", "meter-mic-level", "meter-system-level"] {
            let found = await AX.element(identifier, in: mounted.host)
            let element = try XCTUnwrap(found, "\(identifier) must render")
            let rect = try XCTUnwrap(AX.frame(of: element, in: mounted.host))
            XCTAssertTrue(mounted.host.bounds.insetBy(dx: -0.5, dy: -0.5).contains(rect),
                          "\(identifier) \(rect) leaves \(mounted.host.bounds)")
        }
    }

    func testSettingsSectionTitlesAreHeadings() async throws {
        AX.enable(for: self)
        let mounted = try mount(.settings, textSize: .defaultChoice, width: 1280)
        await AX.drain(mounted.host)
        let appearance = await heading(labelled: "Appearance", in: mounted.host)
        let appearanceElement = try XCTUnwrap(appearance, "Appearance must render")
        XCTAssertEqual(AX.value(appearanceElement, "accessibilityRole") as? String, "AXHeading",
            "Appearance: role=\(AX.value(appearanceElement, "accessibilityRole") as? String ?? "nil")")

        let recordingsTask = await AX.element(
            ScarecrowSettingsSection.recordings.navigationIdentifier, in: mounted.host)
        let recordingsButton = try XCTUnwrap(
            recordingsTask, "The Recordings task must be reachable")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(recordingsButton) ?? false)
        await AX.drain(mounted.host)
        let recordings = await heading(
            labelled: ScarecrowDesign.SettingsCard.recordings.title, in: mounted.host)
        let recordingsElement = try XCTUnwrap(recordings, "Recordings must render")
        XCTAssertEqual(AX.value(recordingsElement, "accessibilityRole") as? String, "AXHeading",
            "Recordings: role=\(AX.value(recordingsElement, "accessibilityRole") as? String ?? "nil")")
        let staleAppearance = await heading(
            labelled: "Appearance", in: mounted.host, timeout: 0.3)
        XCTAssertNil(staleAppearance, "Only the selected task's pane is composed")
    }

    /// The first heading whose label or value is exactly `title`.
    private func heading(labelled title: String, in host: NSView, timeout: TimeInterval = 15) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            await AX.drain(host, duration: 0.05)
            if let found = AX.elements(in: host).first(where: {
                AX.value($0, "accessibilityRole") as? String == "AXHeading"
                    && (AX.value($0, "accessibilityLabel") as? String == title
                        || AX.value($0, "accessibilityValue") as? String == title)
            }) { return found }
        } while Date() < deadline
        return nil
    }

    private func mount(_ destination: ScarecrowDesign.Destination, textSize: ScarecrowMacTextSize,
                       width: CGFloat, summaryCollapsed: Bool = false) throws -> Mounted {
        let suite = "ScarecrowMeterHeader.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(textSize.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
        defaults.set(summaryCollapsed, forKey: "ScarecrowMacLiveSummaryCollapsed")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: MeterHeaderBridge(), microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(),
                                          source: "synthetic meter and header")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: recordings,
            initialDestination: destination)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: width, height: 1400)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                              backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return Mounted(model: model, host: host)
    }
}
