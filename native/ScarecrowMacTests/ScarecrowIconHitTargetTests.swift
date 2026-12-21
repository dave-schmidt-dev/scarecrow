import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// CLEAR-MAC-6: icon-only removal actions keep the shared 44-point hit area, and each
/// Participants row stays one accessibility group holding its name, side and removal controls.
/// The sidebar toggle is measured on the mounted root in `ScarecrowCaptureControlsLayoutTests`.
@MainActor
final class ScarecrowIconHitTargetTests: XCTestCase {
    private let minimum = CGFloat(ScarecrowDesign.Metrics.minimumHitTarget)

    func testParticipantRemovalHitAreaAndRowGrouping() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let rows = ScarecrowParticipantRows(rows: [
            .init(name: "Ada", side: .mic), .init(name: "Grace", side: .system)])
        let host = mount(ScarecrowParticipantRowsEditor(rows: .constant(rows), enabled: true))
        await ScarecrowHostingAccessibility.drain(host)

        for number in 1...2 {
            let rowRect = try await rect("scarecrow.participants.row.\(number)", in: host)
            let remove = try await rect("scarecrow.participants.remove.\(number)", in: host)
            XCTAssertGreaterThanOrEqual(remove.width, minimum - 0.5, "Remove participant \(number): \(remove)")
            XCTAssertGreaterThanOrEqual(remove.height, minimum - 0.5, "Remove participant \(number): \(remove)")
            for control in ["name", "side", "remove"] {
                let child = try await rect("scarecrow.participants.\(control).\(number)", in: host)
                XCTAssertTrue(rowRect.insetBy(dx: -1, dy: -1).contains(child),
                              "Row \(number) \(rowRect) must contain its \(control) control \(child)")
            }
        }
        let first = try await rect("scarecrow.participants.row.1", in: host)
        let second = try await rect("scarecrow.participants.row.2", in: host)
        XCTAssertFalse(first.intersects(second.insetBy(dx: 0, dy: 1)), "Rows \(first) and \(second) overlap")
    }

    /// The Participants popover leaves about 348 points; every role title must fit beside the field.
    func testOrganizationRoleShowsEveryTitleAtPopoverWidth() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let font = NSFont.systemFont(ofSize: NSFont.systemFontSize)
        for size in [ScarecrowMacTextSize.standard, .extraLarge] {
            for role in ScarecrowOrganizationRole.allCases {
                var rows = ScarecrowParticipantRows(rows: [.init(name: "Ada", side: .mic)])
                rows.setOrganizationRole(role, for: rows.rows[0].id)
                let host = mount(ScarecrowParticipantRowsEditor(rows: .constant(rows), enabled: true, organizationEnabled: true)
                    .frame(width: 348)
                    .environment(\.scarecrowTextScale, size.scaleFactor))
                await ScarecrowHostingAccessibility.drain(host)

                let picker = try await rect("scarecrow.participants.role.1", in: host)
                let row = try await rect("scarecrow.participants.row.1", in: host)
                let title = (role.title as NSString).size(withAttributes: [.font: font]).width
                XCTAssertGreaterThanOrEqual(picker.width, title + 24, "\(size) \(role): \(picker) in \(row)")
                XCTAssertTrue(row.insetBy(dx: -1, dy: -1).contains(picker), "\(size) \(role): \(picker) outside \(row)")
            }
        }
    }

    func testReviewTaskRemovalHitArea() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = LandingBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        addTeardownBlock { @MainActor in model.disconnect() }
        try bridge.emit("decision_request", state: "processing", [
            "request_id": "synthetic-hit-target-review", "kind": "summary",
            "prompt": "Review the synthetic summary", "options": ["accept", "edit"],
            "context": ["summary": LandingWire.summaryText,
                        "tasks": [["text": "synthetic task", "owner": NSNull(), "source": "explicit"]]]
                as [String: Any]])
        let request = try XCTUnwrap(model.pendingDecision, "The review request must be pending")
        let host = mount(ScarecrowReviewPage(model: model, request: request))
        await ScarecrowHostingAccessibility.drain(host)

        let remove = try await rect("scarecrow.review.remove-task", in: host)
        XCTAssertGreaterThanOrEqual(remove.width, minimum - 0.5, "Remove task \(remove)")
        XCTAssertGreaterThanOrEqual(remove.height, minimum - 0.5, "Remove task \(remove)")
    }

    // MARK: Harness

    private func mount(_ view: some View) -> NSView {
        let root = view
            .padding(ScarecrowDesign.Spacing.m)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .background(Color.scarecrowBackground)
        let host = NSHostingView(rootView: AnyView(root))
        host.sizingOptions = []
        host.frame = NSRect(x: 0, y: 0, width: 760, height: 720)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }
        return host
    }

    private func rect(_ identifier: String, in host: NSView) async throws -> CGRect {
        let found = await ScarecrowHostingAccessibility.element(identifier, in: host)
        let element = try XCTUnwrap(found, "\(identifier) must be in the accessibility tree")
        return try XCTUnwrap(ScarecrowHostingAccessibility.frame(of: element, in: host), "\(identifier) has no frame")
    }
}
