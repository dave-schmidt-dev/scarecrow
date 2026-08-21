import XCTest

/// Every rule the framing core owes the session contract, exercised without a
/// microphone. These run headless on the simulator precisely because
/// `FrameProducer` imports Foundation and nothing else.
final class FrameProducerTests: XCTestCase {
    private let rate = 16_000
    private let frameSamples = 320
    private var nsPerFrame: UInt64 { 20_000_000 }

    private func pcm(_ count: Int, value: Int16 = 1) -> [Int16] {
        Array(repeating: value, count: count)
    }

    private func nanoseconds(forSamples count: Int) -> UInt64 {
        UInt64(count) * 1_000_000_000 / UInt64(16_000)
    }

    // MARK: - Chunking

    func testRaggedBuffersAreChunkedIntoWholeFramesWithACarriedRemainder() {
        var producer = FrameProducer()

        let first = producer.ingest(samples: pcm(500), hostTimestampNS: 0)
        XCTAssertEqual(first.frames.count, 1)
        XCTAssertEqual(first.frames[0].sampleCount, frameSamples)
        XCTAssertEqual(producer.pendingSampleCount, 180)

        let second = producer.ingest(samples: pcm(200), hostTimestampNS: nanoseconds(forSamples: 500))
        XCTAssertEqual(second.frames.count, 1)
        XCTAssertEqual(producer.pendingSampleCount, 60)
        XCTAssertNil(first.discontinuity)
        XCTAssertNil(second.discontinuity)
    }

    func testNoSampleIsEverLostAcrossRaggedBuffersAndFinish() {
        var producer = FrameProducer()
        let sizes = [7, 1, 512, 320, 33, 1024, 5, 160, 2048]
        var pushed = 0
        var emitted = 0
        var timestamp: UInt64 = 0

        for size in sizes {
            let production = producer.ingest(samples: pcm(size), hostTimestampNS: timestamp)
            emitted += production.frames.reduce(0) { $0 + $1.sampleCount }
            XCTAssertNil(production.discontinuity, "steady feed must not report a gap")
            pushed += size
            timestamp &+= nanoseconds(forSamples: size)
        }
        emitted += producer.finish().reduce(0) { $0 + $1.sampleCount }

        XCTAssertEqual(emitted, pushed, "framing must be lossless end to end")
        XCTAssertEqual(producer.pendingSampleCount, 0)
    }

    func testTrailingPartialFrameSurvivesFinish() {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(100), hostTimestampNS: 0)

        let tail = producer.finish()

