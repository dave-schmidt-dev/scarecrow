import CryptoKit
import Foundation
import ScarecrowShared

/// Durable pair-bound admission for verified phone imports.
///
/// The committer writes the sidecar with the archive. This owner reconciles
/// those admissions through the shared bridge processor after commit and on
/// Mac composition startup, including when the nearby receipt send fails.
public struct ScarecrowPhoneProcessingAdmissionDocument: Codable, Equatable, Sendable {
    public static let currentVersion: Int = 1
    public static let filename = "phone_processing_admission.json"
    public static let intentRootName = ".phone-processing-intents"

    public let version: Int
    public let pairID: String
    public let sessionID: String
    public let manifestDigest: String
    public let receiptSHA256: String
    public let directory: String
    public let intentID: String
    public let intentDigest: String
    public let boundAt: Date
    public var state: String
    public var deferReason: String?

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case pairID = "pair_id"
        case sessionID = "session_id"
        case manifestDigest = "manifest_digest"
        case receiptSHA256 = "receipt_sha256"
        case directory
        case intentID = "intent_id"
        case intentDigest = "intent_digest"
        case boundAt = "bound_at"
        case state
        case deferReason = "defer_reason"
    }

    public init(
        pairID: String,
        sessionID: String,
        manifestDigest: String,
        receiptSHA256: String,
        directory: String,
        boundAt: Date = Date(),
        state: String = "bound",
        deferReason: String? = nil
    ) {
        self.version = Self.currentVersion
        self.pairID = pairID
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.receiptSHA256 = receiptSHA256
        self.directory = directory
        self.intentID = sessionID
        self.intentDigest = receiptSHA256
        self.boundAt = boundAt
        self.state = state
        self.deferReason = deferReason
    }

    public func canonicalData() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        return try encoder.encode(self)
    }

    public static func decodeCanonical(_ data: Data) throws -> Self {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return try decoder.decode(Self.self, from: data)
    }

    public static func load(from directory: URL) -> Self? {
        let url = directory.appendingPathComponent(filename)
        guard let data = try? Data(contentsOf: url), data.count <= 64 * 1_024,
              let document = try? decodeCanonical(data),
              document.version == currentVersion else { return nil }
        return document
    }
}

public struct ScarecrowPhoneProcessingAdmissionStatus: Equatable, Sendable {
    public let directory: String
    public let sessionID: String
    public let pairID: String
    public let intentID: String
    public let intentDigest: String
    public let state: String
    public let phase: String?
    public let held: Bool
    public let deferReason: String?
    public let completed: Bool
    public let transferReceived: Bool

    public init(
        directory: String,
        sessionID: String,
        pairID: String,
        intentID: String,
        intentDigest: String,
        state: String,
        phase: String?,
        held: Bool,
        deferReason: String?,
        completed: Bool,
        transferReceived: Bool
    ) {
        self.directory = directory
        self.sessionID = sessionID
        self.pairID = pairID
        self.intentID = intentID
        self.intentDigest = intentDigest
        self.state = state
        self.phase = phase
        self.held = held
        self.deferReason = deferReason
        self.completed = completed
        self.transferReceived = transferReceived
    }

    public init?(payload: [String: Any]) {
        guard let directory = payload["directory"] as? String,
              let sessionID = payload["session_id"] as? String,
              let pairID = payload["pair_id"] as? String,
              let intentID = payload["intent_id"] as? String,
              let intentDigest = payload["intent_digest"] as? String,
              let state = payload["state"] as? String,
              let completed = payload["completed"] as? Bool,
              let transferReceived = payload["transfer_received"] as? Bool else { return nil }
        self.init(
            directory: directory,
            sessionID: sessionID,
            pairID: pairID,
            intentID: intentID,
            intentDigest: intentDigest,
            state: state,
            phase: payload["phase"] as? String,
            held: payload["held"] as? Bool ?? false,
            deferReason: payload["defer_reason"] as? String,
            completed: completed,
            transferReceived: transferReceived)
    }
}

