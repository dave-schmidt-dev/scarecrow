import XCTest

/// The audio file is the product.  Everything downstream — the Mac's
/// transcription, the archive's hashes, the user's recording — reads bytes this
/// type wrote, and until now nothing read them back in a test.
///
/// The assertion that carries most of this file is **declared size ==
/// fileLength - 44**.  It is chosen over "the header says what I expected"
/// because it needs no opinion about which side is wrong: a header that
/// over-declares and a file that under-writes are the same failure to a reader,
/// and this catches both without the test having to know which happened.
final class WAVWriterTests: XCTestCase {
    private var directory = URL(fileURLWithPath: "/dev/null")

    override func setUpWithError() throws {
        try super.setUpWithError()
        directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("wavwriter-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: directory)
        try super.tearDownWithError()
    }

    private func audioURL(_ name: String = "audio.wav") -> URL {
        directory.appendingPathComponent(name)
    }

    // MARK: - What the header claims versus what is there

    func testTheDeclaredDataSizeIsExactlyTheBytesOnDisk() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append(Array(repeating: Int16(1_000), count: 480))
        try writer.append(Array(repeating: Int16(-1_000), count: 480))
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }

        let file = try Data(contentsOf: url)
        let declared = try Self.declaredDataByteCount(file)
        XCTAssertEqual(declared, file.count - 44)
        // Not redundant with the line above.  The initialiser writes a
        // structurally valid header declaring *zero*, and close patches it: a
        // writer whose patch never happened satisfies every "the header parses"
        // assertion while declaring an empty recording.  Zero has to be ruled
        // out explicitly or this test passes for a file with no audio in it.
        XCTAssertEqual(declared, 960 * 2)
    }

    func testTheRiffSizeAgreesWithTheDataSize() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append(Array(repeating: Int16(7), count: 100))
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }

        let file = try Data(contentsOf: url)
        XCTAssertEqual(try Self.uint32(file, at: 4), UInt32(file.count - 8), "RIFF size is everything after the first 8 bytes")
        XCTAssertEqual(try Self.declaredDataByteCount(file), file.count - 44)
    }

    func testAStereoFileDoesNotDeclareTwiceTheAudioItHolds() throws {
        // `append` takes interleaved samples, so `samples.count` already counts
        // both channels.  Multiplying by the channel count a second time at
        // close declares a file twice the size of the one on disk — a reader
        // that trusts the header runs off the end into whatever follows.
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000, channels: 2)
        try writer.append(Array(repeating: Int16(3), count: 400))   // 200 frames
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }

        let file = try Data(contentsOf: url)
        XCTAssertEqual(try Self.declaredDataByteCount(file), file.count - 44)
        XCTAssertEqual(file.count, 44 + 800)
    }

    func testTheHeaderDescribesTheFormatItActuallyWrote() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 48_000, channels: 2)
        try writer.append(Array(repeating: Int16(0), count: 8))
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }

        let file = try Data(contentsOf: url)
        XCTAssertEqual(Self.ascii(file, at: 0, count: 4), "RIFF")
        XCTAssertEqual(Self.ascii(file, at: 8, count: 4), "WAVE")
        XCTAssertEqual(Self.ascii(file, at: 12, count: 4), "fmt ")
        XCTAssertEqual(try Self.uint32(file, at: 16), 16, "PCM fmt chunk length")
        XCTAssertEqual(try Self.uint16(file, at: 20), 1, "format tag: PCM")
        XCTAssertEqual(try Self.uint16(file, at: 22), 2, "channels")
        XCTAssertEqual(try Self.uint32(file, at: 24), 48_000, "sample rate")
        XCTAssertEqual(try Self.uint32(file, at: 28), 48_000 * 4, "byte rate")
        XCTAssertEqual(try Self.uint16(file, at: 32), 4, "block align")
        XCTAssertEqual(try Self.uint16(file, at: 34), 16, "bits per sample")
        XCTAssertEqual(Self.ascii(file, at: 36, count: 4), "data")
    }

    func testSamplesSurviveTheRoundTripIncludingTheNegativeExtreme() throws {
        // s16le is signed, and the write path goes through `UInt16(bitPattern:)`.
        // The extremes are where a sign mistake shows: `Int16.min` is the one
        // value whose magnitude has no positive counterpart.
        let written: [Int16] = [0, 1, -1, Int16.max, Int16.min, 256, -256]
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append(written)
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }

        let file = try Data(contentsOf: url)
        var read: [Int16] = []
        for index in stride(from: 44, to: file.count, by: 2) {
            let low = UInt16(file[index])
            let high = UInt16(file[index + 1])
            read.append(Int16(bitPattern: low | (high << 8)))
        }
        XCTAssertEqual(read, written)
    }

    func testARecordingWithNoAudioIsAFileThatSaysSoRatherThanOne() throws {
        // A session that captured nothing is an ordinary outcome, not an error.
        // What it must not be is a file that *declares* audio it does not have.
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        guard case let .success(count) = writer.closeDurably() else { return XCTFail("close refused") }
        XCTAssertEqual(count, 0)

        let file = try Data(contentsOf: url)
        XCTAssertEqual(file.count, 44, "header only")
        XCTAssertEqual(try Self.declaredDataByteCount(file), 0)
    }

    // MARK: - The incomplete marker

    func testTheMarkerStandsUntilDurabilityIsProven() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: writer.incompleteMarkerURL.path),
            "a file being written is not a file that may be read"
        )
        try writer.append([1, 2, 3, 4])
        XCTAssertTrue(FileManager.default.fileExists(atPath: writer.incompleteMarkerURL.path))
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }
        XCTAssertFalse(FileManager.default.fileExists(atPath: writer.incompleteMarkerURL.path))
    }

    func testAnAbandonedWriterLeavesTheMarkerStanding() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append([9, 9])
        writer.abandon()
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: writer.incompleteMarkerURL.path),
            "abandon proves nothing, so it must claim nothing"
        )
    }

    func testCloseAfterAbandonDoesNotReportSuccess() throws {
        // `abandon` and `closeDurably` both set `isClosed`, so the early return
        // in close cannot tell "already closed durably" from "abandoned".  It
        // answers the second with the verdict belonging to the first: success,
        // for a file whose header was never patched and whose marker is still
        // on disk.  That is this project's recurring defect — a state with no
        // outcome borrowing one that has.
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append(Array(repeating: Int16(5), count: 100))
        writer.abandon()

        guard case .failure = writer.closeDurably() else {
            return XCTFail("an abandoned file reported a durable close")
        }
        let file = try Data(contentsOf: url)
        XCTAssertEqual(try Self.declaredDataByteCount(file), 0, "the header really was never patched")
    }

    func testClosingTwiceIsStillSuccess() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append([1, 2])
        guard case let .success(first) = writer.closeDurably() else { return XCTFail("close refused") }
        guard case let .success(second) = writer.closeDurably() else {
            return XCTFail("a second close of a durably closed file is not a failure")
        }
        XCTAssertEqual(first, 2)
        XCTAssertEqual(second, 2, "equal to each other is also true of two zeroes")
    }

    // MARK: - Refusals

    func testWritingAfterCloseIsRefused() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }
        XCTAssertThrowsError(try writer.append([1, 2, 3])) { error in
            XCTAssertEqual((error as? SessionWriterError)?.code, "wav_write_after_close")
        }
    }

    func testAppendingNothingIsNotAWrite() throws {
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000)
        try writer.append([])
        XCTAssertEqual(writer.sampleCount, 0)
        guard case .success = writer.closeDurably() else { return XCTFail("close refused") }
        XCTAssertEqual(try Data(contentsOf: url).count, 44)
    }

    func testAFileThatCannotBeCreatedFailsTheStartRatherThanTheClose() {
        let url = directory
            .appendingPathComponent("no-such-directory", isDirectory: true)
            .appendingPathComponent("audio.wav")
        XCTAssertThrowsError(try WAVWriter(url: url, sampleRate: 16_000)) { error in
            // Named, not a raw Foundation error: the marker is written before
            // the WAV, so it is the first thing that can fail, and an unguarded
            // throw here reaches `IOSSessionWriter`'s catch-all as a code the
            // session contract never listed.
            XCTAssertEqual((error as? SessionWriterError)?.code, "wav_marker_create_failed")
        }
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: url.appendingPathExtension("incomplete").path),
            "a start that failed leaves no marker behind to be swept later"
        )
    }

    func testAFileTooLargeToDescribeIsRefusedRatherThanTrapping() throws {
        // `UInt32(36 + dataByteCount)` traps on overflow in Swift; it does not
        // wrap.  So the untreated version of this is a crash at close, which
        // costs the whole session — the transcript and the metrics go with it.
        // A refusal costs the header patch only: the audio bytes are still on
        // disk and the marker still says so.
        let url = audioURL()
        let writer = try WAVWriter(url: url, sampleRate: 16_000, maxDataByteCount: 8)
        try writer.append(Array(repeating: Int16(1), count: 100))

        guard case let .failure(error) = writer.closeDurably() else {
            return XCTFail("a file too large to describe reported a durable close")
        }
        XCTAssertEqual(error.code, "wav_too_large")
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: writer.incompleteMarkerURL.path),
            "the header was never patched, so the file must not read as complete"
        )
        XCTAssertEqual(try Data(contentsOf: url).count, 44 + 200, "the audio itself is still there")
    }

    func testTheCeilingIsTheLargestFileARiffHeaderCanDescribe() {
        XCTAssertEqual(UInt32(exactly: 36 + WAVWriter.riffCeiling), UInt32.max)
        XCTAssertNil(
            UInt32(exactly: 36 + WAVWriter.riffCeiling + 1),
            "one byte above the ceiling is the value that would have trapped"
        )
    }

    // MARK: - Reading the header back

    private static func ascii(_ data: Data, at offset: Int, count: Int) -> String {
        String(decoding: data[offset..<(offset + count)], as: UTF8.self)
    }

    private static func uint16(_ data: Data, at offset: Int) throws -> UInt16 {
        try XCTUnwrap(
            data.count > offset + 1
                ? UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
                : nil
        )
    }

    private static func uint32(_ data: Data, at offset: Int) throws -> UInt32 {
        try XCTUnwrap(
            data.count > offset + 3
                ? (0..<4).reduce(UInt32(0)) { $0 | (UInt32(data[offset + $1]) << (8 * $1)) }
                : nil
        )
    }

    private static func declaredDataByteCount(_ data: Data) throws -> Int {
        XCTAssertEqual(ascii(data, at: 36, count: 4), "data", "reading the size of a chunk that is not there")
        return Int(try uint32(data, at: 40))
    }
}
