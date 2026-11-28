import Foundation
import ScarecrowShared

public enum ScarecrowVoiceManagementID {
    public static func personDetail(_ id: String) -> String { "scarecrow.voicemanagement.\(id).detail" }
    public static func referenceRow(_ id: String) -> String { "scarecrow.voicemanagement.ref.\(id)" }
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
    public static let recordingPicker = "scarecrow.voicemanagement.enrollment.recordingPicker"
    public static let passagePicker = "scarecrow.voicemanagement.enrollment.passagePicker"
    public static let bindPassageButton = "scarecrow.voicemanagement.enrollment.bindPassage"
    public static func holdoutToggle(_ id: String) -> String { "scarecrow.voicemanagement.enrollment.holdout.\(id)" }
    public static let enrollmentPreviewButton = "scarecrow.voicemanagement.enrollment.preview"
    public static let enrollmentConfirmButton = "scarecrow.voicemanagement.enrollment.confirm"
    public static func enrollmentRecordingPicker(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).recordingPicker"
    }
    public static func enrollmentPassagePicker(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).passagePicker"
    }
    public static func enrollmentLinkPersonPicker(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).personPicker"
    }
    public static func enrollmentBindButton(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        "scarecrow.voicemanagement.enrollment.\(role.rawValue).bind"
    }
    public static let confirmDialogApply = "scarecrow.voicemanagement.confirm.apply"
    public static let confirmDialogCancel = "scarecrow.voicemanagement.confirm.cancel"
}

public enum ScarecrowEnrollmentEvidenceRole: String, CaseIterable, Identifiable, Hashable, Sendable {
    case enrollment
    case positiveHoldout = "positive_holdout"
    case negativeHoldout = "negative_holdout"

    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .enrollment: "Enrollment source (A)"
        case .positiveHoldout: "Same-speaker holdout (B)"
        case .negativeHoldout: "Different-speaker holdout (C)"
        }
    }
}

public struct ScarecrowEnrollmentEvidenceSelection: Equatable, Hashable, Sendable {
    public let recordingID: String
    public let entryID: String

    public init(recordingID: String, entryID: String) {
        self.recordingID = recordingID
        self.entryID = entryID
    }

