import AppKit
import Foundation
import ScarecrowShared

/// What the Help menu hands to a support question: where the logs are, and a
/// short state summary safe to paste anywhere.
///
/// The summary is built from allowlisted values only (versions, enum states and
/// the plain failure sentence). It never includes a raw degraded reason, an
/// error message or a path, so nothing user-specific can leak through it.
public enum ScarecrowMacDiagnostics {
    public struct Snapshot: Equatable, Sendable {
        public var appVersion: String
        public var macOSVersion: String
        public var connection: String
        public var failureKind: ScarecrowBridgeFailureKind?
        public var runtime: String
        public var microphone: String

        public init(
            appVersion: String, macOSVersion: String, connection: String,
            failureKind: ScarecrowBridgeFailureKind?, runtime: String, microphone: String
        ) {
            self.appVersion = appVersion
            self.macOSVersion = macOSVersion
            self.connection = connection
            self.failureKind = failureKind
            self.runtime = runtime
            self.microphone = microphone
        }
    }

    /// The pasteable text, one `key: value` per line.
    public static func report(_ snapshot: Snapshot) -> String {
        var lines = [
            "Scarecrow \(snapshot.appVersion)",
            "macOS: \(snapshot.macOSVersion)",
            "Recorder connection: \(snapshot.connection)",
        ]
        if let kind = snapshot.failureKind {
            lines.append("Recorder problem: \(kind.plainSentence) (\(kind.rawValue))")
        }
        lines.append("Recorder state: \(snapshot.runtime)")
        lines.append("Microphone access: \(snapshot.microphone)")
        return lines.joined(separator: "\n")
    }

    @MainActor
    public static func snapshot(
        of model: ScarecrowLocalRecorderViewModel,
        info: [String: Any]? = Bundle.main.infoDictionary,
        osVersion: OperatingSystemVersion = ProcessInfo.processInfo.operatingSystemVersion
    ) -> Snapshot {
        Snapshot(
            appVersion: ScarecrowMacContentView.versionLabel(info: info),
            macOSVersion: "\(osVersion.majorVersion).\(osVersion.minorVersion).\(osVersion.patchVersion)",
            connection: connectionName(model.connectionState),
            failureKind: model.degradedFailureKind,
            runtime: model.runtimeState.rawValue,
            microphone: microphoneName(model.microphonePermissionState))
    }

    static func connectionName(_ state: ScarecrowBridgeConnectionState) -> String {
        switch state {
        case .disconnected: "disconnected"
        case .connecting: "connecting"
        case .connected: "connected"
        case .restarting(let attempt, let maximum): "restarting (attempt \(attempt) of \(maximum))"
        // The reason string is diagnostic text; only the parsed kind is reported.
        case .degraded: "unavailable"
        }
    }

    static func microphoneName(_ state: ScarecrowMacMicrophonePermissionState) -> String {
        switch state {
        case .allowed: "allowed"
        case .notRequested: "not requested"
        case .denied: "denied"
        }
    }

    /// The Mac app's log folder and the bridge's, which sits in `.logs` at the
    /// root of the checkout its launcher lives in (`<root>/scripts/…`).
    public static func logDirectories(
        appLogDirectory: URL? = ScarecrowLog.defaultLogDirectory(),
        launcherCommand: [String] = ScarecrowBridgeConfiguration.launcherCommand()
    ) -> [URL] {
        var directories: [URL] = []
        if let appLogDirectory { directories.append(appLogDirectory) }
        if let launcher = launcherCommand.first, launcher.hasPrefix("/") {
            let root = URL(fileURLWithPath: launcher).standardizedFileURL
                .deletingLastPathComponent()
                .deletingLastPathComponent()
            directories.append(root.appendingPathComponent(".logs", isDirectory: true))
        }
        return directories
    }

    /// Reveals every log folder that exists; returns the folders revealed.
    @MainActor
    @discardableResult
    public static func showLogsInFinder(
        directories: [URL] = logDirectories(),
        reveal: ([URL]) -> Void = { NSWorkspace.shared.activateFileViewerSelecting($0) }
    ) -> [URL] {
        let existing = directories.filter {
            var isDirectory: ObjCBool = false
            return FileManager.default.fileExists(atPath: $0.path, isDirectory: &isDirectory)
                && isDirectory.boolValue
        }
        if !existing.isEmpty { reveal(existing) }
        return existing
    }

    @MainActor
    public static func copy(_ text: String, to pasteboard: NSPasteboard = .general) {
        pasteboard.clearContents()
        pasteboard.setString(text, forType: .string)
    }
}
