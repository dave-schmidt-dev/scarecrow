import Foundation
import ScarecrowShared

// MARK: - Person-first evidence loading and selection

public extension ScarecrowVoiceManagementViewModel {
    /// Saved clips shown in the profile's single list, older entries included.
    var savedClipCount: Int { references.count }

    /// The profile cannot accept another saved clip at this ceiling.
    var isProfileFull: Bool {
        savedClipCount >= ScarecrowPersonEvidenceLimits.maximumSavedClips
    }

    /// Load the saved people used by the explicit linking picker.
    func loadSavedPeople() async {
        guard selectedPersonID != nil else { return }
        peopleGeneration &+= 1
        let generation = peopleGeneration
        isLoadingPeople = true
        peopleError = nil
        defer {
            if peopleGeneration == generation { isLoadingPeople = false }
        }
        do {
            let response = try await client.listPeople()
            guard peopleGeneration == generation, selectedPersonID != nil else { return }
            availablePeople = response.people
        } catch {
            guard peopleGeneration == generation, selectedPersonID != nil else { return }
            availablePeople = []
            peopleError = "Could not load saved people for linking."
        }
    }

    /// Fetch one bounded person-first evidence snapshot and reconcile choices.
    func loadPersonEvidence(personID: String) async {
        guard selectedPersonID == personID else { return }
        evidenceGeneration &+= 1
        let generation = evidenceGeneration
        let hadPreview = enrollmentPreview != nil
        isLoadingEvidence = true
        evidenceError = nil
        cancelEnrollmentPreview()
        defer {
            if evidenceGeneration == generation { isLoadingEvidence = false }
        }
        do {
            let response = try await client.managedPersonEvidence(personID: personID)
            guard selectedPersonID == personID, evidenceGeneration == generation else { return }
            applyEvidence(response)
            if hadPreview {
                notice = "The linked evidence was refreshed. Review the turns and preview again."
            }
        } catch {
            guard selectedPersonID == personID, evidenceGeneration == generation else { return }
            evidence = nil
            evidenceSelections = [:]
            suggestedRoles = []
            evidenceError = "Could not load turns linked to this person."
        }
    }

    /// Reload evidence and saved people after an error or an explicit repair.
    func retryEvidence() async {
        guard let personID = selectedPersonID else { return }
        if peopleError != nil || availablePeople.isEmpty {
            await loadSavedPeople()
        }
        await loadPersonEvidence(personID: personID)
    }

    private func applyEvidence(_ response: ScarecrowPersonEvidenceResponse) {
        evidence = response
        reconcileLinkState(with: response)
        let same = Set(response.sameSpeaker.map(\.selection))
        let different = Set(response.differentSpeaker.map(\.selection))
        let longEnough = Set(
            response.sameSpeaker.filter(\.isEligibleForEnrollment).map(\.selection)
        )
        var changed = false
        for role in ScarecrowEnrollmentEvidenceRole.allCases {
            guard let selection = evidenceSelections[role] else { continue }
            let valid: Bool
            switch role {
            case .enrollment:
                valid = longEnough.contains(selection)
            case .positiveHoldout:
                valid = same.contains(selection)
            case .negativeHoldout:
                valid = different.contains(selection)
            }
            if !valid {
                evidenceSelections[role] = nil
                suggestedRoles.remove(role)
                changed = true
            }
        }
        if changed { enrollmentSelectionGeneration &+= 1 }
        applySuggestedSelections()
        if changed { clearEnrollmentPreview() }
    }

    /// Any link review tied to a changed or removed unlinked turn is discarded.
    private func reconcileLinkState(with response: ScarecrowPersonEvidenceResponse) {
        let unlinked = Dictionary(
            response.unlinked.map { ($0.id, $0) },
            uniquingKeysWith: { first, _ in first }
        )
        if let candidate = linkCandidate {
            if let current = unlinked[candidate.id] {
                if current.revision != candidate.revision {
                    linkCandidate = current
                    pendingPassageLink = nil
                }
            } else {
                linkCandidate = nil
                linkTargetPersonID = nil
                pendingPassageLink = nil
            }
        }
        if let pending = pendingPassageLink,
           unlinked[pending.candidate.id]?.revision != pending.candidate.revision {
            pendingPassageLink = nil
        }
    }

