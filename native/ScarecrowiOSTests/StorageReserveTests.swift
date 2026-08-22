import XCTest

/// T8's hard case, made reachable without filling a phone.
///
/// The refusal is the one behaviour in this client that costs the user
/// something they can see immediately, so every branch of the decision is
/// pinned here rather than inferred from the two call sites that consume it.
final class StorageReserveTests: XCTestCase {
    private let floor = StorageReserve.Floor()
    private let perSecond = StorageReserve.bytesPerSecond(sampleRate: 16_000)

    /// Bytes that leave exactly `seconds` of recordable room under the default
    /// floor.  Written as a helper so the arithmetic appears once: a test that
    /// re-derives the headroom in each case would agree with itself if the
    /// headroom were dropped.
    private func bytesLeaving(seconds: Int) -> Int64 {
        Int64(floor.transferHeadroomBytes) + Int64(seconds) * Int64(perSecond)
    }

    // MARK: - The refusal

    func testAPhoneWithNoRoomRefusesRatherThanRecordingIntoNothing() {
        let verdict = StorageReserve.verdict(availableBytes: 0, bytesPerSecond: perSecond, floor: floor)
        XCTAssertEqual(verdict, .exhausted(remainingSeconds: 0))
        XCTAssertTrue(verdict.refusesToStart)
    }

