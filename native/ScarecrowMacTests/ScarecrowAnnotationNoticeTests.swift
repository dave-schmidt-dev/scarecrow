import Foundation
import XCTest
@testable @_spi(Testing) import ScarecrowMac

@MainActor
final class ScarecrowAnnotationNoticeTests: XCTestCase {
    private func recordingModel(clearDelay: Duration) -> ScarecrowLocalRecorderViewModel {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        model.annotationNoticeClearDelay = clearDelay
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: 0.4, systemLevel: 0.7, elapsed: 12, decision: nil, wordCount: 1))
        return model
    }

    private func waitUntil(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<300 where !condition() {
            try? await Task.sleep(for: .milliseconds(10))
        }
    }

    func testSuccessNoticeClearsAfterTheDelay() async {
        let model = recordingModel(clearDelay: .milliseconds(50))
        model.createAnnotation(.name, text: "Weekly sync")
        await waitUntil { model.annotationNotice != nil }
        XCTAssertEqual(model.annotationNotice, "Name saved.")
        XCTAssertFalse(model.annotationNoticeIsError)
        await waitUntil { model.annotationNotice == nil }
        XCTAssertNil(model.annotationNotice)
    }

    func testNewerNoticeCancelsThePendingClear() async {
        let model = recordingModel(clearDelay: .milliseconds(300))
        model.showAnnotationSuccessNotice("First saved.")
        try? await Task.sleep(for: .milliseconds(200))
        model.showAnnotationSuccessNotice("Second saved.")
        try? await Task.sleep(for: .milliseconds(200))
        // The first clear would have fired by now had it not been cancelled.
        XCTAssertEqual(model.annotationNotice, "Second saved.")
        await waitUntil { model.annotationNotice == nil }
        XCTAssertNil(model.annotationNotice)
    }

    func testErrorNoticeIsNotClearedByAPendingSuccessClear() async {
        let model = recordingModel(clearDelay: .milliseconds(50))
        model.showAnnotationSuccessNotice("Name saved.")
        model.annotationNoticeIsError = true
        model.annotationNotice = "Couldn’t save notes."
        try? await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.annotationNotice, "Couldn’t save notes.")
    }
}