/// Composition-root owner for phone-import processing admission.
///
/// Lives on the main actor with the bridge client. Startup reconcile and
/// post-commit admission stay fire-and-forget so a failed nearby receipt
/// send cannot block the durable pair bind.
@MainActor
public final class ScarecrowPhoneProcessingAdmission {
    public typealias BridgeSend = (String, [String: Any]) async throws -> [String: Any]
    private static let admissionRetryDelays: [Duration] = [
        .seconds(1), .seconds(2), .seconds(4), .seconds(8), .seconds(16),
        .seconds(30), .seconds(60), .seconds(60), .seconds(60),
    ]

    private let recordingsDirectory: URL
    private let send: BridgeSend
    private var reconcileInFlight = false

    public init(recordingsDirectory: URL, send: @escaping BridgeSend) {
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        self.send = send
    }

    /// Called after a durable import publication, even when receipt delivery fails.
    public func notePublished(
        pairID: String,
        result: ScarecrowMacCanonicalCommitResult
    ) {
        guard let receipt = result.receipt,
              let receiptURL = result.receiptURL else { return }
        let directory = receiptURL.deletingLastPathComponent()
        if let existing = ScarecrowPhoneProcessingAdmissionDocument.load(from: directory) {
            // Pair ownership is immutable after the first verified bind.
            guard existing.pairID == pairID,
                  existing.sessionID == receipt.sessionID,
                  existing.manifestDigest == receipt.manifestDigest else { return }
        } else if result.disposition == .imported {
            // The committer should have written the sidecar; recover from intent if needed.
            _ = try? Self.recoverPrepublicationIntent(
                recordingsDirectory: recordingsDirectory,
                pairID: pairID,
                sessionID: receipt.sessionID,
                directory: directory)
        }
        Task { await self.admitPublished(directory: directory) }
    }

    public func reconcileOnStartup() {
        Task { await self.reconcile() }
    }

    public func resume(
        directory: String,
        pairID: String,
        intentID: String,
        intentDigest: String
    ) async throws -> ScarecrowPhoneProcessingAdmissionStatus {
        let payload = try await send("phone_import_resume", [
            "directory": directory,
            "pair_id": pairID,
            "intent_id": intentID,
            "intent_digest": intentDigest,
            "resume": true,
        ])
        guard let status = ScarecrowPhoneProcessingAdmissionStatus(payload: payload) else {
            throw ScarecrowBridgeClientError.commandFailed(
                "Phone import resume returned an invalid status.", code: "phone_import_status_invalid")
        }
        return status
    }

    public func hold(directory: String) async throws -> ScarecrowPhoneProcessingAdmissionStatus {
        let payload = try await send("phone_import_hold", ["directory": directory])
        guard let status = ScarecrowPhoneProcessingAdmissionStatus(payload: payload) else {
            throw ScarecrowBridgeClientError.commandFailed(
                "Phone import hold returned an invalid status.", code: "phone_import_status_invalid")
        }
        return status
    }

    private func admitPublished(directory: URL) async {
        guard let admission = ScarecrowPhoneProcessingAdmissionDocument.load(from: directory) else { return }
        let payload: [String: Any] = [
            "directory": admission.directory,
            "pair_id": admission.pairID,
            "intent_id": admission.intentID,
            "intent_digest": admission.intentDigest,
            "resume": false,
        ]
        for attempt in 0...Self.admissionRetryDelays.count {
            do {
                let response = try await send("phone_import_admit", payload)
                guard let status = ScarecrowPhoneProcessingAdmissionStatus(payload: response),
                      status.deferReason == "busy", !status.held, !status.completed else { return }
            } catch {
                guard Self.isBusy(error) else { return }
            }
            guard attempt < Self.admissionRetryDelays.count else { return }
            do {
                try await Task.sleep(for: Self.admissionRetryDelays[attempt])
            } catch {
                return
            }
        }
    }

    private static func isBusy(_ error: Error) -> Bool {
        guard let failure = error as? ScarecrowBridgeClientError,
              case .commandFailed(_, let code) = failure else { return false }
        return code == "busy" || code == "phone_import_busy"
    }

