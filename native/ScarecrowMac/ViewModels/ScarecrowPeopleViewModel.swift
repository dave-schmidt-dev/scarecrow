import Foundation
import ScarecrowShared

/// Accessibility identifiers for People section in Settings > Voices
public enum ScarecrowPeopleID {
    public static let search = "scarecrow.people.search"
    public static let mergeConfirmButton = "scarecrow.people.merge.confirm"
    public static let mergeCancelButton = "scarecrow.people.merge.cancel"
    public static func undoButton(_ id: String) -> String { "scarecrow.people.\(id).undo" }
    public static func personRow(_ id: String) -> String { "scarecrow.people.\(id).row" }
    public static func preferredName(_ id: String) -> String { "scarecrow.people.\(id).name" }
    public static func aliases(_ id: String) -> String { "scarecrow.people.\(id).aliases" }
    public static func suggestionsToggle(_ id: String) -> String { "scarecrow.people.\(id).suggestions" }
    public static func mergeDestination(_ id: String) -> String { "scarecrow.people.\(id).mergeDestination" }
    public static func mergePreviewButton(_ id: String) -> String { "scarecrow.people.\(id).mergePreview" }
    public static func mergePreviewCard(_ id: String) -> String { "scarecrow.people.\(id).merge.previewCard" }
    public static func unsavedNotice(_ id: String) -> String { "scarecrow.people.\(id).unsaved" }
    public static func save(_ id: String) -> String { "scarecrow.people.\(id).save" }
}

/// Drives the People management workflow inside Mac Settings > Voices.
@MainActor
public final class ScarecrowPeopleViewModel: ObservableObject {
    @Published public private(set) var people: [ScarecrowPerson] = []
    @Published public private(set) var revision: Int = 1
    @Published public private(set) var isBusy: Bool = false
    @Published public private(set) var notice: String?
    @Published public var searchQuery: String = ""

    // Editing state per person
    @Published public var nameDrafts: [String: String] = [:]
    @Published public var aliasDrafts: [String: String] = [:]

    // Merge flow state
    @Published public var selectedSourcePersonID: String?
    @Published public var selectedTargetPersonID: String?
    @Published public private(set) var mergePreview: ScarecrowPeoplePreviewResponse?

    // Last action status / feedback
    @Published public private(set) var lastAppliedNotice: String?

    private let client: ScarecrowVoiceClient

    public init(client: ScarecrowVoiceClient) {
        self.client = client
    }

    // MARK: - Filtering and derived state

    public var filteredPeople: [ScarecrowPerson] {
        let query = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping
        if query.isEmpty { return people }
        return people.filter { person in
            if person.preferredName.precomposedStringWithCanonicalMapping.localizedCaseInsensitiveContains(query) {
                return true
            }
            if person.personID.localizedCaseInsensitiveContains(query) {
                return true
            }
            return person.aliases.contains {
                $0.precomposedStringWithCanonicalMapping.localizedCaseInsensitiveContains(query)
            }
        }
    }

    public func nameDraft(for person: ScarecrowPerson) -> String {
        nameDrafts[person.personID] ?? person.preferredName
    }

    public func aliasesDraft(for person: ScarecrowPerson) -> String {
        aliasDrafts[person.personID] ?? person.aliases.joined(separator: ", ")
    }

