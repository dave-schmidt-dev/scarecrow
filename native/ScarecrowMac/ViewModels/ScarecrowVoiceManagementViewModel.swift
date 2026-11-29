import Foundation
import ScarecrowShared

public enum ScarecrowVoiceManagementID {
    public static func personDetail(_ id: String) -> String { "scarecrow.voicemanagement.\(id).detail" }
    public static func referenceRow(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id)" }
    public static func referenceDetails(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id).details" }
    public static func playRefButton(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id).play" }
    public static func stopRefButton(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id).stop" }
    public static func removeRefButton(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id).remove" }
    public static let deletePersonButton = "scarecrow.voicemanagement.deletePerson"
    public static let undoButton = "scarecrow.voicemanagement.undo"
    public static let forgetButton = "scarecrow.voicemanagement.forget"
    public static func deletedPersonRow(_ id: String) -> String { "scarecrow.voicemanagement.deleted.\(id)" }
    public static func deletedUndoButton(_ id: String) -> String { "scarecrow.voicemanagement.deleted.\(id).undo" }
    public static func deletedForgetButton(_ id: String) -> String { "scarecrow.voicemanagement.deleted.\(id).forget" }
    public static func deletedForgetConfirm(_ id: String) -> String { "scarecrow.voicemanagement.deleted.\(id).forget.confirm" }
    public static let deletedForgetCancel = "scarecrow.voicemanagement.deleted.forget.cancel"
    public static func evidenceRolePicker(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).picker"
    }
    public static func evidenceRoleRow(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).row"
    }
    public static let evidenceRetry = "scarecrow.voicemanagement.enrollment.retry"
    public static let evidenceLoading = "scarecrow.voicemanagement.enrollment.loading"
    public static let evidenceError = "scarecrow.voicemanagement.enrollment.error"
    public static let evidenceEmpty = "scarecrow.voicemanagement.enrollment.empty"
    public static let evidenceMissing = "scarecrow.voicemanagement.enrollment.missing"
    public static let evidenceAdvanced = "scarecrow.voicemanagement.enrollment.advanced"
    public static func evidenceUnlinkedRow(_ id: String) -> String { "scarecrow.voicemanagement.enrollment.unlinked.\(id)" }
    public static func evidenceLinkButton(_ id: String) -> String { "scarecrow.voicemanagement.enrollment.unlinked.\(id).link" }
    public static let evidenceLinkPersonPicker = "scarecrow.voicemanagement.enrollment.unlinked.personPicker"
    public static let evidenceLinkReview = "scarecrow.voicemanagement.enrollment.unlinked.review"
    public static let evidenceLinkConfirmApply = "scarecrow.voicemanagement.enrollment.unlinked.confirm.apply"
    public static let evidenceLinkConfirmCancel = "scarecrow.voicemanagement.enrollment.unlinked.confirm.cancel"
    public static let evidenceUnusable = "scarecrow.voicemanagement.enrollment.unusable"
    public static let enrollmentPreviewButton = "scarecrow.voicemanagement.enrollment.preview"
    public static let enrollmentConfirmButton = "scarecrow.voicemanagement.enrollment.confirm"
    public static let confirmDialogApply = "scarecrow.voicemanagement.confirm.apply"
    public static let confirmDialogCancel = "scarecrow.voicemanagement.confirm.cancel"
}

/// A reviewed link of one corrected turn to a saved person.
public struct ScarecrowPassageLinkRequest: Identifiable, Equatable, Sendable {
    public let candidate: ScarecrowPersonEvidenceCandidate
    public let personID: String
    public let personName: String

    public var id: String { "\(candidate.id):\(personID):\(candidate.revision)" }

    public var confirmationMessage: String {
        "This assigns the full turn in \(candidate.recordingLabel) at \(candidate.timestampLabel) to \(personName). "
            + "Scarecrow will use it as a voice sample to check speaker matches. "
            + "You cannot undo this link here."
    }
}

