import CoreFoundation
import Foundation

/// Verified 21.1 preference detents; numeric receipts remain separate from saved intent.
public enum ScarecrowCaptureGainPreset: String, Codable, Equatable, Sendable {
    case low, normal, high

    public var value: Double {
        switch self {
        case .low: return 0.5
        case .normal: return 1
        case .high: return 2
        }
    }
}

public enum ScarecrowCaptureRoutingMode: String, Codable, Equatable, Sendable {
    case all, include, exclude
}

public struct ScarecrowCapturePreferences: Codable, Equatable, Sendable {
    public let schemaVersion: Int?
    public let revision: Int?
    public let routingMode: ScarecrowCaptureRoutingMode?
    public let includeBundleIDs: [String]?
    public let excludeBundleIDs: [String]?
    public let micGain: ScarecrowCaptureGainPreset?
    public let sysGain: ScarecrowCaptureGainPreset?

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case revision
        case routingMode = "routing_mode"
        case includeBundleIDs = "include_bundle_ids"
        case excludeBundleIDs = "exclude_bundle_ids"
        case micGain = "mic_gain"
        case sysGain = "sys_gain"
    }
}

public struct ScarecrowCaptureApp: Codable, Equatable, Sendable, Identifiable {
    public let bundleID: String
    public let pids: [Int]?
    public let running: Bool?
    public let outputActive: Bool?
    public let selectable: Bool?
    public var id: String { bundleID }

    /// Display eligibility only; this never establishes runtime routing support.
    public var isSelectable: Bool {
        selectable == true && bundleID != "com.zerodelta.scarecrow.mac"
    }

    enum CodingKeys: String, CodingKey {
        case bundleID = "bundle_id"
        case pids, running, selectable
        case outputActive = "output_active"
    }
}

public struct ScarecrowCaptureInventory: Codable, Equatable, Sendable {
    public let availability: String?
    public let revision: Int?
    public let generation: Int?
    public let error: String?
    public let apps: [ScarecrowCaptureApp]?
}

public struct ScarecrowCaptureMuteStatus: Codable, Equatable, Sendable {
    public let state: String?
    public let desired: Bool?
    public let applied: Bool?
    public let error: String?
}

public struct ScarecrowCaptureGainStatus: Codable, Equatable, Sendable {
    public let state: String?
    public let desired: Double?
    public let applied: Double?
    public let error: String?
}

public struct ScarecrowCaptureChannels<Value: Codable & Equatable & Sendable>: Codable, Equatable, Sendable {
    public let mic: Value?
    public let sys: Value?
}

public struct ScarecrowCaptureRoutingSelection: Codable, Equatable, Sendable {
    public let routingMode: ScarecrowCaptureRoutingMode?
    public let includeBundleIDs: [String]?
    public let excludeBundleIDs: [String]?

    enum CodingKeys: String, CodingKey {
        case routingMode = "routing_mode"
        case includeBundleIDs = "include_bundle_ids"
        case excludeBundleIDs = "exclude_bundle_ids"
    }
}

/// No source positions or clocks exist in the verified producer.
public struct ScarecrowCaptureTiming: Codable, Equatable, Sendable {
    public let availability: String?
    public let unknownReason: String?

    enum CodingKeys: String, CodingKey {
        case availability
        case unknownReason = "unknown_reason"
    }
}

public struct ScarecrowCaptureRouting: Codable, Equatable, Sendable {
    public let desired: ScarecrowCaptureRoutingSelection?
    public let applied: ScarecrowCaptureRoutingSelection?
    public let state: String?
    public let error: String?
    public let timing: ScarecrowCaptureTiming?
}

/// Optional fields represent absent older-peer evidence, never enabled defaults.
public struct ScarecrowCaptureSnapshot: Codable, Equatable, Sendable {
    public let preferences: ScarecrowCapturePreferences?
    public let inventory: ScarecrowCaptureInventory?
    public let recording: Bool?
    public let paused: Bool?
    public let captureGeneration: Int?
    public let activeDeviceID: Int?
    public let mute: ScarecrowCaptureChannels<ScarecrowCaptureMuteStatus>?
    public let gain: ScarecrowCaptureChannels<ScarecrowCaptureGainStatus>?
    public let routing: ScarecrowCaptureRouting?

    enum CodingKeys: String, CodingKey {
        case preferences, inventory, recording, paused, mute, gain, routing
        case captureGeneration = "capture_generation"
        case activeDeviceID = "active_device_id"
    }

    /// Remembered missing selections are retained with unknown eligibility and no PIDs.
    public var selectionApps: [ScarecrowCaptureApp] {
        var apps = inventory?.apps ?? []
        var seen = Set(apps.map(\.bundleID))
        let remembered = (preferences?.includeBundleIDs ?? []) + (preferences?.excludeBundleIDs ?? [])
        for bundleID in remembered where seen.insert(bundleID).inserted {
            apps.append(.init(bundleID: bundleID, pids: nil, running: false, outputActive: nil, selectable: nil))
        }
        return apps
    }
}

/// Edits encode through the existing send(command:payload:) string transport seam.
public struct ScarecrowCapturePreferenceEdit: Codable, Equatable, Sendable {
    public var routingMode: ScarecrowCaptureRoutingMode?
    public var includeBundleIDs: [String]?
    public var excludeBundleIDs: [String]?
    public var micGain: ScarecrowCaptureGainPreset?
    public var sysGain: ScarecrowCaptureGainPreset?

