import SwiftUI
import ScarecrowShared

/// Dedicated native subview for managing People (identities, aliases, merge, undo, per-person suggestions)
/// embedded in Mac Settings > Voices.
public struct ScarecrowPeopleSectionView: View {
    @ObservedObject var model: ScarecrowPeopleViewModel
    var managementModel: ScarecrowVoiceManagementViewModel?
    var onOpenSourceRecording: ((String) -> Void)?
    var onOpenRecordings: (() -> Void)?
    @State private var selectedDetailPerson: ScarecrowPerson?

    public init(model: ScarecrowPeopleViewModel, managementModel: ScarecrowVoiceManagementViewModel? = nil,
                onOpenRecordings: (() -> Void)? = nil,
                onOpenSourceRecording: ((String) -> Void)? = nil) {
        self.model = model
        self.managementModel = managementModel
        self.onOpenRecordings = onOpenRecordings
        self.onOpenSourceRecording = onOpenSourceRecording
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            peopleHeading
            searchBar
            peopleList
            if let mgmt = managementModel {
                deletedPeopleSection(mgmt)
            }
            statusNotices
        }
        .sheet(item: $selectedDetailPerson) { person in
            if let mgmt = managementModel {
                ScarecrowPersonDetailView(model: mgmt, person: person, onOpenRecordings: onOpenRecordings,
                                          onOpenSourceRecording: onOpenSourceRecording) {
                    selectedDetailPerson = nil
                    Task {
                        await model.refresh()
                        await mgmt.refreshDeletedPeople()
                    }
                }
            }
        }
        .confirmationDialog(
            "Permanently Forget Deleted Profile?",
            isPresented: Binding(
                get: { managementModel?.deletedForgetPreview != nil },
                set: { if !$0 { managementModel?.cancelDeletedForgetPreview() } }
            )
        ) {
            if let mgmt = managementModel,
               let personID = mgmt.deletedForgetTargetPersonID {
                Button("Permanently Forget", role: .destructive) {
                    Task { _ = await mgmt.confirmDeletedForget(personID: personID) }
                }
                .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedForgetConfirm(personID))
            }
            Button("Cancel", role: .cancel) {
                managementModel?.cancelDeletedForgetPreview()
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedForgetCancel)
        } message: {
            if let mgmt = managementModel,
               let preview = mgmt.deletedForgetPreview,
               let personID = mgmt.deletedForgetTargetPersonID {
                let name = mgmt.deletedPeople.first(where: { $0.personID == personID })?.displayName ?? "this profile"
                let count = preview.affectedReferences
                Text(
                    "This permanently erases \(name) and \(count) voice reference\(count == 1 ? "" : "s"). It cannot be undone."
                )
            }
        }
        .task {
            await model.refresh()
            if let mgmt = managementModel {
                await mgmt.refreshDeletedPeople()
            }
        }
    }

    private var peopleHeading: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "person.2.crop.square.stack")
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text("People & Suggestions")
                .scarecrowFont(ScarecrowFont.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityAddTraits(.isHeader)
            if model.isBusy {
                ScarecrowMotifView(motif: .waitCompact, size: 16, isDecorative: true)
            }
        }
    }

    private var searchBar: some View {
        HStack {
            Image(systemName: "magnifyingglass")
                .foregroundStyle(Color.scarecrowTextMuted)
            TextField("Search people by name or alias…", text: $model.searchQuery)
                .textFieldStyle(.roundedBorder)
                .accessibilityIdentifier(ScarecrowPeopleID.search)
        }
    }

    private var peopleList: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if model.filteredPeople.isEmpty {
                Text(model.searchQuery.isEmpty ? "No people enrolled yet." : "No matching people found.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            } else {
                ForEach(model.filteredPeople) { person in
                    personRow(person)
                    Divider()
                }
            }
        }
        .disabled(model.isBusy)
    }

    private func personRow(_ person: ScarecrowPerson) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    preferredNameField(for: person)
                    suggestionsToggle(for: person)
                    personEditActions(for: person)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    preferredNameField(for: person)
                    suggestionsToggle(for: person)
                    personEditActions(for: person)
                }
            }
            .disabled(model.isBusy)
            let profileLabel = person.selectionLabel(in: model.people)
            if profileLabel != person.preferredName {
                Text(profileLabel).scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }


            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("Aliases")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                TextField(
                    "Comma-separated aliases",
                    text: Binding(
                        get: { model.aliasesDraft(for: person) },
                        set: { model.aliasDrafts[person.personID] = $0 }
                    )
                )
                .textFieldStyle(.roundedBorder)
                .onSubmit { Task { await model.savePersonEdit(personID: person.personID) } }
                .accessibilityIdentifier(ScarecrowPeopleID.aliases(person.personID))
            }
            .disabled(model.isBusy)

            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.m) {
                    personSummary(for: person)
                    Spacer(minLength: ScarecrowDesign.Spacing.s)
                    personActions(for: person)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    personSummary(for: person)
                    personActions(for: person)
                }
            }
            .disabled(model.isBusy)

            if model.selectedSourcePersonID == person.personID,
               let targetID = model.selectedTargetPersonID,
               let target = model.people.first(where: { $0.personID == targetID }) {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        mergeDestinationSummary(target)
                        mergePreviewActions(for: person)
                    }
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        mergeDestinationSummary(target)
                        mergePreviewActions(for: person)
                    }
                }
            }

            if let preview = model.mergePreview, preview.sourcePersonID == person.personID {
                mergePreviewCard(preview)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowPeopleID.personRow(person.personID))
    }

    private func preferredNameField(for person: ScarecrowPerson) -> some View {
        TextField(
            "Preferred name",
            text: Binding(
                get: { model.nameDraft(for: person) },
                set: { model.nameDrafts[person.personID] = $0 }
            )
        )
        .textFieldStyle(.roundedBorder)
        .onSubmit { Task { await model.savePersonEdit(personID: person.personID) } }
        .accessibilityIdentifier(ScarecrowPeopleID.preferredName(person.personID))
    }

    private func suggestionsToggle(for person: ScarecrowPerson) -> some View {
        Toggle(
            "Suggestions",
            isOn: Binding(
                get: { person.suggestionsEnabled },
                set: { _ in Task { await model.toggleSuggestions(for: person.personID) } }
            )
        )
        .toggleStyle(.switch)
        .accessibilityIdentifier(ScarecrowPeopleID.suggestionsToggle(person.personID))
    }

    private func personEditActions(for person: ScarecrowPerson) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                unsavedDraftNotice(for: person)
                editActionButtons(for: person)
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                unsavedDraftNotice(for: person)
                editActionButtons(for: person)
            }
        }
    }

    @ViewBuilder
    private func unsavedDraftNotice(for person: ScarecrowPerson) -> some View {
        if model.hasDraft(for: person) {
            Text("Unsaved name or alias edits")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowWarning)
                .accessibilityIdentifier(ScarecrowPeopleID.unsavedNotice(person.personID))
        }
    }

    private func editActionButtons(for person: ScarecrowPerson) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            if model.hasDraft(for: person) {
                Button("Save") {
                    Task { await model.savePersonEdit(personID: person.personID) }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.isBusy)
                .accessibilityIdentifier(ScarecrowPeopleID.save(person.personID))
            }
            if person.canUndo {
                Button("Undo Merge") {
                    Task { await model.undoMerge(for: person.personID) }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.isBusy)
                .accessibilityIdentifier(ScarecrowPeopleID.undoButton(person.personID))
            }
        }
    }

    private func personSummary(for person: ScarecrowPerson) -> some View {
        Text("\(person.referencesCount) saved clip\(person.referencesCount == 1 ? "" : "s")")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowTextSecondary)
    }

    private func personActions(for person: ScarecrowPerson) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                manageReferencesButton(for: person)
                mergeDestinationMenu(for: person)
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                manageReferencesButton(for: person)
                mergeDestinationMenu(for: person)
            }
        }
    }

    @ViewBuilder
    private func manageReferencesButton(for person: ScarecrowPerson) -> some View {
        if managementModel != nil {
            Button("Voice Clips…") {
                selectedDetailPerson = person
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .accessibilityIdentifier(ScarecrowVoiceManagementID.personDetail(person.personID))
        }
    }

    private func mergeDestinationMenu(for person: ScarecrowPerson) -> some View {
        Menu("Merge into…") {
            ForEach(model.people.filter { $0.personID != person.personID }) { destination in
                Button(destination.selectionLabel(in: model.people)) {
                    model.chooseMergeDestination(
                        sourcePersonID: person.personID,
                        targetPersonID: destination.personID
                    )
                }
            }
        }
        .disabled(model.people.count < 2)
        .accessibilityIdentifier(ScarecrowPeopleID.mergeDestination(person.personID))
    }

    private func mergeDestinationSummary(_ target: ScarecrowPerson) -> some View {
        Text("Destination: \(target.selectionLabel(in: model.people))")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowTextSecondary)
    }

    private func mergePreviewActions(for person: ScarecrowPerson) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            previewMergeButton(for: person)
            Button("Cancel") { model.cancelMerge() }
                .buttonStyle(ScarecrowMacActionButtonStyle())
        }
    }

    private func previewMergeButton(for person: ScarecrowPerson) -> some View {
        Button("Preview Merge…") {
            Task { await model.requestMergePreview() }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
        .disabled(model.isBusy)
        .accessibilityIdentifier(ScarecrowPeopleID.mergePreviewButton(person.personID))
    }

    private var statusNotices: some View {
        Group {
            if let notice = model.notice {
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    Text(notice)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.people.notice")
                    Button("Refresh people") {
                        Task { await model.refresh() }
                    }
                    .buttonStyle(.borderless)
                    .disabled(model.isBusy)
                    .accessibilityIdentifier("scarecrow.people.refresh")
                }
            }
            if let applied = model.lastAppliedNotice {
                Text(applied)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.people.appliedNotice")
            }
        }
    }

    private func deletedPeopleSection(_ mgmt: ScarecrowVoiceManagementViewModel) -> some View {
        Group {
            if !mgmt.deletedPeople.isEmpty {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    Text("Recoverable Deleted Profiles")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    ForEach(mgmt.deletedPeople) { del in
                        ViewThatFits(in: .horizontal) {
                            HStack(spacing: ScarecrowDesign.Spacing.s) {
                                Text(del.displayName)
                                    .scarecrowFont(.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                                Spacer(minLength: ScarecrowDesign.Spacing.s)
                                deletedPersonActions(del, in: mgmt)
                            }
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                                Text(del.displayName)
                                    .scarecrowFont(.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                                deletedPersonActions(del, in: mgmt)
                            }
                        }
                        .padding(ScarecrowDesign.Spacing.xs)
                        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
                        .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedPersonRow(del.personID))
                    }
                }
            }
        }
    }

    private func deletedPersonActions(
        _ person: ScarecrowDeletedPerson,
        in mgmt: ScarecrowVoiceManagementViewModel
    ) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            undoDeletedPersonButton(person, in: mgmt)
            forgetDeletedPersonButton(person, in: mgmt)
        }
    }

    private func undoDeletedPersonButton(
        _ person: ScarecrowDeletedPerson,
        in mgmt: ScarecrowVoiceManagementViewModel
    ) -> some View {
        Button("Undo Delete") {
            Task {
                _ = await mgmt.undoDeletedPerson(personID: person.personID)
                await model.refresh()
            }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedUndoButton(person.personID))
    }

    private func forgetDeletedPersonButton(
        _ person: ScarecrowDeletedPerson,
        in mgmt: ScarecrowVoiceManagementViewModel
    ) -> some View {
        Button("Permanently Forget…", role: .destructive) {
            Task { await mgmt.requestDeletedForgetPreview(personID: person.personID) }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
        .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedForgetButton(person.personID))
    }

    private func mergePreviewCard(_ preview: ScarecrowPeoplePreviewResponse) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Merge Preview")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)

            Text("Merging \(preview.sourceSummary.preferredName) into \(preview.targetSummary.preferredName).")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)

            Text("\(preview.sourceSummary.memberIdentities.count) source identities · \(preview.sourceSummary.referenceCount) references, plus \(preview.targetSummary.memberIdentities.count) source identities · \(preview.targetSummary.referenceCount) references")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)

            Text("Proposed Name: \(preview.proposedPreferredName)")
                .scarecrowFont(.caption)
            Text("Proposed Aliases: \(preview.proposedAliases.joined(separator: ", "))")
                .scarecrowFont(.caption)
            Text("Combined References: \(preview.proposedReferenceCount)")
                .scarecrowFont(.caption)
            referenceDetails(for: preview.sourceSummary)
            referenceDetails(for: preview.targetSummary)
            Text(preview.proposedSuggestionsEnabled ? "Future Suggestions: Enabled" : "Future Suggestions: Disabled (preserved opt-out)")
                .scarecrowFont(.caption)
                .foregroundStyle(preview.proposedSuggestionsEnabled ? Color.scarecrowTextSecondary : Color.scarecrowWarning)

            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    confirmMergeButton
                    cancelMergeButton
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    confirmMergeButton
                    cancelMergeButton
                }
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 6))
        .accessibilityIdentifier(ScarecrowPeopleID.mergePreviewCard(preview.sourcePersonID))
    }

    private var confirmMergeButton: some View {
        Button("Confirm Merge") {
            Task { await model.confirmMerge() }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
        .accessibilityIdentifier(ScarecrowPeopleID.mergeConfirmButton)
    }

    private var cancelMergeButton: some View {
        Button("Cancel") { model.cancelMerge() }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .accessibilityIdentifier(ScarecrowPeopleID.mergeCancelButton)
    }

    private func referenceDetails(for person: ScarecrowPersonSummary) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("\(person.preferredName) reference details")
                .scarecrowFont(ScarecrowFont.label)

            if let references = person.references, !references.isEmpty {
                ForEach(Array(references.prefix(3))) { reference in
                    Text("\(reference.memberID) · \(reference.status) · \(reference.referenceCount ?? 1) references")
                        .scarecrowFont(.caption)
                    Text(reference.source.replacingOccurrences(of: "_", with: " ").capitalized)
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
                let shown = references.prefix(3).reduce(0) {
                    $0 + ($1.referenceCount ?? 1)
                }
                if person.referenceCount > shown {
                    Text("\(person.referenceCount - shown) more references")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
            } else {
                Text(person.referenceCount > 0 ? "Reference details unavailable." : "No references recorded.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
        }
    }
}
