import CryptoKit
import Foundation
import ScarecrowShared

struct ScarecrowSummaryRegenerationJobStatus: Equatable, Sendable {
    let intentID: String
    let intentDigest: String
    let kind: String
    let state: String
    let error: String?
}

public extension ScarecrowRecordingDocumentClient {
    /// Starts summary regeneration through the archive command and its shared owner slot.
    internal func regenerateSummary(
        sessionID: String,
        expectedRevision: Int,
        expectedInputDigest: String,
        intentID: String,
        trigger: String
    ) async throws -> ScarecrowSummaryRegenerationJobStatus {
        guard isSafeRecordingDocumentAddress(sessionID), expectedRevision >= 0,
              ScarecrowHex.isLowercaseSHA256(expectedInputDigest),
              isSafeSummaryVersionID(intentID),
              ["sealed_transcript", "explicit"].contains(trigger) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let response = try await sendSummaryCommand("recording_summary_regenerate", payload: [
            "recording_id": sessionID,
            "expected_revision": expectedRevision,
            "expected_input_digest": expectedInputDigest,
            "intent_id": intentID,
            "trigger": trigger,
        ])
        return try decodeSummaryRegenerationStatus(response.payloadDictionary)
    }

    /// Starts an admitted or deferred operation without creating a second job lifecycle.
    internal func startSummaryRegeneration(
        intentID: String,
        expectedIntentDigest: String
    ) async throws -> ScarecrowSummaryRegenerationJobStatus {
        try await summaryRegenerationJobCommand(
            "archive_job_start", intentID: intentID, expectedIntentDigest: expectedIntentDigest
        )
    }

    /// Reads the shared archive owner status for one stable regeneration intent.
    internal func summaryRegenerationStatus(
        intentID: String,
        expectedIntentDigest: String
    ) async throws -> ScarecrowSummaryRegenerationJobStatus {
        try await summaryRegenerationJobCommand(
            "archive_job_status", intentID: intentID, expectedIntentDigest: expectedIntentDigest
        )
    }

    /// Cancels through the archive owner so its model child is drained and reaped.
    internal func cancelSummaryRegeneration(
        intentID: String,
        expectedIntentDigest: String?
    ) async throws -> ScarecrowSummaryRegenerationJobStatus {
        guard isSafeSummaryVersionID(intentID) else { throw ScarecrowBridgeClientError.invalidFrame }
        let response = try await sendSummaryCommand("archive_job_cancel", payload: ["intent_id": intentID])
        let status = try decodeSummaryRegenerationStatus(response.payloadDictionary)
        guard status.intentID == intentID,
              expectedIntentDigest == nil || status.intentDigest == expectedIntentDigest else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return status
    }

    private func summaryRegenerationJobCommand(
        _ command: String,
        intentID: String,
        expectedIntentDigest: String
    ) async throws -> ScarecrowSummaryRegenerationJobStatus {
        guard isSafeSummaryVersionID(intentID), ScarecrowHex.isLowercaseSHA256(expectedIntentDigest) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let response = try await sendSummaryCommand(command, payload: [
            "intent_id": intentID,
        ])
        let status = try decodeSummaryRegenerationStatus(response.payloadDictionary)
        guard status.intentID == intentID, status.intentDigest == expectedIntentDigest else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return status
    }

    private func decodeSummaryRegenerationStatus(
        _ payload: [String: Any]
    ) throws -> ScarecrowSummaryRegenerationJobStatus {
        guard let intentID = payload["intent_id"] as? String,
              isSafeSummaryVersionID(intentID),
              let intentDigest = payload["intent_digest"] as? String,
              ScarecrowHex.isLowercaseSHA256(intentDigest),
              payload["kind"] as? String == "summary_regeneration",
              let state = payload["state"] as? String,
              ["admitted", "deferred", "running", "completed", "failed", "cancelled", "preserved"].contains(state) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let error = payload["error"] as? String
        guard error == nil || (error!.count <= 128 && error!.unicodeScalars.allSatisfy { $0.isASCII }) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(intentID: intentID, intentDigest: intentDigest, kind: "summary_regeneration",
                     state: state, error: error)
    }

    /// Loads the complete, revision-bound list before returning any rows.
    func listSummaryVersions(
        sessionID: String,
        expectedRevision: Int,
        expectedInputDigest: String,
        byteBudget: Int = 120_000
    ) async throws -> ScarecrowSummaryVersionList {
        guard isSafeRecordingDocumentAddress(sessionID), expectedRevision >= 0,
              ScarecrowHex.isLowercaseSHA256(expectedInputDigest), (256...256 * 1024).contains(byteBudget) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }

        var cursor = 0
        var pageCount = 0
        var listDigest: String?
        var selectedVersionID: String?
        var legacyProvenanceUnknown = false
        var versions: [ScarecrowSummaryVersion] = []
        var seenIDs = Set<String>()

