import Foundation
import XCTest
@testable import ScarecrowShared

final class ScarecrowLogTests: XCTestCase {
    private var directory: URL!

    override func setUpWithError() throws {
        try super.setUpWithError()
        directory = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-log-tests-\(UUID().uuidString)", isDirectory: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: directory)
        try super.tearDownWithError()
    }

    private func fixedClock(_ seconds: TimeInterval = 0) -> @Sendable () -> Date {
        { Date(timeIntervalSince1970: 1_700_000_000 + seconds) }
    }

    func testRenderedLineIsStableAndSingleLine() {
        let record = ScarecrowLogRecord(
            timestamp: Date(timeIntervalSince1970: 1_700_000_000),
            level: .warning,
            category: ScarecrowLogCategory.audio,
            message: "tap dropped\na buffer"
        )

        XCTAssertEqual(
            record.line,
            "2023-11-14T22:13:20.000Z WARN  [audio] tap dropped\\na buffer"
        )
        XCTAssertFalse(record.line.contains("\n"), "A log line must stay greppable.")
    }

    func testAFilteredMessageIsNeverBuilt() {
        let sink = ScarecrowMemoryLogSink()
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .notice, clock: fixedClock())
        var evaluated = 0
        func expensive() -> String {
            evaluated += 1
            return "expensive"
        }

        log.debug(ScarecrowLogCategory.audio, expensive())

        // The audio path logs per buffer at 100 calls a second. If a filtered
        // message still paid for its own interpolation, the instrumentation
        // would cost real time in shipping builds.
        XCTAssertEqual(evaluated, 0)

        log.info(ScarecrowLogCategory.audio, "filtered")
        log.notice(ScarecrowLogCategory.audio, "kept")
        log.error(ScarecrowLogCategory.audio, "kept")

        XCTAssertEqual(sink.records.map(\.message), ["kept", "kept"])
    }

    func testWarningsReachDiskBeforeTheNextStatement() throws {
        let sink = try ScarecrowFileLogSink(
            directory: directory,
            flushThreshold: 1 << 20
        )
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug, clock: fixedClock())

        log.info(ScarecrowLogCategory.audio, "buffered and not yet on disk")
        XCTAssertEqual(try String(contentsOf: sink.fileURL, encoding: .utf8), "")

        log.warning(ScarecrowLogCategory.audio, "must survive a crash")

        let contents = try String(contentsOf: sink.fileURL, encoding: .utf8)
        XCTAssertTrue(contents.contains("buffered and not yet on disk"))
        XCTAssertTrue(contents.contains("must survive a crash"))
    }

    func testTheFileRotatesAndRetainsThePreviousGeneration() throws {
        let sink = try ScarecrowFileLogSink(
            directory: directory,
            maximumBytes: 4 << 10,
            retainedFiles: 2,
            flushThreshold: 1
        )
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug, clock: fixedClock())

        for index in 0..<400 {
            log.info(ScarecrowLogCategory.audio, "entry \(index) \(String(repeating: "x", count: 64))")
        }
        sink.flush()

        let manager = FileManager.default
        XCTAssertTrue(manager.fileExists(atPath: sink.fileURL.path))
        XCTAssertTrue(
            manager.fileExists(atPath: sink.fileURL.appendingPathExtension("1").path),
            "Rotating without retaining the previous file loses the run being debugged."
        )
        let head = try String(contentsOf: sink.fileURL, encoding: .utf8)
        XCTAssertTrue(head.contains("entry 399"), "The newest entry belongs in the head file.")
        XCTAssertLessThanOrEqual(
            try manager.attributesOfItem(atPath: sink.fileURL.path)[.size] as? Int ?? .max,
            8 << 10
        )
    }

    func testTheLogDirectoryAndFileAreOwnerOnly() throws {
        let sink = try ScarecrowFileLogSink(directory: directory)
        sink.write(ScarecrowLogRecord(
            timestamp: Date(), level: .warning, category: ScarecrowLogCategory.audio, message: "private"))

        XCTAssertEqual(try mode(of: directory), 0o700)
        XCTAssertEqual(try mode(of: sink.fileURL), 0o600)
    }

    func testAnExistingWorldReadableLogIsTightenedOnOpen() throws {
        try FileManager.default.createDirectory(
            at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o755])
        let file = directory.appendingPathComponent("scarecrow.log")
        let rotated = directory.appendingPathComponent("scarecrow.log.1")
        for url in [file, rotated] {
            XCTAssertTrue(FileManager.default.createFile(
                atPath: url.path, contents: Data("old\n".utf8), attributes: [.posixPermissions: 0o644]))
        }

        _ = try ScarecrowFileLogSink(directory: directory)

        XCTAssertEqual(try mode(of: directory), 0o700)
        XCTAssertEqual(try mode(of: file), 0o600)
        XCTAssertEqual(try mode(of: rotated), 0o600)
    }

    func testPrivateFileHelpersApplyOwnerOnlyModes() throws {
        let nested = directory.appendingPathComponent("a/b", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: nested)
        let file = nested.appendingPathComponent("data.json")
        try Data("{}".utf8).writeOwnerOnly(to: file)

        XCTAssertEqual(try mode(of: directory), 0o700)
        XCTAssertEqual(try mode(of: nested), 0o700)
        XCTAssertEqual(try mode(of: file), 0o600)
    }

    private func mode(of url: URL) throws -> Int {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        return try XCTUnwrap(attributes[.posixPermissions] as? Int) & 0o777
    }

    func testEveryRotatedURLIsEnumeratedForRetrieval() throws {
        let sink = try ScarecrowFileLogSink(directory: directory, retainedFiles: 3)
        XCTAssertEqual(
            sink.rotatedURLs.map(\.lastPathComponent),
            ["scarecrow.log", "scarecrow.log.1", "scarecrow.log.2", "scarecrow.log.3"]
        )
    }

    func testConcurrentWritersDoNotLoseOrInterleaveRecords() throws {
        let sink = try ScarecrowFileLogSink(directory: directory, flushThreshold: 1)
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug, clock: fixedClock())

        DispatchQueue.concurrentPerform(iterations: 200) { index in
            log.info(ScarecrowLogCategory.audio, "concurrent-\(index)")
        }
        sink.flush()

        let lines = try String(contentsOf: sink.fileURL, encoding: .utf8)
            .split(separator: "\n", omittingEmptySubsequences: true)
        XCTAssertEqual(lines.count, 200)
        for line in lines {
            XCTAssertTrue(line.hasPrefix("2023-11-14T"), "A torn write would corrupt the prefix: \(line)")
        }
    }
}

