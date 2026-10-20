import AppKit
import Foundation
@testable import ScarecrowMac
import SwiftUI
import XCTest

@MainActor
final class ScarecrowPriorContextWiringTests: XCTestCase {
    func testSettingsToggleMountsOnlyAfterPriorContextCapability() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        let host = NSHostingView(rootView: ScarecrowRecordingDefaultsSettingsCard(model: model))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 640, height: 820),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.contentView = nil; window.close() }
        window.contentView = host
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertFalse(hasToggle(in: host))
        model.connectionState = .connected
        model.capabilities = [ScarecrowBridgeFrameParser.priorContextCapability]
        model.priorContextCapabilitiesChanged(model.capabilities)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(hasToggle(in: host))

        model.connectionState = .disconnected
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(hasToggle(in: host))
    }

    private func hasToggle(in host: NSHostingView<ScarecrowRecordingDefaultsSettingsCard>) -> Bool {
        ScarecrowHostingAccessibility.elements(in: host).contains { element in
            ScarecrowHostingAccessibility.value(element, "accessibilityIdentifier") as? String
                == "scarecrow.settings.priorContext.suggest"
        }
    }
}
