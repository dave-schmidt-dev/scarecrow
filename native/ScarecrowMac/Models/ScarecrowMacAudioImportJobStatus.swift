import Foundation

struct ScarecrowMacAudioImportJobStatus: Equatable, Sendable {
    let stageID: String
    let intentID: String
    let intentDigest: String
    let state: String
    let phase: String
    let processedFrames: Int
    let totalFrames: Int
    let stageClaimed: Bool
    let committed: Bool
    let recordingID: String?
    let error: String?

    static func decode(
        _ payload: [String: Any],
        expectedStageID: String?,
        expectedIntentID: String? = nil,
        expectedIntentDigest: String? = nil
    ) throws -> Self {
        guard recordingWireInteger(payload["schema_version"]) == 1,
              let stageID = payload["stage_id"] as? String,
              UUID(uuidString: stageID)?.uuidString.lowercased() == stageID,
              expectedStageID == nil || expectedStageID == stageID,
              let intentID = payload["intent_id"] as? String,
              UUID(uuidString: intentID)?.uuidString.lowercased() == intentID,
              expectedIntentID == nil || expectedIntentID == intentID,
              let intentDigest = payload["intent_digest"] as? String,
              intentDigest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil,
              expectedIntentDigest == nil || expectedIntentDigest == intentDigest,
              let state = payload["state"] as? String,
              ["admitted", "deferred", "running", "committed", "processing", "held", "completed", "cancelled", "failed"].contains(state),
              let phase = payload["phase"] as? String,
              ["claiming", "transcribing", "publishing", "postprocessing", "complete", "held", "cancelled", "failed"].contains(phase),
              let processedFrames = recordingWireInteger(payload["processed_frames"]), processedFrames >= 0,
              let totalFrames = recordingWireInteger(payload["total_frames"]), totalFrames >= processedFrames,
              let stageClaimed = recordingWireBoolean(payload["stage_claimed"]),
              let committed = recordingWireBoolean(payload["committed"]) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }

        let recordingID = try optionalString(payload["recording_id"])
        let error = try optionalString(payload["error"])
        guard (committed == (recordingID != nil)),
              !committed || stageClaimed,
              recordingID.map(isAudioImportAddress) ?? true,
              error.map({ $0.utf8.count <= 512 && $0.unicodeScalars.allSatisfy(\.isASCII) }) ?? true else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(
            stageID: stageID,
            intentID: intentID,
            intentDigest: intentDigest,
            state: state,
            phase: phase,
            processedFrames: processedFrames,
            totalFrames: totalFrames,
            stageClaimed: stageClaimed,
            committed: committed,
            recordingID: recordingID,
            error: error)
    }

    private static func optionalString(_ value: Any?) throws -> String? {
        guard let value, !(value is NSNull) else { return nil }
        guard let string = value as? String else { throw ScarecrowBridgeClientError.invalidFrame }
        return string
    }

    private static func isAudioImportAddress(_ value: String) -> Bool {
        value.range(
            of: #"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_audioimport_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"#,
            options: .regularExpression) != nil
    }
}
