import AppKit
@testable import ScarecrowMac
import SwiftUI
import XCTest

@MainActor
final class ScarecrowEnrichmentMountedTests: XCTestCase {
    func testSettingsAndReferencesRenderAtNarrowWidthWithoutOpeningURLs() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = EnrichmentTestBridge()
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "catalog_read":
                var raw = EnrichmentFixture.configuration(); raw["entries"] = []; raw["next_cursor"] = NSNull(); return raw
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot()
            default: return EnrichmentFixture.configuration()
            }
        }
        let settings = ScarecrowEnrichmentConfigurationModel(); settings.configure(bridge: bridge)
        let references = ScarecrowEnrichmentModel(); references.configure(bridge: bridge); references.select(address: "recording")
        let deadline = Date().addingTimeInterval(3)
        while (settings.configuration == nil || references.items.isEmpty) && Date() < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        for width in [360, 600] {
            let host = NSHostingView(rootView: AnyView(VStack {
                ScarecrowEnrichmentSettingsSection(model: settings)
                ScarecrowReferencesSection(model: references)
            }.padding()))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 700)
            let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false; window.contentView = host
            await ScarecrowHostingAccessibility.drain(host, duration: 0.15)
            let text = ScarecrowHostingAccessibility.elements(in: host).flatMap { element in
                ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                    ScarecrowHostingAccessibility.value(element, $0) as? String
                }
            }.joined(separator: "\n")
            XCTAssertTrue(text.contains("Suggest catalog references"))
            XCTAssertTrue(text.contains("Owner street reference"))
            XCTAssertTrue(text.contains("https://example.test/street"))
            XCTAssertEqual(bridge.calls.filter { $0["action"] as? String == "accept" }.count, 0)
            window.contentView = nil; window.close()
        }
    }
}