    public var item: ScarecrowEnrollmentItem {
        ScarecrowEnrollmentItem(recordingID: recordingID, entryID: entryID)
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
    @Published public private(set) var notice: String?
    @Published public private(set) var lastAppliedNotice: String?

    // Change preview and confirmation state (fenced by target person ID)
    @Published public private(set) var pendingPreview: ScarecrowReferenceChangePreviewResponse?
    @Published public private(set) var pendingTargetPersonID: String?
    @Published public private(set) var pendingTargetReferenceID: String?

    // Audio playback state
    @Published public private(set) var playingReferenceID: String?
    @Published public private(set) var playerReason: String?
    @Published public private(set) var isLoadingReference: Bool = false
    @Published public private(set) var loadingReferenceID: String?

    // Enrollment workflow state
    @Published public private(set) var recordings: [ScarecrowManagedRecording] = []
    @Published public private(set) var availablePeople: [ScarecrowPerson] = []
    @Published public private(set) var passagesByRecording: [String: [ScarecrowManagedPassage]] = [:]
    @Published public private(set) var loadingPassageRecordings: Set<String> = []
    @Published public private(set) var selectedRecordingIDs: [ScarecrowEnrollmentEvidenceRole: String] = [:]
    @Published public private(set) var evidenceSelections: [ScarecrowEnrollmentEvidenceRole: ScarecrowEnrollmentEvidenceSelection] = [:]
    @Published public private(set) var bindingPersonIDs: [ScarecrowEnrollmentEvidenceRole: String] = [:]
    @Published public private(set) var enrollmentPreview: ScarecrowManagedEnrollmentPreviewResponse?
    @Published public private(set) var enrollmentTargetPersonID: String?
    @Published public private(set) var isEnrolling: Bool = false
    @Published public private(set) var enrollmentProgress: String?

    private let client: ScarecrowVoiceClient
    private let player: ScarecrowVoicePlayer
    private var playbackGeneration = 0
    private var playbackEndTask: Task<Void, Never>?
    private var enrollmentSelectionGeneration = 0
    private var enrollmentSelectionRequests: [ScarecrowEnrollmentEvidenceRole: Int] = [:]
    private var passageLoadTokens: [String: Int] = [:]
    private var enrollmentPreviewSnapshot: EnrollmentPreviewSnapshot?

    private struct EnrollmentPreviewSnapshot: Equatable {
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
        // Prevent performing action for wrong person during selection changes
        cancelChangePreview()
        cancelEnrollmentPreview()
        stopPlayback()
        selectedPersonID = personID
        recordings = []
        availablePeople = []
        passagesByRecording = [:]
        loadingPassageRecordings = []
        selectedRecordingIDs = [:]
        evidenceSelections = [:]
        bindingPersonIDs = [:]
        for role in ScarecrowEnrollmentEvidenceRole.allCases {
            enrollmentSelectionRequests[role, default: 0] += 1
        }
        for recordingID in Array(passageLoadTokens.keys) {
            passageLoadTokens[recordingID, default: 0] += 1
        }
        references = []
        exactSeconds = 0
        legacyCount = 0
        undoAvailable = false
        notice = nil

        if let id = personID {
            await refreshReferences(for: id)
            await loadRecordings()
        }
    }

    public func refreshReferences(for personID: String) async {
        isBusy = true
        defer { isBusy = false }
        do {
            let res = try await client.managedReferences(personID: personID)
            guard selectedPersonID == personID else { return }
            self.references = res.references
            self.exactSeconds = res.exactSeconds
            self.legacyCount = res.legacyCount
            self.undoAvailable = res.undoAvailable
        } catch {
            guard selectedPersonID == personID else { return }
            self.notice = "Could not load references for this person."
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
        guard !isBusy, selectedPersonID == personID else { return }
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
        guard !isBusy,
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
            } else if selectedPersonID == personID {
                await refreshReferences(for: personID)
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

    // MARK: - Enrollment and Passage Binding

    public func loadRecordings() async {
        guard let personID = selectedPersonID else { return }
        do {
            let response = try await client.managedRecordings()
            guard selectedPersonID == personID else { return }
            recordings = response.recordings
        } catch {
            guard selectedPersonID == personID else { return }
            recordings = []
            notice = "Could not load recordings for enrollment."
            return
        }
        do {
            let response = try await client.listPeople()
            guard selectedPersonID == personID else { return }
            availablePeople = response.people
            for role in ScarecrowEnrollmentEvidenceRole.allCases {
                if bindingPersonIDs[role] == nil {
                    bindingPersonIDs[role] = defaultBindingPersonID(for: role)
                }
            }
        } catch {
            guard selectedPersonID == personID else { return }
            availablePeople = []
            notice = "Could not load saved people for speaker linking."
        }

        // Start with three distinct recordings when they are available.
        for (role, recording) in zip(ScarecrowEnrollmentEvidenceRole.allCases, recordings) {
            await selectRecording(for: role, recordingID: recording.recordingID)
        }
    }

    public func passages(for recordingID: String?) -> [ScarecrowManagedPassage] {
        guard let recordingID else { return [] }
        return passagesByRecording[recordingID] ?? []
    }

    public func selection(for role: ScarecrowEnrollmentEvidenceRole) -> ScarecrowEnrollmentEvidenceSelection? {
        evidenceSelections[role]
    }

    public func selectedPassage(for role: ScarecrowEnrollmentEvidenceRole) -> ScarecrowManagedPassage? {
        guard let selection = evidenceSelections[role] else { return nil }
        return passagesByRecording[selection.recordingID]?.first(where: { $0.entryID == selection.entryID })
    }

    public func selectRecording(for role: ScarecrowEnrollmentEvidenceRole, recordingID: String) async {
        guard recordings.contains(where: { $0.recordingID == recordingID }) else { return }
        let token = (enrollmentSelectionRequests[role] ?? 0) + 1
        enrollmentSelectionRequests[role] = token
        selectedRecordingIDs[role] = recordingID
        setSelection(nil, for: role)
        let personID = selectedPersonID
        await loadPassages(recordingID: recordingID)
        guard selectedPersonID == personID,
              enrollmentSelectionRequests[role] == token,
              selectedRecordingIDs[role] == recordingID,
              evidenceSelections[role] == nil,
              let first = passagesByRecording[recordingID]?.first else {
            return
        }
        setSelection(.init(recordingID: recordingID, entryID: first.entryID), for: role)
    }

    public func selectPassage(for role: ScarecrowEnrollmentEvidenceRole, entryID: String) {
        guard let recordingID = selectedRecordingIDs[role],
              passagesByRecording[recordingID]?.contains(where: { $0.entryID == entryID }) == true else {
            return
        }
        enrollmentSelectionRequests[role, default: 0] += 1
        setSelection(.init(recordingID: recordingID, entryID: entryID), for: role)
    }

    public func setBindingPersonID(_ personID: String, for role: ScarecrowEnrollmentEvidenceRole) {
        guard availablePeople.contains(where: { $0.personID == personID }) else { return }
        bindingPersonIDs[role] = personID
    }

    public func bindPassage(
        for role: ScarecrowEnrollmentEvidenceRole,
        personID: String,
        expectedRevision: Int,
        confirmed: Bool
    ) async -> Bool {
        guard !isBusy,
              confirmed,
              let targetID = selectedPersonID,
              availablePeople.contains(where: { $0.personID == personID }),
              let selection = evidenceSelections[role],
              let passage = selectedPassage(for: role),
              passage.expectedRevision == expectedRevision,
              passage.libraryPersonID == nil else { return false }
        cancelEnrollmentPreview()
        isBusy = true
        defer { isBusy = false }
        do {
            let result = try await client.managedBindPassage(
                recordingID: selection.recordingID,
                entryID: selection.entryID,
                personID: personID,
                expectedRevision: expectedRevision,
                confirmed: confirmed
            )
            guard result.bound else { return false }
            lastAppliedNotice = "Linked the corrected turn to the saved person."
            if selectedPersonID == targetID {
                await loadPassages(recordingID: selection.recordingID, forceReload: true)
            }
            return true
        } catch {
            if selectedPersonID == targetID {
                notice = "That turn changed before it could be linked. Reload it and try again."
                await loadPassages(recordingID: selection.recordingID, forceReload: true)
            }
            return false
        }
    }

    private func defaultBindingPersonID(for role: ScarecrowEnrollmentEvidenceRole) -> String? {
        switch role {
        case .enrollment, .positiveHoldout:
            return selectedPersonID
        case .negativeHoldout:
            return availablePeople.first(where: { $0.personID != selectedPersonID })?.personID
        }
    }

    private func setSelection(
        _ selection: ScarecrowEnrollmentEvidenceSelection?,
        for role: ScarecrowEnrollmentEvidenceRole
    ) {
        guard evidenceSelections[role] != selection else { return }
        evidenceSelections[role] = selection
        if let selection { selectedRecordingIDs[role] = selection.recordingID }
        enrollmentSelectionGeneration &+= 1
        clearEnrollmentPreview()
    }

    private func loadPassages(recordingID: String, forceReload: Bool = false) async {
        if !forceReload, passagesByRecording[recordingID] != nil { return }
        guard let personID = selectedPersonID else { return }
        let token = (passageLoadTokens[recordingID] ?? 0) + 1
        passageLoadTokens[recordingID] = token
        loadingPassageRecordings.insert(recordingID)
        defer {
            if passageLoadTokens[recordingID] == token {
                loadingPassageRecordings.remove(recordingID)
            }
        }
        do {
            let response = try await client.managedPassages(recordingID: recordingID)
            guard selectedPersonID == personID, passageLoadTokens[recordingID] == token else { return }
            passagesByRecording[recordingID] = response.passages
        } catch {
            guard selectedPersonID == personID, passageLoadTokens[recordingID] == token else { return }
            passagesByRecording.removeValue(forKey: recordingID)
            notice = "Could not load corrected turns from this recording."
        }
    }

    public func cancelEnrollmentPreview() {
        enrollmentSelectionGeneration &+= 1
        clearEnrollmentPreview()
    }

    private func clearEnrollmentPreview() {
        enrollmentPreview = nil
        enrollmentTargetPersonID = nil
        enrollmentPreviewSnapshot = nil
    }

    public func requestEnrollmentPreview(personID: String) async {
        guard !isBusy, !isEnrolling,
              selectedPersonID == personID,
              let enrollment = evidenceSelections[.enrollment]?.item,
              let positive = evidenceSelections[.positiveHoldout]?.item,
              let negative = evidenceSelections[.negativeHoldout]?.item else {
            return
        }
        guard Set([enrollment.recordingID, positive.recordingID, negative.recordingID]).count == 3 else {
            notice = "Choose three different recordings for A, B, and C."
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

    public func confirmEnrollment(personID: String) async -> Bool {
        guard !isBusy, !isEnrolling,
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
                lastAppliedNotice = "Enrolled voice reference successfully."
                clearEnrollmentPreview()
                if selectedPersonID == snapshot.personID {
                    await refreshReferences(for: snapshot.personID)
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

    private func isCurrent(_ snapshot: EnrollmentPreviewSnapshot) -> Bool {
        selectedPersonID == snapshot.personID
            && enrollmentSelectionGeneration == snapshot.generation
            && evidenceSelections[.enrollment]?.item == snapshot.enrollment
            && evidenceSelections[.positiveHoldout]?.item == snapshot.holdouts.first
            && evidenceSelections[.negativeHoldout]?.item == snapshot.holdouts.last
    }
}
