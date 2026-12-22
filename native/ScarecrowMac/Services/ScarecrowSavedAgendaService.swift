import CoreFoundation
import Foundation

/// One transcript line cited for a saved agenda item. `text` is nil exactly when the line is no longer available.
public struct ScarecrowSavedAgendaEvidence: Equatable, Sendable {
    public let entryID: String
    public let elapsed: Double
    public let available: Bool
    public let text: String?

    public init(entryID: String, elapsed: Double, available: Bool, text: String?) {
        self.entryID = entryID
        self.elapsed = elapsed
        self.available = available
        self.text = text
    }
}

/// One agenda topic with its saved results.
public struct ScarecrowSavedAgendaItem: Equatable, Identifiable, Sendable {
    public let id: String
    public let text: String
    public let priority: Bool
    public let manual: ScarecrowAgendaManualMark?
    public let state: ScarecrowAgendaItemState
    public let seconds: Double
    public let citedCount: Int
    public let evidence: [ScarecrowSavedAgendaEvidence]

    public init(id: String, text: String, priority: Bool = false, manual: ScarecrowAgendaManualMark? = nil,
                state: ScarecrowAgendaItemState = .notStarted, seconds: Double = 0, citedCount: Int = 0,
                evidence: [ScarecrowSavedAgendaEvidence] = []) {
        self.id = id
        self.text = text
        self.priority = priority
        self.manual = manual
        self.state = state
        self.seconds = seconds
        self.citedCount = citedCount
        self.evidence = evidence
    }
}

/// The decoded `recording_agenda` reply for one saved recording.
public struct ScarecrowSavedAgenda: Equatable, Sendable {
    public let present: Bool
    public let coverageAvailable: Bool
    public let items: [ScarecrowSavedAgendaItem]

    public init(present: Bool, coverageAvailable: Bool, items: [ScarecrowSavedAgendaItem]) {
        self.present = present
        self.coverageAvailable = coverageAvailable
        self.items = items
    }
}

/// Reads the agenda of a saved recording. Read-only: there is no write path.
@MainActor
public protocol ScarecrowSavedAgendaService: AnyObject {
    var isSupported: Bool { get set }
    func load(address: String) async throws -> ScarecrowSavedAgenda
}

/// Strict decoder for the `recording_agenda` reply payload: exact keys, strict booleans and numbers, bounded sizes.
public enum ScarecrowSavedAgendaDecoder {
    public static let maxItems = 40
    public static let maxEvidencePerItem = 50
    static let maxIDCharacters = 64
    static let maxTextCharacters = 200
    static let maxEntryIDBytes = 512
    static let maxEvidenceTextBytes = 4096

    private static let replyKeys: Set<String> = ["present", "coverage_available", "items"]
    private static let itemKeys: Set<String> = [
        "id", "text", "priority", "manual", "state", "seconds", "cited_count", "evidence",
    ]
    private static let evidenceKeys: Set<String> = ["entry_id", "elapsed", "available", "text"]

