import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class SessionModelTests: XCTestCase {
    func testInitialReadinessAndIdleTransition() {
        let model = SessionModel()

        XCTAssertEqual(model.phase, .ready)
        XCTAssertTrue(model.canStart)
        XCTAssertEqual(model.status.message, "Ready to start a session")

        model.markIdle()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertTrue(model.canStart)
        XCTAssertEqual(model.status.severity, .success)
    }

    func testRecordingPauseResumeAndStopTransitions() {
        let model = SessionModel()

        model.startRecording()
        XCTAssertEqual(model.phase, .recording)
        XCTAssertTrue(model.canPause)
        XCTAssertTrue(model.canStop)

        model.pauseRecording()
        XCTAssertEqual(model.phase, .paused)
        XCTAssertTrue(model.canResume)

        model.resumeRecording()
        XCTAssertEqual(model.phase, .recording)

        model.stopRecording()
        XCTAssertEqual(model.phase, .postprocessing)
        XCTAssertEqual(model.status.progress, 0)
    }

    func testDegradedStateExposesRecoveryAndReturnsToIdle() {
        let model = SessionModel()
        model.startRecording()

        model.markDegraded("Bridge unavailable")

        XCTAssertEqual(model.phase, .degraded)
        XCTAssertTrue(model.canRecover)
        XCTAssertTrue(model.canStop)
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable")
        XCTAssertEqual(model.status.severity, .failure)

        model.recover()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertFalse(model.canRecover)
        XCTAssertNil(model.recoveryMessage)
    }

    func testPostProcessingProgressIsBoundedAndVisible() {
        let model = SessionModel()
        model.beginPostProcessing()
        model.updatePostProcessing(progress: 1.5, message: "Summarizing")

        XCTAssertEqual(model.phase, .postprocessing)
        XCTAssertEqual(model.status.progress, 1)
        XCTAssertEqual(model.status.message, "Summarizing")

        model.finishPostProcessing()
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.status.progress, 1)
    }

    func testAccessibilityIdentifiersCoverReachableControlsAndStatus() {
        let identifiers = [
            SessionAccessibilityID.start,
            SessionAccessibilityID.pause,
            SessionAccessibilityID.resume,
            SessionAccessibilityID.stop,
            SessionAccessibilityID.recover,
            SessionAccessibilityID.recoveryMessage,
            SessionAccessibilityID.phase,
            SessionAccessibilityID.status,
            SessionAccessibilityID.progress,
            SessionAccessibilityID.menuStatus,
            SessionAccessibilityID.menuRecord,
            SessionAccessibilityID.menuPause,
            SessionAccessibilityID.menuResume,
            SessionAccessibilityID.menuStop,
            SessionAccessibilityID.recordingsDirectory
        ]

        XCTAssertEqual(identifiers.count, Set(identifiers).count)
        XCTAssertTrue(identifiers.allSatisfy { $0.hasPrefix("session-") || $0.hasPrefix("menu-") || $0.hasPrefix("settings-") })
    }

    /// A degraded session can still be worth post-processing — the audio is on
    /// disk whatever went wrong upstream — and `beginPostProcessing()` allows
    /// it. Doing so shuts the only door that clears `recoveryMessage`, because
    /// `recover()` guards on `canRecover` and that is false outside `.degraded`.
    /// The failure this pins is silent and outlives the session: an idle,
    /// healthy shell still showing a yellow warning label about a session that
    /// finished.
    func testRecoveryMessageDoesNotSurviveIntoACompletedSession() {
        let model = SessionModel()
        model.startRecording()
        model.markDegraded("Bridge unavailable")

        model.beginPostProcessing()
        XCTAssertFalse(model.canRecover, "recover() is unreachable once post-processing starts")
        model.recover()
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable", "and it is a no-op, not a clear")

        model.finishPostProcessing()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage, "a completed session must not report a stale failure")

        // Dropping the banner must not buy silence about the failure. If this
        // asserted only `recoveryMessage == nil`, deleting the message on the
        // way out would pass — trading a stale warning for a false all-clear.
        XCTAssertEqual(model.status.severity, .warning)
        XCTAssertTrue(
            model.status.message.contains("Bridge unavailable"),
            "the completion must still name what failed, got: \(model.status.message)"
        )
    }

    /// The clean case, so the warning above cannot be reached by reporting
    /// every completed session as a failure.
    func testAnUndegradedSessionStillCompletesAsASuccess() {
        let model = SessionModel()
        model.startRecording()
        model.stopRecording()
        model.finishPostProcessing()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage)
        XCTAssertEqual(model.status.severity, .success)
        XCTAssertEqual(model.status.message, "Session complete")
    }

    /// `updateStatus` already refuses to overwrite an unacknowledged failure and
    /// says so in a comment. `markIdle` is the same door with no guard on it.
    func testMarkIdleCannotPaperOverAnUnacknowledgedFailure() {
        let model = SessionModel()
        model.startRecording()
        model.markDegraded("Bridge unavailable")

        model.markIdle()

        XCTAssertEqual(model.phase, .degraded, "a routine transition must not clear a failure")
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable")
        XCTAssertTrue(model.canRecover, "recover() is still the way out")

        model.recover()
        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage)
    }

    // MARK: - Rendered state

    /// Builds a model in `phase`, and fails rather than returning the wrong one.
    /// A helper that silently produced the wrong state would make every
    /// assertion below a statement about something else.
    private func model(in phase: SessionPhase) -> SessionModel {
        let model = SessionModel()
        switch phase {
        case .ready:
            break
        case .idle:
            model.markIdle()
        case .recording:
            model.startRecording()
        case .paused:
            model.startRecording()
            model.pauseRecording()
        case .degraded:
            model.startRecording()
            model.markDegraded("Bridge unavailable")
        case .postprocessing:
            model.startRecording()
            model.stopRecording()
        }
        XCTAssertEqual(model.phase, phase, "helper built the wrong phase")
        return model
    }

    /// Raw pixels, not a TIFF or PNG wrapper, so the comparison is about what
    /// was drawn and not about container metadata.
    private func renderedPixels(_ model: SessionModel) -> Data? {
        let renderer = ImageRenderer(content: SessionView(model: model))
        renderer.scale = 1
        guard let image = renderer.cgImage, let pixels = image.dataProvider?.data else {
            return nil
        }
        return pixels as Data
    }

    /// Snapshot coverage for the six shell states: each one renders, and none of
    /// them renders as another.
    ///
    /// This is deliberately the weaker of the two view assertions. `SessionView`
    /// draws the phase badge, the status message and sometimes a recovery label,
    /// so two phases differ for more than one reason and this test cannot say
    /// which. What it does catch is a view that stopped consulting the phase at
    /// all, and a phase that fails to render — neither of which the state-machine
    /// tests can see, because they never build a view.
    /// `testEveryPhaseHasItsOwnLabelAndSymbol` is where the precision lives.
    func testEveryPhaseRendersAndNoTwoPhasesRenderAlike() {
        var renders: [SessionPhase: Data] = [:]

        for phase in SessionPhase.allCases {
            guard let pixels = renderedPixels(model(in: phase)) else {
                XCTFail("\(phase) did not render")
                continue
            }
            XCTAssertFalse(pixels.isEmpty, "\(phase) rendered an empty image")
            renders[phase] = pixels
        }

        XCTAssertEqual(renders.count, SessionPhase.allCases.count)
        for (phase, pixels) in renders {
            for (other, otherPixels) in renders where other != phase {
                XCTAssertNotEqual(
                    pixels,
                    otherPixels,
                    "\(phase) and \(other) render identically"
                )
            }
        }
    }

    /// The badge is the one element whose entire job is to show the phase, so
    /// it is rendered alone. Found by mutation: hard-coding
    /// `Label("Scarecrow", systemImage: "circle")` survived both tests above,
    /// because `SessionView` also draws a per-phase status message and a
    /// per-phase control row and stayed distinct without the badge.
    func testTheStatusBadgeActuallyConsultsThePhase() {
        var renders: [SessionPhase: Data] = [:]

        for phase in SessionPhase.allCases {
            let renderer = ImageRenderer(content: StatusBadge(model: model(in: phase)))
            renderer.scale = 1
            guard let image = renderer.cgImage, let pixels = image.dataProvider?.data else {
                XCTFail("the badge did not render for \(phase)")
                continue
            }
            renders[phase] = pixels as Data
        }

        XCTAssertEqual(renders.count, SessionPhase.allCases.count)
        for (phase, pixels) in renders {
            for (other, otherPixels) in renders where other != phase {
                XCTAssertNotEqual(
                    pixels,
                    otherPixels,
                    "the badge draws \(phase) and \(other) the same"
                )
            }
        }
    }

    /// The two switches a phase can be rendered wrong by. Driven from
    /// `allCases`, so a seventh phase fails here until it is given a label
    /// rather than inheriting one.
    func testEveryPhaseHasItsOwnLabelAndSymbol() {
        let expected: [SessionPhase: (label: String, symbol: String)] = [
            .ready: ("Ready", "circle"),
            .idle: ("Idle", "circle"),
            .recording: ("Recording", "record.circle"),
            .paused: ("Paused", "pause.circle"),
            .degraded: ("Degraded", "exclamationmark.triangle"),
            .postprocessing: ("Post-processing", "gearshape")
        ]

        XCTAssertEqual(
            expected.count,
            SessionPhase.allCases.count,
            "a phase exists that this table does not describe"
        )

        for phase in SessionPhase.allCases {
            guard let want = expected[phase] else {
                XCTFail("no expectation for \(phase)")
                continue
            }
            XCTAssertEqual(phase.displayName, want.label)
            XCTAssertEqual(phase.systemImage, want.symbol)
        }

        // `.ready` and `.idle` deliberately share a symbol, so distinctness has
        // to be claimed for the labels alone — asserting it over the pairs would
        // pass on a table where every phase drew the same circle.
        let labels = SessionPhase.allCases.map(\.displayName)
        XCTAssertEqual(labels.count, Set(labels).count, "two phases share a label")
    }


    private func renderedPixels(_ view: some View) -> Data? {
        let renderer = ImageRenderer(content: view)
        renderer.scale = 1
        guard let image = renderer.cgImage, let pixels = image.dataProvider?.data
        else { return nil }
        return pixels as Data
    }

    /// The mutant the pairwise-distinctness test above cannot see: a badge that
    /// keeps `phase.displayName` but hard-codes the symbol. Every phase still
    /// renders differently, because the labels already differ, so distinctness
    /// stays satisfied while the symbol is frozen. Isolating the symbol by
    /// pixels needs two phases that share a label, and none do.
    ///
    /// So this compares the badge against a replica of its own body built from
    /// the phase's real symbol. The comparison is an *equality*, which is what
    /// makes it safe: a replica whose modifiers had drifted from the badge's
    /// would fail loudly here rather than quietly satisfying an inequality for
    /// the wrong reason. That failure mode -- an assertion passing because the
    /// two sides differ in some way other than the one under test -- is the
    /// thing this test is shaped to avoid.
    ///
    /// Cost of that shape: the replica duplicates `StatusBadge`'s modifier
    /// chain, so a styling change breaks this test. That is deliberate. It
    /// breaks visibly and is a two-line fix; the alternative is no coverage of
    /// the symbol at all until a UI test target lands under M8.
    func testTheBadgeDrawsThePhasesOwnSymbolAndNotAFrozenOne() {
        for phase in SessionPhase.allCases {
            guard let badge = renderedPixels(StatusBadge(model: model(in: phase)))
            else {
                XCTFail("the badge did not render for \(phase)")
                continue
            }
            let replica = renderedPixels(
                Label(phase.displayName, systemImage: phase.systemImage)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(.quaternary, in: Capsule())
                    .accessibilityIdentifier(SessionAccessibilityID.phase)
            )
            XCTAssertEqual(
                badge,
                replica,
                "the badge for \(phase) does not draw \(phase.systemImage); "
                    + "either it ignores the phase's symbol, or StatusBadge's "
                    + "modifiers changed and this replica needs the same edit"
            )
        }
    }

}
