import Foundation

/// Wire types mirroring `scarecrow.native_runtime.voices` (open/page/cancel) and
/// `scarecrow.voice_clip_transport` (spec `scarecrow.pcm_pages.v1`).
public enum ScarecrowVoiceWire {
    public static let openCommand = "voice_clip_open"
    public static let pageCommand = "voice_clip_page"
    public static let cancelCommand = "voice_clip_cancel"
    public static let commands: Set<String> = [openCommand, pageCommand, cancelCommand]

    // Isolated excerpt-embedding jobs and pending references (hello_ack capability voice_inference_v1).
    public static let inferenceCapability = "voice_inference_v1"
    public static let submitCommand = "voice_inference_submit"
    public static let statusCommand = "voice_inference_status"
    public static let inferenceCancelCommand = "voice_inference_cancel"
    public static let stopCommand = "voice_inference_stop"
    public static let referenceCommand = "recording_voice_reference"
    public static let inferenceCommands: Set<String> = [
        submitCommand, statusCommand, inferenceCancelCommand, stopCommand, referenceCommand,
    ]

    public static let transportSpec = "scarecrow.pcm_pages.v1"
    public static let pcmSpec = "scarecrow.canonical_pcm.v1"
    public static let pcmFormat = "f32le_interleaved"
    public static let maxPageBytes = 65_536
    public static let maxFrameBytes = 262_144
    public static let allowedRates: Set<Int> = [16_000, 24_000, 44_100, 48_000]
    public static let maxSeconds = 30

    public static func openPayload(recordingID: String, entryID: String, expectedRevision: Int,
                                   expectedSourceSHA256: String, snapshotDigest: String) -> [String: Any] {
        ["recording_id": recordingID, "entry_id": entryID, "expected_revision": expectedRevision,
         "expected_source_sha256": expectedSourceSHA256, "snapshot_digest": snapshotDigest]
    }

    public static func pagePayload(clipRequestID: String, offset: Int, cursor: String) -> [String: Any] {
        ["clip_request_id": clipRequestID, "offset": offset, "cursor": cursor]
    }

    public static func cancelPayload(clipRequestID: String) -> [String: Any] {
        ["clip_request_id": clipRequestID]
    }

    static func isSHA256Hex(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { ($0 >= 48 && $0 <= 57) || ($0 >= 97 && $0 <= 102) }
    }
}

/// Mirrors `PCMMetadata`.
public struct ScarecrowVoicePCMMetadata: Codable, Equatable, Sendable {
    public let sourceStartFrame: Int
    public let frameCount: Int
    public let sampleRate: Int
    public let channels: Int
    public let totalBytes: Int
    public let sha256: String
    public let format: String
    public let spec: String

    enum CodingKeys: String, CodingKey {
        case sourceStartFrame = "source_start_frame", frameCount = "frame_count"
        case sampleRate = "sample_rate", channels
        case totalBytes = "total_bytes", sha256, format, spec
    }

    public var bytesPerFrame: Int { 4 * channels }
}

/// Mirrors `PageManifest` (`asdict`).
public struct ScarecrowVoicePageManifest: Codable, Equatable, Sendable {
    public let pcm: ScarecrowVoicePCMMetadata
    public let pageBytes: Int
    public let spec: String
    public let requestID: String
    public let sourceDigest: String
    public let snapshotDigest: String
    public let requestDigest: String

    enum CodingKeys: String, CodingKey {
        case pcm, spec
        case pageBytes = "page_bytes", requestID = "request_id"
        case sourceDigest = "source_digest", snapshotDigest = "snapshot_digest"
        case requestDigest = "request_digest"
    }
}

/// Response payload of `voice_clip_open`.
public struct ScarecrowVoiceOpenPayload: Codable, Equatable, Sendable {
    public let clipRequestID: String
    public let manifest: ScarecrowVoicePageManifest
    public let manifestID: String
    public let cursor: String
    public let offset: Int
    public let expiresInSeconds: Double

    enum CodingKeys: String, CodingKey {
        case clipRequestID = "clip_request_id", manifest
        case manifestID = "manifest_id", cursor, offset
        case expiresInSeconds = "expires_in_seconds"
    }
}

/// Response payload of `voice_clip_page`; `data` is base64 raw PCM.
public struct ScarecrowVoicePagePayload: Codable, Equatable, Sendable {
    public let clipRequestID: String
    public let manifestID: String
    public let index: Int
    public let offset: Int
    public let data: String
    public let sha256: String
    public let cursor: String
    public let nextCursor: String
    public let complete: Bool

    enum CodingKeys: String, CodingKey {
        case clipRequestID = "clip_request_id", manifestID = "manifest_id"
        case index, offset, data, sha256, cursor
        case nextCursor = "next_cursor", complete
    }
}

/// Response payload of `voice_clip_cancel`.
public struct ScarecrowVoiceCancelPayload: Codable, Equatable, Sendable {
    public let clipRequestID: String
    public let cancelled: Bool