    /// Keep explicit picks and choose a valid complete triple for the remaining roles.
    private func applySuggestedSelections() {
        guard let evidence else { return }
        let roles = ScarecrowEnrollmentEvidenceRole.allCases
        let candidates: [ScarecrowEnrollmentEvidenceRole: [ScarecrowPersonEvidenceCandidate]] = [
            .enrollment: evidence.sameSpeaker.filter(\.isEligibleForEnrollment),
            .positiveHoldout: evidence.sameSpeaker,
            .negativeHoldout: evidence.differentSpeaker,
        ]
        var explicit: [ScarecrowEnrollmentEvidenceRole: ScarecrowEnrollmentEvidenceSelection] = [:]
        for role in roles where !suggestedRoles.contains(role) {
            if let selection = evidenceSelections[role] {
                explicit[role] = selection
            }
        }

        func orderedOptions(for role: ScarecrowEnrollmentEvidenceRole) -> [ScarecrowPersonEvidenceCandidate] {
            let available = candidates[role] ?? []
            if let fixed = explicit[role] {
                return available.filter { $0.selection == fixed }
            }
            guard let current = evidenceSelections[role], suggestedRoles.contains(role),
                  let index = available.firstIndex(where: { $0.selection == current }) else {
                return available
            }
            var ordered = available
            let preferred = ordered.remove(at: index)
            ordered.insert(preferred, at: 0)
            return ordered
        }

        let enrollmentOptions = orderedOptions(for: .enrollment)
        let positiveOptions = orderedOptions(for: .positiveHoldout)
        let negativeOptions = orderedOptions(for: .negativeHoldout)
        for enrollment in enrollmentOptions {
            for positive in positiveOptions where positive.recordingID != enrollment.recordingID {
                for negative in negativeOptions
                    where negative.recordingID != enrollment.recordingID
                        && negative.recordingID != positive.recordingID {
                    let selected: [ScarecrowEnrollmentEvidenceRole: ScarecrowPersonEvidenceCandidate] = [
                        .enrollment: enrollment,
                        .positiveHoldout: positive,
                        .negativeHoldout: negative,
                    ]
                    for role in roles where explicit[role] == nil {
                        if let candidate = selected[role] {
                            setSelection(candidate.selection, for: role, suggested: true)
                        }
                    }
                    return
                }
            }
        }

        // If no complete triple exists, keep explicit choices and offer the
        // best nonconflicting partial suggestions so the UI can explain what's missing.
        for role in roles where suggestedRoles.contains(role) {
            setSelection(nil, for: role)
        }
        if evidenceSelections[.enrollment] == nil,
           let first = candidates[.enrollment]?.first(where: {
               !isRecordingUsedElsewhere($0, for: .enrollment)
           }) {
            setSelection(first.selection, for: .enrollment, suggested: true)
        }
        // A comparison is only useful once a clip long enough to add is chosen.
        if evidenceSelections[.enrollment] != nil {
            if evidenceSelections[.positiveHoldout] == nil,
               let second = evidence.sameSpeaker.first(where: {
                   $0.recordingID != evidenceSelections[.enrollment]?.recordingID
                       && !isRecordingUsedElsewhere($0, for: .positiveHoldout)
               }) {
                setSelection(second.selection, for: .positiveHoldout, suggested: true)
            }
            if evidenceSelections[.negativeHoldout] == nil,
               let third = evidence.differentSpeaker.first(where: {
                   !isRecordingUsedElsewhere($0, for: .negativeHoldout)
               }) {
                setSelection(third.selection, for: .negativeHoldout, suggested: true)
            }
        }
    }

    // MARK: Discovered evidence

    func candidates(for role: ScarecrowEnrollmentEvidenceRole) -> [ScarecrowPersonEvidenceCandidate] {
        guard let evidence else { return [] }
        let available = role.usesSameSpeakerList
            ? evidence.sameSpeaker
            : evidence.differentSpeaker
        guard role == .enrollment else { return available }
        // Only the enrollment clip has a minimum length. Short same-person
        // turns remain selectable for the comparison roles.
        return available.filter(\.isEligibleForEnrollment)
    }

    func selection(for role: ScarecrowEnrollmentEvidenceRole) -> ScarecrowEnrollmentEvidenceSelection? {
        evidenceSelections[role]
    }

    func selectedCandidate(for role: ScarecrowEnrollmentEvidenceRole) -> ScarecrowPersonEvidenceCandidate? {
        guard let selection = evidenceSelections[role] else { return nil }
        return candidates(for: role).first(where: { $0.selection == selection })
    }

    /// True when another role already uses this turn; three distinct turns are required.
    func isSelectedElsewhere(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        guard role.usesSameSpeakerList else { return false }
        let siblings: [ScarecrowEnrollmentEvidenceRole] = role == .enrollment
            ? [.positiveHoldout]
            : [.enrollment]
        return siblings.contains { evidenceSelections[$0] == candidate.selection }
    }

    /// Three distinct recordings are required, so a recording already in use
    /// by another part is not offered again.
    func isRecordingUsedElsewhere(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        ScarecrowEnrollmentEvidenceRole.allCases.contains { other in
            other != role && evidenceSelections[other]?.recordingID == candidate.recordingID
        }
    }

    func isCandidateTaken(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        isSelectedElsewhere(candidate, for: role)
            || isRecordingUsedElsewhere(candidate, for: role)
    }

