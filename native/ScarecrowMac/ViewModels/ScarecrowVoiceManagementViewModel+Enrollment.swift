import Foundation
import ScarecrowShared

/// Reviews and applies a reference or an explicit speaker link.
public extension ScarecrowVoiceManagementViewModel {
    func cancelEnrollmentPreview() {
        enrollmentSelectionGeneration &+= 1
        clearEnrollmentPreview()
    }

    func clearEnrollmentPreview() {
        enrollmentPreview = nil
        enrollmentTargetPersonID = nil
        enrollmentPreviewSnapshot = nil
    }

    func requestEnrollmentPreview(personID: String) async {
        guard !isBusy, !isEnrolling, !isLinking, selectedPersonID == personID else { return }
        if let reason = enrollmentBlockingReason {
            notice = reason
            return
        }
        guard let enrollment = evidenceSelections[.enrollment]?.item,
              let positive = evidenceSelections[.positiveHoldout]?.item,
              let negative = evidenceSelections[.negativeHoldout]?.item else {
            return
        }
        let holdouts = [positive, negative]
        let snapshot = EnrollmentPreviewSnapshot(
            generation: enrollmentSelectionGeneration,
            personID: personID,
            enrollment: enrollment,
            holdouts: holdouts
        )
        clearEnrollmentPreview()
        isEnrolling = true
        enrollmentProgress = "Checking the selected audio and local voice model. This can take several minutes."
        notice = nil
        defer {
            isEnrolling = false
            enrollmentProgress = nil
        }
        do {
            let prev = try await client.managedEnrollmentPreview(
                personID: personID,
                enrollment: enrollment,
                holdouts: holdouts
            )
            guard isCurrent(snapshot) else {
                if selectedPersonID == personID {
                    notice = "The selected turns changed during preview. Review them and preview again."
                }
                return
            }
            self.enrollmentPreview = prev
            self.enrollmentTargetPersonID = personID
            enrollmentPreviewSnapshot = snapshot
        } catch {
            guard isCurrent(snapshot) else { return }
            notice = "Could not preview enrollment. Review the selected turns and try again."
            clearEnrollmentPreview()
        }
    }

    func confirmEnrollment(personID: String) async -> Bool {
        guard !isBusy, !isEnrolling, !isLinking,
              let prev = enrollmentPreview,
              let digest = prev.previewDigest,
              ScarecrowHex.isLowercaseSHA256(digest),
              prev.canApply,
              let snapshot = enrollmentPreviewSnapshot,
              snapshot.personID == personID,
              enrollmentTargetPersonID == personID,
              isCurrent(snapshot) else {
            if enrollmentPreview != nil {
                cancelEnrollmentPreview()
                notice = "This preview is no longer current. Review the turns and preview again."
            }
            return false
        }
        isEnrolling = true
        enrollmentProgress = "Saving the validated voice reference…"
        notice = nil
        defer {
            isEnrolling = false
            enrollmentProgress = nil
        }
        do {
            let res = try await client.managedEnrollmentApply(
                personID: snapshot.personID,
                enrollment: snapshot.enrollment,
                holdouts: snapshot.holdouts,
                previewDigest: digest,
                confirmed: true
            )
            if res.applied {
                lastAppliedNotice = "Voice clip saved."
                clearEnrollmentPreview()
                if selectedPersonID == snapshot.personID {
                    await refreshReferences(for: snapshot.personID)
                    if !isProfileFull { await loadPersonEvidence(personID: snapshot.personID) }
                }
                return true
            }
            cancelEnrollmentPreview()
            if selectedPersonID == snapshot.personID {
                notice = "The preview changed before it could be saved. Reload the turns and preview again."
            }
            return false
        } catch {
            cancelEnrollmentPreview()
            if selectedPersonID == snapshot.personID {
                notice = "Enrollment could not be saved. Review the turns and preview again."
            }
            return false
        }
    }

    internal func isCurrent(_ snapshot: EnrollmentPreviewSnapshot) -> Bool {
        selectedPersonID == snapshot.personID
            && enrollmentSelectionGeneration == snapshot.generation
            && evidenceSelections[.enrollment]?.item == snapshot.enrollment
            && evidenceSelections[.positiveHoldout]?.item == snapshot.holdouts.first
            && evidenceSelections[.negativeHoldout]?.item == snapshot.holdouts.last
    }

    // MARK: Explicit linking (advanced)

    func beginLink(_ candidate: ScarecrowPersonEvidenceCandidate) {
        guard !isEnrolling, !isLinking,
              evidence?.unlinked.contains(where: { $0.id == candidate.id }) == true else { return }
        linkCandidate = candidate
        linkTargetPersonID = nil
        pendingPassageLink = nil
    }

    /// Duplicate preferred names stay distinguishable without transcript text.
    func personLabel(_ person: ScarecrowPerson) -> String {
        person.selectionLabel(in: availablePeople)
    }

    func setLinkTargetPersonID(_ personID: String?) {
        guard let personID else {
            linkTargetPersonID = nil
            pendingPassageLink = nil
            return
        }
        guard availablePeople.contains(where: { $0.personID == personID }) else { return }
        linkTargetPersonID = personID
        pendingPassageLink = nil
    }

    /// Review the explicit link before any mutation is sent.
    @discardableResult
    func reviewPassageLink() -> Bool {
        guard !isLinking,
              let candidate = linkCandidate,
              let personID = linkTargetPersonID,
              let person = availablePeople.first(where: { $0.personID == personID }),
              evidence?.unlinked.contains(where: { $0.id == candidate.id }) == true else {
            return false
        }
        pendingPassageLink = ScarecrowPassageLinkRequest(
            candidate: candidate,
            personID: personID,
            personName: personLabel(person)
        )
        return true
    }

    func cancelPassageLink() {
        linkCandidate = nil
        linkTargetPersonID = nil
        pendingPassageLink = nil
    }

    func cancelLinkReview() {
        pendingPassageLink = nil
    }

    func confirmPassageLink() async -> Bool {
        guard !isLinking, !isEnrolling,
              let request = pendingPassageLink,
              let ownerPersonID = selectedPersonID,
              availablePeople.contains(where: { $0.personID == request.personID }),
              evidence?.unlinked.contains(where: { $0.id == request.candidate.id }) == true else {
            pendingPassageLink = nil
            return false
        }
        isLinking = true
        notice = nil
        defer { isLinking = false }
        do {
            let result = try await client.managedBindPassage(
                recordingID: request.candidate.recordingID,
                entryID: request.candidate.entryID,
                personID: request.personID,
                expectedRevision: request.candidate.revision,
                confirmed: true
            )
            guard result.bound else {
                pendingPassageLink = nil
                if selectedPersonID == ownerPersonID {
                    notice = "That turn changed before it could be linked. Reload it and try again."
                    await loadPersonEvidence(personID: ownerPersonID)
                }
                return false
            }
            pendingPassageLink = nil
            linkCandidate = nil
            linkTargetPersonID = nil
            if selectedPersonID == ownerPersonID {
                lastAppliedNotice = "Linked the corrected turn to \(request.personName)."
                await loadPersonEvidence(personID: ownerPersonID)
            }
            return true
        } catch {
            pendingPassageLink = nil
            if selectedPersonID == ownerPersonID {
                notice = "That turn changed before it could be linked. Reload it and try again."
                await loadPersonEvidence(personID: ownerPersonID)
            }
            return false
        }
    }
}
