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
    public let bundleID: String?
    public let pids: [Int]?
    public let running: Bool?
    public let outputActive: Bool?
    public let selectable: Bool?
    /// The top-level app's display name, when the recorder could resolve its bundle.
    public var name: String? = nil
    /// Bundle ids of helper processes folded into this row, so one row stands for the whole app.
    public var helperBundleIDs: [String]? = nil
    public var id: String { bundleID ?? "unattributed:\((pids ?? []).map(String.init).joined(separator: ","))" }

    /// What the picker calls this row: the app's name, else its bundle id.
    public var displayName: String { name ?? bundleID ?? "Unattributed audio" }

    /// Display eligibility only; this never establishes runtime routing support.
    public var isSelectable: Bool {
        selectable == true && bundleID?.isEmpty == false && bundleID != "com.zerodelta.scarecrow.mac"
    }

    enum CodingKeys: String, CodingKey {
        case bundleID = "bundle_id"
        case pids, running, selectable, name
        case outputActive = "output_active"
        case helperBundleIDs = "helper_bundle_ids"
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

/// Optional writer-acknowledged positions; absence never implies availability.
public struct ScarecrowCaptureTiming: Codable, Equatable, Sendable {
    public let availability: String?
    public let unknownReason: String?
    public let evidenceKind: String?
    public let captureGeneration: Int?
    public let routingRevision: String?
    public let clockEpochID: String?
    public let sampleRate: Int?
    public let sampleCount: Int?
    public let archiveSampleStart: Int?
    public let monotonicStartNS: Int?
    public let monotonicEndNS: Int?

    enum CodingKeys: String, CodingKey {
        case availability
        case unknownReason = "unknown_reason"
        case evidenceKind = "evidence_kind", captureGeneration = "capture_generation"
        case routingRevision = "routing_revision", clockEpochID = "clock_epoch_id"
        case sampleRate = "sample_rate", sampleCount = "sample_count"
        case archiveSampleStart = "archive_sample_start"
        case monotonicStartNS = "monotonic_start_ns", monotonicEndNS = "monotonic_end_ns"
    }
}

/// Presentation copy of owner evidence, never authority to activate a route.
public struct ScarecrowCaptureRoutingReceipt: Codable, Equatable, Sendable {
    public let candidateID: String
    public let tapID: Int
    public let tapUUID: String
    public let aggregateID: Int
    public let preferencesRevision: Int
    public let inventoryRevision: Int
    public let inventoryGeneration: Int
    public let captureGeneration: Int
    public let restorationVerified: Bool
    public let evidenceKind: String
    public let operationID: String
    public let operationGeneration: Int

    enum CodingKeys: String, CodingKey {
        case candidateID = "candidate_id", tapID = "tap_id", tapUUID = "tap_uuid"
        case aggregateID = "aggregate_id", preferencesRevision = "preferences_revision"
        case inventoryRevision = "inventory_revision", inventoryGeneration = "inventory_generation"
        case captureGeneration = "capture_generation", restorationVerified = "restoration_verified"
        case evidenceKind = "evidence_kind", operationID = "operation_id"
        case operationGeneration = "operation_generation"
    }
}

public struct ScarecrowCaptureRouting: Codable, Equatable, Sendable {
    public let desired: ScarecrowCaptureRoutingSelection?
    public let applied: ScarecrowCaptureRoutingSelection?
    public let state: String?
    public let error: String?
    public let timing: ScarecrowCaptureTiming?
    public let receipt: ScarecrowCaptureRoutingReceipt?
}

/// Optional fields represent absent older-peer evidence, never enabled defaults.
public struct ScarecrowCaptureSnapshot: Codable, Equatable, Sendable {
    public let routingDetailsVersion: Int?
    public let preferences: ScarecrowCapturePreferences?
    public let inventory: ScarecrowCaptureInventory?
    public let recording: Bool?
    public let paused: Bool?
    public let captureGeneration: Int?
    public let activeDeviceID: Int?
    public let mute: ScarecrowCaptureChannels<ScarecrowCaptureMuteStatus>?
    public let gain: ScarecrowCaptureChannels<ScarecrowCaptureGainStatus>?
    public let routing: ScarecrowCaptureRouting?
    /// False when Only/Except can never filter on this recorder; nil from older recorders.
    public let appRoutingAvailable: Bool?

    enum CodingKeys: String, CodingKey {
        case preferences, inventory, recording, paused, mute, gain, routing
        case routingDetailsVersion = "routing_details_version"
        case appRoutingAvailable = "app_routing_available"
        case captureGeneration = "capture_generation"
        case activeDeviceID = "active_device_id"
    }

    /// Remembered missing selections are retained with unknown eligibility and no PIDs.
    public var selectionApps: [ScarecrowCaptureApp] {
        var apps = inventory?.apps ?? []
        var seen = Set(apps.compactMap(\.bundleID))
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

    static func snapshotPayload(_ payload: [String: String]) throws -> [String: Any] {
        guard Set(payload.keys).isSubset(of: ["routing_details_version"]),
              payload["routing_details_version"] == nil || payload["routing_details_version"] == "1" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return payload.isEmpty ? [:] : ["routing_details_version": 1]
    }

    static func updatePayload(_ payload: [String: String]) throws -> [String: Any] {
        guard Set(payload.keys).subtracting(["routing_details_version"]) == ["expected_revision", "changes"],
              payload["routing_details_version"] == nil || payload["routing_details_version"] == "1",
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
            var result: [String: Any] = ["expected_revision": revision, "changes": changes]
            if payload["routing_details_version"] != nil { result["routing_details_version"] = 1 }
            return result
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
                  (app.bundleID == nil ? app.selectable != true : app.bundleID!.utf8.count <= 512)
                      && (app.pids ?? []).count <= 512 && (app.pids ?? []).allSatisfy({ $0 >= 0 })
                      && (app.name?.utf8.count ?? 0) <= 255
                      && (app.helperBundleIDs ?? []).count <= 256
                      && (app.helperBundleIDs ?? []).allSatisfy({ !$0.isEmpty && $0.utf8.count <= 255 })
              }) else { throw ScarecrowBridgeClientError.invalidFrame }
        let gains = [snapshot.gain?.mic?.desired, snapshot.gain?.mic?.applied,
                     snapshot.gain?.sys?.desired, snapshot.gain?.sys?.applied].compactMap { $0 }
        guard gains.allSatisfy({ $0.isFinite && [0.5, 1.0, 2.0].contains($0) }) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard (snapshot.inventory?.apps ?? []).count <= 512 else { throw ScarecrowBridgeClientError.invalidFrame }
        guard let version = snapshot.routingDetailsVersion else {
            guard snapshot.routing?.applied == nil, snapshot.routing?.receipt == nil,
                  snapshot.routing?.state == nil || snapshot.routing?.state == "unsupported",
                  snapshot.routing?.timing?.availability == nil || snapshot.routing?.timing?.availability == "unavailable"
            else { throw ScarecrowBridgeClientError.invalidFrame }
            return
        }
        guard version == 1, let routing = snapshot.routing,
              ["pending", "active", "failed", "unsupported"].contains(routing.state ?? ""),
              [routing.desired, routing.applied].compactMap({ $0 }).allSatisfy({ selection in
                  [selection.includeBundleIDs, selection.excludeBundleIDs].compactMap { $0 }.allSatisfy {
                      $0.count <= 256 && Set($0).count == $0.count && $0.allSatisfy { !$0.isEmpty && $0.utf8.count <= 255 }
                  }
              }) else { throw ScarecrowBridgeClientError.invalidFrame }
        if routing.state != "active" {
            guard routing.applied == nil, routing.receipt == nil,
                  routing.timing?.availability == nil || routing.timing?.availability == "unavailable"
            else { throw ScarecrowBridgeClientError.invalidFrame }
            return
        }
        guard snapshot.recording == true,
              let applied = routing.applied, let mode = applied.routingMode,
              let receipt = routing.receipt, let timing = routing.timing,
              receipt.restorationVerified, receipt.evidenceKind == "catap-readback",
              !receipt.candidateID.isEmpty, receipt.candidateID.utf8.count <= 128,
              !receipt.tapUUID.isEmpty, receipt.tapUUID.utf8.count <= 128,
              !receipt.operationID.isEmpty, receipt.operationID.utf8.count <= 128,
              [receipt.tapID, receipt.aggregateID, receipt.operationGeneration].allSatisfy({ $0 >= 0 }),
              receipt.preferencesRevision == snapshot.preferences?.revision,
              receipt.inventoryRevision == snapshot.inventory?.revision,
              receipt.inventoryGeneration == snapshot.inventory?.generation,
              receipt.captureGeneration == snapshot.captureGeneration,
              snapshot.inventory?.availability == "available",
              mode == snapshot.preferences?.routingMode,
              ["available", "partial"].contains(timing.availability ?? ""), timing.evidenceKind == "archive_write_ack",
              timing.captureGeneration == receipt.captureGeneration,
              timing.routingRevision == String(receipt.preferencesRevision),
              timing.clockEpochID?.isEmpty == false, (timing.clockEpochID?.utf8.count ?? 0) <= 128,
              let rate = timing.sampleRate, (1...384000).contains(rate),
              let count = timing.sampleCount, (1...262144).contains(count),
              let start = timing.archiveSampleStart, start >= 0
        else { throw ScarecrowBridgeClientError.invalidFrame }
        if timing.availability == "available" {
            guard let begin = timing.monotonicStartNS, let end = timing.monotonicEndNS,
                  begin >= 0, end >= begin else { throw ScarecrowBridgeClientError.invalidFrame }
        } else if timing.unknownReason?.isEmpty != false {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let selected = mode == .include ? applied.includeBundleIDs : applied.excludeBundleIDs
        let expected = mode == .include ? snapshot.preferences?.includeBundleIDs : snapshot.preferences?.excludeBundleIDs
        let blocked = Set((snapshot.inventory?.apps ?? []).filter { $0.selectable == false }.compactMap(\.bundleID))
            .union(["com.zerodelta.scarecrow.mac"])
        guard mode == .all || Set(selected ?? []) == Set(expected ?? []),
              Set(selected ?? []).isDisjoint(with: blocked),
              mode == .include || (applied.includeBundleIDs ?? []).isEmpty,
              mode == .exclude || (applied.excludeBundleIDs ?? []).isEmpty
        else { throw ScarecrowBridgeClientError.invalidFrame }

    }
}

private extension ScarecrowCaptureSnapshot.CodingKeys {
    static var allKeys: [String] {
        ["routing_details_version", "preferences", "inventory", "recording", "paused", "capture_generation", "active_device_id", "mute", "gain", "routing"]
    }
}

private extension ScarecrowCapturePreferenceEdit.CodingKeys {
    static var allKeys: [String] {
        ["routing_mode", "include_bundle_ids", "exclude_bundle_ids", "mic_gain", "sys_gain"]
    }
}
