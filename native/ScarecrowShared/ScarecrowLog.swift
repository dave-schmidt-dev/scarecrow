import Foundation
import os

/// Severity ordering for Scarecrow's shared log.
///
/// The raw values are the ordering, so `level >= flushLevel` is the flush test
/// the file sink uses: anything at or above it (warning by default, info on the
/// Mac) is handed to the file at once. Warnings and errors reach disk before the
/// next statement runs, because the failures worth reading back are exactly the
/// ones that may kill the process before a buffered write lands.
public enum ScarecrowLogLevel: Int, Comparable, CaseIterable, Sendable {
    case debug = 0
    case info = 1
    case notice = 2
    case warning = 3
    case error = 4

    public static func < (lhs: Self, rhs: Self) -> Bool { lhs.rawValue < rhs.rawValue }

    /// Fixed width so rendered lines column-align in a pulled log file.
    public var token: String {
        switch self {
        case .debug: "DEBUG"
        case .info: "INFO "
        case .notice: "NOTE "
        case .warning: "WARN "
        case .error: "ERROR"
        }
    }

    /// `.error` and `.fault` are the two types the unified log persists by
    /// default, so warning and above survive to a sysdiagnose without the app
    /// having to opt each subsystem in.
    public var osLogType: OSLogType {
        switch self {
        case .debug: .debug
        case .info: .info
        case .notice: .default
        case .warning: .error
        case .error: .fault
        }
    }
}

/// Well-known category names. Free-form strings work, but a shared constant
/// keeps `log show --predicate 'category == "audio"'` honest across both apps.
public enum ScarecrowLogCategory: Sendable {
    public static let audio = "audio"
    public static let engine = "engine"
    public static let outbox = "outbox"
    public static let cloud = "cloud"
    public static let bridge = "bridge"
    public static let importer = "import"
    public static let ui = "ui"
}

/// One rendered log entry. Sinks receive this rather than a formatted string so
/// a sink can render for its own medium and tests can assert on the fields.
public struct ScarecrowLogRecord: Equatable, Sendable {
    public let timestamp: Date
    public let level: ScarecrowLogLevel
    public let category: String
    public let message: String

    public init(timestamp: Date, level: ScarecrowLogLevel, category: String, message: String) {
        self.timestamp = timestamp
        self.level = level
        self.category = category
        self.message = message
    }

    /// A single newline-free line, so a log file stays greppable line by line
    /// even when a message carries an embedded newline.
    public var line: String {
        let flattened = message
            .replacingOccurrences(of: "\r\n", with: "\\n")
            .replacingOccurrences(of: "\n", with: "\\n")
        return "\(Self.stamp(timestamp)) \(level.token) [\(category)] \(flattened)"
    }

    public static func stamp(_ date: Date) -> String { formatter.string(from: date) }

    // Formatters are documented thread-safe for formatting; the annotation
    // records that the immutability, not luck, is what makes this shared.
    nonisolated(unsafe) private static let formatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        return formatter
    }()
}

/// A destination for log records. Conformers must tolerate concurrent writes
/// from the main actor, the outbox actor, and ordinary dispatch queues.
public protocol ScarecrowLogSink: AnyObject, Sendable {
    func write(_ record: ScarecrowLogRecord)
    func flush()
}

/// Keeps the most recent records in memory. Backs both the test assertions and
/// any in-app diagnostics surface, so neither has to parse the file.
public final class ScarecrowMemoryLogSink: ScarecrowLogSink, @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [ScarecrowLogRecord] = []
    private let limit: Int

    public init(limit: Int = 2_000) { self.limit = max(1, limit) }

    public func write(_ record: ScarecrowLogRecord) {
        lock.withLock {
            storage.append(record)
            if storage.count > limit { storage.removeFirst(storage.count - limit) }
        }
    }

    public func flush() {}

    public var records: [ScarecrowLogRecord] { lock.withLock { storage } }

    public func drain() -> [ScarecrowLogRecord] {
        lock.withLock {
            defer { storage.removeAll(keepingCapacity: true) }
            return storage
        }
    }
}