    enum CodingKeys: String, CodingKey {
        case clipRequestID = "clip_request_id", cancelled
    }
}

public enum ScarecrowVoiceClipError: Error, Equatable, Sendable {
    case remote(String)
    /// Source artifact, worker or reference service is not available; never a success.
    case unavailable(String)
    case invalidManifest(String)
    case pageRejected(String)
    case digestMismatch(String)
    case timeout
    case cancelled
}

// MARK: - Voice inference jobs

/// Response of `voice_inference_submit`.
public struct ScarecrowVoiceSubmitPayload: Codable, Equatable, Sendable {
    public let jobID: String
    public let artifactSHA256: String

    enum CodingKeys: String, CodingKey { case jobID = "job_id", artifactSHA256 = "artifact_sha256" }
}

/// One job in `voice_inference_status`.
public struct ScarecrowVoiceJobStatus: Codable, Equatable, Sendable {
    public let state: String
    public let progress: Double
    public let attempts: Int
    public let error: String?

    public var isTerminal: Bool { ["done", "failed", "cancelled"].contains(state) }
}

/// Response of `voice_inference_status`; read-only, never waits on inference.
public struct ScarecrowVoiceInferenceStatus: Codable, Equatable, Sendable {
    public let started: Bool
    public let stopped: Bool
    public let jobs: [String: ScarecrowVoiceJobStatus]
}

/// Response of `voice_inference_cancel`.
public struct ScarecrowVoiceInferenceCancelPayload: Codable, Equatable, Sendable {
    public let jobID: String
    public let cancelled: Bool

    enum CodingKeys: String, CodingKey { case jobID = "job_id", cancelled }
}

/// Response of `voice_inference_stop`.
public struct ScarecrowVoiceInferenceStopPayload: Codable, Equatable, Sendable {
    public let stopped: Bool
}

// MARK: - Pending references

/// Subset of the frozen compatibility record that the UI may show; unknown keys are ignored.
public struct ScarecrowVoiceReferenceProvenance: Codable, Equatable, Sendable {
    public let modelID: String?
    public let extractionKind: String?
    public let calibrationReceipt: String?

    enum CodingKeys: String, CodingKey {
        case modelID = "model_id", extractionKind = "extraction_kind", calibrationReceipt = "calibration_receipt"
    }
}

/// One stored reference without its vector.
public struct ScarecrowVoiceReference: Codable, Equatable, Sendable {
    public let name: String
    public let state: String
    public let provenance: ScarecrowVoiceReferenceProvenance?

    /// Only `active` (exact calibration receipt) may ever match; everything else is not used.
    public var isUsedForMatching: Bool { state == "active" }
    public var isPending: Bool { state == "pending" }
}

/// Response of `recording_voice_reference` with `action: read`.
public struct ScarecrowVoiceReferenceSnapshot: Codable, Equatable, Sendable {
    public let schema: String
    public let names: [String: String]
    public let references: [String: ScarecrowVoiceReference]
}

/// Response of `recording_voice_reference` with `action: confirm`.
public struct ScarecrowVoiceConfirmPayload: Codable, Equatable, Sendable {
    public let schema: String
    public let label: String
    public let status: String
    public let reason: String
    public let namePersisted: Bool
    public let referenceCreated: Bool

    enum CodingKeys: String, CodingKey {
        case schema, label, status, reason
        case namePersisted = "name_persisted", referenceCreated = "reference_created"
    }
}

/// Outcome of a confirm call. Only `.pending` means a reference exists; the name persists in all cases.
public enum ScarecrowVoiceAdmission: Equatable, Sendable {
    case pending(alreadyPending: Bool)
    case namesOnly
    case unavailable(String)
    case rejected(String)

    public static func from(_ payload: ScarecrowVoiceConfirmPayload) -> ScarecrowVoiceAdmission {
        switch payload.status {
        case "pending": return .pending(alreadyPending: !payload.referenceCreated)
        case "names_only": return .namesOnly
        case "unavailable": return .unavailable(payload.reason)
        default: return .rejected(payload.reason)
        }
    }
}

public extension ScarecrowVoiceWire {
    static func submitPayload(recordingID: String, entryID: String, expectedRevision: Int,
                              expectedSourceSHA256: String, snapshotDigest: String) -> [String: Any] {
        openPayload(recordingID: recordingID, entryID: entryID, expectedRevision: expectedRevision,
                    expectedSourceSHA256: expectedSourceSHA256, snapshotDigest: snapshotDigest)
    }

    static func inferenceCancelPayload(jobID: String) -> [String: Any] { ["job_id": jobID] }

    static func referenceReadPayload() -> [String: Any] { ["action": "read"] }

    static func referenceConfirmPayload(label: String, name: String, rememberOn: Bool, confirmed: Bool,
                                        jobID: String?) -> [String: Any] {
        var payload: [String: Any] = ["action": "confirm", "label": label, "name": name,
                                      "remember_on": rememberOn, "confirmed": confirmed]
        if let jobID { payload["job_id"] = jobID }
        return payload
    }
}
