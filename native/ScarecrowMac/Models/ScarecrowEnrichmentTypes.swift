import CoreFoundation
import Foundation

public enum ScarecrowEnrichmentMode: String, Codable, Sendable { case off; case localCatalog = "local_catalog" }
public enum ScarecrowReferenceState: String, Codable, Sendable { case proposed, accepted, rejected }

public struct ScarecrowCatalogEntry: Codable, Equatable, Identifiable, Sendable {
    public var id: String
    public var displayName: String
    public var aliases: [String]
    public var metadata: [String: String]
    public var url: String?
    public var dictionary: [String: Any] {
        ["entry_id": id, "display_name": displayName, "aliases": aliases,
         "metadata": metadata, "url": url as Any? ?? NSNull()]
    }
    public init(id: String = UUID().uuidString, displayName: String = "", aliases: [String] = [],
                metadata: [String: String] = [:], url: String? = nil) {
        self.id = id; self.displayName = displayName; self.aliases = aliases
        self.metadata = metadata; self.url = url
    }
    static func decode(_ raw: [String: Any]) throws -> Self {
        guard let id = ScarecrowEnrichmentWire.identifier(raw["entry_id"]),
              let name = ScarecrowEnrichmentWire.text(raw["display_name"], 512), !name.isEmpty,
              let aliases = raw["aliases"] as? [String], (1...8).contains(aliases.count),
              aliases.allSatisfy({ !$0.isEmpty && $0.unicodeScalars.count <= 128 && !$0.contains("\0") }),
              let metadata = raw["metadata"] as? [String: String], metadata.count <= 32,
              metadata.allSatisfy({ ScarecrowEnrichmentWire.text($0.key, 128) != nil && !$0.key.isEmpty
                  && !$0.value.isEmpty && ScarecrowEnrichmentWire.text($0.value, 2048) != nil }) else { throw ScarecrowBridgeClientError.invalidFrame }
        let url = try ScarecrowEnrichmentWire.url(raw["url"])
        return .init(id: id, displayName: name, aliases: aliases, metadata: metadata, url: url)
    }
}

public struct ScarecrowEnrichmentReceipt: Equatable, Sendable {
    public let commandID: String
    public let requestDigest: String
    public let action: String
    public let revision: Int
    public let referenceID: String?
    public let decisionRevision: Int?
    public let resultState: String?
    static func decode(_ raw: Any?) throws -> Self? {
        guard let raw, !(raw is NSNull) else { return nil }
        guard let object = raw as? [String: Any],
              let id = ScarecrowEnrichmentWire.identifier(object["command_id"]),
              let digest = ScarecrowEnrichmentWire.digest(object["request_digest"]),
              let action = (object["action"] ?? object["kind"]) as? String,
              ["settings_update", "catalog_upsert", "catalog_remove", "catalog_initialize", "decision", "undo"].contains(action),
              let revision = ScarecrowEnrichmentWire.integer(object["revision"] ?? object["document_revision"]), revision > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        let reference = object["reference_id"] as? String
        let decision = ScarecrowEnrichmentWire.integer(object["decision_revision"])
        let result = object["result_state"] as? String
        if action == "decision" || action == "undo" {
            guard ScarecrowEnrichmentWire.identifier(reference) != nil, let decision, decision > 0,
                  let result, ScarecrowReferenceState(rawValue: result) != nil else { throw ScarecrowBridgeClientError.invalidFrame }
        }
        return .init(commandID: id, requestDigest: digest, action: action, revision: revision,
                     referenceID: reference, decisionRevision: decision, resultState: result)
    }
}

