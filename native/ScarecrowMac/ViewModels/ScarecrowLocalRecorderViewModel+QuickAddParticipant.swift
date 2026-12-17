import Foundation

/// A remembered organization for a person, as the runtime's `recall_organization` op reports it.
struct ScarecrowRecalledOrganization: Equatable, Sendable {
    let organization: String
    let role: ScarecrowOrganizationRole

    /// Reads a `live_speaker_op` `recall_organization` reply payload:
    /// `{"found": Bool, "organization": String, "organizationRole": "absent"|"internal"|"external",
    ///   "recording_key": String, "complete": Bool}`.
    ///
    /// Tolerant by design: an older runtime, a miss, a malformed field or an unknown role all
    /// mean "nothing to apply", never an error. `organization_role` is accepted as an alias;
    /// `recording_key` and `complete` are informational and ignored.
    static func decode(_ payload: [String: Any]) -> ScarecrowRecalledOrganization? {
        guard payload["found"] as? Bool == true,
              let raw = payload["organization"] as? String else { return nil }
        let organization = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let roleName = (payload["organizationRole"] as? String) ?? (payload["organization_role"] as? String) ?? ""
        let role = ScarecrowOrganizationRole(rawValue: roleName) ?? .absent
        // The runtime also reports a person remembered only as Internal or External.
        guard !organization.isEmpty || role != .absent else { return nil }
        return .init(organization: organization, role: role)
    }
}

/// Resumes a continuation exactly once, whichever of a reply or a timer arrives first.
@MainActor
private final class OnceResume<Value: Sendable> {
    private var continuation: CheckedContinuation<Value, Never>?
    init(_ continuation: CheckedContinuation<Value, Never>) { self.continuation = continuation }
    func finish(_ value: Value) {
        continuation?.resume(returning: value)
        continuation = nil
    }
}

extension ScarecrowLocalRecorderViewModel {
    /// Whether a click on `turn`'s chip should add the speaker instead of opening the editor.
    func isQuickAddEligible(_ turn: ScarecrowSpeakerTurn) -> Bool {
        ScarecrowQuickAddParticipant.isEligible(turn: turn, snapshot: liveSpeakers, canAnnotate: canAnnotate)
    }

    /// Adds the recognized speaker of `turn` to Participants, then applies the organization the
    /// app remembers for that name. Reports through a toast; never throws. A missing, failed or
    /// slow recall adds the person without an organization.
    func quickAddParticipant(from turn: ScarecrowSpeakerTurn, recallTimeout: Duration = .seconds(3)) async {
        let name = ScarecrowParticipantRows.canonicalName(turn.speakerName)
        let key = ScarecrowParticipantRows.identity(name)
        // A second click while the first add runs is swallowed, never routed to the editor.
        guard !quickAddInFlight.contains(key), isQuickAddEligible(turn),
              let session = annotationSessionID else { return }
        let epoch = annotationEpoch
        let capture = captureEpoch
        quickAddInFlight.insert(key)
        defer { quickAddInFlight.remove(key) }
        func sameSession() -> Bool {
            epoch == annotationEpoch && capture == captureEpoch && annotationSessionID == session
        }

        // Adding a person changes the roster revision, which drops every saved organization
        // association; read them first so they can be written back with the new person's.
        let previous = await currentOrganizations()
        guard sameSession() else { return }
        do {
            _ = try await addParticipant(name: name, source: turn.source, allowEmptyRoster: true)
        } catch {
            guard sameSession() else { return }
            toasts.show(.init(error.localizedDescription, style: .error))
            return
        }
        guard sameSession() else { return }
        let recalled = await recallOrganization(for: name, timeout: recallTimeout)
        guard sameSession() else { return }
        var organizations = previous
        if let recalled { organizations[key] = recalled }
        guard !organizations.isEmpty else {
            toasts.show(.init(ScarecrowQuickAddParticipant.successToast))
            return
        }
        let saved = await saveOrganizations(organizations, epoch: epoch, capture: capture, session: session)
        guard sameSession() else { return }
        toasts.show(saved
            ? .init(ScarecrowQuickAddParticipant.successToast)
            : .init(ScarecrowQuickAddParticipant.organizationNotSavedToast, style: .warning))
    }

    /// Asks the runtime for the organization remembered for `name`; nil on any miss or failure.
    func recallOrganization(for name: String, timeout: Duration) async -> ScarecrowRecalledOrganization? {
        let bridge = self.bridge
        let response: ScarecrowRecordingDocumentResponse? = await withCheckedContinuation { continuation in
            let once = OnceResume<ScarecrowRecordingDocumentResponse?>(continuation)
            Task { @MainActor in
                let reply = try? await bridge.sendDocumentCommand(
                    name: "live_speaker_op", payload: ["op": "recall_organization", "name": name],
                    requestID: UUID().uuidString)
                once.finish(reply)
            }
            Task { @MainActor in
                try? await Task.sleep(for: timeout)
                once.finish(nil)
            }
        }
        guard let response, response.ok else { return nil }
        return ScarecrowRecalledOrganization.decode(response.payloadDictionary)
    }

    /// The organizations saved for the current Participants, keyed by name identity; empty when
    /// there are none or they cannot be read.
    private func currentOrganizations() async -> [String: ScarecrowRecalledOrganization] {
        guard let note = ScarecrowParticipantRows.latestSaved(in: savedAnnotations)?.text,
              let rows = try? await participantRowsWithMetadata(ScarecrowParticipantRows(note: note)) else { return [:] }
        var result: [String: ScarecrowRecalledOrganization] = [:]
        for row in rows.rows where !row.organization.isEmpty || row.organizationRole != .absent {
            result[ScarecrowParticipantRows.identity(ScarecrowParticipantRows.canonicalName(row.name))] =
                .init(organization: row.organization, role: row.organizationRole)
        }
        return result
    }

    /// Writes `organizations` (keyed by name identity) onto the new Participants rows and saves
    /// them, leaving the banner as it was: the toast reports a failure, and there is no draft to keep.
    private func saveOrganizations(
        _ organizations: [String: ScarecrowRecalledOrganization], epoch: Int, capture: Int, session: String
    ) async -> Bool {
        // The note save releases the mutation slot on the next actor turn.
        for _ in 0..<100 where isAnnotationMutationInFlight {
            try? await Task.sleep(for: .milliseconds(20))
        }
        guard epoch == annotationEpoch, capture == captureEpoch, annotationSessionID == session,
              !isAnnotationMutationInFlight,
              let note = ScarecrowParticipantRows.latestSaved(in: savedAnnotations)?.text else { return false }
        var rows = ScarecrowParticipantRows(note: note)
        for row in rows.rows {
            let identity = ScarecrowParticipantRows.identity(ScarecrowParticipantRows.canonicalName(row.name))
            guard let value = organizations[identity] else { continue }
            rows.setOrganization(value.organization, for: row.id)
            rows.setOrganizationRole(value.role, for: row.id)
        }
        let previousMessage = errorMessage
        let previousIsError = annotationNoticeIsError
        let saved = await saveParticipantMetadata(rows)
        if !saved {
            errorMessage = previousMessage
            annotationNoticeIsError = previousIsError
        }
        return saved
    }
}