/// Mirrors into the unified log so Console.app and `log stream` work while a
/// device is attached, without the app having to be launched from a terminal.
public final class ScarecrowOSLogSink: ScarecrowLogSink, @unchecked Sendable {
    private let subsystem: String
    private let lock = NSLock()
    private var loggers: [String: Logger] = [:]

    public init(subsystem: String = ScarecrowLog.defaultSubsystem) { self.subsystem = subsystem }

    public func write(_ record: ScarecrowLogRecord) {
        let logger = lock.withLock { () -> Logger in
            if let existing = loggers[record.category] { return existing }
            let created = Logger(subsystem: subsystem, category: record.category)
            loggers[record.category] = created
            return created
        }
        // `.public` because these are our own diagnostics, not user content --
        // the default would redact every interpolation to <private> and make a
        // pulled log useless.
        logger.log(level: record.level.osLogType, "\(record.message, privacy: .public)")
    }

    public func flush() {}
}

/// A size-rotated file sink under the app container.
///
/// The unified log is not retrievable from a locked-down device without a
/// sysdiagnose, so the file is the copy `xcrun devicectl device copy from`
/// pulls. It lives in Application Support rather than Caches because the system
/// may purge Caches at exactly the memory pressure worth investigating.
public final class ScarecrowFileLogSink: ScarecrowLogSink, @unchecked Sendable {
    public let fileURL: URL
    private let maximumBytes: Int
    private let retainedFiles: Int
    private let flushThreshold: Int
    private let flushLevel: ScarecrowLogLevel

    private let lock = NSLock()
    private var pending: [UInt8] = []
    /// Serial, so batches land in the order `write` enqueued them. It owns the
    /// handle and the rotation, keeping file I/O off the logging thread.
    private let io = DispatchQueue(label: "com.zerodelta.scarecrow.log-file", qos: .utility)
    private var handle: FileHandle?
    private var bytesOnDisk = 0

    public init(
        directory: URL,
        name: String = "scarecrow.log",
        maximumBytes: Int = 2 << 20,
        retainedFiles: Int = 3,
        flushThreshold: Int = 8 << 10,
        flushLevel: ScarecrowLogLevel = .warning
    ) throws {
        try ScarecrowPrivateFiles.createDirectory(at: directory)
        self.fileURL = directory.appendingPathComponent(name, isDirectory: false)
        self.maximumBytes = max(4 << 10, maximumBytes)
        self.retainedFiles = max(0, retainedFiles)
        self.flushThreshold = max(1, flushThreshold)
        self.flushLevel = flushLevel
        // The log directory is the app's own, so logs written before files were
        // owner-only are tightened too, rotated generations included.
        try? FileManager.default.setAttributes(
            [.posixPermissions: ScarecrowPrivateFiles.directoryPermissions], ofItemAtPath: directory.path)
        for url in rotatedURLs.dropFirst() where FileManager.default.fileExists(atPath: url.path) {
            try? ScarecrowPrivateFiles.restrictFile(at: url)
        }
        io.sync { openOnQueue() }
    }

    deinit { try? handle?.close() }

    public func write(_ record: ScarecrowLogRecord) {
        let encoded = Array((record.line + "\n").utf8)
        lock.withLock {
            pending.append(contentsOf: encoded)
            if record.level >= flushLevel || pending.count >= flushThreshold { enqueueLocked() }
        }
        if record.level >= .warning { io.sync {} }
    }

    /// Returns once everything written so far is on disk; quit relies on it.
    public func flush() {
        lock.withLock { enqueueLocked() }
        io.sync {}
    }

    /// Every file this sink owns, newest first. The caller pulls all of them,
    /// because the interesting run may have already rotated out of the head.
    public var rotatedURLs: [URL] {
        [fileURL] + (1...max(1, retainedFiles)).map { rotatedURL(index: $0) }
    }

    private func rotatedURL(index: Int) -> URL {
        fileURL.appendingPathExtension(String(index))
    }

