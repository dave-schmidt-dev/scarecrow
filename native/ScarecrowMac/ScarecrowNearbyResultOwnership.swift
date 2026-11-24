import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

public enum ScarecrowNearbyResultsProviderError: Error, Equatable, Sendable {
    /// Generic absence: never reveals whether another pair owns the recording.
    case unavailable
    case notReady
    case archiveChanged
    case fenced
    case busy
}

struct ScarecrowMacResultAdmission {
    let pairID: String
    let sessionID: String
    let manifestDigest: String
    let receiptSHA256: String
    let directory: String
}

/// Verified archive ownership for the current paired phone. The receiver's
/// authenticated pair context is an input here; a legacy import with no
/// admission, or an admission for another pair, grants nothing.
enum ScarecrowMacResultOwnership {
    static func verify(
        recordingsDirectory: URL,
        source: ScarecrowNearbyResultSource
    ) throws -> (directory: URL, receiptSHA256: String) {
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        guard fileExistsWithoutSymlink(indexURL) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let index: ScarecrowMacImportIndex
        do {
            index = try decodeMacImportIndex(Data(contentsOf: indexURL))
        } catch {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        // layout-ok: source.sessionID was validated as a canonical session UUID.
        guard let entry = index[source.sessionID],
              entry.manifestDigest == source.manifestDigest,
              isPlainName(entry.directory) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let directory = recordingsDirectory.appendingPathComponent( // layout-ok: index directory passed plain-name validation above.
            entry.directory, isDirectory: true)
        guard directory.standardizedFileURL.deletingLastPathComponent()
                == recordingsDirectory.standardizedFileURL,
              isDirectory(directory) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        guard fileExistsWithoutSymlink(receiptURL) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let receiptData: Data
        do {
            receiptData = try Data(contentsOf: receiptURL)
        } catch {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        guard receiptData.count <= 1_048_576,
              let receipt = try? PhoneImportReceipt.decodeCanonical(receiptData),
              receipt.status == "imported",
              receipt.sessionID == source.sessionID,
              receipt.manifestDigest == source.manifestDigest,
              receipt.audioSHA256 == entry.audioSHA256,
              receipt.audioByteCount == entry.audioBytes,
              receipt.eventsSHA256 == entry.eventsSHA256,
              receipt.eventsByteCount == entry.eventsBytes else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let receiptSHA256 = ScarecrowNearbyResultContent.sha256(receiptData)
        guard let admission = try? readAdmission(
            directory: directory,
            expected: .init(
                pairID: source.pairID,
                sessionID: source.sessionID,
                manifestDigest: source.manifestDigest,
                receiptSHA256: receiptSHA256,
                directory: entry.directory)) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        _ = admission
        for name in ["audio.wav", "iphone_events.jsonl"] {
            let url = directory.appendingPathComponent(name)
            var info = stat()
            guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
                throw ScarecrowNearbyResultsProviderError.unavailable
            }
        }
        return (directory, receiptSHA256)
    }

    private static func readAdmission(
        directory: URL,
        expected: ScarecrowMacResultAdmission
    ) throws -> ScarecrowMacResultAdmission {
        let url = directory.appendingPathComponent("phone_processing_admission.json")
        let data: Data
        do {
            data = try Data(contentsOf: url)
        } catch {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let requiredKeys: Set<String> = [
            "v", "pair_id", "session_id", "manifest_digest", "receipt_sha256",
            "directory", "intent_id", "intent_digest",
        ]
        let optionalKeys: Set<String> = ["bound_at", "state", "defer_reason", "updated_at"]
        guard data.count <= 4096,
              let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              requiredKeys.isSubset(of: Set(object.keys)),
              Set(object.keys).subtracting(requiredKeys).isSubset(of: optionalKeys),
              let version = object["v"] as? Int, version == 1,
              object["pair_id"] as? String == expected.pairID,
              object["session_id"] as? String == expected.sessionID,
              object["manifest_digest"] as? String == expected.manifestDigest,
              object["receipt_sha256"] as? String == expected.receiptSHA256,
              object["directory"] as? String == expected.directory,
              let intentID = object["intent_id"] as? String,
              intentID == expected.sessionID,
              let intentDigest = object["intent_digest"] as? String,
              intentDigest == expected.receiptSHA256,
              Self.hasValidProcessingState(object),
              Self.hasValidAdmissionDate(object) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        return ScarecrowMacResultAdmission(
            pairID: expected.pairID,
            sessionID: expected.sessionID,
            manifestDigest: expected.manifestDigest,
            receiptSHA256: expected.receiptSHA256,
            directory: expected.directory)
    }

    private static func hasValidProcessingState(_ object: [String: Any]) -> Bool {
        guard let state = object["state"] as? String else { return false }
        let validStates: Set<String> = [
            "bound", "deferred", "processing", "awaiting_decision", "held", "completed",
        ]
        guard validStates.contains(state) else { return false }
        guard let reason = object["defer_reason"] else { return true }
        if reason is NSNull { return true }
        return ["model_unavailable", "missing_input", "busy", "disconnect"]
            .contains(reason as? String ?? "")
    }

    private static func hasValidAdmissionDate(_ object: [String: Any]) -> Bool {
        if let boundAt = object["bound_at"] {
            guard let value = boundAt as? String,
                  ISO8601DateFormatter().date(from: value) != nil else { return false }
        }
        if let updatedAt = object["updated_at"] {
            guard let value = updatedAt as? NSNumber,
                  value.doubleValue.isFinite,
                  value.doubleValue > 0 else { return false }
        }
        return true
    }

    private static func isPlainName(_ value: String) -> Bool {
        !value.isEmpty
            && value.utf8.count <= 255
            && value != "."
            && value != ".."
            && !value.contains("/")
            && !value.contains("\u{0}")
    }

    private static func fileExistsWithoutSymlink(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    private static func isDirectory(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR
    }
}