        repeat {
            pageCount += 1
            guard pageCount <= 20 else { throw ScarecrowBridgeClientError.invalidFrame }
            var payload: [String: Any] = [
                "recording_id": sessionID,
                "expected_revision": expectedRevision,
                "expected_input_digest": expectedInputDigest,
                "cursor": cursor,
                "byte_budget": byteBudget,
            ]
            if cursor > 0, let listDigest { payload["list_digest"] = listDigest }
            let response = try await sendSummaryCommand("recording_summary_list", payload: payload)
            let page = response.payloadDictionary
            guard let recordingID = page["recording_id"] as? String,
                  recordingID == sessionID,
                  recordingWireInteger(page["revision"]) == expectedRevision,
                  let inputDigest = page["input_digest"] as? String,
                  inputDigest == expectedInputDigest,
                  let incomingListDigest = page["list_digest"] as? String,
                  ScarecrowHex.isLowercaseSHA256(incomingListDigest),
                  let selected = decodeSelectedVersionID(page["selected_version_id"]),
                  let rows = page["versions"] as? [[String: Any]], rows.count <= 5,
                  let hasMore = recordingWireBoolean(page["has_more"]),
                  let nextCursor = recordingWireInteger(page["next_cursor"]),
                  let legacy = decodeLegacyProvenance(page["legacy_provenance"]) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            if let listDigest {
                guard incomingListDigest == listDigest, selected == selectedVersionID,
                      legacy == legacyProvenanceUnknown else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
            } else {
                listDigest = incomingListDigest
                selectedVersionID = selected
                legacyProvenanceUnknown = legacy
            }

            guard nextCursor == cursor + rows.count,
                  nextCursor <= 100,
                  hasMore ? (!rows.isEmpty && nextCursor > cursor && nextCursor < 100)
                          : nextCursor >= cursor else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            for row in rows {
                guard let version = ScarecrowSummaryVersion.decode(row, currentInputDigest: expectedInputDigest),
                      version.selected == (version.versionID == selectedVersionID),
                      seenIDs.insert(version.versionID).inserted else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                versions.append(version)
            }
            cursor = nextCursor
            if !hasMore { break }
        } while cursor < 100