public struct ScarecrowEnrichmentConfiguration: Equatable, Sendable {
    public let libraryID: String
    public let mode: ScarecrowEnrichmentMode
    public let settingsRevision: Int
    public let settingsStatus: String
    public let settingsError: String?
    public let catalogStatus: String
    public let catalogError: String?
    public let catalogID: String?
    public let catalogRevision: Int
    public let catalogDigest: String?
    public let catalogCount: Int
    public let receipt: ScarecrowEnrichmentReceipt?
    static func decode(_ raw: [String: Any]) throws -> Self {
        guard ScarecrowEnrichmentWire.integer(raw["schema"]) == 1,
              let library = ScarecrowEnrichmentWire.text(raw["library_id"], 4096), !library.isEmpty,
              let modeText = raw["mode"] as? String, let mode = ScarecrowEnrichmentMode(rawValue: modeText),
              let revision = ScarecrowEnrichmentWire.integer(raw["settings_revision"]),
              let status = raw["settings_status"] as? String, ["valid", "invalid"].contains(status),
              let catalogStatus = raw["catalog_status"] as? String, ["valid", "invalid", "absent"].contains(catalogStatus),
              let catalogRevision = ScarecrowEnrichmentWire.integer(raw["catalog_revision"]),
              let count = ScarecrowEnrichmentWire.integer(raw["catalog_count"]), count <= 500 else { throw ScarecrowBridgeClientError.invalidFrame }
        let id = raw["catalog_id"] as? String
        let digest = raw["catalog_digest"] as? String
        if catalogStatus == "valid" {
            guard ScarecrowEnrichmentWire.identifier(id) != nil, ScarecrowEnrichmentWire.digest(digest) != nil, catalogRevision > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        }
        return .init(libraryID: library, mode: mode, settingsRevision: revision,
                     settingsStatus: status, settingsError: raw["settings_error"] as? String,
                     catalogStatus: catalogStatus, catalogError: raw["catalog_error"] as? String,
                     catalogID: id, catalogRevision: catalogRevision, catalogDigest: digest,
                     catalogCount: count, receipt: try ScarecrowEnrichmentReceipt.decode(raw["receipt"]))
    }
}

public struct ScarecrowReferenceBinding: Codable, Equatable, Sendable {
    public let recordingID: String
    public let address: String
    public let revision: Int
    public let transcriptRevision: Int
    public let transcriptDigest: String
    public let projectionDigest: String
    public var guards: [String: Any] {
        ["recording_id": recordingID, "address": address, "expected_revision": revision,
         "expected_transcript_revision": transcriptRevision, "expected_transcript_digest": transcriptDigest,
         "expected_projection_digest": projectionDigest]
    }
    static func decode(_ raw: [String: Any]) throws -> Self {
        guard let id = ScarecrowEnrichmentWire.identifier(raw["recording_id"]),
              let address = ScarecrowEnrichmentWire.identifier(raw["address"]),
              let revision = ScarecrowEnrichmentWire.integer(raw["revision"]),
              let transcriptRevision = ScarecrowEnrichmentWire.integer(raw["transcript_revision"]),
              let digest = ScarecrowEnrichmentWire.digest(raw["transcript_digest"]),
              let projection = ScarecrowEnrichmentWire.digest(raw["projection_digest"]) else { throw ScarecrowBridgeClientError.invalidFrame }
        return .init(recordingID: id, address: address, revision: revision, transcriptRevision: transcriptRevision,
                     transcriptDigest: digest, projectionDigest: projection)
    }
}

public struct ScarecrowReference: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let sourceID: String
    public let sourceDigest: String
    public let start: Int
    public let end: Int
    public let surface: String
    public let title: String
    public let metadata: [String: String]
    public let url: String?
    public let timestamp: String?
    public let state: ScarecrowReferenceState
    public let decisionRevision: Int
    public let mappingStatus: String
    public let catalogAvailable: Bool
    public let warning: String?
    static func decode(_ raw: [String: Any]) throws -> Self {
        guard let id = ScarecrowEnrichmentWire.identifier(raw["reference_id"]),
              let source = ScarecrowEnrichmentWire.identifier(raw["source_id"]),
              let digest = ScarecrowEnrichmentWire.digest(raw["source_digest"]),
              let span = raw["span"] as? [String: Any], span["entry_id"] as? String == source,
              let start = ScarecrowEnrichmentWire.integer(span["start"]),
              let end = ScarecrowEnrichmentWire.integer(span["end"]), end > start,
              let surface = ScarecrowEnrichmentWire.text(raw["surface"], 64*1024),
              end-start == surface.unicodeScalars.count,
              let title = ScarecrowEnrichmentWire.text(raw["display_name"], 512),
              let metadata = raw["metadata"] as? [String: String], metadata.count <= 32,
              metadata.allSatisfy({ ScarecrowEnrichmentWire.text($0.key, 128) != nil && ScarecrowEnrichmentWire.text($0.value, 2048) != nil }),
              let stateText = raw["state"] as? String, let state = ScarecrowReferenceState(rawValue: stateText),
              let revision = ScarecrowEnrichmentWire.integer(raw["decision_revision"]),
              let mapping = raw["mapping_status"] as? String, ["exact", "shifted", "degraded", "detached"].contains(mapping),
              let available = ScarecrowEnrichmentWire.boolean(raw["catalog_available"]) else { throw ScarecrowBridgeClientError.invalidFrame }
        return .init(id: id, sourceID: source, sourceDigest: digest, start: start, end: end,
                     surface: surface, title: title, metadata: metadata, url: try ScarecrowEnrichmentWire.url(raw["url"]),
                     timestamp: raw["timestamp"] as? String, state: state, decisionRevision: revision,
                     mappingStatus: mapping, catalogAvailable: available, warning: raw["warning"] as? String)
    }
}

