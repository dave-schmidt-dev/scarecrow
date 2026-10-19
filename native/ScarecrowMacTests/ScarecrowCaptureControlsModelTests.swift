import Combine
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// The capture controls live in a child model; the recorder view model forwards them and relays
/// the child's change notifications so views observing only the view model still redraw.
@MainActor
final class ScarecrowCaptureControlsModelTests: XCTestCase {
    private final class Counter { var value = 0 }

    func testChildMutationsInvalidateTheViewModel() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        let counter = Counter()
        let subscription = model.objectWillChange.sink { _ in counter.value += 1 }
        defer { subscription.cancel() }

        model.captureControls.captureNotice = "Synthetic notice"
        XCTAssertEqual(counter.value, 1, "A published child property must fire the view model's objectWillChange")
        model.captureControls.showsAudioControls = true
        model.captureControls.isLoadingCapturePreferences = true
        model.captureControls.captureSnapshot = try CaptureFakeBridge.snapshot()
        model.captureControls.captureIntent = .init(routingMode: .include)
        model.captureControls.pendingInputID = 8
        XCTAssertEqual(counter.value, 6)

        XCTAssertEqual(model.captureNotice, "Synthetic notice")
        XCTAssertTrue(model.showsAudioControls)
        XCTAssertTrue(model.isLoadingCapturePreferences)
        XCTAssertEqual(model.captureSnapshot?.activeDeviceID, 7)
        XCTAssertEqual(model.captureIntent.routingMode, .include)
        XCTAssertEqual(model.pendingInputID, 8)
    }

    func testViewModelForwardersWriteThroughToTheChild() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        let counter = Counter()
        let subscription = model.objectWillChange.sink { _ in counter.value += 1 }
        defer { subscription.cancel() }

        model.showsAudioControls = true
        model.pendingMicMute = true
        XCTAssertTrue(model.captureControls.showsAudioControls)
        XCTAssertEqual(model.captureControls.pendingMicMute, true)
        XCTAssertEqual(counter.value, 2, "A forwarded write must notify once, not once per layer")

        model.queuedCaptureEdit = .init(micGain: .high)
        model.captureRefreshRequired = true
        XCTAssertEqual(model.captureControls.queuedCaptureEdit, .init(micGain: .high))
        XCTAssertTrue(model.captureControls.captureRefreshRequired)
        XCTAssertEqual(counter.value, 2, "Unpublished engine state stays silent, as it was on the view model")
    }

    func testChildReadsRecorderStateThroughItsInjectedHost() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        XCTAssertTrue(model.captureControls.host === model)
        XCTAssertTrue(model.captureControls.supportsCapturePreferences)
        model.connectionState = .disconnected
        XCTAssertFalse(model.captureControls.supportsCapturePreferences)
        model.connectionState = .connected
        model.capabilities = []
        XCTAssertFalse(model.captureControls.supportsCapturePreferences)
    }
}
