import AVFoundation
import XCTest

/// Format conversion runs headless: building formats, a converter, and PCM
/// buffers touches no microphone and needs no audio session, so the whole path
/// from a hardware-shaped buffer to contract PCM is testable on a simulator.
final class PCMConverterTests: XCTestCase {
    private func hardwareFormat(sampleRate: Double = 48_000, channels: AVAudioChannelCount = 1) -> AVAudioFormat {
        AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: channels)!
    }

    private func buffer(
        format: AVAudioFormat,
        frames: AVAudioFrameCount,
        fill: (Int, Int) -> Float = { _, _ in 0 }
    ) -> AVAudioPCMBuffer {
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)!
        buffer.frameLength = frames
        for channel in 0..<Int(format.channelCount) {
            let data = buffer.floatChannelData![channel]
            for frame in 0..<Int(frames) {
                data[frame] = fill(channel, frame)
            }
        }
        return buffer
    }

    func testOutputFormatIsExactlyTheContractPCM() throws {
        let converter = try XCTUnwrap(PCMConverter(inputFormat: hardwareFormat()))

        XCTAssertEqual(converter.outputFormat.sampleRate, 16_000)
        XCTAssertEqual(converter.outputFormat.channelCount, 1)
        XCTAssertEqual(converter.outputFormat.commonFormat, .pcmFormatInt16)
    }

    func testFortyEightKilohertzIsResampledToSixteenAcrossASequenceOfBuffers() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))

        // Measured, not assumed: a single buffer comes back short because the
        // resampler retains part of its input, so the meaningful assertion is
        // over a sequence. 10 x 4800 frames at 48 kHz is 1 s => 16000 samples.
        var total = 0
        for _ in 0..<10 {
            total += try converter.convert(buffer(format: format, frames: 4_800)).count
        }
        total += try converter.drain().count

        XCTAssertEqual(Double(total), 16_000, accuracy: 16)
    }

    func testASingleBufferIsShortOnlyByABoundedStartupDelay() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))

        let samples = try converter.convert(buffer(format: format, frames: 4_800))

        // Held-back samples are delay, not loss; they arrive on the next call.
        // The bound matters because anything larger would be audible at start.
        XCTAssertLessThanOrEqual(1_600 - samples.count, 320, "startup delay exceeds 20 ms")
        XCTAssertGreaterThan(samples.count, 1_000)
    }

    func testTheConverterTailIsFlushedRatherThanLost() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))
        var streamed = 0
        for _ in 0..<5 {
            streamed += try converter.convert(buffer(format: format, frames: 4_800) { _, _ in 0.25 }).count
        }

        let tail = try converter.drain()

        // 5 x 4800 frames is 8000 samples at 16 kHz. Without the drain the
        // session's last fraction of a second is silently absent.
        XCTAssertGreaterThan(tail.count, 0, "the resampler was holding audio that stop() would have dropped")
        XCTAssertEqual(Double(streamed + tail.count), 8_000, accuracy: 16)
    }

    func testStereoInputIsDownmixedToOneChannel() throws {
        let format = hardwareFormat(channels: 2)
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))

        var samples: [Int16] = []
        for _ in 0..<5 {
            samples += try converter.convert(buffer(format: format, frames: 4_800) { _, _ in 0.5 })
        }
        samples += try converter.drain()

        XCTAssertEqual(Double(samples.count), 8_000, accuracy: 16)
        XCTAssertTrue(samples.contains { $0 != 0 }, "a downmix of non-silent input is not silence")
    }

    func testSilenceConvertsToSilenceRatherThanNoise() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))

        let samples = try converter.convert(buffer(format: format, frames: 4_800))

        XCTAssertFalse(samples.isEmpty)
        XCTAssertTrue(samples.allSatisfy { $0 == 0 })
    }

    func testASineSurvivesConversionAtRoughlyItsOriginalLevel() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))
        // 1 kHz is well under the 8 kHz Nyquist limit of the 16 kHz target, so
        // it must survive rather than alias.
        let tone = buffer(format: format, frames: 9_600) { _, frame in
            0.5 * sin(2 * .pi * 1_000 * Float(frame) / 48_000)
        }

        let samples = try converter.convert(tone)

        let peak = samples.map { abs(Int($0)) }.max() ?? 0
        XCTAssertGreaterThan(peak, Int(0.4 * 32_767), "a 1 kHz tone at half scale must not lose level")
        XCTAssertLessThanOrEqual(peak, 32_767)
    }

    func testConverterStateIsCarriedAcrossBuffersSoTotalLengthTracksTheRatio() throws {
        // A converter rebuilt per buffer restarts its filter every 10 ms.
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))

        var total = 0
        for _ in 0..<50 {
            total += try converter.convert(buffer(format: format, frames: 480)).count
        }

        // 50 x 480 frames at 48 kHz is 500 ms => 8000 samples at 16 kHz.
        // A converter rebuilt per buffer drifts well outside this bound.
        XCTAssertEqual(Double(total), 8_000, accuracy: 64)
    }

    func testEmptyBufferConvertsToNothingWithoutError() throws {
        let format = hardwareFormat()
        let converter = try XCTUnwrap(PCMConverter(inputFormat: format))
        let empty = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 512)!
        empty.frameLength = 0

        XCTAssertEqual(try converter.convert(empty), [])
    }
}