@MainActor
public final class ScarecrowVoiceManagementViewModel: ObservableObject {
    @Published public private(set) var selectedPersonID: String?
    @Published public private(set) var references: [ScarecrowManagedReferenceRow] = []
    @Published public private(set) var exactSeconds: Double = 0.0
    @Published public private(set) var legacyCount: Int = 0
    @Published public private(set) var undoAvailable: Bool = false
    @Published public private(set) var deletedPeople: [ScarecrowDeletedPerson] = []
    @Published public private(set) var deletedForgetPreview: ScarecrowReferenceChangePreviewResponse?
    @Published public private(set) var deletedForgetTargetPersonID: String?
    @Published public private(set) var isBusy: Bool = false
    @Published public internal(set) var notice: String?
    @Published public internal(set) var lastAppliedNotice: String?

    // Change preview and confirmation state (fenced by target person ID)
    @Published public private(set) var pendingPreview: ScarecrowReferenceChangePreviewResponse?
    @Published public private(set) var pendingTargetPersonID: String?
    @Published public private(set) var pendingTargetReferenceID: String?

    // Audio playback state
    @Published public private(set) var playingReferenceID: String?
    @Published public private(set) var playerReason: String?
    @Published public private(set) var isLoadingReference: Bool = false
    @Published public private(set) var loadingReferenceID: String?

    // Person-first evidence state
    @Published public internal(set) var evidence: ScarecrowPersonEvidenceResponse?
    @Published public internal(set) var isLoadingEvidence = false
    @Published public internal(set) var evidenceError: String?
    @Published public internal(set) var evidenceSelections: [ScarecrowEnrollmentEvidenceRole: ScarecrowEnrollmentEvidenceSelection] = [:]
    /// Roles whose current turn was filled automatically and can be changed freely.
    @Published public internal(set) var suggestedRoles: Set<ScarecrowEnrollmentEvidenceRole> = []
    @Published public internal(set) var availablePeople: [ScarecrowPerson] = []
    @Published public internal(set) var isLoadingPeople = false
    @Published public internal(set) var peopleError: String?

    // Explicit linking of an unlinked corrected turn (advanced flow)
    @Published public internal(set) var linkCandidate: ScarecrowPersonEvidenceCandidate?
    @Published public internal(set) var linkTargetPersonID: String?
    @Published public internal(set) var pendingPassageLink: ScarecrowPassageLinkRequest?
    @Published public internal(set) var isLinking = false

    // Enrollment preview and progress
    @Published public internal(set) var enrollmentPreview: ScarecrowManagedEnrollmentPreviewResponse?
    @Published public internal(set) var enrollmentTargetPersonID: String?
    @Published public internal(set) var isEnrolling: Bool = false
    @Published public internal(set) var enrollmentProgress: String?

    let client: ScarecrowVoiceClient
    private let player: ScarecrowVoicePlayer
    private var playbackGeneration = 0
    private var playbackEndTask: Task<Void, Never>?
    var referenceGeneration = 0
    var evidenceGeneration = 0
    var peopleGeneration = 0
    var enrollmentSelectionGeneration = 0
    var enrollmentPreviewSnapshot: EnrollmentPreviewSnapshot?

    struct EnrollmentPreviewSnapshot: Equatable {
        let generation: Int
        let personID: String
        let enrollment: ScarecrowEnrollmentItem
        let holdouts: [ScarecrowEnrollmentItem]
    }

    public init(client: ScarecrowVoiceClient, realWireReceipt: String? = nil) {
        self.client = client
        self.player = ScarecrowVoicePlayer(realWireReceipt: realWireReceipt)
    }

    // MARK: - Person Selection Safety

    public func selectPerson(personID: String?) async {
        // Selection changes clear every operation fenced by the previous person.
        cancelChangePreview()
        cancelEnrollmentPreview()
        cancelPassageLink()
        stopPlayback()
        selectedPersonID = personID
        referenceGeneration &+= 1
        evidenceGeneration &+= 1
        peopleGeneration &+= 1
        evidence = nil
        evidenceError = nil
        isLoadingEvidence = false
        evidenceSelections = [:]
        suggestedRoles = []
        linkCandidate = nil
        linkTargetPersonID = nil
        pendingPassageLink = nil
        availablePeople = []
        isLoadingPeople = false
        peopleError = nil
        references = []
        exactSeconds = 0
        legacyCount = 0
        undoAvailable = false
        notice = nil
        lastAppliedNotice = nil

        if let id = personID {
            await refreshReferences(for: id)
            guard selectedPersonID == id, !isProfileFull else { return }
            await loadSavedPeople()
            await loadPersonEvidence(personID: id)
        }
    }