public struct ScarecrowReferencesSnapshot: Equatable, Sendable {
    public let binding: ScarecrowReferenceBinding
    public let items: [ScarecrowReference]
    public let nextCursor: Int?
    public let total: Int
    public let complete: Bool
    public let status: String
    public let workStatus: String?
    public let reason: String?
    public let receipt: ScarecrowEnrichmentReceipt?
    static func decode(_ raw: [String: Any]) throws -> Self {
        let binding = try ScarecrowReferenceBinding.decode(raw)
        guard let rows = raw["items"] as? [[String: Any]], rows.count <= 20,
              let total = ScarecrowEnrichmentWire.integer(raw["total"]), total <= 1000,
              let complete = ScarecrowEnrichmentWire.boolean(raw["complete"]),
              let status = raw["status"] as? String, ["absent", "valid", "stale", "incomplete"].contains(status) else { throw ScarecrowBridgeClientError.invalidFrame }
        let next = ScarecrowEnrichmentWire.integer(raw["next_cursor"])
        guard raw["next_cursor"] is NSNull || (next != nil && next! <= total) else { throw ScarecrowBridgeClientError.invalidFrame }
        let items = try rows.map(ScarecrowReference.decode)
        guard Set(items.map(\.id)).count == items.count else { throw ScarecrowBridgeClientError.invalidFrame }
        return .init(binding: binding, items: items, nextCursor: next, total: total, complete: complete,
                     status: status, workStatus: raw["work_status"] as? String,
                     reason: raw["incomplete_reason"] as? String,
                     receipt: try ScarecrowEnrichmentReceipt.decode(raw["receipt"]))
    }
}

/// Bounds and strict JSON scalar decoding shared by this one wire capability.
enum ScarecrowEnrichmentWire {
    static func object(_ data: Data) throws -> [String: Any] {
        guard data.count <= 128*1024, let raw = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
        return raw
    }
    static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue >= 0,
              number.doubleValue.rounded() == number.doubleValue, number.doubleValue <= Double(Int.max-1) else { return nil }
        return number.intValue
    }
    static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }
    static func text(_ value: Any?, _ limit: Int) -> String? {
        guard let text = value as? String, text.utf8.count <= limit, !text.contains("\0") else { return nil }
        return text
    }
    static func identifier(_ value: Any?) -> String? {
        guard let text = text(value, 128), !text.isEmpty,
              text.range(of: #"^[A-Za-z0-9][A-Za-z0-9._:-]*$"#, options: .regularExpression) != nil else { return nil }
        return text
    }
    static func digest(_ value: Any?) -> String? {
        guard let text = value as? String, text.count == 64,
              text.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil else { return nil }
        return text
    }
    static func url(_ value: Any?) throws -> String? {
        guard let value, !(value is NSNull) else { return nil }
        guard let text = text(value, 4096), let url = URLComponents(string: text),
              !text.unicodeScalars.contains(where: { $0.value < 0x20 || CharacterSet.whitespacesAndNewlines.contains($0) }),
              url.scheme?.lowercased() == "https", url.host?.isEmpty == false, url.user == nil, url.password == nil,
              url.port.map({ (1...65535).contains($0) }) ?? true else { throw ScarecrowBridgeClientError.invalidFrame }
        return text
    }
}
