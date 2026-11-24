import Foundation
import SwiftUI

public enum ScarecrowMacTextSize: String, CaseIterable, Identifiable, Sendable {
    case standard
    case large
    case extraLarge

    public static let userDefaultsKey = "ScarecrowMacTextSize"
    public static let defaultChoice = ScarecrowMacTextSize.large

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .standard: return "Standard"
        case .large: return "Large"
        case .extraLarge: return "Extra Large"
        }
    }

    public var scaleFactor: CGFloat {
        switch self {
        case .standard: return 1.0
        case .large: return 1.2
        case .extraLarge: return 1.4
        }
    }
}

public enum ScarecrowMacError: Error, Equatable, LocalizedError, Sendable {
    case invalidSessionID
    case stagingFailed(String)

    public var errorDescription: String? {
        switch self {
        case .invalidSessionID: return "Enter a session ID using letters, numbers, ., _, or - only."
        case .stagingFailed(let message): return "Could not stage local recording metadata: \(message)"
        }
    }
}

public enum ScarecrowMacLibraryLocationError: Error, Equatable, LocalizedError, Sendable {
    case notLocalDirectory

    public var errorDescription: String? {
        "Choose a local folder for the recording library."
    }
}

/// Resolves and persists the Mac-only recording-library location. This never
/// migrates, copies, or deletes recordings; it only selects the root used by
/// future local recorder and transfer work.
public enum ScarecrowMacLibraryLocation {
    public static let userDefaultsKey = "ScarecrowMacRecordingsDirectory"

    public static func resolve(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        savedPath: String? = UserDefaults.standard.string(forKey: userDefaultsKey),
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> URL {
        let selectedPath = environment["SCARECROW_DEFAULT_RECORDINGS_DIR"]
            .flatMap(Self.nonEmptyPath)
            ?? savedPath.flatMap(Self.nonEmptyPath)
        return (selectedPath.map { URL(fileURLWithPath: $0) }
            ?? homeDirectory.appendingPathComponent("recordings", isDirectory: true))
            .standardizedFileURL
    }

    public static func hasEnvironmentOverride(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Bool {
        environment["SCARECROW_DEFAULT_RECORDINGS_DIR"].flatMap(Self.nonEmptyPath) != nil
    }

    @discardableResult
    public static func validateAndPersist(
        _ directory: URL,
        fileManager: FileManager = .default,
        defaults: UserDefaults = .standard
    ) throws -> URL {
        let standardized = try validate(directory, fileManager: fileManager)
        defaults.set(standardized.path, forKey: userDefaultsKey)
        return standardized
    }

    /// Validates and creates a local library folder without changing the saved root.
    public static func validate(
        _ directory: URL,
        fileManager: FileManager = .default
    ) throws -> URL {
        guard directory.isFileURL else { throw ScarecrowMacLibraryLocationError.notLocalDirectory }
        let standardized = directory.standardizedFileURL
        var isDirectory: ObjCBool = false
        if fileManager.fileExists(atPath: standardized.path, isDirectory: &isDirectory) {
            guard isDirectory.boolValue else { throw ScarecrowMacLibraryLocationError.notLocalDirectory }
        } else {
            try fileManager.createDirectory(at: standardized, withIntermediateDirectories: true)
        }
        return standardized
    }

    public static func persist(_ directory: URL, defaults: UserDefaults = .standard) {
        defaults.set(directory.standardizedFileURL.path, forKey: userDefaultsKey)
    }

    private static func nonEmptyPath(_ path: String) -> String? {
        let trimmed = path.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }
}

public enum ScarecrowMacSessionIDValidator {
    public static func isValidSessionID(_ value: String) -> Bool {
        !value.isEmpty && value.count <= 128 && value.unicodeScalars.allSatisfy {
            ($0.value >= 48 && $0.value <= 57) || ($0.value >= 65 && $0.value <= 90) ||
            ($0.value >= 97 && $0.value <= 122) || $0 == "." || $0 == "_" || $0 == "-"
        }
    }
}