    private func reconcile() async {
        if reconcileInFlight { return }
        reconcileInFlight = true
        defer { reconcileInFlight = false }
        for attempt in 0...Self.admissionRetryDelays.count {
            do {
                let response = try await send("phone_import_reconcile", [:])
                guard Self.containsBusyAdmission(response) else { return }
            } catch {
                guard Self.isBusy(error) else { return }
            }
            guard attempt < Self.admissionRetryDelays.count else { return }
            do {
                try await Task.sleep(for: Self.admissionRetryDelays[attempt])
            } catch {
                return
            }
        }
    }

    private static func containsBusyAdmission(_ response: [String: Any]) -> Bool {
        guard let results = response["results"] as? [[String: Any]] else { return false }
        return results.contains { result in
            result["defer_reason"] as? String == "busy"
                && result["held"] as? Bool != true
                && result["completed"] as? Bool != true
        }
    }

    private static func recoverPrepublicationIntent(
        recordingsDirectory: URL,
        pairID: String,
        sessionID: String,
        directory: URL
    ) throws -> Bool {
        guard let canonicalSessionID = try? ScarecrowCanonicalSessionID.validate(sessionID) else {
            return false
        }
        let intentRoot = recordingsDirectory.appendingPathComponent( // layout-ok: inside: reserved app-owned phone intent root
            ScarecrowPhoneProcessingAdmissionDocument.intentRootName, isDirectory: true)
        let intentURL = intentRoot.appendingPathComponent("\(canonicalSessionID).json") // layout-ok: inside: filename uses a validated canonical session ID
        guard let data = try? Data(contentsOf: intentURL),
              let intent = try? ScarecrowPhoneProcessingAdmissionDocument.decodeCanonical(data),
              intent.pairID == pairID,
              intent.sessionID == canonicalSessionID else { return false }
        let destination = directory.appendingPathComponent( // layout-ok: inside: committer-provided canonical session directory
            ScarecrowPhoneProcessingAdmissionDocument.filename)
        if !FileManager.default.fileExists(atPath: destination.path) {
            try intent.canonicalData().writeOwnerOnly(to: destination)
        }
        try? FileManager.default.removeItem(at: intentURL)
        return true
    }
}

enum ScarecrowPhoneProcessingAdmissionSupport {
    static func receiptDigest(_ receipt: PhoneImportReceipt) throws -> String {
        try receipt.receiptDigest()
    }

    static func makeAdmission(
        pairID: String,
        receipt: PhoneImportReceipt,
        directory: String
    ) throws -> ScarecrowPhoneProcessingAdmissionDocument {
        .init(
            pairID: pairID,
            sessionID: receipt.sessionID,
            manifestDigest: receipt.manifestDigest,
            receiptSHA256: try receipt.receiptDigest(),
            directory: directory)
    }

    static func writePrepublicationIntent(
        recordingsDirectory: URL,
        admission: ScarecrowPhoneProcessingAdmissionDocument,
        durability: any ScarecrowMacImportDurability
    ) throws {
        let sessionID = try ScarecrowCanonicalSessionID.validate(admission.sessionID)
        let root = recordingsDirectory.appendingPathComponent( // layout-ok: inside: reserved app-owned phone intent root
            ScarecrowPhoneProcessingAdmissionDocument.intentRootName, isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: root)
        let url = root.appendingPathComponent("\(sessionID).json") // layout-ok: inside: filename uses a validated canonical session ID
        try admission.canonicalData().writeOwnerOnly(to: url)
        try durability.synchronizeFile(at: url)
        try durability.synchronizeDirectory(at: root)
    }

    static func clearPrepublicationIntent(
        recordingsDirectory: URL,
        sessionID: String
    ) {
        guard let sessionID = try? ScarecrowCanonicalSessionID.validate(sessionID) else { return }
        let url = recordingsDirectory.appendingPathComponent( // layout-ok: inside: reserved app-owned phone intent root
            ScarecrowPhoneProcessingAdmissionDocument.intentRootName, isDirectory: true)
            .appendingPathComponent("\(sessionID).json") // layout-ok: inside: filename uses a validated canonical session ID
        try? FileManager.default.removeItem(at: url)
    }
}