    /// Hands the buffer to `io` under the lock, so batch order matches write order.
    private func enqueueLocked() {
        guard !pending.isEmpty else { return }
        let batch = Data(pending)
        pending.removeAll(keepingCapacity: true)
        io.async { self.appendOnQueue(batch) }
    }

    private func appendOnQueue(_ batch: Data) {
        rotateIfNeededOnQueue(adding: batch.count)
        guard let handle else { return }
        try? handle.write(contentsOf: batch)
        bytesOnDisk += batch.count
    }

    private func rotateIfNeededOnQueue(adding count: Int) {
        guard bytesOnDisk > 0, bytesOnDisk + count > maximumBytes else { return }
        try? handle?.close()
        handle = nil

        let manager = FileManager.default
        if retainedFiles == 0 {
            try? manager.removeItem(at: fileURL)
        } else {
            try? manager.removeItem(at: rotatedURL(index: retainedFiles))
            for index in stride(from: retainedFiles - 1, through: 1, by: -1) {
                let source = rotatedURL(index: index)
                guard manager.fileExists(atPath: source.path) else { continue }
                try? manager.moveItem(at: source, to: rotatedURL(index: index + 1))
            }
            try? manager.removeItem(at: rotatedURL(index: 1))
            try? manager.moveItem(at: fileURL, to: rotatedURL(index: 1))
        }
        openOnQueue()
    }

    private func openOnQueue() {
        let manager = FileManager.default
        if manager.fileExists(atPath: fileURL.path) {
            // A log written before files were owner-only keeps its old mode otherwise.
            try? ScarecrowPrivateFiles.restrictFile(at: fileURL)
        } else {
            ScarecrowPrivateFiles.createFile(at: fileURL)
        }
        handle = try? FileHandle(forWritingTo: fileURL)
        bytesOnDisk = Int((try? handle?.seekToEnd()) ?? 0 ?? 0)
    }
}

/// The process-wide log facade.
///
/// Deliberately not an actor and not `@MainActor`: it is called from the audio
/// drain queue, the outbox actor, and the main actor, and an isolated logger
/// would force an `await` at every call site -- which is precisely how logging
/// gets dropped from the paths that need it most.
public final class ScarecrowLog: @unchecked Sendable {
    public static let defaultSubsystem = "com.zerodelta.scarecrow"
    public static let shared = ScarecrowLog()

    private let lock = NSLock()
    private var sinks: [ScarecrowLogSink]
    private var threshold: ScarecrowLogLevel
    private let clock: @Sendable () -> Date

    public init(
        sinks: [ScarecrowLogSink] = [],
        minimumLevel: ScarecrowLogLevel = .info,
        clock: @escaping @Sendable () -> Date = { Date() }
    ) {
        self.sinks = sinks
        self.threshold = minimumLevel
        self.clock = clock
    }

    public var minimumLevel: ScarecrowLogLevel {
        get { lock.withLock { threshold } }
        set { lock.withLock { threshold = newValue } }
    }

    public func replaceSinks(_ replacement: [ScarecrowLogSink]) {
        lock.withLock { sinks = replacement }
    }

    public func addSink(_ sink: ScarecrowLogSink) {
        lock.withLock { sinks.append(sink) }
    }

    public func flush() {
        for sink in lock.withLock({ sinks }) { sink.flush() }
    }

    /// `@autoclosure` so an interpolated message costs nothing when the level is
    /// filtered out -- the debug lines in the audio path run per buffer.
    public func log(
        _ level: ScarecrowLogLevel,
        _ category: String,
        _ message: @autoclosure () -> String
    ) {
        let targets = lock.withLock { level >= threshold ? sinks : [] }
        guard !targets.isEmpty else { return }
        let record = ScarecrowLogRecord(
            timestamp: clock(),
            level: level,
            category: category,
            message: message()
        )
        for sink in targets { sink.write(record) }
    }

    public func debug(_ category: String, _ message: @autoclosure () -> String) {
        log(.debug, category, message())
    }

    public func info(_ category: String, _ message: @autoclosure () -> String) {
        log(.info, category, message())
    }

