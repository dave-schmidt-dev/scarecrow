import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Headless layout check of the Voices card (never ordered on screen).
@MainActor
final class ScarecrowVoicesRenderTests: XCTestCase {
    func testUnavailableCardRendersAtNormalAndNarrowWidths() throws {
        for width in [720, 380] {
            let view = ScarecrowVoicesSettingsHost(bridge: UnavailableBridge(), capabilities: [])
            let host = NSHostingView(rootView: view)
            host.frame = NSRect(x: 0, y: 0, width: width, height: 200)
            host.appearance = NSAppearance(named: .darkAqua)
            host.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(host.fittingSize.height, 0)
            XCTAssertLessThanOrEqual(host.fittingSize.width, CGFloat(width) + 1)
        }
    }
}

@MainActor
private final class UnavailableBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        .init(requestID: requestID, command: name, ok: false, state: "idle", errorCode: "unavailable", error: "unavailable")
    }
}
