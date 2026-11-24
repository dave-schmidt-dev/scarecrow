import Foundation

extension ScarecrowMacRecordingCatalog {
    func phoneProcessingPresentation(
        directory: URL,
        sessionID: String,
        midMigration: Bool
    ) -> (
        state: ScarecrowMacRecordingRow.ProcessingState,
        phase: String?,
        disposition: ScarecrowMacRecordingRow.RecoveryDisposition
    ) {
        if midMigration {
            return (
                .interruptedRecordingManual,
                nil,
                .unavailable(reason: "This recording's state folder is being reorganized. Keep its files unchanged.")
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
                .unavailable(reason: "Imported iPhone recordings cannot use Mac legacy recovery.")
            )
        }
        if let marker,
           marker.fields["owner"] as? String == "local-capture",
           marker.fields["origin"] as? String == "phone-import" {
            if recordingWireBoolean(marker.fields["import_held"]) == true {
                if let admission {
                    return (
                        .interrupted,
                        phase,
                        .phoneImportResume(
                            directory: directory.lastPathComponent,
                            pairID: admission.pairID,
                            intentID: admission.intentID,
                            intentDigest: admission.intentDigest)
                    )
                }
                return (.interrupted, phase, .phoneImportUnavailable(reason: "Phone import processing is held."))
            }
            if phase == "awaiting-decision" {
                return (
                    .awaitingDecision,
                    phase,
                    .unavailable(reason: "Confirm speakers on this Mac before processing continues.")
                )
            }
            if markerOwnerIsLive(marker.fields, markerURL: activeURL) {
                return (
                    .processing,
                    phase,
                    .unavailable(reason: "Imported iPhone audio is still processing.")
                )
            }
            if let admission {
                return (
                    .interrupted,
                    phase,
                    .phoneImportResume(
                        directory: directory.lastPathComponent,
                        pairID: admission.pairID,
                        intentID: admission.intentID,
                        intentDigest: admission.intentDigest)
                )
            }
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
                        intentDigest: admission.intentDigest)
                )
            }
            return (
                .interrupted,
                nil,
                .phoneImportResume(
                    directory: directory.lastPathComponent,
                    pairID: admission.pairID,
                    intentID: admission.intentID,
                    intentDigest: admission.intentDigest)
            )
        }
        // Legacy imports without pair evidence stay readable and never grant
        // result ownership or processing resume for the current pair.
        return (
            .complete,
            nil,
            .unavailable(reason: "Imported iPhone recordings cannot use Mac legacy recovery.")
        )
    }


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