    public func hasDraft(for person: ScarecrowPerson) -> Bool {
        let nameChanged = nameDrafts[person.personID].map {
            $0.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping != person.preferredName
        } ?? false
        let aliasesChanged = aliasDrafts[person.personID].map { rawAliases in
            rawAliases.split(separator: ",")
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping }
                .filter { !$0.isEmpty } != person.aliases
        } ?? false
        return nameChanged || aliasesChanged
    }

    public func canUndo(for person: ScarecrowPerson) -> Bool {
        person.canUndo && person.undoRevision != nil
    }

    /// Sets the row's person as the merge source and the chosen person as its destination.
    public func chooseMergeDestination(sourcePersonID: String, targetPersonID: String) {
        guard sourcePersonID != targetPersonID,
              people.contains(where: { $0.personID == sourcePersonID }),
              people.contains(where: { $0.personID == targetPersonID }) else {
            notice = "Choose another person as the merge destination."
            return
        }
        selectedSourcePersonID = sourcePersonID
        selectedTargetPersonID = targetPersonID
        mergePreview = nil
        notice = nil
    }

    // MARK: - API Actions

    public func refresh() async {
        guard !isBusy else { return }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let res = try await client.listPeople()
            self.people = res.people
            self.revision = res.revision
            self.mergePreview = nil
        } catch {
            self.notice = "Could not load people. Check the runtime connection and retry."
        }
    }

    public func savePersonEdit(
        personID: String,
        suggestionsEnabled: Bool? = nil,
        includeDrafts: Bool = true
    ) async -> Bool {
        guard !isBusy, let person = people.first(where: { $0.personID == personID }) else { return false }
        let rawName = includeDrafts ? (nameDrafts[personID] ?? person.preferredName) : person.preferredName
        let preferredName = rawName.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping
        guard !preferredName.isEmpty else {
            notice = "Preferred name cannot be empty."
            return false
        }

        let rawAliases = includeDrafts
            ? (aliasDrafts[personID] ?? person.aliases.joined(separator: ", "))
            : person.aliases.joined(separator: ", ")
        let aliases = rawAliases
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).precomposedStringWithCanonicalMapping }
            .filter { !$0.isEmpty }

        let suggestions = suggestionsEnabled ?? person.suggestionsEnabled

        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let res = try await client.editPerson(
                personID: personID,
                preferredName: preferredName,
                aliases: aliases,
                suggestionsEnabled: suggestions,
                expectedRevision: revision
            )
            // Update local snapshot
            if let idx = people.firstIndex(where: { $0.personID == personID }) {
                people[idx] = res.person
            }
            revision = res.revision
            mergePreview = nil
            if includeDrafts {
                nameDrafts[personID] = nil
                aliasDrafts[personID] = nil
            }
            lastAppliedNotice = "Updated \(res.person.preferredName)."
            return true
        } catch {
            notice = "Could not save these changes. Refresh people and retry."
            return false
        }
    }

    public func toggleSuggestions(for personID: String) async {
        guard let person = people.first(where: { $0.personID == personID }) else { return }
        _ = await savePersonEdit(
            personID: personID,
            suggestionsEnabled: !person.suggestionsEnabled,
            includeDrafts: false
        )
    }

    public func requestMergePreview() async {
        guard !isBusy,
              let sourceID = selectedSourcePersonID,
              let targetID = selectedTargetPersonID,
              sourceID != targetID else {
            notice = "Select two distinct persons to merge."
            return
        }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let preview = try await client.previewMerge(sourcePersonID: sourceID, targetPersonID: targetID)
            self.mergePreview = preview
        } catch {
            notice = "Could not prepare a merge preview. Refresh people and try again."
            self.mergePreview = nil
        }
    }

    public func cancelMerge() {
        mergePreview = nil
        selectedSourcePersonID = nil
        selectedTargetPersonID = nil
    }

    public func confirmMerge() async -> Bool {
        guard !isBusy, let preview = mergePreview else { return false }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let res = try await client.mergePeople(
                sourcePersonID: preview.sourcePersonID,
                targetPersonID: preview.targetPersonID,
                previewDigest: preview.previewDigest,
                confirmed: true
            )
            cancelMerge()
            if let index = people.firstIndex(where: { $0.personID == res.person.personID }) {
                people[index] = res.person
            } else {
                people.append(res.person)
            }
            people.removeAll(where: { $0.personID == preview.sourcePersonID })
            revision = res.revision
            lastAppliedNotice = "Merged into \(res.person.preferredName). Changes apply to new calls immediately."
            do {
                let listRes = try await client.listPeople()
                self.people = listRes.people
                self.revision = listRes.revision
            } catch {
                notice = "Merge completed, but people could not refresh. Use Refresh people to reload."
            }
            return true
        } catch {
            mergePreview = nil
            notice = "Merge could not be confirmed. Refresh people and preview the merge again."
            return false
        }
    }

    public func undoMerge(for personID: String) async -> Bool {
        guard !isBusy,
              let person = people.first(where: { $0.personID == personID }),
              let undoRev = person.undoRevision,
              person.canUndo else {
            return false
        }
        isBusy = true
        notice = nil
        defer { isBusy = false }
        do {
            let res = try await client.undoMerge(
                personID: personID,
                undoRevision: undoRev,
                confirmed: true
            )
            revision = res.revision
            if let index = people.firstIndex(where: { $0.personID == personID }) {
                let merged = people[index]
                people[index] = ScarecrowPerson(
                    personID: merged.personID,
                    preferredName: merged.preferredName,
                    aliases: merged.aliases,
                    memberIdentities: merged.memberIdentities,
                    referenceCount: merged.referencesCount,
                    suggestionsEnabled: merged.suggestionsEnabled,
                    color: merged.color,
                    canUndo: false,
                    undoRevision: nil,
                    revision: res.revision
                )
            }
            lastAppliedNotice = "Merge undone. Restored \(res.restoredPersonIDs.count) persons."
            do {
                let listRes = try await client.listPeople()
                self.people = listRes.people
                self.revision = listRes.revision
            } catch {
                notice = "Merge undone, but people could not refresh. Use Refresh people to reload restored names."
            }
            return true
        } catch {
            notice = "Undo is no longer available. Refresh people before trying again."
            return false
        }
    }
}