    public func notice(_ category: String, _ message: @autoclosure () -> String) {
        log(.notice, category, message())
    }

    public func warning(_ category: String, _ message: @autoclosure () -> String) {
        log(.warning, category, message())
    }

    public func error(_ category: String, _ message: @autoclosure () -> String) {
        log(.error, category, message())
    }

    /// `Library/Application Support/Scarecrow/Logs` inside the app container.
    public static func defaultLogDirectory() -> URL? {
        let manager = FileManager.default
        guard
            let base = try? manager.url(
                for: .applicationSupportDirectory,
                in: .userDomainMask,
                appropriateFor: nil,
                create: true
            )
        else { return nil }
        return base
            .appendingPathComponent("Scarecrow", isDirectory: true)
            .appendingPathComponent("Logs", isDirectory: true)
    }

    /// Installs the unified-log mirror plus the retrievable file, and returns
    /// the file's path so a caller can print it once at launch. Returning nil
    /// means the file sink could not be opened and only the mirror is live.
    @discardableResult
    public static func bootstrap(
        subsystem: String = defaultSubsystem,
        minimumLevel: ScarecrowLogLevel = .debug,
        directory: URL? = defaultLogDirectory(),
        flushLevel: ScarecrowLogLevel = .warning
    ) -> URL? {
        var installed: [ScarecrowLogSink] = [ScarecrowOSLogSink(subsystem: subsystem)]
        var location: URL?
        if let directory, let file = try? ScarecrowFileLogSink(directory: directory, flushLevel: flushLevel) {
            installed.append(file)
            location = file.fileURL
        }
        shared.replaceSinks(installed)
        shared.minimumLevel = minimumLevel
        return location
    }
}

extension ScarecrowLog {
    /// One call at app launch: install the sinks and write the banner.
    ///
    /// The banner exists so a log pulled off a device answers "which build is
    /// this?" without cross-referencing anything, and so the file's own path is
    /// recorded in the unified log where an attached console can read it.
    ///
    /// Under XCTest the file sink is skipped: a test host writing to the real
    /// container would interleave with a captured session and make a pulled log
    /// ambiguous. Tests exercise the sinks directly against a temporary
    /// directory instead.
    @discardableResult
    /// Modification time of the bundle executable, as a build identity.
    ///
    /// The version and build number are static across a debugging session, so
    /// they cannot answer "is the binary on the device the one I just built?"
    /// -- the question that costs a round trip when the answer is no. The
    /// executable's timestamp changes on every build and needs no bookkeeping.
    private static func buildStamp(_ bundle: Bundle) -> String {
        guard let executable = bundle.executableURL,
              let modified = try? FileManager.default
                  .attributesOfItem(atPath: executable.path)[.modificationDate] as? Date
        else { return "unknown" }
        return ScarecrowLogRecord.stamp(modified)
    }

    public static func bootstrapForApp(
        _ client: String,
        bundle: Bundle = .main,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        flushLevel: ScarecrowLogLevel = .warning
    ) -> URL? {
        let underTest = environment["XCTestConfigurationFilePath"] != nil
            || NSClassFromString("XCTestCase") != nil
        let location = bootstrap(
            directory: underTest ? nil : defaultLogDirectory(), flushLevel: flushLevel)
        let version = bundle.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        let build = bundle.infoDictionary?["CFBundleVersion"] as? String ?? "?"
        shared.notice(
            ScarecrowLogCategory.ui,
            "scarecrow \(client) \(version) (\(build)) built \(buildStamp(bundle))"
                + " launched; log=\(location?.path ?? "memory only")"
        )
        // Force the banner to disk. Notice is below the warning threshold that
        // flushes eagerly, so without this the file sits at zero bytes until
        // 8 KB accumulates -- and a launch that crashes before then is pulled
        // off the device as an empty file that cannot even name the build.
        shared.flush()
        return location
    }
}

public func scarecrowLog(
    _ level: ScarecrowLogLevel,
    _ category: String,
    _ message: @autoclosure () -> String
) {
    ScarecrowLog.shared.log(level, category, message())
}
