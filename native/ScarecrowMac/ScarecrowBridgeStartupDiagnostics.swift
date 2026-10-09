import Darwin
import Dispatch
import Foundation
import ScarecrowShared

enum ScarecrowBridgeStartupDiagnosticStream: String, Sendable {
    case stdout
    case stderr
}

enum ScarecrowBridgeStartupDiagnosticParser {
    private static let startupPhases: Set<String> = [
        "bridge_log_configuring",
        "supervisor_worker_launch",
        "worker_permission_repair",
        "worker_runtime_recovery",
        "worker_socket_bind",
        "worker_socket_bound",
    ]
    private static let exceptionTypes: Set<String> = [
        "BlockingIOError",
        "FileNotFoundError",
        "ImportError",
        "ModuleNotFoundError",
        "OSError",
        "PermissionError",
        "RuntimeError",
        "TimeoutError",
        "TypeError",
        "ValueError",
    ]
    private static let startupSources: Set<String> = [
        "__main__.py",
        "component_configuration.py",
        "config.py",
        "logging_setup.py",
        "runtime.py",
        "server.py",
        "supervisor.py",
    ]

    static func fact(for line: String) -> String? {
        guard !line.isEmpty else { return nil }
        guard line.unicodeScalars.allSatisfy({ (0x20...0x7e).contains($0.value) }) else {
            return "unclassified_output"
        }

        let prefix = "SCARECROW_STARTUP phase="
        if line.hasPrefix(prefix) {
            let phase = String(line.dropFirst(prefix.count))
            return startupPhases.contains(phase) ? "phase=\(phase)" : "unclassified_output"
        }

        if let source = tracebackFact(for: line) { return source }
        if let separator = line.firstIndex(of: ":") {
            let name = String(line[..<separator])
            if exceptionTypes.contains(name) { return "exception=\(name)" }
        }
        return "unclassified_output"
    }

    private static func tracebackFact(for line: String) -> String? {
        guard let opening = line.range(of: "File \"") else { return nil }
        let afterOpening = line[opening.upperBound...]
        guard let closing = afterOpening.firstIndex(of: "\"") else { return nil }
        let path = afterOpening[..<closing]
        guard let basename = path.split(separator: "/").last,
              startupSources.contains(String(basename)) else {
            return nil
        }
        let suffix = afterOpening[closing...].dropFirst()
        let location = ", line "
        guard suffix.hasPrefix(location) else { return nil }
        let number = suffix.dropFirst(location.count).prefix { $0.isNumber }
        guard !number.isEmpty,
              let lineNumber = Int(number),
              (1...100_000).contains(lineNumber) else {
            return nil
        }
        return "source=\(basename) line=\(lineNumber)"
    }
}

struct ScarecrowBridgeStartupLineParser {
    private static let maximumLineBytes = 1_024
    private var line: [UInt8] = []
    private var discardingLongLine = false

    mutating func append(
        _ bytes: ArraySlice<UInt8>
    ) -> [String] {
        var facts: [String] = []
        for byte in bytes {
            guard byte == 0x0a else {
                guard !discardingLongLine else { continue }
                if line.count == Self.maximumLineBytes {
                    line.removeAll(keepingCapacity: true)
                    discardingLongLine = true
                } else {
                    line.append(byte)
                }
                continue
            }

            if !discardingLongLine {
                if line.last == 0x0d { line.removeLast() }
                if !line.isEmpty {
                    let decoded = String(bytes: line, encoding: .utf8)
                    facts.append(
                        decoded.flatMap {
                            ScarecrowBridgeStartupDiagnosticParser.fact(for: $0)
                        } ?? "unclassified_output")
                }
            }
            line.removeAll(keepingCapacity: true)
            discardingLongLine = false
        }
        return facts
    }
}

/// Drains owned child output without retaining or logging its arbitrary contents.
final class ScarecrowBridgeStartupDiagnostics: @unchecked Sendable {
    private let stdout: ScarecrowBridgeStartupDiagnosticPipe
    private let stderr: ScarecrowBridgeStartupDiagnosticPipe