        XCTAssertEqual(tail.count, 1)
        XCTAssertEqual(tail[0].sampleCount, 100, "the tail of a recording is never discarded")
        XCTAssertTrue(producer.finish().isEmpty, "finish is idempotent")
    }

    // MARK: - Sequence and timestamps

    func testSequenceIncrementsAndTimestampsFollowTheContractFormula() {
        var producer = FrameProducer()

        let production = producer.ingest(samples: pcm(frameSamples * 4), hostTimestampNS: 1_000)

        XCTAssertEqual(production.frames.map(\.sequence), [0, 1, 2, 3])
        XCTAssertEqual(production.frames.map(\.epoch), [0, 0, 0, 0])
        for (index, frame) in production.frames.enumerated() {
            XCTAssertEqual(frame.timestampNS, 1_000 &+ UInt64(index) * nsPerFrame)
            XCTAssertEqual(frame.durationNS, nsPerFrame)
        }
    }

    func testTimestampsDoNotDriftOverAThousandFrames() {
        var producer = FrameProducer()
        var timestamp: UInt64 = 0
        var seen: [PCMFrame] = []

        // 190-sample buffers never align to a 320-sample frame, so every frame
        // timestamp is derived from a carried anchor rather than handed to us.
        for _ in 0..<2_000 {
            seen.append(contentsOf: producer.ingest(samples: pcm(190), hostTimestampNS: timestamp).frames)
            timestamp &+= nanoseconds(forSamples: 190)
        }

        XCTAssertGreaterThan(seen.count, 1_000)
        for (index, frame) in seen.enumerated() {
            XCTAssertEqual(
                frame.timestampNS,
                UInt64(index) * nsPerFrame,
                "frame \(index) drifted; timestamps must derive from an anchor, not accumulate"
            )
        }
    }

    // MARK: - Discontinuity

    func testJitterInsideToleranceIsNotADiscontinuity() {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(frameSamples), hostTimestampNS: 0)

        let jittered = producer.ingest(samples: pcm(frameSamples), hostTimestampNS: nsPerFrame + 120_000)

        XCTAssertNil(jittered.discontinuity, "120 µs is inside the 125 µs tolerance")
        XCTAssertEqual(jittered.frames.map(\.epoch), [0])
        XCTAssertEqual(jittered.frames.map(\.sequence), [1])
    }

    func testAHardwareGapBreaksTheEpochAndReportsTheLostSamples() throws {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(frameSamples + 100), hostTimestampNS: 0)

        // 20 ms later than the samples we hold imply: a real gap, not jitter.
        let afterGap = producer.ingest(
            samples: pcm(frameSamples),
            hostTimestampNS: nanoseconds(forSamples: frameSamples + 100) + nsPerFrame
        )

        let discontinuity = try XCTUnwrap(afterGap.discontinuity)
        XCTAssertEqual(discontinuity.reason, .hardwareGap)
        XCTAssertEqual(discontinuity.previousEpoch, 0)
        XCTAssertEqual(discontinuity.epoch, 1)
        XCTAssertEqual(discontinuity.estimatedLostSamples, frameSamples)

        // The 100 carried samples are flushed as a short frame in the OLD epoch,
        // then the new epoch restarts numbering.
        XCTAssertEqual(afterGap.frames.count, 2)
        XCTAssertEqual(afterGap.frames[0].sampleCount, 100)
        XCTAssertEqual(afterGap.frames[0].epoch, 0)
        XCTAssertEqual(afterGap.frames[1].epoch, 1)
        XCTAssertEqual(afterGap.frames[1].sequence, 0)
    }

    func testGapsAreNeverPaddedWithSilence() {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(frameSamples, value: 32), hostTimestampNS: 0)

        // A one-second hole. Padding it would emit 50 frames of fabricated audio.
        let afterGap = producer.ingest(
            samples: pcm(frameSamples, value: 32),
            hostTimestampNS: nsPerFrame + 1_000_000_000
        )

        XCTAssertEqual(afterGap.frames.count, 1, "a gap is declared, never filled in")
        XCTAssertFalse(afterGap.frames.contains { $0.samples.contains(0) })
        XCTAssertEqual(afterGap.discontinuity?.estimatedLostSamples, 16_000)
    }

    func testExplicitDiscontinuityFlushesThePartialFrameBeforeBreakingTheEpoch() {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(frameSamples + 50), hostTimestampNS: 0)

        let production = producer.markDiscontinuity(reason: .interruptionBegan)

        XCTAssertEqual(production.frames.count, 1)
        XCTAssertEqual(production.frames[0].sampleCount, 50)
        XCTAssertEqual(production.frames[0].epoch, 0, "captured audio belongs to the epoch it was captured in")
        XCTAssertEqual(production.discontinuity?.reason, .interruptionBegan)
        XCTAssertEqual(production.discontinuity?.epoch, 1)
        XCTAssertNil(production.discontinuity?.estimatedLostSamples, "an interruption's loss is not measurable here")
        XCTAssertEqual(producer.currentEpoch, 1)
    }

    func testEpochsNeverRepeatAcrossRepeatedInterruptions() {
        var producer = FrameProducer()
        var epochs: [Int] = []

        for _ in 0..<5 {
            _ = producer.ingest(samples: pcm(frameSamples), hostTimestampNS: 0)
            epochs.append(producer.markDiscontinuity(reason: .interruptionEnded).discontinuity!.epoch)
        }

        XCTAssertEqual(epochs, [1, 2, 3, 4, 5])
        XCTAssertEqual(Set(epochs).count, epochs.count, "a reused epoch would conflate two recordings")
    }

    func testTimestampsAfterAnExplicitDiscontinuityRestartFromTheNewHostClock() {
        var producer = FrameProducer()
        _ = producer.ingest(samples: pcm(frameSamples), hostTimestampNS: 0)
        _ = producer.markDiscontinuity(reason: .pause)

        let resumed = producer.ingest(samples: pcm(frameSamples), hostTimestampNS: 9_000_000_000)

        XCTAssertNil(resumed.discontinuity, "the pause already broke continuity; do not report it twice")
        XCTAssertEqual(resumed.frames.map(\.timestampNS), [9_000_000_000])
        XCTAssertEqual(resumed.frames.map(\.sequence), [0])
    }

    // MARK: - Configuration

    func testEmptyBufferIsANoOp() {
        var producer = FrameProducer()
        let production = producer.ingest(samples: [], hostTimestampNS: 0)
        XCTAssertTrue(production.frames.isEmpty)
        XCTAssertNil(production.discontinuity)
    }

    func testDefaultConfigurationMatchesTheSessionContract() {
        let configuration = FrameProducerConfiguration()
        XCTAssertEqual(configuration.sampleRate, 16_000)
        XCTAssertEqual(configuration.frameSamples, 320, "320 samples at 16 kHz is the contract's 20 ms cap")
        XCTAssertEqual(configuration.toleranceNS, 125_000)
    }
}