final class ScarecrowTapCountersTests: XCTestCase {
    func testAcceptedBuffersAreDistinguishedFromEachRejectionReason() {
        let counters = ScarecrowTapCounters()

        counters.record(rejection: nil, frameCount: 1_024, channelCount: 1, sampleRate: 48_000)
        counters.record(
            rejection: .framesExceedCapacity,
            frameCount: 8_192,
            channelCount: 1,
            sampleRate: 48_000
        )
        counters.record(rejection: .queueFull, frameCount: 1_024, channelCount: 1, sampleRate: 48_000)
        counters.record(rejection: .queueFull, frameCount: 1_024, channelCount: 1, sampleRate: 48_000)

        let stats = counters.snapshot()
        XCTAssertEqual(stats.delivered, 4)
        XCTAssertEqual(stats.accepted, 1)
        XCTAssertEqual(stats.rejected, 3)
        XCTAssertEqual(stats.rejections[.framesExceedCapacity], 1)
        XCTAssertEqual(stats.rejections[.queueFull], 2)
        XCTAssertEqual(stats.largestFrameCount, 8_192)
        XCTAssertEqual(stats.lastSampleRate, 48_000)
    }

    /// The empty-WAV failure is silent by construction: nothing throws and the
    /// file is well-formed. The only signal is that every buffer was rejected,
    /// so that has to log above info.
    func testAnAllRejectedSessionReportsAtWarning() throws {
        let sink = ScarecrowMemoryLogSink()
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug)
        let counters = ScarecrowTapCounters()

        for _ in 0..<32 {
            counters.record(
                rejection: .framesExceedCapacity,
                frameCount: 8_192,
                channelCount: 1,
                sampleRate: 48_000
            )
        }
        counters.report("session end", log: log)

        let record = try XCTUnwrap(sink.records.last)
        XCTAssertEqual(record.level, .warning)
        XCTAssertTrue(record.message.contains("accepted=0"), record.message)
        XCTAssertTrue(record.message.contains("frames_exceed_capacity=32"), record.message)
        XCTAssertTrue(record.message.contains("maxFrames=8192"), record.message)
    }

    /// A tap that never fires at all is a different fault from one that fires
    /// and is rejected, and the log has to say which without ambiguity.
    func testATapThatNeverFiredSaysSoExplicitly() {
        let sink = ScarecrowMemoryLogSink()
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug)

        ScarecrowTapCounters().report("session end", log: log)

        XCTAssertEqual(sink.records.last?.level, .warning)
        XCTAssertEqual(sink.records.last?.message, "session end tap delivered no buffers at all")
    }

    func testCleanSessionsReportAtInfo() {
        let sink = ScarecrowMemoryLogSink()
        let log = ScarecrowLog(sinks: [sink], minimumLevel: .debug)
        let counters = ScarecrowTapCounters()

        counters.record(rejection: nil, frameCount: 1_024, channelCount: 1, sampleRate: 48_000)
        counters.report("in flight", log: log)

        XCTAssertEqual(sink.records.last?.level, .info)
        XCTAssertTrue(sink.records.last?.message.contains("rejected=0") ?? false)
    }

    func testResetClearsEveryField() {
        let counters = ScarecrowTapCounters()
        counters.record(rejection: .queueFull, frameCount: 512, channelCount: 2, sampleRate: 44_100)
        counters.reset()

        XCTAssertEqual(counters.snapshot(), ScarecrowTapStats())
    }

    func testCountersSurviveConcurrentRealtimeStyleWrites() {
        let counters = ScarecrowTapCounters()

        DispatchQueue.concurrentPerform(iterations: 1_000) { index in
            counters.record(
                rejection: index.isMultiple(of: 2) ? nil : .queueFull,
                frameCount: index,
                channelCount: 1,
                sampleRate: 48_000
            )
        }

        let stats = counters.snapshot()
        XCTAssertEqual(stats.delivered, 1_000)
        XCTAssertEqual(stats.accepted, 500)
        XCTAssertEqual(stats.rejections[.queueFull], 500)
        XCTAssertEqual(stats.largestFrameCount, 999)
    }
}
