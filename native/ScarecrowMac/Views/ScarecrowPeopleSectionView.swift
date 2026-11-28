import SwiftUI
import ScarecrowShared

/// Dedicated native subview for managing People (identities, aliases, merge, undo, per-person suggestions)
/// embedded in Mac Settings > Voices.
public struct ScarecrowPeopleSectionView: View {
    @ObservedObject var model: ScarecrowPeopleViewModel
    var managementModel: ScarecrowVoiceManagementViewModel?
    @State private var selectedDetailPerson: ScarecrowPerson?

    public init(model: ScarecrowPeopleViewModel, managementModel: ScarecrowVoiceManagementViewModel? = nil) {
        self.model = model
        self.managementModel = managementModel
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            peopleHeading
            searchBar
            peopleList
            mergeControls
            previewSection
            if let mgmt = managementModel {
                deletedPeopleSection(mgmt)
            }
            statusNotices
        }
        .sheet(item: $selectedDetailPerson) { person in
            if let mgmt = managementModel {
                ScarecrowPersonDetailView(model: mgmt, person: person) {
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
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                TextField(
                    "Preferred name",
                    text: Binding(
                        get: { model.nameDraft(for: person) },
                        set: { model.nameDrafts[person.personID] = $0 }
                    )
                )
                .textFieldStyle(.roundedBorder)
                .onSubmit {
                    Task { await model.savePersonEdit(personID: person.personID) }
                }
                .accessibilityIdentifier(ScarecrowPeopleID.preferredName(person.personID))

                Toggle(
                    "Suggestions",
                    isOn: Binding(
                        get: { person.suggestionsEnabled },
                        set: { _ in Task { await model.toggleSuggestions(for: person.personID) } }
                    )
                )
                .toggleStyle(.switch)
                .accessibilityIdentifier(ScarecrowPeopleID.suggestionsToggle(person.personID))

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
                    .accessibilityIdentifier(ScarecrowPeopleID.undoButton(person.personID))
                }
            }
            .disabled(model.isBusy)

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text("Aliases:")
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
                .onSubmit {
                    Task { await model.savePersonEdit(personID: person.personID) }
                }
                .accessibilityIdentifier(ScarecrowPeopleID.aliases(person.personID))
            }
            .disabled(model.isBusy)

            HStack(spacing: ScarecrowDesign.Spacing.m) {
                Text("\(person.memberIdentities.count) source identity, \(person.referencesCount) references")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                Spacer()

                if managementModel != nil {
                    Button("Manage References…") {
                        selectedDetailPerson = person
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.personDetail(person.personID))
                }

                if model.selectedSourcePersonID == person.personID {
                    Text("Source for merge")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowAccent)
                    Button("Clear") { model.selectedSourcePersonID = nil }
                        .buttonStyle(.borderless)
                } else if model.selectedTargetPersonID == person.personID {
                    Text("Target for merge")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowSuccess)
                    Button("Clear") { model.selectedTargetPersonID = nil }
                        .buttonStyle(.borderless)
                } else {
                    Menu("Select for Merge") {
                        Button("Merge this into another…") {
                            model.selectedSourcePersonID = person.personID
                        }
                        Button("Merge another into this…") {
                            model.selectedTargetPersonID = person.personID
                        }
                    }
                    .accessibilityIdentifier(ScarecrowPeopleID.selectMerge(person.personID))
                }
            }
            .disabled(model.isBusy)
        }
        .accessibilityIdentifier(ScarecrowPeopleID.personRow(person.personID))
    }

    private var mergeControls: some View {
        Group {
            if model.selectedSourcePersonID != nil || model.selectedTargetPersonID != nil {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Preview Merge…") {
                        Task { await model.requestMergePreview() }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(model.selectedSourcePersonID == nil || model.selectedTargetPersonID == nil || model.selectedSourcePersonID == model.selectedTargetPersonID)
                    .accessibilityIdentifier(ScarecrowPeopleID.mergePreviewButton)

                    Button("Cancel Selection") {
                        model.cancelMerge()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                }
            }
        }
        .disabled(model.isBusy)
    }

    private var previewSection: some View {
        Group {
            if let preview = model.mergePreview {
                mergePreviewCard(preview)
            }
        }
        .disabled(model.isBusy)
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
                        HStack(spacing: ScarecrowDesign.Spacing.s) {
                            Text(del.displayName)
                                .scarecrowFont(.body)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                            Text("(\(del.personID))")
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextMuted)
                            Spacer()
                            Button("Undo Delete") {
                                Task {
                                    _ = await mgmt.undoDeletedPerson(personID: del.personID)
                                    await model.refresh()
                                }
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedUndoButton(del.personID))

                            Button("Permanently Forget…", role: .destructive) {
                                Task {
                                    await mgmt.requestDeletedForgetPreview(personID: del.personID)
                                }
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                            .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedForgetButton(del.personID))
                        }
                        .padding(ScarecrowDesign.Spacing.xs)
                        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
                        .accessibilityIdentifier(ScarecrowVoiceManagementID.deletedPersonRow(del.personID))
                    }
                }
            }
        }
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

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Confirm Merge") {
                    Task { await model.confirmMerge() }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                .accessibilityIdentifier(ScarecrowPeopleID.mergeConfirmButton)

                Button("Cancel") {
                    model.cancelMerge()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .accessibilityIdentifier(ScarecrowPeopleID.mergeCancelButton)
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 6))
        .accessibilityIdentifier("scarecrow.people.merge.previewCard")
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
