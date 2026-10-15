import Foundation
import XCTest
@testable import ScarecrowMac

/// Synthetic held Start acknowledgements; no devices, model, or GUI host.
@MainActor
final class ScarecrowArchiveModelAdmissionTests: XCTestCase {
    func testStartDrainKeepsMainActorResponsiveAndBusyFailureVisible() async {
        let bridge = CaptureFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .idle
        model.start()
        await bridge.dispatched(0)
        XCTAssertEqual(bridge.calls[0].name, "start")
        XCTAssertTrue(model.isStarting)
        XCTAssertEqual(model.status, "Preparing recording resources…")
        let progress = expectation(description: "MainActor advances during archive drain")
        Task { @MainActor in
            model.telemetry.update(micLevel: 0.4, systemLevel: nil, elapsed: nil, wordCount: nil)
            progress.fulfill()
        }
        await fulfillment(of: [progress], timeout: 0.5)
        XCTAssertEqual(model.micLevel, 0.4)
        bridge.finish(0, error: NSError(domain: "SyntheticArchiveBusy", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "Archive resources are busy; try Record again"]))
        await bridge.completed(0)
        // Resume the command task after the bridge continuation completes.
        await Task.yield()
        XCTAssertFalse(model.isStarting)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertEqual(model.runtimeState, .idle)
    }
}
