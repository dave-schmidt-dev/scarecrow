import AVFoundation
import XCTest

/// `AVAudioCaptureEngine` says of itself that it is "deliberately thin and
/// branch-free" because it is "the only part of the iOS client that a simulator
/// cannot honestly exercise", and that "if logic accumulates here, it
/// accumulates in the one place no test can reach."
///
/// Two decisions had accumulated there anyway: which `CaptureEvent` an
/// interruption notification means, and whether a route change is a
/// discontinuity.  Neither needs an audio device to decide — they are functions
/// of a dictionary and of two strings — so the untestable part was the file they
/// were sitting in, not the decisions themselves.
///
/// These tests cover both halves: the decisions directly, and separately the
/// fact that the notifications actually reach them.  The second half is not
/// redundant.  A pure function can be perfectly tested and never called, and an
/// observer that was never installed produces no events — which is spelled
/// exactly like a notification that correctly produced none.
final class AVAudioCaptureEngineTests: XCTestCase {
    private var center: NotificationCenter!
    private var engine: AVAudioCaptureEngine!
    private var events: [CaptureEvent] = []

    override func setUp() {
        super.setUp()
        // A private centre rather than `.default`: with `.default` this suite
        // would be listening to the whole process, and a real route change
        // arriving from the system mid-test is a failure nobody could
        // reproduce.  One test below deliberately uses `.default` anyway,
        // because that is the wiring production depends on.
        center = NotificationCenter()
        engine = AVAudioCaptureEngine(notificationCenter: center)
        events = []
        engine.onEvent = { [weak self] event in self?.events.append(event) }
    }

    override func tearDown() {
        engine = nil
        center = nil
        super.tearDown()
    }

    // MARK: - What a route change means

    func testARouteChangeWhileNothingIsBeingCapturedIsNotADiscontinuity() {
        // `start()` sets the category and activates the session, and both of
        // those post a route change.  Reporting them describes this class's own
        // configuration call as if the user had pulled a plug — and the event
        // means "capture continuity broke", which is a claim about a capture
        // that has not begun.
        center.post(name: AVAudioSession.routeChangeNotification, object: nil)

        XCTAssertEqual(events, [], "a route change before capture reported a break in it")

        // The engine really was listening; the silence above is a decision, not
        // a disconnected observer.  Without this the test passes just as well
        // for an engine that ignores every notification it is sent.
        center.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue]
        )
        XCTAssertEqual(events, [.interruptionBegan], "the engine was not listening at all")
    }

    func testANewMicrophoneMidCaptureIsADiscontinuity() {
        XCTAssertEqual(
            AVAudioCaptureEngine.routeChangeEvent(
                previousInputUID: "built-in", currentInputUID: "usb-interface", isCapturing: true),
            .routeChanged(inputChanged: true)
        )
    }

    func testHeadphonesComingOutMidCaptureIsNotANewMicrophone() {
        // The distinction the event exists for: the output changed, the input
        // did not, and the audio being recorded never stopped.
        XCTAssertEqual(
            AVAudioCaptureEngine.routeChangeEvent(
                previousInputUID: "built-in", currentInputUID: "built-in", isCapturing: true),
            .routeChanged(inputChanged: false)
        )
    }

    func testARouteWithNoInputOnEitherSideIsNotAChangeOfInput() {
        // Both nil is the shape a simulator with no input device produces.  It
        // has to mean "unchanged" rather than "changed", or every route change
        // on such a device is a phantom discontinuity.
        XCTAssertEqual(
            AVAudioCaptureEngine.routeChangeEvent(
                previousInputUID: nil, currentInputUID: nil, isCapturing: true),
            .routeChanged(inputChanged: false)
        )
    }

    func testAnInputAppearingWhereThereWasNoneIsAChange() {
        XCTAssertEqual(
            AVAudioCaptureEngine.routeChangeEvent(
                previousInputUID: nil, currentInputUID: "built-in", isCapturing: true),
            .routeChanged(inputChanged: true)
        )
    }

    func testNotCapturingSuppressesEvenAGenuineInputChange() {
        // The suppression is about capture, not about whether the route moved.
        // Stated separately from the notification test above so that a fix
        // which only special-cased "no input on either side" cannot pass.
        XCTAssertNil(
            AVAudioCaptureEngine.routeChangeEvent(
                previousInputUID: "built-in", currentInputUID: "usb-interface", isCapturing: false)
        )
    }

    // MARK: - What an interruption means

    func testAnInterruptionThatBeganIsReportedAsBeginning() {
        center.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue]
        )
        XCTAssertEqual(events, [.interruptionBegan])
    }

    func testTheEndOfAnInterruptionCarriesTheSystemsPermissionToResume() {
        center.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [
                AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.ended.rawValue,
                AVAudioSessionInterruptionOptionKey: AVAudioSession.InterruptionOptions.shouldResume.rawValue,
            ]
        )
        XCTAssertEqual(events, [.interruptionEnded(shouldResume: true)])
    }

    func testAnInterruptionThatEndedWithoutPermissionDoesNotInventIt() {
        // Absent options must read as "do not resume".  The system's permission
        // is not advisory — resuming without it fails silently — so the
        // direction of this default is the difference between a session that
        // stops and one that believes it is recording nothing.
        center.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.ended.rawValue]
        )
        XCTAssertEqual(events, [.interruptionEnded(shouldResume: false)])
    }

    func testAnInterruptionWithNoTypeIsNotReportedAsEitherKind() {
        center.post(name: AVAudioSession.interruptionNotification, object: nil, userInfo: nil)
        XCTAssertEqual(events, [], "a notification with no type was given one")

        // Same reason as the route-change case: without a control, this test
        // cannot tell "correctly declined" from "never received anything".
        center.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue]
        )
        XCTAssertEqual(events, [.interruptionBegan], "the engine was not listening at all")
    }

    func testAnUnrecognisedInterruptionTypeIsNotTreatedAsAKindWeKnow() {
        // A value that is present and unreadable, as distinct from the absent
        // key above.  It kills a different mutant: defaulting the failed
        // `rawValue:` to `.began` would stop a capture on a notification whose
        // meaning this version does not know.
        //
        // Not a test of `@unknown default` -- that arm needs an interruption
        // type a future SDK adds and is unreachable from here.
        XCTAssertNil(AVAudioCaptureEngine.interruptionEvent(from: [
            AVAudioSessionInterruptionTypeKey: UInt(99),
        ]))
    }

    // MARK: - Media services

    func testAMediaServicesResetIsReported() {
        center.post(name: AVAudioSession.mediaServicesWereResetNotification, object: nil)
        XCTAssertEqual(events, [.mediaServicesWereReset])
    }

    // MARK: - The wiring production actually uses

    func testTheDefaultInitialiserListensToTheProcessWideCentre() {
        // Every test above uses an injected centre, so all of them would pass
        // for an engine that never touched `NotificationCenter.default` — which
        // is the only centre the system posts to.  This is the one test that
        // fails if the default argument is wrong.
        let production = AVAudioCaptureEngine()
        var received: [CaptureEvent] = []
        production.onEvent = { received.append($0) }

        NotificationCenter.default.post(
            name: AVAudioSession.interruptionNotification,
            object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue]
        )

        XCTAssertEqual(received, [.interruptionBegan])
    }
}