    public init(
        routingMode: ScarecrowCaptureRoutingMode? = nil,
        includeBundleIDs: [String]? = nil,
        excludeBundleIDs: [String]? = nil,
        micGain: ScarecrowCaptureGainPreset? = nil,
        sysGain: ScarecrowCaptureGainPreset? = nil
    ) {
        self.routingMode = routingMode
        self.includeBundleIDs = includeBundleIDs
        self.excludeBundleIDs = excludeBundleIDs
        self.micGain = micGain
        self.sysGain = sysGain
    }

    enum CodingKeys: String, CodingKey {
        case routingMode = "routing_mode"
        case includeBundleIDs = "include_bundle_ids"
        case excludeBundleIDs = "exclude_bundle_ids"
        case micGain = "mic_gain"
        case sysGain = "sys_gain"
    }

    public func payload(expectedRevision: Int) throws -> [String: String] {
        guard expectedRevision >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let changes = try encoder.encode(self)
        let payload = ["expected_revision": String(expectedRevision), "changes": String(decoding: changes, as: UTF8.self)]
        _ = try ScarecrowCaptureWire.updatePayload(payload)
        return payload
    }
}

/// Bounded capture-only validation, independent of document decoding and transport ownership.
enum ScarecrowCaptureWire {
    static let snapshotCommands: Set<String> = ["capture_snapshot", "capture_preferences_update"]
    private static let capacity = 256 * 1024

    static func snapshot(from frame: [String: Any]) throws -> ScarecrowCaptureSnapshot? {
        guard let command = frame["command"] as? String, snapshotCommands.contains(command) else { return nil }
        guard frame["protocol"] as? String == ScarecrowBridgeFrameParser.protocolName,
              integer(frame["version"]) == ScarecrowBridgeFrameParser.version,
              boolean(frame["ok"]) != nil,
              let requestID = frame["request_id"] as? String, !requestID.isEmpty else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard let value = frame["payload"], !(value is NSNull) else { return nil }
        guard let payload = value as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
        let fields = Set(ScarecrowCaptureSnapshot.CodingKeys.allKeys)
        guard !fields.isDisjoint(with: payload.keys) else { return nil }
        let data = try boundedData(payload)
        do {
            let snapshot = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: data)
            try validate(snapshot)
            return snapshot
        } catch {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }

    static func updatePayload(_ payload: [String: String]) throws -> [String: Any] {
        guard Set(payload.keys) == ["expected_revision", "changes"],
              let revisionText = payload["expected_revision"], revisionText.utf8.count <= 32,
              let revision = Int(revisionText), revision >= 0,
              let changesText = payload["changes"], changesText.utf8.count <= capacity else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        do {
            guard let changes = try JSONSerialization.jsonObject(with: Data(changesText.utf8)) as? [String: Any],
                  !changes.isEmpty,
                  Set(changes.keys).isSubset(of: Set(ScarecrowCapturePreferenceEdit.CodingKeys.allKeys)),
                  !changes.values.contains(where: { $0 is NSNull }) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            _ = try JSONDecoder().decode(ScarecrowCapturePreferenceEdit.self, from: boundedData(changes))
            return ["expected_revision": revision, "changes": changes]
        } catch {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }

    static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
        return Int(exactly: number.doubleValue)
    }

    static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private static func boundedData(_ object: [String: Any]) throws -> Data {
        guard JSONSerialization.isValidJSONObject(object) else { throw ScarecrowBridgeClientError.invalidFrame }
        let data = try JSONSerialization.data(withJSONObject: object)
        guard data.count <= capacity else { throw ScarecrowBridgeClientError.invalidFrame }
        return data
    }

    private static func validate(_ snapshot: ScarecrowCaptureSnapshot) throws {
        if let schema = snapshot.preferences?.schemaVersion, schema != 1 {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let integers = [snapshot.preferences?.revision, snapshot.inventory?.revision,
                        snapshot.inventory?.generation, snapshot.captureGeneration, snapshot.activeDeviceID]
        guard integers.compactMap({ $0 }).allSatisfy({ $0 >= 0 }),
              (snapshot.inventory?.apps ?? []).allSatisfy({ app in
                  !app.bundleID.isEmpty && (app.pids ?? []).allSatisfy({ $0 >= 0 })
              }) else { throw ScarecrowBridgeClientError.invalidFrame }
        let gains = [snapshot.gain?.mic?.desired, snapshot.gain?.mic?.applied,
                     snapshot.gain?.sys?.desired, snapshot.gain?.sys?.applied].compactMap { $0 }
        guard gains.allSatisfy({ $0.isFinite && [0.5, 1.0, 2.0].contains($0) }) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        // 21.1 has no applied routing receipts or available source clock evidence.
        guard snapshot.routing?.applied == nil,
              snapshot.routing?.state == nil || snapshot.routing?.state == "unsupported",
              snapshot.routing?.timing?.availability == nil || snapshot.routing?.timing?.availability == "unavailable" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }
}

private extension ScarecrowCaptureSnapshot.CodingKeys {
    static var allKeys: [String] {
        ["preferences", "inventory", "recording", "paused", "capture_generation", "active_device_id", "mute", "gain", "routing"]
    }
}

private extension ScarecrowCapturePreferenceEdit.CodingKeys {
    static var allKeys: [String] {
        ["routing_mode", "include_bundle_ids", "exclude_bundle_ids", "mic_gain", "sys_gain"]
    }
}