    func canSelect(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        guard !isEnrolling else { return false }
        return candidates(for: role).contains(where: { $0.id == candidate.id })
            && !isCandidateTaken(candidate, for: role)
    }

    @discardableResult
    func selectCandidate(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        guard canSelect(candidate, for: role) else { return false }
        setSelection(candidate.selection, for: role)
        return true
    }

    @discardableResult
    func selectEvidence(
        recordingID: String,
        entryID: String,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> Bool {
        guard let candidate = candidates(for: role).first(where: {
            $0.recordingID == recordingID && $0.entryID == entryID
        }) else { return false }
        return selectCandidate(candidate, for: role)
    }

    private func setSelection(
        _ selection: ScarecrowEnrollmentEvidenceSelection?,
        for role: ScarecrowEnrollmentEvidenceRole,
        suggested: Bool = false
    ) {
        guard evidenceSelections[role] != selection else {
            if !suggested { suggestedRoles.remove(role) }
            return
        }
        evidenceSelections[role] = selection
        if suggested {
            suggestedRoles.insert(role)
        } else {
            suggestedRoles.remove(role)
        }
        enrollmentSelectionGeneration &+= 1
        clearEnrollmentPreview()
    }

    // MARK: Understandable readiness

    /// Precise reasons the preview cannot run, or an empty list when it can.
    var evidenceGuidance: [String] {
        if let evidenceError { return [evidenceError] }
        guard let evidence else { return [] }
        var messages: [String] = []
        func append(_ message: String) {
            if !messages.contains(message) { messages.append(message) }
        }
        for code in evidence.missing {
            append(ScarecrowPersonEvidenceCopy.missing(code))
        }
        if isProfileFull {
            append(ScarecrowPersonEvidenceLimits.fullMessage(savedClipCount: references.count))
        }
        let hasEnrollmentCandidate = evidence.sameSpeaker.contains(where: \.isEligibleForEnrollment)
        if !evidence.sameSpeaker.isEmpty && !hasEnrollmentCandidate {
            append(ScarecrowPersonEvidenceLimits.enrollmentTooShortMessage)
        }
        if let enrollment = evidenceSelections[.enrollment],
           let positive = evidenceSelections[.positiveHoldout],
           let negative = evidenceSelections[.negativeHoldout] {
            let recordings = Set([
                enrollment.recordingID,
                positive.recordingID,
                negative.recordingID,
            ])
            if recordings.count < 3 {
                append("Choose enrollment, same-speaker and different-speaker turns from three different recordings.")
            }
        } else if hasEnrollmentCandidate {
            append("Choose a turn for every part of the comparison.")
        }
        if evidence.unreadableRecordings > 0 && !evidence.missing.contains("some_recordings_unreadable") {
            append(ScarecrowPersonEvidenceCopy.missing("some_recordings_unreadable"))
        }
        return messages
    }

    /// Nil means Preview is enabled; otherwise the visible reason it is disabled.
    var enrollmentBlockingReason: String? {
        if isLoadingEvidence { return "Finding turns linked to this person…" }
        if let evidenceError { return evidenceError }
        guard let evidence else { return "Finding turns linked to this person…" }
        if isProfileFull { return ScarecrowPersonEvidenceLimits.fullMessage(savedClipCount: references.count) }
        let hasEnrollmentCandidate = evidence.sameSpeaker.contains(where: \.isEligibleForEnrollment)
        if !hasEnrollmentCandidate {
            if evidenceSelections[.enrollment] == nil, !evidence.sameSpeaker.isEmpty {
                return ScarecrowPersonEvidenceLimits.enrollmentTooShortMessage
            }
            if evidenceSelections[.enrollment] == nil, !evidence.unlinked.isEmpty {
                return "Link a turn to this person before adding a clip."
            }
        }
        for role in ScarecrowEnrollmentEvidenceRole.allCases {
            guard evidenceSelections[role] != nil else {
                return evidenceGuidance.first ?? "Choose evidence for every part of the comparison."
            }
        }
        guard evidence.sameSpeaker.contains(where: {
                  evidenceSelections[.enrollment] == $0.selection && $0.isEligibleForEnrollment
              }),
              evidence.sameSpeaker.contains(where: { evidenceSelections[.positiveHoldout] == $0.selection }),
              evidence.differentSpeaker.contains(where: { evidenceSelections[.negativeHoldout] == $0.selection }) else {
            return "The selected turns are no longer available. Choose them again."
        }
        let recordings = Set(ScarecrowEnrollmentEvidenceRole.allCases.compactMap {
            evidenceSelections[$0]?.recordingID
        })
        if recordings.count < ScarecrowEnrollmentEvidenceRole.allCases.count {
            return "Choose turns from three different recordings."
        }
        if evidence.missing.contains("no_linked_turns")
            || evidence.missing.contains("no_usable_linked_turns")
            || evidence.missing.contains("no_different_speaker_turns") {
            return evidenceGuidance.first
        }
        return nil
    }
}
