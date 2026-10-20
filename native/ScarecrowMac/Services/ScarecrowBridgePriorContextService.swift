import CoreFoundation
import Foundation

/// Bridge adapter for the capability-gated `prior_context` request/response command.
@MainActor
public final class ScarecrowBridgePriorContextService: ScarecrowPriorContextService {
    public static let capability = ScarecrowBridgeFrameParser.priorContextCapability
    private static let responseLimit = 64 * 1024
    private static let recordingKeyPattern = #"^rk:[0-9a-f]{64}$"#
    private static let targetFamilies: Set<String> = ["participants", "title", "transcript"]

    private let bridge: any ScarecrowBridgeServing
    public var isSupported: Bool

    public init(bridge: any ScarecrowBridgeServing, isSupported: Bool = false) {
        self.bridge = bridge
        self.isSupported = isSupported
    }

    public func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions {
        guard (1...3).contains(limit), address.map(validAddress) ?? true else { throw invalidPayload() }
        var fields: [String: Any] = ["limit": limit]
        if let address { fields["address"] = address }
        let payload = try await send("suggest", fields: fields)
        try requireKeys(payload, ["recording_key", "suggestions", "complete"])
        guard let recordingKey = validKey(payload["recording_key"]),
              let raw = payload["suggestions"] as? [[String: Any]], raw.count <= 3,
              let complete = strictBoolean(payload["complete"]) else { throw invalidPayload() }
        let suggestions = try raw.map(decodeCandidate)
        guard Set(suggestions.map(\.targetKey)).count == suggestions.count else { throw invalidPayload() }
        return .init(recordingKey: recordingKey, suggestions: suggestions, complete: complete)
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
        let payload = try await send("list", fields: fields)
        try requireKeys(payload, ["recording_key", "links"])
        guard let recordingKey = validKey(payload["recording_key"]),
              let raw = payload["links"] as? [[String: Any]], raw.count <= 200 else {
            throw invalidPayload()
        }
        let links = try raw.map(decodeLink)
        guard Set(links.map(\.targetKey)).count == links.count else { throw invalidPayload() }
        return .init(recordingKey: recordingKey, links: links)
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
              let families = raw["families"] as? [String], families.count <= 3,
              families.allSatisfy({ Self.targetFamilies.contains($0) }) else { throw invalidPayload() }
        return .init(targetKey: targetKey, title: title, date: date, address: address,
                     score: score, families: families)
    }

    private func decodeLink(_ raw: [String: Any]) throws -> ScarecrowPriorContextLink {
        try requireKeys(raw, ["target_key", "state", "title", "date", "address", "available", "decided_at"])
        guard let targetKey = validKey(raw["target_key"]),
              let stateText = raw["state"] as? String,
              let state = ScarecrowPriorContextLink.State(rawValue: stateText),
              let title = boundedString(raw["title"], limit: 512),
              let date = boundedString(raw["date"], limit: 32),
              let address = boundedString(raw["address"], limit: 512),
              let available = strictBoolean(raw["available"]),
              let decidedAt = boundedString(raw["decided_at"], limit: 40),
              Self.isTimestamp(decidedAt) else { throw invalidPayload() }
        return .init(targetKey: targetKey, state: state, title: title, date: date,
                     address: address, available: available, decidedAt: decidedAt)
    }

    private func requireKeys(_ object: [String: Any], _ expected: [String]) throws {
        guard Set(object.keys) == Set(expected) else { throw invalidPayload() }
    }

    private func validKey(_ value: Any?) -> String? {
        guard let key = value as? String,
              key.utf8.count == 67,
              key.range(of: Self.recordingKeyPattern, options: .regularExpression) != nil else { return nil }
        return key
    }

    private func validAddress(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.count <= 512
    }

    private func validCandidate(_ candidate: ScarecrowPriorContextCandidate) -> Bool {
        candidate.score.isFinite && (0...1).contains(candidate.score)
            && candidate.families.count <= 3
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