    func testTheLineIsDrawnAtTheFloorAndNotOneSecondEitherSide() {
        // At the floor exactly: allowed. The floor is the minimum acceptable
        // recording, not the first unacceptable one.
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: bytesLeaving(seconds: floor.refuseBelowSeconds),
                bytesPerSecond: perSecond,
                floor: floor
            ),
            .low(remainingSeconds: floor.refuseBelowSeconds)
        )
        // One byte under, and the whole second it belonged to is gone.
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: bytesLeaving(seconds: floor.refuseBelowSeconds) - 1,
                bytesPerSecond: perSecond,
                floor: floor
            ),
            .exhausted(remainingSeconds: floor.refuseBelowSeconds - 1)
        )
    }

    /// The warning line gets the same treatment as the refusal line, and for a
    /// less obvious reason: nothing downstream *acts* on `.low`, so an off-by-one
    /// here changes only which sentence a user reads and would never surface as
    /// a failure anywhere else.  A boundary nothing else can catch is a boundary
    /// that has to be asserted here.
    func testTheWarningLineIsDrawnAtItsFloorAndNotOneSecondEitherSide() {
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: bytesLeaving(seconds: floor.warnBelowSeconds),
                bytesPerSecond: perSecond,
                floor: floor
            ),
            .sufficient(remainingSeconds: floor.warnBelowSeconds),
            "an hour of room warned that storage is running low"
        )
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: bytesLeaving(seconds: floor.warnBelowSeconds) - 1,
                bytesPerSecond: perSecond,
                floor: floor
            ),
            .low(remainingSeconds: floor.warnBelowSeconds - 1)
        )
    }

    /// The one that catches a reserve computed from the WAV bitrate alone.
    ///
    /// `materialiseChunk` writes a chunk beside the session and the uploader
    /// discards it before asking for the next, so the transfer costs one chunk
    /// of headroom for as long as the session exists.  A phone allowed to record
    /// into that chunk's space records a session it can never seal — which is
    /// the T5 failure (a recording that exists and cannot be delivered) arrived
    /// at through the T8 door.
    func testTheChunkTheTransferNeedsIsNotCountedAsRecordableSpace() {
        let headroomOnly = Int64(floor.transferHeadroomBytes)
        let verdict = StorageReserve.verdict(
            availableBytes: headroomOnly,
            bytesPerSecond: perSecond,
            floor: floor
        )
        XCTAssertEqual(verdict, .exhausted(remainingSeconds: 0))
        // And the same byte count, with the headroom mistakenly ignored, would
        // have read as nearly twenty-five minutes of room. This is the size of
        // the mistake, not a restatement of the assertion above.
        XCTAssertGreaterThan(headroomOnly / Int64(perSecond), 1_400)
    }

    // MARK: - "I could not tell" is not a verdict

    func testABitrateOfZeroIsNotUnlimitedRoom() {
        XCTAssertEqual(
            StorageReserve.verdict(availableBytes: 1_000_000_000, bytesPerSecond: 0, floor: floor),
            .unmeasurable("invalid_bitrate")
        )
    }

    func testACapacityThatDidNotComeBackIsNotAnEmptyDisk() {
        let verdict = StorageReserve.verdict(availableBytes: nil, bytesPerSecond: perSecond, floor: floor)
        XCTAssertEqual(verdict, .unmeasurable("capacity_unavailable"))
        XCTAssertFalse(
            verdict.refusesToStart,
            "a failed measurement stopped the recorder; a broken ruler is not a full disk"
        )
    }

    func testANegativeCapacityIsNonsenseRatherThanDisaster() {
        // The API cannot contractually produce this. If it does, calling it
        // "exhausted" would refuse to record on a phone with a terabyte free.
        XCTAssertEqual(
            StorageReserve.verdict(availableBytes: -1, bytesPerSecond: perSecond, floor: floor),
            .unmeasurable("negative_capacity")
        )
    }

    /// A warn line at or below the refuse line makes `.low` unreachable: every
    /// assertion in this file still passes, the verdict is still produced, and
    /// the early warning T8 requires simply never fires again.  A
    /// misconfiguration that silently deletes a state is the exact shape the
    /// fourth case exists to refuse to hide.
    func testAFloorThatWouldDeleteTheWarningSaysSoInsteadOfSwallowingIt() {
        let collapsed = StorageReserve.Floor(refuseBelowSeconds: 300, warnBelowSeconds: 300)
        XCTAssertEqual(
            StorageReserve.verdict(availableBytes: bytesLeaving(seconds: 1_000), bytesPerSecond: perSecond, floor: collapsed),
            .unmeasurable("floor_misordered")
        )
        let inverted = StorageReserve.Floor(refuseBelowSeconds: 3_600, warnBelowSeconds: 300)
        XCTAssertEqual(
            StorageReserve.verdict(availableBytes: bytesLeaving(seconds: 1_000), bytesPerSecond: perSecond, floor: inverted),
            .unmeasurable("floor_misordered")
        )
    }

    func testANegativeFloorIsRejectedRatherThanInvertingTheComparison() {
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: 0,
                bytesPerSecond: perSecond,
                floor: StorageReserve.Floor(refuseBelowSeconds: -1, warnBelowSeconds: 3_600)
            ),
            .unmeasurable("floor_negative")
        )
        XCTAssertEqual(
            StorageReserve.verdict(
                availableBytes: 0,
                bytesPerSecond: perSecond,
                floor: StorageReserve.Floor(transferHeadroomBytes: -1)
            ),
            .unmeasurable("floor_negative")
        )
    }

    // MARK: - Vacuity guard

    /// Every band of the default floor is reachable with a plausible phone.
    ///
    /// Without this, a floor edited to refuse at a terabyte would make every
    /// other test above still pass while the recorder never started again, and
    /// a floor edited to refuse at zero would make it never refuse at all.
    func testAllThreeBandsAreReachableUnderTheShippedFloor() {
        let observed = [
            bytesLeaving(seconds: 0),
            bytesLeaving(seconds: (floor.refuseBelowSeconds + floor.warnBelowSeconds) / 2),
            bytesLeaving(seconds: floor.warnBelowSeconds * 4),
        ].map { StorageReserve.verdict(availableBytes: $0, bytesPerSecond: perSecond, floor: floor) }

        XCTAssertTrue(observed[0].refusesToStart, "nothing refuses; the floor no longer protects anything")
        if case .low = observed[1] {} else { XCTFail("the warning band is unreachable: \(observed[1])") }
        if case .sufficient = observed[2] {} else { XCTFail("an empty phone is not sufficient: \(observed[2])") }
        // And the shipped floor is a duration a person would recognise, not an
        // accident of arithmetic: refusing under five minutes, warning under an
        // hour. Asserted because these are the numbers a user experiences.
        XCTAssertEqual(floor.refuseBelowSeconds, 300)
        XCTAssertEqual(floor.warnBelowSeconds, 3_600)
    }

    // MARK: - The unit the decision is made in

    func testBytesPerSecondIsTheDeclaredPCMAndNotAGuess() {
        // s16le, mono, as declared once in `session_start`.
        XCTAssertEqual(StorageReserve.bytesPerSecond(sampleRate: 16_000), 32_000)
        XCTAssertEqual(StorageReserve.bytesPerSecond(sampleRate: 48_000), 96_000)
    }

    func testTheDescriptionIsCoarseBecauseTheMeasurementIs() {
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 0), "less than a minute")
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 59), "less than a minute")
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 60), "about 1 minute")
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 3_599), "about 59 minutes")
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 3_600), "about 1 hour")
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: 7_200), "about 2 hours")
        // A negative reading reaches this only through a caller that has already
        // gone wrong; it must still produce a sentence rather than "about -1".
        XCTAssertEqual(StorageReserve.describe(remainingSeconds: -5), "less than a minute")
    }

    // MARK: - The one syscall

    /// Closure injection means every test above runs without touching a volume,
    /// which is the point — and it also means the real query has no coverage at
    /// all.  A mistyped resource key returns `nil` rather than failing to
    /// compile, which would route every phone in production to `.unmeasurable`
    /// while this file stayed green.  This pins the key and nothing else.
    func testTheRealCapacityQueryAnswersForADirectoryThatExists() throws {
        let directory = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-reserve-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let bytes = try XCTUnwrap(
            StorageReserve.availableBytes(onVolumeContaining: directory),
            "volumeAvailableCapacityForImportantUsage returned nothing; the key is wrong "
                + "and every device would read as unmeasurable"
        )
        XCTAssertGreaterThan(bytes, 0)
    }

    func testACapacityQueryAgainstAPathThatIsNotThereReportsNothingRatherThanZero() {
        let missing = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-absent-\(UUID().uuidString)")
        // Nil, not 0: zero would be a measurement, and this is the absence of
        // one. The caller's job is to hand over a directory that exists, and
        // the writer does — this pins what happens when it does not.
        XCTAssertNil(StorageReserve.availableBytes(onVolumeContaining: missing))
    }
}
