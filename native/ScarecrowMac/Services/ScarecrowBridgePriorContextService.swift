import CoreFoundation
import Foundation

/// Bridge adapter for the capability-gated `prior_context` request/response command.
@MainActor
public final class ScarecrowBridgePriorContextService: ScarecrowPriorContextService {
    public static let capability = ScarecrowBridgeFrameParser.priorContextCapability
    public static let chainCapability = ScarecrowBridgeFrameParser.priorContextChainCapability
    private static let responseLimit = 64 * 1024
    private static let recordingKeyPattern = #"^rk:[0-9a-f]{64}$"#
    private static let seriesIDPattern = #"^[0-9a-f]{32}$"#
    private static let targetFamilies: Set<String> = ["participants", "title", "context", "transcript"]

    private let bridge: any ScarecrowBridgeServing
    public var isSupported: Bool
    public var supportsChainMetadata = false

    private var hasChainCapability: Bool {
        (bridge as? ScarecrowBridgeClient)?.negotiatedCapabilities.contains(Self.chainCapability)
            ?? supportsChainMetadata
    }

    public init(bridge: any ScarecrowBridgeServing, isSupported: Bool = false) {
        self.bridge = bridge
        self.isSupported = isSupported
        self.supportsChainMetadata =
            (bridge as? ScarecrowBridgeClient)?.negotiatedCapabilities.contains(Self.chainCapability) ?? false
    }

    public func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions {
        guard (1...3).contains(limit), address.map(validAddress) ?? true else { throw invalidPayload() }
        var fields: [String: Any] = ["limit": limit]
        if let address { fields["address"] = address }
        let payload = try await send("suggest", fields: fields)
        try requireKeys(payload, ["recording_key", "suggestions", "complete"], optional: ["diagnostics"])
        guard let recordingKey = validKey(payload["recording_key"]),
              let raw = payload["suggestions"] as? [[String: Any]], raw.count <= 3,
              let complete = strictBoolean(payload["complete"]) else { throw invalidPayload() }
        let suggestions = try raw.map(decodeCandidate)
        guard Set(suggestions.map(\.targetKey)).count == suggestions.count else { throw invalidPayload() }
        let diagnostics = try decodeDiagnostics(payload["diagnostics"])
        return .init(recordingKey: recordingKey, suggestions: suggestions, complete: complete,
                     reason: diagnostics.reason, eligibleCount: diagnostics.eligible,
                     lowScoreCount: diagnostics.lowScore, bestScore: diagnostics.bestScore,
                     bestFamilies: diagnostics.bestFamilies)
    }