    public func refreshReferences(for personID: String) async {
        referenceGeneration &+= 1
        let generation = referenceGeneration
        isBusy = true
        defer { isBusy = false }
        do {
            let res = try await client.managedReferences(personID: personID)
            guard selectedPersonID == personID, referenceGeneration == generation else { return }
            self.references = res.references
            self.exactSeconds = res.exactSeconds
            self.legacyCount = res.legacyCount
            self.undoAvailable = res.undoAvailable
        } catch {
            guard selectedPersonID == personID, referenceGeneration == generation else { return }
            self.notice = "Could not load voice references for this person."
        }
    }

    public func refreshDeletedPeople() async {
        do {
            let res = try await client.managedDeletedPeople()
            self.deletedPeople = res.deletedPeople
            if let target = deletedForgetTargetPersonID,
               !res.deletedPeople.contains(where: { $0.personID == target }) {
                cancelDeletedForgetPreview()
            }
        } catch {
            // Non-fatal if runtime does not support deleted people query yet
            self.deletedPeople = []
            cancelDeletedForgetPreview()
        }
    }

    // MARK: - Destructive Operation Previews and Application

    public func requestChangePreview(personID: String, operation: String, referenceID: String? = nil) async {
        guard !isBusy, !isEnrolling, !isLinking, selectedPersonID == personID else { return }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let prev = try await client.managedChangePreview(
                personID: personID,
                operation: operation,
                referenceID: referenceID
            )
            guard selectedPersonID == personID else { return }
            self.pendingPreview = prev
            self.pendingTargetPersonID = personID
            self.pendingTargetReferenceID = referenceID
        } catch {
            self.notice = "Could not prepare change preview."
            self.cancelChangePreview()
        }
    }

    public func cancelChangePreview() {
        pendingPreview = nil
        pendingTargetPersonID = nil
        pendingTargetReferenceID = nil
    }

    public func confirmChange(personID: String) async -> Bool {
        guard !isBusy, !isEnrolling, !isLinking,
              let prev = pendingPreview,
              pendingTargetPersonID == personID,
              selectedPersonID == personID else {
            cancelChangePreview()
            return false
        }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        if prev.operation != "undo" {
            stopPlayback()
        }
        do {
            let res = try await client.managedChangeApply(
                personID: personID,
                operation: prev.operation,
                previewDigest: prev.previewDigest,
                confirmed: true,
                referenceID: pendingTargetReferenceID
            )
            guard res.applied else {
                self.notice = "Operation was not applied."
                return false
            }
            let op = prev.operation
            cancelChangePreview()
            lastAppliedNotice = "Action completed successfully."
            if op == "delete_person" || op == "forget" {
                selectedPersonID = nil
                references = []
                exactSeconds = 0
                legacyCount = 0
                undoAvailable = false
                evidence = nil
                evidenceSelections = [:]
                suggestedRoles = []
            } else if selectedPersonID == personID {
                let wasFull = isProfileFull
                await refreshReferences(for: personID)
                if selectedPersonID == personID, wasFull, !isProfileFull {
                    await loadSavedPeople()
                    await loadPersonEvidence(personID: personID)
                }
            }
            await refreshDeletedPeople()
            return true
        } catch {
            cancelChangePreview()
            self.notice = "Change could not be confirmed."
            return false
        }
    }

    public func undo(for personID: String) async -> Bool {
        await requestChangePreview(personID: personID, operation: "undo")
        return await confirmChange(personID: personID)
    }

    public func forget(for personID: String) async -> Bool {
        await requestChangePreview(personID: personID, operation: "forget")
        return await confirmChange(personID: personID)
    }

    public func undoDeletedPerson(personID: String) async -> Bool {
        isBusy = true
        defer { isBusy = false }
        do {
            let prev = try await client.managedChangePreview(personID: personID, operation: "undo")
            let res = try await client.managedChangeApply(
                personID: personID,
                operation: "undo",
                previewDigest: prev.previewDigest,
                confirmed: true
            )
            if res.applied {
                await refreshDeletedPeople()
                return true
            }
            return false
        } catch {
            self.notice = "Could not recover deleted profile."
            return false
        }
    }

    public func requestDeletedForgetPreview(personID: String) async {
        guard !isBusy, deletedPeople.contains(where: { $0.personID == personID }) else { return }
        cancelDeletedForgetPreview()
        isBusy = true
        defer { isBusy = false }
        do {
            let prev = try await client.managedChangePreview(personID: personID, operation: "forget")
            guard prev.operation == "forget",
                  deletedPeople.contains(where: { $0.personID == personID }) else { return }
            deletedForgetPreview = prev
            deletedForgetTargetPersonID = personID
        } catch {
            self.notice = "Could not prepare permanent forget preview."
            cancelDeletedForgetPreview()
        }
    }

    public func cancelDeletedForgetPreview() {
        deletedForgetPreview = nil
        deletedForgetTargetPersonID = nil
    }

    public func confirmDeletedForget(personID: String) async -> Bool {
        guard !isBusy,
              deletedForgetTargetPersonID == personID,
              deletedPeople.contains(where: { $0.personID == personID }),
              let preview = deletedForgetPreview,
              preview.operation == "forget" else {
            cancelDeletedForgetPreview()
            return false
        }
        isBusy = true
        defer { isBusy = false }
        stopPlayback()
        do {
            let res = try await client.managedChangeApply(
                personID: personID,
                operation: "forget",
                previewDigest: preview.previewDigest,
                confirmed: true
            )
            if res.applied {
                cancelDeletedForgetPreview()
                await refreshDeletedPeople()
                return true
            }
            cancelDeletedForgetPreview()
            self.notice = "The preview changed. Review the deleted profile again."
            return false
        } catch {
            cancelDeletedForgetPreview()
            self.notice = "Could not purge deleted profile."
            return false
        }
    }

    // MARK: - Playback

    public func playReference(personID: String, referenceID: String) async {
        guard selectedPersonID == personID else { return }
        stopPlayback()
        let generation = playbackGeneration
        isLoadingReference = true
        loadingReferenceID = referenceID
        playerReason = nil
        do {
            let managedClip = try await client.loadManagedReferenceClip(
                personID: personID,
                referenceID: referenceID
            )
            guard playbackGeneration == generation, selectedPersonID == personID else { return }
            isLoadingReference = false
            loadingReferenceID = nil
            let result = player.playManaged(
                managedClip,
                personID: personID,
                referenceID: referenceID
            )
            switch result {
            case .started:
                playingReferenceID = referenceID
                playerReason = nil
                let duration = Double(managedClip.clip.frameCount) / Double(managedClip.clip.sampleRate)
                playbackEndTask = Task { [weak self] in
                    do {
                        try await Task.sleep(for: .seconds(duration))
                    } catch {
                        return
                    }
                    guard !Task.isCancelled else { return }
                    self?.finishPlayback(generation: generation)
                }
            case .unavailable(let reason):
                playerReason = reason
                playingReferenceID = nil
            }
        } catch {
            guard playbackGeneration == generation, selectedPersonID == personID else { return }
            isLoadingReference = false
            loadingReferenceID = nil
            playerReason = "This reference could not be verified or the source is unavailable."
            playingReferenceID = nil
        }
    }

    public func stopPlayback() {
        playbackGeneration &+= 1
        playbackEndTask?.cancel()
        playbackEndTask = nil
        isLoadingReference = false
        loadingReferenceID = nil
        _ = client.cancelActiveClip()
        player.stop()
        playingReferenceID = nil
        playerReason = nil
    }

    private func finishPlayback(generation: Int) {
        guard playbackGeneration == generation else { return }
        playbackEndTask = nil
        _ = client.cancelActiveClip()
        player.stop()
        playingReferenceID = nil
    }
}