    /// Decodes a reply payload, throwing `invalidPayload` for any unknown shape.
    public static func decode(_ data: Data) throws -> ScarecrowSavedAgenda {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw invalidPayload() }
        return try decode(object)
    }

    /// Decodes an already parsed reply payload.
    public static func decode(_ object: [String: Any]) throws -> ScarecrowSavedAgenda {
        guard Set(object.keys) == replyKeys,
              let present = strictBoolean(object["present"]),
              let coverage = strictBoolean(object["coverage_available"]),
              let raw = object["items"] as? [Any], raw.count <= maxItems else { throw invalidPayload() }
        let items = try raw.map { entry -> ScarecrowSavedAgendaItem in
            guard let dictionary = entry as? [String: Any] else { throw invalidPayload() }
            return try decodeItem(dictionary)
        }
        guard Set(items.map(\.id)).count == items.count, present || items.isEmpty else { throw invalidPayload() }
        return ScarecrowSavedAgenda(present: present, coverageAvailable: coverage, items: items)
    }

    static func invalidPayload() -> ScarecrowBridgeClientError {
        .commandFailed("The recorder returned an invalid agenda response.", code: "invalid_frame")
    }

    private static func decodeItem(_ raw: [String: Any]) throws -> ScarecrowSavedAgendaItem {
        guard Set(raw.keys) == itemKeys,
              let id = boundedText(raw["id"], maxCharacters: maxIDCharacters),
              let text = boundedText(raw["text"], maxCharacters: maxTextCharacters),
              let priority = strictBoolean(raw["priority"]),
              let manual = decodeManual(raw["manual"]),
              let stateText = raw["state"] as? String, let state = ScarecrowAgendaItemState(rawValue: stateText),
              let seconds = nonNegativeNumber(raw["seconds"]),
              let cited = nonNegativeInteger(raw["cited_count"]),
              let rawEvidence = raw["evidence"] as? [Any], rawEvidence.count <= maxEvidencePerItem else {
            throw invalidPayload()
        }
        let evidence = try rawEvidence.map { entry -> ScarecrowSavedAgendaEvidence in
            guard let dictionary = entry as? [String: Any] else { throw invalidPayload() }
            return try decodeEvidence(dictionary)
        }
        return ScarecrowSavedAgendaItem(
            id: id, text: text, priority: priority, manual: manual, state: state,
            seconds: seconds, citedCount: cited, evidence: evidence)
    }

    private static func decodeEvidence(_ raw: [String: Any]) throws -> ScarecrowSavedAgendaEvidence {
        guard Set(raw.keys) == evidenceKeys,
              let entryID = raw["entry_id"] as? String, !entryID.isEmpty, entryID.utf8.count <= maxEntryIDBytes,
              let elapsed = nonNegativeNumber(raw["elapsed"]),
              let available = strictBoolean(raw["available"]) else { throw invalidPayload() }
        let text: String?
        if available {
            guard let line = raw["text"] as? String, line.utf8.count <= maxEvidenceTextBytes else { throw invalidPayload() }
            text = line
        } else {
            guard raw["text"] is NSNull else { throw invalidPayload() }
            text = nil
        }
        return ScarecrowSavedAgendaEvidence(entryID: entryID, elapsed: elapsed, available: available, text: text)
    }

    /// Outer nil means invalid; `.some(nil)` is an explicit null.
    private static func decodeManual(_ value: Any?) -> ScarecrowAgendaManualMark?? {
        guard let value else { return nil }
        if value is NSNull { return .some(nil) }
        guard let text = value as? String, let mark = ScarecrowAgendaManualMark(rawValue: text) else { return nil }
        return .some(mark)
    }

    private static func boundedText(_ value: Any?, maxCharacters: Int) -> String? {
        guard let text = value as? String, !text.contains("\0"),
              !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              text.unicodeScalars.count <= maxCharacters else { return nil }
        return text
    }

    private static func strictBoolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private static func nonNegativeNumber(_ value: Any?) -> Double? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue >= 0 else { return nil }
        return number.doubleValue
    }

    private static func nonNegativeInteger(_ value: Any?) -> Int? {
        guard let number = nonNegativeNumber(value), number.rounded() == number,
              number < 9_007_199_254_740_992 else { return nil }
        return Int(number)
    }
}

/// Bridge adapter for the capability-gated, read-only `recording_agenda` command.
@MainActor
public final class ScarecrowBridgeSavedAgendaService: ScarecrowSavedAgendaService {
    public static let capability = "recording_agenda_v1"
    public static let command = "recording_agenda"
    private static let responseLimit = 4 * 1024 * 1024

    private let bridge: any ScarecrowBridgeServing
    public var isSupported: Bool

    public init(bridge: any ScarecrowBridgeServing, isSupported: Bool = false) {
        self.bridge = bridge
        self.isSupported = isSupported
    }

    public func load(address: String) async throws -> ScarecrowSavedAgenda {
        guard isSupported else {
            throw ScarecrowBridgeClientError.commandFailed(
                "This recorder does not support saved agendas.", code: "unsupported_capability")
        }
        guard !address.isEmpty, address.utf8.count <= 512 else { throw ScarecrowSavedAgendaDecoder.invalidPayload() }
        let response = try await bridge.sendDocumentCommand(
            name: Self.command, payload: ["address": address], requestID: UUID().uuidString)
        guard response.command == Self.command else { throw ScarecrowBridgeClientError.invalidFrame }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "The recorder refused the agenda request.", code: response.errorCode)
        }
        guard response.payloadData.count <= Self.responseLimit else { throw ScarecrowSavedAgendaDecoder.invalidPayload() }
        return try ScarecrowSavedAgendaDecoder.decode(response.payloadData)
    }
}
