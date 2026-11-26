import Foundation

extension ScarecrowMacRecordingCatalog {
    func phoneProcessingPresentation(
        directory: URL,
        sessionID: String,
        midMigration: Bool
    ) -> (
        state: ScarecrowMacRecordingRow.ProcessingState,
        phase: String?,
        disposition: ScarecrowMacRecordingRow.RecoveryDisposition,
        canTrashInterruptedImport: Bool
    ) {
        if midMigration {
            return (
                .interruptedRecordingManual,
                nil,
                .unavailable(reason: "This recording's state folder is being reorganized. Keep its files unchanged."),
                false
            )
        }
        let admission = ScarecrowPhoneProcessingAdmissionDocument.load(from: directory)
        let activeURL = directory.appendingPathComponent(".active")
        let active = pathExists(activeURL)
        let marker = active && isRegularFile(activeURL) ? activeMarker(at: activeURL) : nil
        let phase = marker?.fields["phase"] as? String
        let completion = directory.appendingPathComponent("phone_import_complete.json")
        if !active,
           isRegularFile(completion),
           let admission,
           admission.sessionID == sessionID,
           completionMatches(completion, admission: admission) {
            return (
                .complete,
                nil,
                .unavailable(reason: "Imported iPhone recordings cannot use Mac legacy recovery."),
                false
            )
        }
        if active {
            guard let marker,
                  marker.fields["owner"] as? String == "local-capture",
                  marker.fields["origin"] as? String == "phone-import",
                  let markerIntentID = marker.fields["intent_id"] as? String,
                  !markerIntentID.isEmpty,
                  let markerIntentDigest = marker.fields["intent_digest"] as? String,
                  ScarecrowRecordingExportSelection.hex(markerIntentDigest),
                  let pid = recordingWireInteger(marker.fields["pid"]), pid > 0,
                  let phase,
                  Self.allowedPhoneImportPhases.contains(phase) else {
                return (
                    .interruptedRecordingManual,
                    phase,
                    .unavailable(reason: "The iPhone processing marker is invalid. Keep this recording unchanged."),
                    false
                )
            }
            if let admission,
               (admission.sessionID != sessionID
                    || markerIntentID != admission.intentID
                    || markerIntentDigest != admission.intentDigest) {
                return (
                    .interruptedRecordingManual,
                    phase,
                    .unavailable(reason: "The iPhone processing marker does not match its import receipt."),
                    false
                )
            }
            if phase == "awaiting-decision" {
                return (
                    .awaitingDecision,
                    phase,
                    .unavailable(reason: "Confirm speakers on this Mac before processing continues."),
                    false
                )
            }
            let ownerIsLive = markerOwnerIsLive(marker.fields, markerURL: activeURL)
            let isHeld = recordingWireBoolean(marker.fields["import_held"]) == true
            if ownerIsLive && !isHeld {
                return (
                    .processing,
                    phase,
                    .unavailable(reason: "Imported iPhone audio is still processing."),
                    false
                )
            }
            if ownerIsLive && isHeld {
                let disposition: ScarecrowMacRecordingRow.RecoveryDisposition
                if let admission {
                    disposition = .phoneImportResume(
                        directory: directory.lastPathComponent,
                        pairID: admission.pairID,
                        intentID: admission.intentID,
                        intentDigest: admission.intentDigest)
                } else {
                    disposition = .phoneImportUnavailable(reason: "This iPhone import is held by a live process.")
                }
                return (.interrupted, phase, disposition, false)
            }
            let disposition: ScarecrowMacRecordingRow.RecoveryDisposition
            if let admission {
                disposition = .phoneImportResume(
                    directory: directory.lastPathComponent,
                    pairID: admission.pairID,
                    intentID: admission.intentID,
                    intentDigest: admission.intentDigest)
            } else {
                disposition = .phoneImportUnavailable(reason: "This iPhone import was interrupted before recovery could be saved.")
            }
            return (.interrupted, phase, disposition, true)
        }
        if let admission {
            if admission.deferReason == "model_unavailable" {
                return (
                    .interrupted,
                    nil,
                    .phoneImportResume(
                        directory: directory.lastPathComponent,
                        pairID: admission.pairID,
                        intentID: admission.intentID,
                        intentDigest: admission.intentDigest),
                    true
                )
            }
            return (
                .interrupted,
                nil,
                .phoneImportResume(
                    directory: directory.lastPathComponent,
                    pairID: admission.pairID,
                    intentID: admission.intentID,
                    intentDigest: admission.intentDigest),
                true
            )
        }
        // Legacy imports without pair evidence stay readable and never grant
        // result ownership or processing resume for the current pair.
        return (
            .complete,
            nil,
            .unavailable(reason: "Imported iPhone recordings cannot use Mac legacy recovery."),
            false
        )
    }

    private static let allowedPhoneImportPhases: Set<String> = [
        "compress", "diarize", "summarize", "review", "awaiting-decision"
    ]

    private func completionMatches(_ url: URL, admission: ScarecrowPhoneProcessingAdmissionDocument) -> Bool {
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              data.count <= 64 * 1_024,
              let fields = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
        return fields["version"] as? Int == 1
            && fields["pair_id"] as? String == admission.pairID
            && fields["session_id"] as? String == admission.sessionID
            && fields["recording_id"] as? String == admission.directory
            && fields["receipt_sha256"] as? String == admission.receiptSHA256
            && fields["intent_id"] as? String == admission.intentID
            && fields["intent_digest"] as? String == admission.intentDigest
    }
}