    init(
        stdout: FileHandle,
        stderr: FileHandle,
        logger: ScarecrowLog = .shared
    ) {
        self.stdout = ScarecrowBridgeStartupDiagnosticPipe(
            handle: stdout, stream: .stdout, logger: logger)
        self.stderr = ScarecrowBridgeStartupDiagnosticPipe(
            handle: stderr, stream: .stderr, logger: logger)
    }

    func start() {
        stdout.start()
        stderr.start()
    }

    func close() {
        stdout.close()
        stderr.close()
    }

    func finish() {
        close()
    }

    deinit { close() }
}

private final class ScarecrowBridgeStartupDiagnosticPipe: @unchecked Sendable {
    private static let maximumReservedFacts = 16
    private static let maximumDetailFacts = 8
    private let handle: FileHandle
    private let descriptor: Int32
    private let canDrainNonblocking: Bool
    private let stream: ScarecrowBridgeStartupDiagnosticStream
    private let logger: ScarecrowLog
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.bridge-diagnostics")
    private var source: DispatchSourceRead?
    private var parser = ScarecrowBridgeStartupLineParser()
    private var loggedReservedFacts = Set<String>()
    private var loggedDetailFacts = Set<String>()
    private var closed = false

    init(handle: FileHandle, stream: ScarecrowBridgeStartupDiagnosticStream, logger: ScarecrowLog) {
        self.handle = handle
        self.stream = stream
        self.logger = logger
        descriptor = handle.fileDescriptor
        let flags = Darwin.fcntl(descriptor, F_GETFL)
        canDrainNonblocking = flags >= 0
            && Darwin.fcntl(descriptor, F_SETFL, flags | O_NONBLOCK) >= 0
    }

    func start() {
        queue.async { [self] in
            guard !closed else { return }
            guard canDrainNonblocking else {
                closeOnQueue()
                return
            }
            let reader = DispatchSource.makeReadSource(fileDescriptor: descriptor, queue: queue)
            source = reader
            reader.setEventHandler { [weak self] in
                guard let self else { return }
                self.drain(descriptor: self.descriptor)
            }
            reader.setCancelHandler { [handle] in try? handle.close() }
            reader.resume()
        }
    }

    func close() {
        queue.async { [self] in
            guard !closed else { return }
            if canDrainNonblocking { drain(descriptor: descriptor) }
            closeOnQueue()
        }
    }

    private func drain(descriptor: Int32) {
        var bytes = [UInt8](repeating: 0, count: 4_096)
        for _ in 0..<16 where !closed {
            let count = bytes.withUnsafeMutableBytes { buffer in
                Darwin.read(descriptor, buffer.baseAddress, buffer.count)
            }
            if count > 0 {
                for fact in parser.append(bytes.prefix(count)) {
                    log(fact)
                }
                continue
            }
            if count == 0 {
                closeOnQueue()
                return
            }
            if errno == EINTR { continue }
            if errno == EAGAIN || errno == EWOULDBLOCK { return }
            closeOnQueue()
            return
        }
    }

    private func log(_ fact: String) {
        if fact.hasPrefix("phase=") || fact.hasPrefix("exception=") {
            guard loggedReservedFacts.count < Self.maximumReservedFacts,
                  loggedReservedFacts.insert(fact).inserted else { return }
        } else {
            guard loggedDetailFacts.count < Self.maximumDetailFacts,
                  loggedDetailFacts.insert(fact).inserted else { return }
        }
        logger.info(
            ScarecrowLogCategory.bridge,
            "child_startup_observation stream=\(stream.rawValue) \(fact)")
    }

    private func closeOnQueue() {
        guard !closed else { return }
        closed = true
        guard let source else {
            try? handle.close()
            return
        }
        self.source = nil
        source.setEventHandler {}
        source.cancel()
    }
}