    public func decide(address: String?, expectedRecordingKey: String,
                       candidate: ScarecrowPriorContextCandidate,
                       state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextMutation {
        guard validKey(expectedRecordingKey) != nil, validKey(candidate.targetKey) != nil,
              validCandidate(candidate), address.map(validAddress) ?? true,
              state == .confirmed || state == .denied else { throw invalidPayload() }
        var fields: [String: Any] = [
            "expected_recording_key": expectedRecordingKey,
            "target_key": candidate.targetKey,
            "state": state.rawValue,
            "score": candidate.score,
            "families": candidate.families,
        ]
        if let address { fields["address"] = address }
        return try decodeMutation(
            try await send("decide", fields: fields), expectedKey: expectedRecordingKey,
            expectedTargetKey: candidate.targetKey, expectedState: state)
    }

    public func list(address: String?) async throws -> ScarecrowPriorContextLinks {
        guard address.map(validAddress) ?? true else { throw invalidPayload() }
        var fields: [String: Any] = [:]
        if let address { fields["address"] = address }
        let optedIn = hasChainCapability
        if optedIn { fields["include_inherited_metadata"] = true }
        let payload = try await send("list", fields: fields)
        var expectedFields: Set<String> = ["recording_key", "links"]
        if optedIn { expectedFields.insert("complete") }
        try requireKeys(payload, Array(expectedFields))
        guard let recordingKey = validKey(payload["recording_key"]),
              let raw = payload["links"] as? [[String: Any]], raw.count <= 200 else {
            throw invalidPayload()
        }
        let complete: Bool
        if optedIn {
            guard let decoded = strictBoolean(payload["complete"]) else { throw invalidPayload() }
            complete = decoded
        } else {
            complete = true
        }
        let links = try raw.map { try decodeLink($0, allowInheritance: optedIn) }
        guard Set(links.map(\.targetKey)).count == links.count else { throw invalidPayload() }
        return .init(recordingKey: recordingKey, links: links, complete: complete)
    }

    public func remove(address: String?, expectedRecordingKey: String,
                       targetKey: String) async throws -> ScarecrowPriorContextMutation {
        guard validKey(expectedRecordingKey) != nil, validKey(targetKey) != nil,
              address.map(validAddress) ?? true else { throw invalidPayload() }
        var fields: [String: Any] = [
            "expected_recording_key": expectedRecordingKey,
            "target_key": targetKey,
        ]
        if let address { fields["address"] = address }
        return try decodeMutation(
            try await send("remove", fields: fields), expectedKey: expectedRecordingKey,
            expectedTargetKey: targetKey, expectedState: .removed)
    }

    public func undoInheritedRemove(address: String?, expectedRecordingKey: String,
                                    targetKey: String, expectedDecidedAt: String) async throws {
        guard hasChainCapability, validKey(expectedRecordingKey) != nil,
              validKey(targetKey) != nil, address.map(validAddress) ?? true,
              boundedString(expectedDecidedAt, limit: 40).map(Self.isTimestamp) == true else {
            throw invalidPayload()
        }
        var fields: [String: Any] = [
            "expected_recording_key": expectedRecordingKey,
            "target_key": targetKey,
            "expected_decided_at": expectedDecidedAt,
        ]
        if let address { fields["address"] = address }
        let payload = try await send("undo_inherited_remove", fields: fields)
        try requireKeys(payload, ["recording_key", "restored"])
        guard validKey(payload["recording_key"]) == expectedRecordingKey,
              strictBoolean(payload["restored"]) == true else { throw invalidPayload() }
    }

    public func listSeries() async throws -> ScarecrowPriorContextSeriesCatalog {
        try decodeCatalog(await send("series_list", fields: [:]))
    }

    public func createSeries(name: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog {
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, clean.count <= 80 else { throw invalidPayload() }
        return try decodeCatalog(await send("series_create", fields: [
            "name": clean, "expected_revision": expectedRevision,
        ]))
    }

    public func setDefaultSeries(_ seriesID: String?, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog {
        guard seriesID == nil || validSeriesID(seriesID) != nil else { throw invalidPayload() }
        var fields: [String: Any] = ["expected_revision": expectedRevision]
        fields["series_id"] = (seriesID as Any?) ?? NSNull()
        return try decodeCatalog(await send("series_default", fields: fields))
    }

    public func setSeriesEnabled(_ enabled: Bool, seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog {
        guard validSeriesID(seriesID) != nil else { throw invalidPayload() }
        return try decodeCatalog(await send("series_enable", fields: [
            "series_id": seriesID, "enabled": enabled, "expected_revision": expectedRevision,
        ]))
    }

    public func stageSeries(seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesStage {
        guard validSeriesID(seriesID) != nil else { throw invalidPayload() }
        let payload = try await send("series_stage", fields: [
            "series_id": seriesID, "expected_revision": expectedRevision,
        ])
        try requireKeys(payload, ["series_id", "revision", "members", "complete", "pending", "ineligible"])
        guard let returnedID = validSeriesID(payload["series_id"]), returnedID == seriesID,
              let revision = strictInteger(payload["revision"]),
              let rawMembers = payload["members"] as? [[String: Any]], rawMembers.count <= 3,
              let complete = strictBoolean(payload["complete"]),
              let pending = strictInteger(payload["pending"]), pending >= 0,
              let ineligible = strictInteger(payload["ineligible"]), ineligible >= 0 else {
            throw invalidPayload()
        }
        let members = try rawMembers.map(decodeStagedMember)
        guard Set(members.map(\.targetKey)).count == members.count else { throw invalidPayload() }
        return .init(seriesID: seriesID, revision: revision, members: members,
                     complete: complete, pending: pending, ineligible: ineligible)
    }

    public func browse(address: String?, limit: Int) async throws -> ScarecrowPriorContextBrowse {
        guard (1...20).contains(limit), address.map(validAddress) ?? true else { throw invalidPayload() }
        var fields: [String: Any] = ["limit": limit]
        if let address { fields["address"] = address }
        let payload = try await send("series_browse", fields: fields)
        try requireKeys(payload, ["recording_key", "candidates", "complete", "diagnostics"])
        guard let recordingKey = validKey(payload["recording_key"]),
              let raw = payload["candidates"] as? [[String: Any]], raw.count <= 20,
              let complete = strictBoolean(payload["complete"]) else { throw invalidPayload() }
        let diagnostics = try decodeDiagnostics(payload["diagnostics"])
        let candidates = try raw.map(decodeCandidate)
        guard Set(candidates.map(\.targetKey)).count == candidates.count else { throw invalidPayload() }
        return .init(recordingKey: recordingKey, candidates: candidates, complete: complete,
                     reason: diagnostics.reason, eligibleCount: diagnostics.eligible)
    }

    public func materializeSeries(startToken: String) async throws -> ScarecrowPriorContextMaterialization {
        guard startToken.range(of: #"^[0-9a-f]{32}$"#, options: .regularExpression) != nil else {
            throw invalidPayload()
        }
        let payload = try await send("series_materialize", fields: ["start_token": startToken])
        try requireKeys(payload, ["recording_key", "complete", "linked", "pending", "unavailable"])
        guard let recordingKey = validKey(payload["recording_key"]),
              let complete = strictBoolean(payload["complete"]),
              let linked = strictInteger(payload["linked"]), linked >= 0,
              let pending = strictInteger(payload["pending"]), pending >= 0,
              let unavailable = strictInteger(payload["unavailable"]), unavailable >= 0 else {
            throw invalidPayload()
        }
        return .init(recordingKey: recordingKey, complete: complete, linked: linked,
                     pending: pending, unavailable: unavailable)
    }

    private func send(_ action: String, fields: [String: Any]) async throws -> [String: Any] {
        guard isSupported else {
            throw ScarecrowBridgeClientError.commandFailed(
                "This recorder does not support connected recordings.", code: "unsupported_capability")
        }
        var payload = fields
        payload["action"] = action
        let response = try await bridge.sendDocumentCommand(
            name: "prior_context", payload: payload, requestID: UUID().uuidString)
        guard response.command == "prior_context" else { throw ScarecrowBridgeClientError.invalidFrame }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "The recorder refused the connected-recording request.",
                code: response.errorCode)
        }
        guard response.payloadData.count <= Self.responseLimit,
              let object = try JSONSerialization.jsonObject(with: response.payloadData) as? [String: Any] else {
            throw invalidPayload()
        }
        return object
    }

    private func decodeMutation(_ payload: [String: Any], expectedKey: String,
                                expectedTargetKey: String,
                                expectedState: ScarecrowPriorContextLink.State) throws -> ScarecrowPriorContextMutation {
        try requireKeys(payload, ["recording_key", "link"])
        guard let recordingKey = validKey(payload["recording_key"]), recordingKey == expectedKey,
              let rawLink = payload["link"] as? [String: Any] else { throw invalidPayload() }
        let link = try decodeLink(rawLink)
        guard link.targetKey == expectedTargetKey, link.state == expectedState else { throw invalidPayload() }
        return .init(recordingKey: recordingKey, link: link)
    }

    private func decodeCandidate(_ raw: [String: Any]) throws -> ScarecrowPriorContextCandidate {
        try requireKeys(raw, ["target_key", "title", "date", "address", "score", "families"])
        guard let targetKey = validKey(raw["target_key"]),
              let title = boundedString(raw["title"], limit: 512),
              let date = boundedString(raw["date"], limit: 32),
              let address = boundedString(raw["address"], limit: 512),
              let score = strictNumber(raw["score"]), (0...1).contains(score),
              let families = raw["families"] as? [String], families.count <= 4,
              families.allSatisfy({ Self.targetFamilies.contains($0) }) else { throw invalidPayload() }
        return .init(targetKey: targetKey, title: title, date: date, address: address,
                     score: score, families: families)
    }

    private func decodeStagedMember(_ raw: [String: Any]) throws -> ScarecrowPriorContextStagedMember {
        try requireKeys(raw, ["recording_key", "address_hint", "date_hint", "title", "verified"])
        guard let key = validKey(raw["recording_key"]),
              let address = raw["address_hint"] as? String,
              ScarecrowPriorContextSeriesValidation.validAddress(address),
              let date = boundedString(raw["date_hint"], limit: 160),
              let title = raw["title"] as? String,
              title.unicodeScalars.count <= ScarecrowPriorContextSeriesValidation.maxTitleCharacters,
              let verified = strictBoolean(raw["verified"]),
              !address.isEmpty else { throw invalidPayload() }
        return .init(targetKey: key, address: address, date: String(date.prefix(10)),
                     title: title, verified: verified)
    }

    private func decodeCatalog(_ payload: [String: Any]) throws -> ScarecrowPriorContextSeriesCatalog {
        try requireKeys(payload, ["status", "revision", "default_series_id", "series"])
        guard let status = payload["status"] as? String,
              ["absent", "ok", "corrupt", "unknown_schema"].contains(status),
              let revision = strictInteger(payload["revision"]), revision >= 0,
              let raw = payload["series"] as? [[String: Any]], raw.count <= 64 else {
            throw invalidPayload()
        }
        let defaultID: String?
        if payload["default_series_id"] is NSNull {
            defaultID = nil
        } else if let value = validSeriesID(payload["default_series_id"]) {
            defaultID = value
        } else {
            throw invalidPayload()
        }
        var seen = Set<String>()
        let rows = try raw.map { row -> ScarecrowPriorContextSeries in
            try requireKeys(row, ["series_id", "name", "enabled", "member_count"])
            guard let id = validSeriesID(row["series_id"]), seen.insert(id).inserted,
                  let name = boundedString(row["name"], limit: 320), !name.isEmpty,
                  let enabled = strictBoolean(row["enabled"]),
                  let count = strictInteger(row["member_count"]), count >= 0 else {
                throw invalidPayload()
            }
            return .init(id: id, name: name, enabled: enabled, memberCount: count)
        }
        guard defaultID == nil || rows.contains(where: { $0.id == defaultID && $0.enabled }) else {
            throw invalidPayload()
        }
        return .init(status: status, revision: revision, defaultSeriesID: defaultID, series: rows)
    }

    private func decodeDiagnostics(_ raw: Any?) throws -> (reason: String, eligible: Int, lowScore: Int, bestScore: Double, bestFamilies: [String]) {
        guard let raw else { return ("unknown", 0, 0, 0, []) }
        guard let value = raw as? [String: Any],
              let reason = boundedString(value["reason"], limit: 64),
              let eligible = strictInteger(value["eligible"]), eligible >= 0 else {
            throw invalidPayload()
        }
        let lowScore: Int
        if let raw = value["low_score"] {
            guard let decoded = strictInteger(raw) else { throw invalidPayload() }
            lowScore = decoded
        } else {
            lowScore = 0
        }
        let bestScore: Double
        if let raw = value["best_score"] {
            guard let decoded = strictNumber(raw) else { throw invalidPayload() }
            bestScore = decoded
        } else {
            bestScore = 0
        }
        let bestFamilies: [String]
        if let raw = value["best_families"] {
            guard let decoded = raw as? [String] else { throw invalidPayload() }
            bestFamilies = decoded
        } else {
            bestFamilies = []
        }
        guard lowScore >= 0, (0...1).contains(bestScore), bestFamilies.count <= 4,
              Set(bestFamilies).count == bestFamilies.count,
              bestFamilies.allSatisfy(Self.targetFamilies.contains) else {
            throw invalidPayload()
        }
        return (reason, eligible, lowScore, bestScore, bestFamilies)
    }

    private func decodeLink(_ raw: [String: Any], allowInheritance: Bool = false) throws -> ScarecrowPriorContextLink {
        let required: Set<String> = ["target_key", "state", "title", "date", "address", "available", "decided_at"]
        let optional: Set<String> = allowInheritance ? ["inherited", "via_title"] : []
        try requireKeys(raw, Array(required), optional: optional)
        guard let targetKey = validKey(raw["target_key"]),
              let stateText = raw["state"] as? String,
              let state = ScarecrowPriorContextLink.State(rawValue: stateText),
              let title = boundedString(raw["title"], limit: 512),
              let date = boundedString(raw["date"], limit: 32),
              let address = boundedString(raw["address"], limit: 512),
              let available = strictBoolean(raw["available"]),
              let decidedAt = boundedString(raw["decided_at"], limit: 40) else { throw invalidPayload() }
        let inherited: Bool
        let viaTitle: String?
        if let rawInherited = raw["inherited"] {
            guard allowInheritance, state == .confirmed, strictBoolean(rawInherited) == true,
                  let title = boundedString(raw["via_title"], limit: 512) else {
                throw invalidPayload()
            }
            inherited = true
            viaTitle = title
        } else {
            guard raw["via_title"] == nil else { throw invalidPayload() }
            inherited = false
            viaTitle = nil
        }
        guard inherited ? decidedAt.isEmpty : Self.isTimestamp(decidedAt) else {
            throw invalidPayload()
        }
        return .init(targetKey: targetKey, state: state, title: title, date: date,
                     address: address, available: available, decidedAt: decidedAt,
                     inherited: inherited, viaTitle: viaTitle)
    }

    private func requireKeys(_ object: [String: Any], _ expected: [String], optional: Set<String> = []) throws {
        guard Set(object.keys).isSuperset(of: Set(expected)),
              Set(object.keys).subtracting(Set(expected)).isSubset(of: optional) else {
            throw invalidPayload()
        }
    }

    private func validKey(_ value: Any?) -> String? {
        guard let key = value as? String,
              key.utf8.count == 67,
              key.range(of: Self.recordingKeyPattern, options: .regularExpression) != nil else { return nil }
        return key
    }

    private func validSeriesID(_ value: Any?) -> String? {
        guard let value = value as? String,
              value.range(of: Self.seriesIDPattern, options: .regularExpression) != nil else { return nil }
        return value
    }

    private func validAddress(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.count <= 512
    }

    private func validCandidate(_ candidate: ScarecrowPriorContextCandidate) -> Bool {
        candidate.score.isFinite && (0...1).contains(candidate.score)
            && candidate.families.count <= 4
            && Set(candidate.families).count == candidate.families.count
            && candidate.families.allSatisfy(Self.targetFamilies.contains)
    }

    private func boundedString(_ value: Any?, limit: Int) -> String? {
        guard let text = value as? String, text.utf8.count <= limit else { return nil }
        return text
    }

    private func strictBoolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private func strictNumber(_ value: Any?) -> Double? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite else { return nil }
        return number.doubleValue
    }

    private func strictInteger(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue.rounded() == number.doubleValue,
              number.doubleValue >= Double(Int.min), number.doubleValue <= Double(Int.max) else { return nil }
        return number.intValue
    }

    private static func isTimestamp(_ value: String) -> Bool {
        let internet = ISO8601DateFormatter()
        if internet.date(from: value) != nil { return true }
        internet.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return internet.date(from: value) != nil
    }

    private func invalidPayload() -> ScarecrowBridgeClientError {
        .commandFailed("The recorder returned an invalid connected-recording response.", code: "invalid_frame")
    }
}
