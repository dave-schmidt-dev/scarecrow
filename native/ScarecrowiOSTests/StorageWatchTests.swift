import XCTest

final class StorageWatchTests: XCTestCase {
    private let rungs = StorageWatch.Rungs(seconds: [3_600, 1_800, 900, 300])

    // MARK: - Crossing rungs

    func testAHealthyReserveSaysNothing() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.sufficient(remainingSeconds: 7_200)), .none)
    }

    func testEachRungIsAnnouncedOnceOnTheWayDown() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 3_000)), .low(remainingSeconds: 3_000))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 2_400)), .none, "same rung, announced twice")
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 1_700)), .low(remainingSeconds: 1_700))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 1_000)), .none)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 800)), .low(remainingSeconds: 800))
        XCTAssertEqual(watch.observe(.exhausted(remainingSeconds: 200)), .critical(remainingSeconds: 200))
    }

    /// A reserve that falls several rungs between two checks announces the one
    /// it landed on, not the ones it flew past.
    func testASteepDropAnnouncesWhereItLandedAndNotEveryRungBetween() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 500)), .low(remainingSeconds: 500))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 450)), .none)
    }

    func testBelowTheLastRungNothingFurtherIsAnnounced() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.exhausted(remainingSeconds: 250)), .critical(remainingSeconds: 250))
        XCTAssertEqual(watch.observe(.exhausted(remainingSeconds: 10)), .none)
        XCTAssertEqual(watch.observe(.exhausted(remainingSeconds: 0)), .none)
    }

    // MARK: - Hysteresis

    /// The chatter case: recording pushes the reserve down while the uploader
    /// deleting a transferred chunk pushes it back up.  Crossing a rung, rising
    /// above it and crossing again must not announce twice.
    func testClimbingBackOverARungDoesNotRearmIt() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 850)), .low(remainingSeconds: 850))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 950)), .none, "rose above the rung")
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 840)), .none, "and announced it a second time")
    }

    func testOnlyAReturnToFullHealthRearmsTheLadder() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 850)), .low(remainingSeconds: 850))
        XCTAssertEqual(watch.observe(.sufficient(remainingSeconds: 5_000)), .none)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 840)), .low(remainingSeconds: 840))
    }

    func testRearmingIsAboveTheWholeLadderAndNotMerelyAboveTheRungAnnounced() {
        var watch = StorageWatch(rungs: rungs)
        _ = watch.observe(.low(remainingSeconds: 850))
        // 2,000s is above 1,800 and 900 but still under the top rung.
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 2_000)), .none)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 850)), .none)
    }

    /// The boundary itself: a rung is crossed strictly below it.
    func testARungIsCrossedBelowItAndNotAtIt() {
        var watch = StorageWatch(rungs: StorageWatch.Rungs(seconds: [900]))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 900)), .none, "sitting exactly on a rung is not past it")
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 899)), .low(remainingSeconds: 899))
    }

    // MARK: - Unmeasurable

    func testAnUnmeasurableReserveIsAnnouncedOncePerReason() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.unmeasurable("capacity_unavailable")), .unmeasurable("capacity_unavailable"))
        XCTAssertEqual(watch.observe(.unmeasurable("capacity_unavailable")), .none)
        XCTAssertEqual(watch.observe(.unmeasurable("negative_capacity")), .unmeasurable("negative_capacity"))
    }

    func testAMeasurementThatRecoversMakesTheNextFailureNewsAgain() {
        var watch = StorageWatch(rungs: rungs)
        _ = watch.observe(.unmeasurable("capacity_unavailable"))
        XCTAssertEqual(watch.observe(.sufficient(remainingSeconds: 9_000)), .none)
        XCTAssertEqual(watch.observe(.unmeasurable("capacity_unavailable")), .unmeasurable("capacity_unavailable"))
    }

    /// A failed measurement is not a changed reserve.  Forgetting the rung state
    /// would make the next successful reading repeat what was already said.
    func testAFailedMeasurementDoesNotForgetWhichRungWasAnnounced() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 850)), .low(remainingSeconds: 850))
        _ = watch.observe(.unmeasurable("capacity_unavailable"))
        XCTAssertEqual(watch.observe(.low(remainingSeconds: 840)), .none)
    }

    func testNoVerdictAtAllSaysNothing() {
        var watch = StorageWatch(rungs: rungs)
        XCTAssertEqual(watch.observe(nil), .none)
    }

    // MARK: - Rungs

    func testRungsAreSortedAndDeduplicatedRatherThanTrusted() {
        XCTAssertEqual(StorageWatch.Rungs(seconds: [300, 3_600, 900, 300, 1_800]).seconds,
                       [3_600, 1_800, 900, 300])
    }

    func testNonPositiveRungsAreDropped() {
        XCTAssertEqual(StorageWatch.Rungs(seconds: [900, 0, -60]).seconds, [900])
    }

    /// A ladder that empties itself is a configuration that silently turns off
    /// every storage announcement.  It falls back to the default instead.
    func testALadderThatEmptiesItselfFallsBackRatherThanGoingSilent() {
        XCTAssertEqual(StorageWatch.Rungs(seconds: []).seconds, StorageWatch.Rungs.default.seconds)
        XCTAssertEqual(StorageWatch.Rungs(seconds: [0, -1]).seconds, StorageWatch.Rungs.default.seconds)
    }

    func testTheLastDefaultRungSitsOnTheRefusalLine() {
        XCTAssertEqual(StorageWatch.Rungs.default.seconds.last, StorageReserve.Floor().refuseBelowSeconds)
    }

    // MARK: - Events

    func testEachAnnouncementMapsToTheEventTheCoordinatorAccepts() {
        XCTAssertNil(StorageWatch.event(for: .none))
        XCTAssertEqual(StorageWatch.event(for: .low(remainingSeconds: 42)), .storageLow(remainingSeconds: 42))
        XCTAssertEqual(StorageWatch.event(for: .critical(remainingSeconds: 7)), .storageCritical(remainingSeconds: 7))
        XCTAssertEqual(StorageWatch.event(for: .unmeasurable("why")), .storageUnmeasurable(reason: "why"))
    }
}