        guard let listDigest, selectedVersionID == nil || seenIDs.contains(selectedVersionID!) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return ScarecrowSummaryVersionList(
            recordingID: sessionID,
            revision: expectedRevision,
            inputDigest: expectedInputDigest,
            selectedVersionID: selectedVersionID,
            listDigest: listDigest,
            versions: versions,
            legacyProvenanceUnknown: legacyProvenanceUnknown
        )
    }

    /// Reads and hashes the complete text for one member of a verified listing.
    func readSummaryVersion(
        from list: ScarecrowSummaryVersionList,
        versionID: String,
        byteBudget: Int = 120_000
    ) async throws -> ScarecrowSummaryVersionPreview {
        guard let version = list.versions.first(where: { $0.versionID == versionID }),
              isSafeRecordingDocumentAddress(list.recordingID), list.revision >= 0,
              ScarecrowHex.isLowercaseSHA256(list.inputDigest), (256...256 * 1024).contains(byteBudget) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }

        var cursor = 0
        var pageCount = 0
        var totalBytes = 0
        var chunks: [String] = []
        repeat {
            pageCount += 1
            guard pageCount <= 1024 else { throw ScarecrowBridgeClientError.invalidFrame }
            let response = try await sendSummaryCommand("recording_summary_read", payload: [
                "recording_id": list.recordingID,
                "expected_revision": list.revision,
                "expected_input_digest": list.inputDigest,
                "version_id": version.versionID,
                "manifest_digest": version.manifestDigest,
                "summary_digest": version.summaryDigest,
                "cursor": cursor,
                "byte_budget": byteBudget,
            ])
            let page = response.payloadDictionary
            guard page["recording_id"] as? String == list.recordingID,
                  recordingWireInteger(page["revision"]) == list.revision,
                  page["input_digest"] as? String == list.inputDigest,
                  decodeSelectedVersionID(page["selected_version_id"]) == list.selectedVersionID,
                  page["version_id"] as? String == version.versionID,
                  page["manifest_digest"] as? String == version.manifestDigest,
                  page["summary_digest"] as? String == version.summaryDigest,
                  page["version_input_digest"] as? String == version.inputDigest,
                  let stale = recordingWireBoolean(page["stale"]), stale == version.stale,
                  let chunk = page["summary_chunk"] as? String,
                  let hasMore = recordingWireBoolean(page["has_more"]),
                  let nextCursor = recordingWireInteger(page["next_cursor"]) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let scalarCount = chunk.unicodeScalars.count
            guard scalarCount <= 8192,
                  nextCursor == cursor + scalarCount,
                  hasMore ? (scalarCount == 8192 && nextCursor > cursor)
                          : nextCursor >= cursor else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            totalBytes += chunk.utf8.count
            guard totalBytes <= 8 * 1024 * 1024 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            chunks.append(chunk)
            cursor = nextCursor
            if !hasMore { break }
        } while true

        let text = chunks.joined()
        guard Self.summarySHA256(Data(text.utf8)) == version.summaryDigest else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(recordingID: list.recordingID, revision: list.revision,
                     inputDigest: list.inputDigest, version: version, text: text)
    }

    /// Pages every stored request for a verified listing member. Each page is
    /// bound to the version, manifest and request digest; any identity drift,
    /// cursor discontinuity or oversize page fails the whole inspection.
    func inspectSummaryRequests(
        from list: ScarecrowSummaryVersionList,
        versionID: String,
        byteBudget: Int = 120_000
    ) async throws -> ScarecrowSummaryRequestInspection {
        guard let version = list.versions.first(where: { $0.versionID == versionID }),
              isSafeRecordingDocumentAddress(list.recordingID), list.revision >= 0,
              ScarecrowHex.isLowercaseSHA256(list.inputDigest), (256...256 * 1024).contains(byteBudget) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var entries: [ScarecrowSummaryRequestEntry] = []
        var requestCount = 1
        var index = 0
        var totalBytes = 0
        while index < requestCount {
            guard index < 256 else { throw ScarecrowBridgeClientError.invalidFrame }
            var cursor = 0
            var pageCount = 0
            var chunks: [String] = []
            var digest: String?
            var phase: String?
            repeat {
                pageCount += 1
                guard pageCount <= 4096 else { throw ScarecrowBridgeClientError.invalidFrame }
                var payload: [String: Any] = [
                    "recording_id": list.recordingID,
                    "expected_revision": list.revision,
                    "expected_input_digest": list.inputDigest,
                    "version_id": version.versionID,
                    "manifest_digest": version.manifestDigest,
                    "summary_digest": version.summaryDigest,
                    "view": "request",
                    "request_index": index,
                    "cursor": cursor,
                    "byte_budget": byteBudget,
                ]
                if let digest { payload["request_digest"] = digest }
                let response = try await sendSummaryCommand("recording_summary_read", payload: payload)
                let page = response.payloadDictionary
                guard page["recording_id"] as? String == list.recordingID,
                      recordingWireInteger(page["revision"]) == list.revision,
                      page["input_digest"] as? String == list.inputDigest,
                      page["version_id"] as? String == version.versionID,
                      page["manifest_digest"] as? String == version.manifestDigest,
                      page["summary_digest"] as? String == version.summaryDigest,
                      page["view"] as? String == "request",
                      let count = recordingWireInteger(page["request_count"]), (0...256).contains(count),
                      recordingWireInteger(page["request_index"]) == (count == 0 ? 0 : index),
                      let chunk = page["request_chunk"] as? String,
                      let hasMore = recordingWireBoolean(page["has_more"]),
                      let nextCursor = recordingWireInteger(page["next_cursor"]) else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                if pageCount == 1 { requestCount = count } else if count != requestCount {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                if count == 0 {
                    guard chunk.isEmpty, !hasMore, nextCursor == 0, page["request_digest"] is NSNull
                            || page["request_digest"] == nil else {
                        throw ScarecrowBridgeClientError.invalidFrame
                    }
                    return .init(recordingID: list.recordingID, versionID: version.versionID, entries: [])
                }
                guard let incomingDigest = page["request_digest"] as? String, ScarecrowHex.isLowercaseSHA256(incomingDigest),
                      digest == nil || digest == incomingDigest,
                      let incomingPhase = page["phase"] as? String, !incomingPhase.isEmpty,
                      incomingPhase.count <= 64, phase == nil || phase == incomingPhase else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                digest = incomingDigest
                phase = incomingPhase
                let scalarCount = chunk.unicodeScalars.count
                guard scalarCount <= 4096, nextCursor == cursor + scalarCount,
                      hasMore ? (scalarCount == 4096 && nextCursor > cursor) : true else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                totalBytes += chunk.utf8.count
                guard totalBytes <= 8 * 1024 * 1024 else { throw ScarecrowBridgeClientError.invalidFrame }
                chunks.append(chunk)
                cursor = nextCursor
                if !hasMore { break }
            } while true
            guard let digest, let phase else { throw ScarecrowBridgeClientError.invalidFrame }
            entries.append(.init(index: index, phase: phase, requestDigest: digest, text: chunks.joined()))
            index += 1
        }
        return .init(recordingID: list.recordingID, versionID: version.versionID, entries: entries)
    }

    private func sendSummaryCommand(
        _ name: String,
        payload: [String: Any]
    ) async throws -> ScarecrowRecordingDocumentResponse {
        let requestID = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: name, payload: payload, requestID: requestID)
        guard response.requestID == requestID, response.command == name,
              response.payloadData.count <= 256 * 1024 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "Summary versions could not be loaded.", code: response.errorCode)
        }
        return response
    }

    private static func summarySHA256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

private func decodeSelectedVersionID(_ value: Any?) -> String?? {
    guard let value else { return nil }
    if value is NSNull { return .some(nil) }
    guard let versionID = value as? String, isSafeSummaryVersionID(versionID) else { return nil }
    return .some(versionID)
}

private func decodeLegacyProvenance(_ value: Any?) -> Bool? {
    guard let value else { return nil }
    if value is NSNull { return false }
    guard let provenance = value as? String, provenance == "unknown" else { return nil }
    return true
}

private func isSafeRecordingDocumentAddress(_ value: String) -> Bool {
    !value.isEmpty && !value.contains("/") && !value.contains("\\") && !value.hasPrefix(".")
}
