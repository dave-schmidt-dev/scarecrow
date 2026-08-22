import SwiftUI
import XCTest
@testable import ScarecrowMac

extension View {
    /// This view's body, or nil if it has none to give.
    ///
    /// SwiftUI's primitives (`Text`, `Button`, `Image`) declare `Body == Never`
    /// and trap with "body was called on a primitive View" if it is accessed.
    /// The guard is a type comparison rather than a cast because the trap is a
    /// fatalError, not a throw -- there is nothing to catch.
    fileprivate var probeBody: Any? { Body.self == Never.self ? nil : body }
}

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

    /// The lower half of the same clamp. The case above passes 1.5 and gets 1,
    /// which leaves `max(progress, 0)` free to be deleted with nothing
    /// noticing: no test had ever passed a negative. `ProgressView(value:)`
    /// takes the value against its total, so a negative renders as a bar that
    /// un-fills itself part way through a run.
    func testProgressBelowZeroIsClampedRatherThanPassedThrough() {
        let model = SessionModel()
        model.beginPostProcessing()
        model.updatePostProcessing(progress: -0.5, message: "Summarizing")

        XCTAssertEqual(model.status.progress, 0)
        XCTAssertEqual(model.phase, .postprocessing)
    }

    /// `updatePostProcessing` guards on the phase, and every call to it in this
    /// file is preceded by `beginPostProcessing()` -- so the guard had only
    /// ever been observed letting calls *through*. Its rejection is the half
    /// that matters: `SessionView` renders the progress bar on
    /// `if let progress = model.status.progress` and never consults the phase,
    /// so without the guard a live recording grows a post-processing bar.
    func testPostProcessingUpdatesAreIgnoredWhileRecording() {
        let model = SessionModel()
        model.startRecording()
        XCTAssertNil(model.status.progress, "a recording session has no progress to report")

        model.updatePostProcessing(progress: 0.5, message: "Summarizing")

        XCTAssertEqual(model.phase, .recording, "the update must not move the session")
        XCTAssertNil(model.status.progress, "and must not give it a progress bar")
        XCTAssertFalse(
            model.status.message.contains("Summarizing"),
            "nor relabel it, got: \(model.status.message)"
        )
    }

    /// The same unobserved guard on the more expensive door. Without it,
    /// `finishPostProcessing()` called from `.recording` sends a session that
    /// is still recording straight to `.idle` and reports "Session complete" --
    /// a running recording described to the user as finished, with the start
    /// control offered again.
    func testFinishingIsIgnoredWhileRecording() {
        let model = SessionModel()
        model.startRecording()

        model.finishPostProcessing()

        XCTAssertEqual(
            model.phase, .recording,
            "a live session must not be completed out from under itself"
        )
        XCTAssertNotEqual(model.status.message, "Session complete")
        XCTAssertNil(model.status.progress)
    }

    /// The other five guards, which were all deletable in silence. Measured one
    /// mutant per guard against a copy of the project: removing any of
    /// `startRecording`/`pauseRecording`/`resumeRecording`/`stopRecording`'s
    /// `guard can*`, or `updateStatus`'s `guard phase != .degraded`, left every
    /// other case in this file green.
    ///
    /// The `can*` properties are not untested -- but they are tested as
    /// properties, and the reachability cases assert only that the *view* does
    /// not offer the control. "The button is hidden" and "the model refuses the
    /// call" are different claims, and the model is what a menu command, a
    /// keyboard shortcut, or a daemon event reaches without passing through a
    /// button at all.
    ///
    /// Each case is arranged so the call would change something visible if it
    /// went through -- a distinctive status message where the phase alone would
    /// not move -- so passing cannot mean the call was a no-op regardless.
    func testARejectedTransitionChangesNothingObservable() {
        struct Rejection {
            let name: String
            let arrange: () -> SessionModel
            let isBlocked: (SessionModel) -> Bool
            let act: (SessionModel) -> Void
        }

        // `startRecording` and `resumeRecording` both land on `.recording`, so
        // the phase cannot witness them: without its guard each one silently
        // rewrites the status of a session already running.
        func recordingWithADistinctStatus() -> SessionModel {
            let model = SessionModel()
            model.startRecording()
            model.updateStatus("Capturing the standup")
            return model
        }

        let rejections = [
            Rejection(
                name: "startRecording() while already recording",
                arrange: recordingWithADistinctStatus,
                isBlocked: { !$0.canStart },
                act: { $0.startRecording() }
            ),
            Rejection(
                name: "pauseRecording() while idle",
                arrange: {
                    let model = SessionModel()
                    model.markIdle()
                    return model
                },
                isBlocked: { !$0.canPause },
                act: { $0.pauseRecording() }
            ),
            Rejection(
                name: "resumeRecording() while recording",
                arrange: recordingWithADistinctStatus,
                isBlocked: { !$0.canResume },
                act: { $0.resumeRecording() }
            ),
            Rejection(
                name: "stopRecording() before anything started",
                arrange: { SessionModel() },
                isBlocked: { !$0.canStop },
                act: { $0.stopRecording() }
            ),
            Rejection(
                name: "updateStatus() while degraded",
                arrange: {
                    let model = SessionModel()
                    model.startRecording()
                    model.markDegraded("Bridge unavailable")
                    return model
                },
                isBlocked: { $0.phase == .degraded },
                act: { $0.updateStatus("All good") }
            ),
        ]

        for rejection in rejections {
            let model = rejection.arrange()
            XCTAssertTrue(
                rejection.isBlocked(model),
                "\(rejection.name): the arrangement is not actually blocked, so "
                    + "this case would pass whatever the guard did"
            )
            let phase = model.phase
            let status = model.status
            let recoveryMessage = model.recoveryMessage

            rejection.act(model)

            XCTAssertEqual(model.phase, phase, "\(rejection.name) moved the phase")
            XCTAssertEqual(model.status, status, "\(rejection.name) rewrote the status")
            XCTAssertEqual(
                model.recoveryMessage, recoveryMessage,
                "\(rejection.name) touched the recovery message"
            )
        }
    }

    /// `updateStatus` rebuilds the whole `SessionStatus`, and it carries the
    /// old `progress` across by hand. Dropping that argument compiles, reads
    /// like a simplification, and erases the post-processing bar the moment any
    /// routine notice arrives -- the iOS client's route changes and
    /// interruptions are exactly such notices, and they arrive while a session
    /// is finalizing. `SessionView` renders on `status.progress != nil`, so the
    /// bar does not shrink, it vanishes.
    func testARoutineStatusUpdateKeepsThePostProcessingProgress() {
        let model = SessionModel()
        model.beginPostProcessing()
        model.updatePostProcessing(progress: 0.4)

        model.updateStatus("Microphone changed")

        XCTAssertEqual(model.status.progress, 0.4, "the bar must survive a routine notice")
        XCTAssertEqual(model.status.message, "Microphone changed")
        XCTAssertEqual(model.phase, .postprocessing)
    }

    /// And it must carry the caller's severity rather than flattening every
    /// notice to neutral. A route change the user should see is the reason this
    /// method takes a severity at all; hard-coding `.neutral` keeps every
    /// existing case green because the default is already `.neutral`.
    func testAStatusUpdateCarriesTheSeverityItWasGiven() {
        let model = SessionModel()
        model.startRecording()

        model.updateStatus("Switched to the built-in microphone", severity: .warning)

        XCTAssertEqual(model.status.severity, .warning)
        XCTAssertEqual(model.phase, .recording, "a notice is not a phase change")
    }

    /// Pausing is the one state where the app looks alive and is not recording,
    /// so it announces itself as a warning. Nothing observed that: the severity
    /// could be flattened to `.neutral` and every other case stayed green,
    /// leaving a paused session looking like an ordinary running one.
    func testPausingAnnouncesItselfAsAWarningRatherThanANeutralNotice() {
        let model = SessionModel()
        model.startRecording()
        XCTAssertEqual(model.status.severity, .success)

        model.pauseRecording()

        XCTAssertEqual(model.status.severity, .warning)
    }

    // Knowingly not pinned by a mutant-killing case, and not a gap:
    // `startRecording`'s `recoveryMessage = nil`. Removing it leaves every case
    // green, but no test can reach it either, because the state it defends
    // against -- `recoveryMessage != nil && canStart` -- has no construction
    // through the public API. The line stays as a belt on a transition that
    // would otherwise depend on every future caller preserving that argument.
    //
    // That used to be the whole entry, argued in prose right here, which is the
    // weakest form the claim can take: a comment asserting a state is
    // unreachable is checked by exactly nobody the day someone adds a
    // transition, and it would keep asserting it while being wrong. The sweep
    // below is the same argument as a computation.

    /// Walks every state the public API can reach and asserts that none of them
    /// offers Start while a recovery message is still showing.
    ///
    /// This is the executable form of the note above. It is a breadth-first
    /// search over *abstract* states -- the pair (phase, is a recovery message
    /// present) -- where each state is reached by replaying a path of public
    /// calls against a fresh model.
    ///
    /// The abstraction is exact rather than merely convenient, and that is what
    /// makes the walk a proof and not a sample: every guard in `SessionModel`
    /// tests `phase` and nothing else, and every write to `recoveryMessage` is
    /// either an unconditional nil or an unconditional message. So a successor's
    /// pair is a function of its predecessor's pair and the call alone. Nothing
    /// carried in `status` can change which pair comes next, so collapsing
    /// `status` away discards no reachable state -- the search space really is
    /// the 6x2 grid it walks, and running it to a fixpoint really does see
    /// everything.
    ///
    /// Replaying from a fresh model instead of caching one model per state is
    /// what makes the dedup sound: two paths agreeing on the pair are
    /// interchangeable for every question asked here, and re-running the shorter
    /// one is free at this size.
    func testNoReachableStateOffersAStartWhileCarryingARecoveryMessage() {
        struct Call {
            let name: String
            let apply: (SessionModel) -> Void
        }
        // Hand-maintained, and this is the sweep's one soft edge: a public
        // mutator added to `SessionModel` and not added here is invisible to the
        // walk, which would then report a smaller reachable set with nothing to
        // signal it had missed a door. Swift offers no reflection over the
        // methods of a non-`@objc` final class, so there is nothing to derive
        // this list from. Add the call here in the edit that adds it to the
        // model.
        let calls: [Call] = [
            Call(name: "markIdle()") { $0.markIdle() },
            Call(name: "startRecording()") { $0.startRecording() },
            Call(name: "pauseRecording()") { $0.pauseRecording() },
            Call(name: "resumeRecording()") { $0.resumeRecording() },
            Call(name: "stopRecording()") { $0.stopRecording() },
            Call(name: "updateStatus(_:)") { $0.updateStatus("a routine notice") },
            Call(name: "markDegraded(_:)") { $0.markDegraded("the capture device vanished") },
            Call(name: "recover()") { $0.recover() },
            Call(name: "beginPostProcessing()") { $0.beginPostProcessing() },
            Call(name: "updatePostProcessing(progress:)") { $0.updatePostProcessing(progress: 0.5) },
            Call(name: "finishPostProcessing()") { $0.finishPostProcessing() },
        ]

        func replay(_ path: [Int]) -> SessionModel {
            let model = SessionModel()
            for step in path { calls[step].apply(model) }
            return model
        }
        func describe(_ path: [Int]) -> String {
            path.isEmpty
                ? "a fresh SessionModel"
                : path.map { calls[$0].name }.joined(separator: " -> ")
        }

        // `SessionPhase` is Equatable but not Hashable, and widening a model's
        // conformances to suit a test is the wrong direction; its index into
        // `allCases` is a faithful stand-in that costs the model nothing.
        struct State: Hashable {
            let phase: Int
            let carrying: Bool
        }
        func state(of model: SessionModel) -> State {
            State(
                phase: SessionPhase.allCases.firstIndex(of: model.phase) ?? -1,
                carrying: model.recoveryMessage != nil
            )
        }

        var shortestPath: [State: [Int]] = [state(of: SessionModel()): []]
        var frontier: [[Int]] = [[]]
        while !frontier.isEmpty {
            let path = frontier.removeFirst()
            for step in calls.indices {
                let next = path + [step]
                let reached = state(of: replay(next))
                if shortestPath[reached] == nil {
                    shortestPath[reached] = next
                    frontier.append(next)
                }
            }
        }

        for (reached, path) in shortestPath where reached.carrying {
            let model = replay(path)
            XCTAssertFalse(
                model.canStart,
                "\(describe(path)) ends in \(model.phase) still showing a recovery "
                    + "message while offering Start. startRecording() clears "
                    + "recoveryMessage, so taking that door would erase the failure "
                    + "without the user ever acknowledging it -- either close the "
                    + "door, or make the clearing deliberate and pin it with a case."
            )
        }

        let reachedPhases = Set(shortestPath.keys.map(\.phase))
        let unreached = SessionPhase.allCases.enumerated()
            .filter { !reachedPhases.contains($0.offset) }
            .map { "\($0.element)" }
        XCTAssertEqual(
            unreached,
            [],
            "no sequence of public calls enters \(unreached). Either the phase is "
                + "dead and should go, or the call that opens it is missing from "
                + "this sweep's list -- in which case every other verdict here is "
                + "drawn from a smaller state space than the model actually has."
        )

        let carryingPhases = Set(
            shortestPath.keys.filter(\.carrying).map { "\(SessionPhase.allCases[$0.phase])" }
        )
        XCTAssertEqual(
            carryingPhases,
            ["degraded", "postprocessing"],
            "a recovery message now survives into \(carryingPhases), and the note "
                + "above this test describes a narrower model than the one that "
                + "exists. This is a tripwire on that prose, not a rule about which "
                + "phases may carry a message: if the new one is intended, say so "
                + "there and widen this set."
        )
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
    // MARK: - Accessibility identifier attachment
    //
    // `testAccessibilityIdentifiersCoverReachableControlsAndStatus` (above)
    // asserts the constants are unique and correctly prefixed. That is worth
    // keeping and is NOT what these test: it passes unchanged if
    // `ScarecrowViews.swift` attaches none of them, because it only ever looks
    // at the constants, never at a view.
    //
    // These walk the constructed view value instead. `.accessibilityIdentifier`
    // wraps its view in `ModifiedContent<_, AccessibilityAttachmentModifier>`
    // and stores the string inside the modifier, so reflection finds it -- and
    // stops finding it the moment the modifier is deleted. That is attachment
    // observed rather than assumed, without a UI test target.
    //
    // Deliberately not a source grep over ScarecrowViews.swift. A grep proves a
    // line of text exists; it goes green for an identifier attached to a view
    // that was never placed in the hierarchy, or one commented out on the line
    // below. The walk starts at the top-level view a person actually sees, so
    // what it reports is reachability.

    /// Every string reachable from `view`, following nested view bodies.
    ///
    /// The body recursion is what makes this reach the controls at all:
    /// `SessionControls` is `private`, so `@testable` cannot construct it and
    /// there is no way to assert on it directly. Descending through
    /// `SessionView`'s body reaches it anyway, and asserts the stronger
    /// property in passing -- not "this private view carries an identifier" but
    /// "this identifier is reachable from the window".
    private func reachableStrings(_ view: some View) -> Set<String> {
        var found = Set<String>()
        Self.walk(view, depth: 0, into: &found)
        return found
    }

    /// The recursion ceiling, shared by all three walks and by `offers`.
    /// The reasoning behind the number is on `walk` below.
    private static let depthCap = 60

    private static func walk(_ value: Any, depth: Int, into found: inout Set<String>) {
        // Generous, because the cost of being wrong is asymmetric: an
        // identifier sits ~5 levels under its own ModifiedContent, and nesting
        // one view inside another adds several more, so a tight cap truncates
        // and reads as "not attached". An earlier draft capped at 14 and
        // reported exactly that for a view that was fine.
        //
        // Not asserted on, which was tried and reverted: the cap is reached on
        // every ordinary run, because the walk also descends into Combine
        // publishers and layout internals that go deeper than any view
        // structure and can hold no identifier. Failing when it is reached
        // turned all four of these red at once. It bounds recursion; it is not
        // an error condition, and the missing-identifier message below carries
        // the warning instead.
        guard depth <= depthCap else { return }
        if let string = value as? String {
            found.insert(string)
            return
        }
        // Primitives (Text, Button, ...) declare `Body == Never` and trap at
        // runtime if `body` is touched, so the type check has to happen before
        // the access, not inside a `try?`.
        if let view = value as? any View, let body = view.probeBody {
            walk(body, depth: depth + 1, into: &found)
        }
        for child in Mirror(reflecting: value).children {
            walk(child.value, depth: depth + 1, into: &found)
        }
    }

    /// Values of type `T` the view hierarchy holds, **excluding** the model's own.
    ///
    /// The exclusion is the whole point. `SessionView` stores the `SessionModel`,
    /// so an unfiltered walk reaches `status.progress` through the model
    /// reference whatever the view does with it -- a bar hard-coded to zero
    /// would still "find" the right number, and the assertion would be reading
    /// its own input rather than the view's output. Cutting the walk at
    /// `SessionModel` leaves only values the view actually copied into the
    /// hierarchy.
    ///
    /// Separate from `reachableStrings`, which deliberately does *not* cut:
    /// every assertion built on it is either about an accessibility identifier
    /// (a constant that lives in the view, never in the model) or about a string
    /// being absent, and an absence assertion is only made stronger by searching
    /// a wider hierarchy.
    private func reachableValues<T>(_ view: some View, as type: T.Type) -> [T] {
        var found = [T]()
        Self.walkValues(view, depth: 0, into: &found)
        return found
    }

    private static func walkValues<T>(_ value: Any, depth: Int, into found: inout [T]) {
        guard depth <= depthCap else { return }
        if value is SessionModel { return }
        if let match = value as? T {
            found.append(match)
            return
        }
        if let view = value as? any View, let body = view.probeBody {
            walkValues(body, depth: depth + 1, into: &found)
        }
        for child in Mirror(reflecting: value).children {
            walkValues(child.value, depth: depth + 1, into: &found)
        }
    }

    /// The first value of type `T` satisfying `matches`, stopping the walk there.
    ///
    /// Same traversal and same `SessionModel` cutoff as `reachableValues`; the
    /// difference is that it returns as soon as it has an answer. That matters
    /// more than it sounds: walking `SettingsView` to exhaustion reaches the same
    /// handful of bindings along 181,304 distinct paths through SwiftUI's `Form`
    /// internals, and collecting all of them costs about ten seconds. The
    /// identifier test above already pays a similar bill for the same reason.
    ///
    /// Only sound when any match will do. For an absence claim the full walk is
    /// still required -- stopping early cannot prove nothing is there.
    private func firstReachableValue<T>(
        _ view: some View, as type: T.Type, where matches: (T) -> Bool
    ) -> T? {
        Self.firstValue(view, depth: 0, cap: Self.depthCap, matches: matches)
    }

    private static func firstValue<T>(
        _ value: Any, depth: Int, cap: Int, matches: (T) -> Bool
    ) -> T? {
        guard depth <= cap else { return nil }
        if value is SessionModel { return nil }
        if let candidate = value as? T {
            // Deliberately does not descend into a non-matching candidate, so
            // that this visits exactly the nodes `reachableValues` visits.
            return matches(candidate) ? candidate : nil
        }
        if let view = value as? any View, let body = view.probeBody,
            let hit: T = firstValue(body, depth: depth + 1, cap: cap, matches: matches) {
            return hit
        }
        for child in Mirror(reflecting: value).children {
            if let hit: T = firstValue(child.value, depth: depth + 1, cap: cap, matches: matches) {
                return hit
            }
        }
        return nil
    }

    /// Both spellings of a number, because a dynamic cast does not bridge them.
    ///
    /// Swift converts `CGFloat` and `Double` implicitly at compile time, but
    /// `anyCGFloat as? Double` fails at runtime. SwiftUI stores some numeric
    /// arguments as one and some as the other, and which it uses for a given
    /// argument is not a documented promise -- asking for only `Double` would
    /// make this silently blind the day an argument changes representation.
    private func reachableDoubles(_ view: some View) -> [Double] {
        reachableValues(view, as: Double.self)
            + reachableValues(view, as: CGFloat.self).map(Double.init)
    }

    /// Just the accessibility identifiers among them.
    ///
    /// Takes `Any` rather than `some View` because the reachability cases below
    /// hold a heterogeneous list -- `SessionView`, `MenuBarStatusView` and
    /// `SettingsView` are unrelated types -- and the walk underneath has always
    /// been `Any`-based anyway.
    private func identifiers(in view: Any) -> Set<String> {
        var found = Set<String>()
        Self.walk(view, depth: 0, into: &found)
        return found.filter {
            $0.hasPrefix("session-") || $0.hasPrefix("menu-") || $0.hasPrefix("settings-")
        }
    }

    /// Whether one particular identifier is reachable, stopping at the first hit.
    ///
    /// Sound for the same reason `firstReachableValue` is: the claim is that a
    /// named control is present, and one occurrence settles it. The absence half
    /// cannot use this and does not -- an early exit can confirm something is
    /// there, never that nothing is.
    ///
    /// This walk also cuts at `SessionModel`, which `identifiers(in:)` does not.
    /// That only tightens the claim: identifier constants are declared in the
    /// view layer and never held by the model, so cutting removes paths along
    /// which a hit would have proved nothing about what the view renders.
    ///
    /// Deepens in steps instead of running one search at the full cap, which is
    /// not a micro-optimisation. Measured on `SettingsView`, finding
    /// `settings-recordings-directory` costs 0.002s with a limit of 20 and
    /// 3.382s with a limit of 60 -- and the identifier itself sits at depth 20,
    /// unreachable at 15. The extra three seconds buy nothing: they are spent in
    /// `Form` subtrees that a depth-first walk falls into *before* it reaches the
    /// field, and that a shallower limit simply turns back from. Depth-first
    /// order is not breadth order, so a shallow answer can sit behind a deep
    /// detour.
    ///
    /// Re-walking the shallow levels on each pass is the price. It is small,
    /// because each pass visits what the previous one did plus one level more,
    /// so the total is a constant factor over the pass that finally succeeds --
    /// and it is bounded by the same cap, so nothing reachable before becomes
    /// unreachable now.
    private func offers(_ identifier: String, in view: Any) -> Bool {
        // The last limit is always the cap itself, whatever the cap is, so this
        // can never conclude "not here" from a shallower sweep than the walkers.
        var limits = Array(stride(from: 10, to: Self.depthCap, by: 10))
        limits.append(Self.depthCap)
        for limit in limits {
            let hit: String? = Self.firstValue(view, depth: 0, cap: limit) { $0 == identifier }
            if hit != nil { return true }
        }
        return false
    }

    /// Whether a control is merely present or actually usable.
    ///
    /// `.disabled(_:)` looked unobservable in-process and was recorded as such:
    /// `.disabled(true)` and `.disabled(false)` reflect to *identical* value
    /// trees, because the flag is captured inside
    /// `_EnvironmentKeyTransformModifier`'s closure rather than stored beside
    /// it. Two mutants that flipped a control's `.disabled` argument survived
    /// the whole Mac suite, and the conclusion drawn was that XCUITest was the
    /// only place `isEnabled` could be read.
    ///
    /// That conclusion looked at the wrong half of the modifier. The flag is
    /// not stored, but the closure that applies it is -- and a closure can be
    /// called. `transform(&true)` returns exactly the `isEnabled` the control
    /// was built with, which is the view's output, not the model's input.
    private enum Usability: Equatable {
        case notFound
        case enabled
        case disabled
    }

    /// `nil` unless `modifier` transforms `EnvironmentValues.isEnabled`; else
    /// what it makes of `enabled`.
    ///
    /// Identified by its key path rather than by its type name: a name match
    /// would also accept some future `Bool` environment transform that has
    /// nothing to do with being usable, and would break silently -- reporting
    /// every control enabled -- if the type were ever renamed.
    private static func applyingIsEnabled(_ modifier: Any, to enabled: Bool) -> Bool? {
        var transformsIsEnabled = false
        var transform: ((inout Bool) -> Void)?
        for child in Mirror(reflecting: modifier).children {
            if let keyPath = child.value as? WritableKeyPath<EnvironmentValues, Bool>,
                keyPath == \EnvironmentValues.isEnabled {
                transformsIsEnabled = true
            }
            if let found = child.value as? ((inout Bool) -> Void) { transform = found }
        }
        guard transformsIsEnabled, let transform else { return nil }
        var result = enabled
        transform(&result)
        return result
    }

    /// Does anything under `value` equal `identifier`?
    private static func mentions(_ identifier: String, _ value: Any, depth: Int) -> Bool {
        guard depth <= depthCap else { return false }
        if let string = value as? String { return string == identifier }
        for child in Mirror(reflecting: value).children {
            if mentions(identifier, child.value, depth: depth + 1) { return true }
        }
        return false
    }

    /// `enabled` with every `isEnabled` transform under `value` applied.
    private static func allIsEnabled(_ value: Any, enabled: Bool, depth: Int) -> Bool {
        guard depth <= depthCap else { return enabled }
        var result = enabled
        let children = Mirror(reflecting: value).children
        if let modifier = children.first(where: { $0.label == "modifier" })?.value,
            let applied = applyingIsEnabled(modifier, to: result) {
            result = applied
        }
        for child in children {
            result = allIsEnabled(child.value, enabled: result, depth: depth + 1)
        }
        if let view = value as? any View, let body = view.probeBody {
            result = allIsEnabled(body, enabled: result, depth: depth + 1)
        }
        return result
    }

    /// The subtree of the control carrying `identifier`, plus the `isEnabled`
    /// accumulated on the way down to it.
    ///
    /// One walker for both questions asked of a control -- whether it is usable
    /// and what it does -- because they are the same search with different
    /// readings of the same node.
    /// What a control's own modifier chain says about it, gathered on the way
    /// down rather than searched for afterwards.
    ///
    /// `enabled` and `shortcut` both have to be carried, and for the same
    /// reason: a modifier applied *outside* `.accessibilityIdentifier` is not in
    /// the subtree the identifier hands back, so searching only that subtree
    /// finds it exactly when it happens to have been written on the inside.
    /// `shortcut` used to be searched for that way, and a mutant that moved
    /// `.keyboardShortcut` one line below the identifier survived the suite.
    private struct Control {
        let content: Any
        let enabled: Bool
        let shortcut: KeyboardShortcut?
    }

    private static func control(
        _ identifier: String, in value: Any, enabled: Bool,
        shortcut: KeyboardShortcut?, depth: Int
    ) -> Control? {
        guard depth <= depthCap else { return nil }
        let children = Array(Mirror(reflecting: value).children)
        let content = children.first { $0.label == "content" }?.value
        let modifier = children.first { $0.label == "modifier" }?.value

        if let content, let modifier {
            let carriedEnabled = applyingIsEnabled(modifier, to: enabled) ?? enabled
            // The modifier chain runs outside-in, so the first shortcut seen on
            // the way down is the outermost. Keep it; an inner one applied to
            // the same control would be the same value in any code worth
            // pinning, and preferring the outer one keeps this deterministic.
            let carriedShortcut = shortcut ?? firstShortcut(modifier, depth: 0)
            if mentions(identifier, modifier, depth: 0) {
                return Control(content: content, enabled: carriedEnabled, shortcut: carriedShortcut)
            }
            if let hit = control(
                identifier, in: content, enabled: carriedEnabled,
                shortcut: carriedShortcut, depth: depth + 1
            ) { return hit }
        }
        if let view = value as? any View, let body = view.probeBody,
            let hit = control(
                identifier, in: body, enabled: enabled, shortcut: shortcut, depth: depth + 1
            ) { return hit }
        // Only skip the two labels that were actually followed above. A node can
        // carry a `content` child without a `modifier` one -- `VStack` reaches
        // its children through `_tree.content` -- and skipping `content`
        // unconditionally walked straight past every stacked control.
        //
        // Siblings reached here are *branches*, not ancestors, so neither
        // `enabled` nor `shortcut` picks up anything from the chain above: a
        // shortcut on Start must not be reported for Stop.
        let alreadyFollowed = content != nil && modifier != nil
        for child in children {
            if alreadyFollowed, child.label == "content" || child.label == "modifier" { continue }
            if let hit = control(
                identifier, in: child.value, enabled: enabled,
                shortcut: shortcut, depth: depth + 1
            ) { return hit }
        }
        return nil
    }

    private func usability(_ identifier: String, in view: Any) -> Usability {
        guard let control = Self.control(
            identifier, in: view, enabled: true, shortcut: nil, depth: 0
        )
        else { return .notFound }
        // `.disabled` may be written either side of `.accessibilityIdentifier`,
        // so the answer is every transform on the path combined. Order does not
        // matter: SwiftUI's transform is `$0 = $0 && !flag`, so `.disabled(false)`
        // cannot re-enable something an enclosing `.disabled(true)` turned off.
        return Self.allIsEnabled(control.content, enabled: control.enabled, depth: 0)
            ? .enabled : .disabled
    }

    /// What the control carrying `identifier` does when pressed.
    ///
    /// `Button` stores its action as `ButtonAction.closure`, and the closure can
    /// be called. The cast has to name the isolation -- `as? () -> Void` fails
    /// and `as? @MainActor () -> Void` succeeds -- because the global actor is
    /// part of the runtime function type, not an annotation erased before it.
    ///
    /// Invoking it is not the same as pressing the control: SwiftUI stops a
    /// *press* on a disabled button, not a call to its closure. Usability is the
    /// separate question, asked separately above.
    private func action(_ identifier: String, in view: Any) -> (@MainActor () -> Void)? {
        guard let control = Self.control(
            identifier, in: view, enabled: true, shortcut: nil, depth: 0
        )
        else { return nil }
        return Self.firstAction(control.content, depth: 0)
    }

    /// The keyboard shortcut attached to `identifier`, if any.
    ///
    /// `.keyboardShortcut` stores its value where `.disabled` does not.
    /// `.disabled` goes through `_EnvironmentKeyTransformModifier`, which keeps
    /// the flag inside a closure; `.keyboardShortcut` goes through
    /// `_EnvironmentKeyWritingModifier<KeyboardShortcut?>`, which holds the
    /// shortcut as a plain stored `value`. So this one needs no closure trick --
    /// the walk just has to find it.
    private func shortcut(_ identifier: String, in view: Any) -> KeyboardShortcut? {
        guard let control = Self.control(
            identifier, in: view, enabled: true, shortcut: nil, depth: 0
        )
        else { return nil }
        return control.shortcut ?? Self.firstShortcut(control.content, depth: 0)
    }

    private static func firstShortcut(_ value: Any, depth: Int) -> KeyboardShortcut? {
        guard depth <= depthCap else { return nil }
        if let shortcut = value as? KeyboardShortcut { return shortcut }
        let mirror = Mirror(reflecting: value)
        for child in mirror.children {
            if let hit = firstShortcut(child.value, depth: depth + 1) { return hit }
        }
        if let view = value as? any View, let body = view.probeBody {
            return firstShortcut(body, depth: depth + 1)
        }
        return nil
    }

    private static func firstAction(_ value: Any, depth: Int) -> (@MainActor () -> Void)? {
        guard depth <= depthCap else { return nil }
        let mirror = Mirror(reflecting: value)
        for child in mirror.children where child.label == "closure" {
            if let closure = child.value as? (@MainActor () -> Void) { return closure }
        }
        for child in mirror.children {
            if let hit = firstAction(child.value, depth: depth + 1) { return hit }
        }
        if let view = value as? any View, let body = view.probeBody {
            return firstAction(body, depth: depth + 1)
        }
        return nil
    }

    /// Where each identifier should appear, and where it must not.
    ///
    /// `absentIn` is the half that gives this teeth. Without it a view that
    /// attached every control unconditionally -- offering Pause during
    /// playback, Recover when nothing is broken -- would satisfy every
    /// present-case here.
    ///
    /// Both halves hand over the view itself rather than a finished
    /// `Set<String>`, so that each test walks it the way its own claim allows.
    /// Returning the set forced the exhaustive walk on both halves, and the
    /// presence half was paying about thirteen seconds for an answer it could
    /// have had at the first hit -- the same 181,304-paths-to-the-same-binding
    /// problem `firstReachableValue` was added for, in a different view.
    private struct Reachability {
        let identifier: String
        let presentIn: () -> Any
        let absentIn: (() -> Any)?
    }

    private func reachabilityCases() -> [Reachability] {
        func session(_ phase: SessionPhase) -> () -> Any {
            { SessionView(model: self.model(in: phase)) }
        }
        func menu(_ phase: SessionPhase) -> () -> Any {
            { MenuBarStatusView(model: self.model(in: phase)) }
        }
        return [
            // Always offered; `.disabled()` governs whether they are usable,
            // which is a separate property from being present and labelled.
            .init(identifier: SessionAccessibilityID.start,
                  presentIn: session(.ready), absentIn: nil),
            .init(identifier: SessionAccessibilityID.stop,
                  presentIn: session(.recording), absentIn: nil),
            .init(identifier: SessionAccessibilityID.phase,
                  presentIn: session(.ready), absentIn: nil),
            .init(identifier: SessionAccessibilityID.status,
                  presentIn: session(.ready), absentIn: nil),
            .init(identifier: SessionAccessibilityID.menuStatus,
                  presentIn: menu(.ready), absentIn: nil),
            .init(identifier: SessionAccessibilityID.menuRecord,
                  presentIn: menu(.ready), absentIn: nil),
            .init(identifier: SessionAccessibilityID.menuStop,
                  presentIn: menu(.recording), absentIn: nil),
            .init(identifier: SessionAccessibilityID.recordingsDirectory,
                  presentIn: { SettingsView(model: self.model(in: .ready)) },
                  absentIn: nil),

            // Offered only in the state that can act on them.
            .init(identifier: SessionAccessibilityID.pause,
                  presentIn: session(.recording), absentIn: session(.paused)),
            .init(identifier: SessionAccessibilityID.resume,
                  presentIn: session(.paused), absentIn: session(.recording)),
            .init(identifier: SessionAccessibilityID.recover,
                  presentIn: session(.degraded), absentIn: session(.recording)),
            .init(identifier: SessionAccessibilityID.menuPause,
                  presentIn: menu(.recording), absentIn: menu(.paused)),
            .init(identifier: SessionAccessibilityID.menuResume,
                  presentIn: menu(.paused), absentIn: menu(.recording)),
            // `stopRecording()` is the only transition that sets a progress
            // value, and `markDegraded` the only one that sets a recovery
            // message -- so these two ride on phase without being phase.
            .init(identifier: SessionAccessibilityID.progress,
                  presentIn: session(.postprocessing), absentIn: session(.recording)),
            .init(identifier: SessionAccessibilityID.recoveryMessage,
                  presentIn: session(.degraded), absentIn: session(.recording))
        ]
    }

    func testEveryIdentifierIsAttachedInTheStateThatOffersIt() {
        for reachability in reachabilityCases() {
            XCTAssertTrue(
                offers(reachability.identifier, in: reachability.presentIn()),
                """
                \(reachability.identifier) is declared but not reachable in the \
                state that offers it. Either the .accessibilityIdentifier is \
                gone from ScarecrowViews.swift, or the control it labels is no \
                longer in the hierarchy. If the modifier is plainly still \
                there, suspect the walk's depth cap before suspecting SwiftUI: \
                deeper nesting pushes an identifier past \(Self.depthCap) levels and \
                reads exactly the same as absence.
                """)
        }
    }

    func testConditionalControlsAreNotOfferedInStatesThatCannotActOnThem() {
        for reachability in reachabilityCases() {
            guard let absentIn = reachability.absentIn else { continue }
            XCTAssertFalse(
                identifiers(in: absentIn()).contains(reachability.identifier),
                """
                \(reachability.identifier) is reachable in a state that cannot \
                act on it -- the control is attached unconditionally where it \
                should be behind a model check.
                """)
        }
    }

    /// Every always-present control is usable exactly where the model says it is.
    ///
    /// The affordance half of the accessibility contract, and a different claim
    /// from the attachment tests above: those pin that Start is *there*, this
    /// pins that pressing it could do something. Before this, Start was
    /// offered-but-inert in `.recording`, `.paused`, `.degraded` and
    /// `.postprocessing`, Stop in `.ready` and `.idle`, and nothing failed if
    /// either became clickable -- the model guards keep the *transition* safe
    /// (`testARejectedTransitionChangesNothingObservable`), so the exposure was
    /// a user being invited to press a button that does nothing.
    ///
    /// Both polarities are exercised by the table itself, which is what makes it
    /// self-checking: an instrument stuck on `.enabled` passes the two phases
    /// where Start is usable and fails the four where it is not.
    func testEveryControlIsUsableExactlyWhereTheModelSaysItIs() {
        struct Control {
            let identifier: String
            let surface: String
            let usable: (SessionModel) -> Bool
            let view: (SessionModel) -> Any
        }
        let controls: [Control] = [
            .init(identifier: SessionAccessibilityID.start, surface: "window",
                  usable: { $0.canStart }, view: { SessionView(model: $0) }),
            .init(identifier: SessionAccessibilityID.stop, surface: "window",
                  usable: { $0.canStop }, view: { SessionView(model: $0) }),
            .init(identifier: SessionAccessibilityID.menuRecord, surface: "menu bar",
                  usable: { $0.canStart }, view: { MenuBarStatusView(model: $0) }),
            .init(identifier: SessionAccessibilityID.menuStop, surface: "menu bar",
                  usable: { $0.canStop }, view: { MenuBarStatusView(model: $0) })
        ]
        for phase in SessionPhase.allCases {
            for control in controls {
                let subject = model(in: phase)
                let wanted: Usability = control.usable(subject) ? .enabled : .disabled
                XCTAssertEqual(
                    usability(control.identifier, in: control.view(subject)), wanted,
                    """
                    \(control.identifier) on the \(control.surface) is \
                    \(wanted == .enabled ? "disabled" : "usable") in \(phase), \
                    and the model says it should be the other way round. \
                    `.notFound` instead would mean the control or its identifier \
                    left the hierarchy, which the attachment tests above cover.
                    """)
            }
        }
    }

    /// A control offered only where it can act carries no `.disabled` at all.
    ///
    /// Pause, Resume and Recover are inside `if model.canX` blocks rather than
    /// disabled in place, so "present" and "usable" are the same fact for them.
    /// Asserting `.enabled` rather than skipping them is what would catch the
    /// day one is disabled *and* conditional -- present, allowed by the guard,
    /// and still not pressable.
    func testAConditionallyOfferedControlIsUsableWhereverItIsOffered() {
        let conditional: [(String, (SessionModel) -> Any)] = [
            (SessionAccessibilityID.pause, { SessionView(model: $0) }),
            (SessionAccessibilityID.resume, { SessionView(model: $0) }),
            (SessionAccessibilityID.recover, { SessionView(model: $0) }),
            (SessionAccessibilityID.menuPause, { MenuBarStatusView(model: $0) }),
            (SessionAccessibilityID.menuResume, { MenuBarStatusView(model: $0) })
        ]
        var everOffered = Set<String>()
        for phase in SessionPhase.allCases {
            for (identifier, surface) in conditional {
                let found = usability(identifier, in: surface(model(in: phase)))
                if found == .notFound { continue }
                everOffered.insert(identifier)
                XCTAssertEqual(
                    found, .enabled,
                    """
                    \(identifier) is offered in \(phase) and disabled there. A \
                    control behind an `if model.canX` block is either absent or \
                    pressable; disabled *and* conditional is neither.
                    """)
            }
        }
        // Otherwise a walk that found nothing anywhere would satisfy the loop
        // above by never entering it.
        XCTAssertEqual(
            everOffered.count, conditional.count,
            """
            \(conditional.count - everOffered.count) conditional control(s) were \
            never found in any phase, so the assertion above never ran for them.
            """)
    }

    /// Every control drives the transition its label promises.
    ///
    /// The last third of the accessibility contract, and the one nothing checked:
    /// the attachment tests pin that Start is *there*, the usability tests pin
    /// that it is *pressable*, and neither would notice if it called
    /// `stopRecording()`. `Button` stores its action as `ButtonAction.closure`
    /// and the closure can be called, so the wiring is observable in-process
    /// after all -- no UI test target needed for this either.
    ///
    /// Reached through the same `control(_:in:)` walk as usability, so a control
    /// that moved out of the hierarchy fails here as `.notFound` rather than
    /// silently passing.
    func testEveryControlDrivesTheTransitionItsLabelPromises() {
        struct Press {
            let identifier: String
            let surface: String
            let from: SessionPhase
            let to: SessionPhase
            let view: (SessionModel) -> Any
        }
        func window(_ id: String, _ from: SessionPhase, _ to: SessionPhase) -> Press {
            Press(identifier: id, surface: "window", from: from, to: to,
                  view: { SessionView(model: $0) })
        }
        func menu(_ id: String, _ from: SessionPhase, _ to: SessionPhase) -> Press {
            Press(identifier: id, surface: "menu bar", from: from, to: to,
                  view: { MenuBarStatusView(model: $0) })
        }
        let presses: [Press] = [
            window(SessionAccessibilityID.start, .ready, .recording),
            window(SessionAccessibilityID.start, .idle, .recording),
            window(SessionAccessibilityID.pause, .recording, .paused),
            window(SessionAccessibilityID.resume, .paused, .recording),
            window(SessionAccessibilityID.stop, .recording, .postprocessing),
            window(SessionAccessibilityID.stop, .paused, .postprocessing),
            window(SessionAccessibilityID.stop, .degraded, .postprocessing),
            window(SessionAccessibilityID.recover, .degraded, .idle),
            menu(SessionAccessibilityID.menuRecord, .ready, .recording),
            menu(SessionAccessibilityID.menuRecord, .idle, .recording),
            menu(SessionAccessibilityID.menuPause, .recording, .paused),
            menu(SessionAccessibilityID.menuResume, .paused, .recording),
            menu(SessionAccessibilityID.menuStop, .recording, .postprocessing),
            menu(SessionAccessibilityID.menuStop, .paused, .postprocessing)
        ]
        for press in presses {
            let subject = model(in: press.from)
            guard let action = action(press.identifier, in: press.view(subject)) else {
                XCTFail("""
                    \(press.identifier) on the \(press.surface) offers no reachable \
                    action in \(press.from). Either the control left the hierarchy \
                    or it is no longer a Button.
                    """)
                continue
            }
            action()
            XCTAssertEqual(
                subject.phase, press.to,
                """
                pressing \(press.identifier) on the \(press.surface) in \
                \(press.from) left the session in \(subject.phase), not \(press.to). \
                The control is wired to the wrong model call.
                """)
        }
    }

    func testEveryDeclaredIdentifierHasAReachabilityCase() {
        // Source-read on purpose, and only for this one property. Attachment is
        // tested above by walking a real view; completeness cannot be, because
        // a caseless enum's static lets are not enumerable at runtime, so a
        // constant added without a case here would simply never be looked for
        // and every test above would stay green. The declaration site is the
        // only thing that knows the full set.
        let views = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()          // ScarecrowMacTests
            .deletingLastPathComponent()          // native
            .appendingPathComponent("ScarecrowCore/SessionModel.swift")
        guard let source = try? String(contentsOf: views, encoding: .utf8) else {
            return XCTFail("could not read SessionModel.swift at \(views.path)")
        }
        guard let enumBody = source
            .components(separatedBy: "public enum SessionAccessibilityID {").last?
            .components(separatedBy: "\n}").first
        else { return XCTFail("SessionAccessibilityID is no longer a simple enum block") }

        let declared = enumBody
            .components(separatedBy: .newlines)
            .filter { $0.contains("public static let") }
            .count
        XCTAssertGreaterThan(declared, 0, "parsed the enum but found no constants")
        XCTAssertEqual(
            declared, reachabilityCases().count,
            """
            SessionAccessibilityID declares \(declared) identifiers but only \
            \(reachabilityCases().count) have a reachability case. A new \
            identifier needs one, or nothing ever checks it is attached.
            """)
    }

    /// The menu bar names its own status, and never names a phase it is not in.
    ///
    /// The menu bar extra is the only surface up when the window is closed, so
    /// it is frequently the whole of what a user is told about the session.
    ///
    /// Written first as the narrower claim "never renders the bare word
    /// Recording", after finding that the record button labelled itself
    /// `canStart ? "Start recording" : "Recording"` -- and `canStart` is false in
    /// four phases, not one, so paused, degraded and post-processing sessions
    /// were all told they were recording. Fixed by deriving the label from
    /// `phase.displayName`.
    ///
    /// Widened after two further mutants survived the narrow version: hard-coding
    /// the menu's status line to a constant, and hard-coding the record label to
    /// "Paused" (a real phase name, just not always the right one). Both are the
    /// same defect as the original with a different literal in it, which is the
    /// signal that the assertion was written about the literal rather than about
    /// the property.
    ///
    /// Presence asks the walk that cuts at `SessionModel`, absence the wider one,
    /// for the reason given on `reachableValues`.
    func testTheMenuBarNamesItsOwnStatusAndNoForeignPhase() {
        for phase in SessionPhase.allCases {
            let model = model(in: phase)
            let rendered = reachableValues(MenuBarStatusView(model: model), as: String.self)
            let anywhere = reachableStrings(MenuBarStatusView(model: model))

            XCTAssertTrue(
                rendered.contains(model.status.message),
                "the menu bar in \(phase) never renders its own status message "
                    + "(\"\(model.status.message)\"). With the window closed this is "
                    + "the only account of the session the user gets, and it is "
                    + "not coming from the model."
            )

            for other in SessionPhase.allCases where other != phase {
                XCTAssertFalse(
                    anywhere.contains(other.displayName),
                    "the menu bar in \(phase) renders \"\(other.displayName)\", the "
                        + "display name of \(other). Some element -- most likely the "
                        + "record button's label, which is chosen by a Bool derived "
                        + "from a six-valued phase -- is naming a state the session "
                        + "is not in."
                )
            }
        }
    }

    /// The Settings directory field writes back, rather than displaying a value
    /// it cannot change.
    ///
    /// Found by mutation: replacing `$model.recordingsDirectory` with
    /// `.constant("~/recordings")` survived every case. The field kept its
    /// accessibility identifier and its initial text, so every assertion about
    /// it still held -- a control that looks editable, accepts typing, and
    /// silently discards it.
    ///
    /// The binding is pulled out of the constructed view rather than rebuilt
    /// here, so this exercises the one the view actually installed. Finding *a*
    /// `Binding<String>` proves nothing on its own: `.constant` is one too. The
    /// kill comes from writing through it and reading the model.
    ///
    /// Identified by a sentinel rather than by position, and the first draft got
    /// this wrong by asserting there was exactly one binding to find. A probe
    /// put the real number at **181,304** -- the walk reaches the same few
    /// bindings along an enormous number of distinct paths through SwiftUI's
    /// `Form` internals, so any assertion about how many there are, or about
    /// which one comes first, is a statement about the reflection order and not
    /// about the view. Matching on a value the field is the only plausible
    /// source of is stable against all of that.
    ///
    /// It is also why this asks `firstReachableValue` rather than collecting
    /// them: exhausting that walk cost 9.8 seconds in a suite whose other cases
    /// run in milliseconds, and every one of those paths after the first is
    /// redundant here.
    func testTheSettingsDirectoryFieldWritesThroughToTheModel() {
        let sentinel = "~/Recordings/only-this-field-could-be-holding-this"
        let replacement = "~/Recordings/edited-by-the-test"
        let model = SessionModel(recordingsDirectory: sentinel)

        let directory = firstReachableValue(
            SettingsView(model: model), as: Binding<String>.self,
            where: { $0.wrappedValue == sentinel }
        )

        guard let directory else {
            XCTFail(
                "no binding in SettingsView holds the directory the model was "
                    + "given. The field is bound to a constant or to some other "
                    + "storage, so it shows a value the model does not have -- or "
                    + "the walk no longer reaches the field at all."
            )
            return
        }

        directory.wrappedValue = replacement

        XCTAssertEqual(
            model.recordingsDirectory,
            replacement,
            "editing the Settings directory field does not reach the model. The "
                + "binding reads from the model but does not write back, so the "
                + "field accepts an edit, shows it, and discards it."
        )
    }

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

    /// The window's own text agrees with the model, and never names a phase the
    /// session is not in.
    ///
    /// Found by mutation: hard-coding the phase line under the title to
    /// `Text("Ready")`, and the session status to `Text("")`, each survived
    /// every other case in this file. `testEveryPhaseRendersAndNoTwoPhasesRenderAlike`
    /// cannot see either, and its own docstring says why -- the badge alone
    /// makes the six renders pairwise distinct, so any *other* element may go
    /// constant while all fifteen comparisons stay green. Presence and
    /// truthfulness are separate properties, and only presence was gated.
    ///
    /// The second half is what catches a hard-coded phase line, because the
    /// badge renders `displayName` too: asserting the right name is reachable
    /// passes on the mutant. Asserting no *other* phase's name is reachable does
    /// not, and it states the stronger property anyway -- a window in
    /// `.degraded` has no business with the word "Ready" anywhere in it.
    ///
    /// The two halves ask two different walks, and the first draft got this
    /// wrong. Written against `reachableStrings`, the status-message assertion
    /// was vacuous: `SessionView` stores the `SessionModel`, so
    /// `status.message` is reachable through the model reference no matter what
    /// the `Text` renders, and `Text("")` survived. Presence therefore asks
    /// `reachableValues`, which cuts the walk at `SessionModel` and sees only
    /// what the view copied out. Absence keeps the wider walk, where searching
    /// more of the hierarchy can only make the claim stronger.
    func testTheWindowNamesItsOwnPhaseAndItsOwnStatusAndNoOthers() {
        for phase in SessionPhase.allCases {
            let model = model(in: phase)
            // Presence is asked of the walk that cuts at `SessionModel`;
            // absence is asked of the wider one. See the note above.
            let rendered = reachableValues(SessionView(model: model), as: String.self)
            let strings = reachableStrings(SessionView(model: model))

            XCTAssertTrue(
                rendered.contains(model.status.message),
                "the window in \(phase) never renders its own status message "
                    + "(\"\(model.status.message)\"). The status Text is either "
                    + "constant or reading something other than model.status."
            )
            XCTAssertTrue(
                rendered.contains(phase.displayName),
                "the window in \(phase) never renders \"\(phase.displayName)\" -- "
                    + "neither the line under the title nor the badge names the "
                    + "phase the session is actually in."
            )

            for other in SessionPhase.allCases where other != phase {
                // Two phases could legitimately share a display name, and that
                // would make this unsatisfiable rather than false;
                // `testEveryPhaseHasItsOwnLabelAndSymbol` is what forbids it, so
                // this can assume it.
                XCTAssertFalse(
                    strings.contains(other.displayName),
                    "the window in \(phase) renders \"\(other.displayName)\", "
                        + "the display name of \(other). Some element is naming a "
                        + "phase from a constant rather than from the model."
                )
            }
        }
    }

    /// The bar is handed the progress the model reports, not a constant.
    ///
    /// Found by mutation: `ProgressView(value: 0)` survived every other case in
    /// this file, because the only thing asserted about the bar was that its
    /// accessibility identifier is reachable in `.postprocessing` and absent in
    /// `.recording`. A bar pinned at empty satisfies both.
    ///
    /// Written first as a pixel comparison -- two renders of the same phase with
    /// the same message, differing only in progress -- and that test failed
    /// against unmodified production code. It was the instrument that was wrong,
    /// not the view. A standalone probe settled it: `ImageRenderer` renders
    /// `ProgressView(value: 0.2)` and `ProgressView(value: 0.8)` to byte-identical
    /// output, bare, framed, in a `VStack`, and with an explicit `.linear` style,
    /// while a `Text` control in the same size band renders differently. The
    /// determinate fill is simply not rasterised by the offscreen renderer, so
    /// no pixel assertion about it can ever be more than a coin flip. Recorded
    /// here because the obvious next idea, when someone finds this test, is to
    /// rewrite it as a snapshot.
    func testThePostProcessingBarIsHandedTheProgressTheModelReports() {
        // Deliberately not round and not near any layout constant in
        // `ScarecrowViews.swift` (4, 8, 10, 12, 20, 28, 320, 460, 520): the
        // assertion is that a specific Double is reachable, so a value that
        // could plausibly be a padding would make a coincidence look like a pass.
        for value in [0.37, 0.62, 0.91] {
            let model = model(in: .postprocessing)
            model.updatePostProcessing(progress: value, message: "Transcribing")

            let reachable = reachableDoubles(SessionView(model: model))

            XCTAssertTrue(
                reachable.contains { abs($0 - value) < 1e-9 },
                "the window renders \(value) nowhere while post-processing is "
                    + "\(Int(value * 100))% done. The bar is being handed a "
                    + "constant, or a value from somewhere other than "
                    + "`model.status.progress` -- it shows a fixed amount of work "
                    + "done for any amount of work actually done."
            )
        }
    }

    /// The recovery banner is drawn as a warning, and only when there is one.
    ///
    /// Found by mutation: `.foregroundStyle(.green)` on the recovery label
    /// survived every case in this file. Colour is a severity channel -- a
    /// failure the user has not acknowledged, rendered in the same green the
    /// rest of the app uses for success, is the same class of untruth as a
    /// paused session labelled "Recording", and equally invisible to a test that
    /// only asks whether the label is present.
    ///
    /// Reflection rather than pixels, though a probe confirmed both work here:
    /// the rendered bytes do differ when the style changes, unlike
    /// `ProgressView`'s fill. Reflection is preferred because it names the
    /// colour in the failure message instead of reporting that two images
    /// differ, and because it does not re-fail every time an unrelated layout
    /// constant moves.
    func testTheRecoveryBannerIsDrawnAsAWarningAndOnlyWhereThereIsOne() {
        let degraded = reachableValues(SessionView(model: model(in: .degraded)), as: Color.self)
        XCTAssertTrue(
            degraded.contains(.yellow),
            "the recovery banner in .degraded is not drawn in yellow -- it is "
                + "\(degraded.isEmpty ? "not styled with any Color at all" : "\(degraded)"). "
                + "An unacknowledged failure is being reported in a colour that "
                + "does not read as one."
        )

        for phase in SessionPhase.allCases where phase != .degraded {
            let model = model(in: phase)
            guard model.recoveryMessage == nil else { continue }
            XCTAssertEqual(
                reachableValues(SessionView(model: model), as: Color.self),
                [],
                "the window in \(phase) carries an explicit Color while holding no "
                    + "recovery message. The banner is the only element in "
                    + "ScarecrowViews.swift styled with one, so either it renders "
                    + "with nothing to say, or a second colour was added and this "
                    + "test can no longer tell them apart."
            )
        }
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

    /// `.keyboardShortcut(.return)` does not mean Return.
    ///
    /// `keyboardShortcut(_:modifiers:)` defaults `modifiers` to `.command`, so
    /// the Start button is bound to Command-Return. The bare-Return binding is a
    /// different value -- `KeyboardShortcut.defaultAction`, whose `modifiers` is
    /// empty -- and the two are not equal. This test asserts the shortcut that
    /// is actually there, so that changing it to `.defaultAction` (or to
    /// anything else) has to be a decision somebody makes on purpose rather than
    /// a silent drift away from what this row of the backlog claimed for months.
    ///
    /// The absence half is not a separate walk: the same helper that finds
    /// Start's shortcut returns nil for every other control, so a blind walk
    /// fails the presence assertion before it can pass the absence ones.
    @MainActor
    func testTheOnlyKeyboardShortcutIsCommandReturnOnStart() {
        let model = SessionModel()
        let window = SessionView(model: model)
        let menu = MenuBarStatusView(model: model)

        guard let start = shortcut(SessionAccessibilityID.start, in: window) else {
            return XCTFail("the Start button offers no reachable keyboard shortcut")
        }
        XCTAssertEqual(
            start, KeyboardShortcut(.return),
            "Start's shortcut changed; if that was deliberate, change this line too"
        )
        XCTAssertEqual(
            start.modifiers, .command,
            """
            Start is bound to Command-Return, not Return. \
            `.keyboardShortcut(.return)` defaults modifiers to .command; \
            bare Return would be `.keyboardShortcut(.defaultAction)`.
            """
        )
        XCTAssertNotEqual(
            start, .defaultAction,
            "if Start became the default button, this test should say so rather than still pass"
        )

        // Every control named here is unconditionally present in the view it is
        // paired with, and that is asserted first. Without it, `shortcut` could
        // return nil because the walk never reached the control at all and the
        // absence assertions would pass against a view with no buttons in it.
        let unshortcut: [(String, Any)] = [
            (SessionAccessibilityID.stop, window),
            (SessionAccessibilityID.menuRecord, menu),
            (SessionAccessibilityID.menuStop, menu)
        ]
        for (identifier, view) in unshortcut {
            XCTAssertTrue(
                offers(identifier, in: view),
                "\(identifier) is not reachable, so its shortcut assertion below proves nothing"
            )
            XCTAssertNil(
                shortcut(identifier, in: view),
                "\(identifier) grew a keyboard shortcut that nothing documents"
            )
        }
    }

}
