import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// The Capture annotation editor, shown in a popover anchored to the
    /// annotation controls. It closes on a successful save, Close, Esc or a
    /// click outside; an unsaved draft is kept for the next open.
    func annotationEditor(_ category: ScarecrowMacAnnotationCategory) -> some View {
        annotationDetail(category)
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.annotation-pane")
    }

    var annotationPopoverBinding: Binding<Bool> {
        Binding(
            get: { annotationPane.selectedCategory != nil },
            set: { presented in
                if !presented { annotationPane.close() }
            })
    }

    private func annotationDetail(_ category: ScarecrowMacAnnotationCategory) -> some View {
        let selected = model.savedAnnotations.first { $0.id == selectedAnnotationID }
        let isNew = selected == nil
        let isEmpty = category == .speakers
            ? participantRows.isEmpty : annotationDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        // Precall details stay in memory until the next recording or app quit.
        let editable = canEditAnnotation(category)
        let stagesPrecallInfo = !model.canAnnotate && editable
        let route = annotationSaveRoute(category, selected: selected)
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack(alignment: .firstTextBaseline) {
                Text(category.title)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)

                // Participants shows the note the rows edit, not an older selected one.
                if let shown = Self.annotationDeleteTarget(
                    selected: selected, saved: model.savedAnnotations, canAnnotate: model.canAnnotate
                ) {
                    Text(formatElapsed(shown.elapsed))
                        .scarecrowFont(ScarecrowFont.eyebrow)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.metadata")
                }

                Spacer()

                // Name and Participants are one entry per session: Save edits it, so no New.
                if selected != nil, category != .name, category != .speakers {
                    Button {
                        beginNewAnnotation(category)
                    } label: {
                        Text("New")
                    }
                    .buttonStyle(.plain)
                    .disabled(!editable || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("New annotation")
                    .accessibilityIdentifier("scarecrow.annotation-pane.add")
                }

                Button("Close") { annotationPane.close() }
                    .buttonStyle(.plain)
                    .disabled(model.isAnnotationMutationInFlight)
                    .accessibilityIdentifier("scarecrow.annotation-pane.close")
            }
            Text(category.purpose)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("scarecrow.annotation-pane.guidance")
            if category == .context {
                contextMeetingTypeSection
                if model.supportsPriorContext,
                   model.priorContextModel.seriesModel.isPreStart {
                    ScarecrowPriorContextSeriesControls(model: model.priorContextModel)
                }
                if model.supportsPriorContext, model.runtimeState == .recording || model.runtimeState == .paused {
                    Button("Browse earlier recordings") {
                        annotationPane.close()
                        Task { await model.priorContextModel.seriesModel.browseEarlier() }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(model.priorContextModel.seriesModel.isBrowsing)
                    .accessibilityIdentifier("scarecrow.context.browseEarlier")
                }
            }
            if editable {
                if category.flagsMomentWhenEmpty, isNew {
                    Text("Save an empty draft to flag this moment without text.")
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                if category == .speakers, let notice = model.speakerRecallNotice {
                    // Recalled names never replace what was typed: with names in the rows they are
                    // shown for reading and the owner clears the rows to use them.
                    let offer = ScarecrowLocalRecorderViewModel.recalledNamesOffer(
                        notice: notice, hints: model.speakerHints, draft: participantRows.note
                    )
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        HStack {
                            Text(notice).scarecrowFont(.callout)
                            Spacer()
                            if offer == .use {
                                Button("Use recalled names") { participantRows = .init(note: model.speakerHints) }
                                    .buttonStyle(.plain)
                                    .disabled(!editable || model.isAnnotationMutationInFlight)
                                    .accessibilityIdentifier("scarecrow.speaker-recall.use")
                            }
                            Button("Dismiss") { model.speakerRecallNotice = nil }
                                .buttonStyle(.plain)
                                .disabled(model.isAnnotationMutationInFlight)
                                .accessibilityIdentifier("scarecrow.speaker-recall.dismiss")
                        }
                        if offer == .keptForReading {
                            Text("\(ScarecrowParticipantRows(note: model.speakerHints).summary). Clear the rows to use these names.")
                                .scarecrowFont(.callout)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier("scarecrow.speaker-recall.kept")
                        }
                    }
                    .padding(8)
                    .background(Color.scarecrowBackground, in: RoundedRectangle(cornerRadius: 6))
                    .accessibilityIdentifier("scarecrow.speaker-recall.notice")
                }
                if category == .name {
                    TextField(category.prompt, text: $annotationDraft)
                        .scarecrowFont(ScarecrowFont.body)
                        .textFieldStyle(.roundedBorder)
                        .disabled(!editable || model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.annotation-pane.editor")
                        .onSubmit {
                            guard editable,
                                  !model.isAnnotationMutationInFlight,
                                  !isEmpty
                            else { return }
                            saveAnnotation(category, selected: selected)
                        }
                } else if category == .speakers {
                    ScarecrowParticipantRowsEditor(
                        rows: $participantRows, enabled: editable && !model.isAnnotationMutationInFlight,
                        organizationEnabled: model.canAnnotate
                    ).task {
                        let original = participantRows
                        guard model.canAnnotate, !original.isEmpty else { return }
                        if let bound = try? await model.participantRowsWithMetadata(original), participantRows == original { participantRows = bound }
                    }
                } else {
                    ScarecrowAnnotationTextEditor(
                        text: $annotationDraft,
                        enabled: editable && !model.isAnnotationMutationInFlight,
                        label: "\(category.title) editor",
                        onSubmit: {
                            guard editable, !model.isAnnotationMutationInFlight,
                                  !annotationDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
                            saveAnnotation(category, selected: selected)
                        }
                    )
                    .frame(minHeight: 70, maxHeight: 140)
                    .overlay(alignment: .topLeading) {
                        if isEmpty {
                            Text(category.prompt)
                                .scarecrowFont(ScarecrowFont.body)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .padding(.horizontal, 5)
                                .padding(.top, 0)
                                .allowsHitTesting(false)
                        }
                    }
                    // A visible field boundary keeps the editor and its placeholder apart from the
                    // help text above, which uses the same font and color.
                    .padding(.horizontal, 6)
                    .padding(.vertical, 5)
                    .background(
                        RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius, style: .continuous)
                            .fill(Color.scarecrowSurface)
                            .overlay(
                                RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius, style: .continuous)
                                    .strokeBorder(Color.scarecrowControlBorder)
                            )
                    )
                    .disabled(!editable || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("\(category.title) editor")
                    .accessibilityIdentifier("scarecrow.annotation-pane.editor")
                }
                if stagesPrecallInfo {
                    Text("Saved for the next recording until you quit Scarecrow.")
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.stagedNote")
                }
                if category == .speakers {
                    participantsWarningLabels
                }
                if let notice = model.annotationNotice, model.annotationNoticeIsError {
                    annotationStatusNotice(notice, isError: true)
                        .accessibilityIdentifier("scarecrow.annotation-pane.error")
                }
                if let label = model.annotationMutationLabel {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        ScarecrowMotifView(motif: .waitCompact, size: 16, isDecorative: true)
                        Text(label)
                            .scarecrowFont(.callout)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    .accessibilityIdentifier("scarecrow.annotation-pane.progress")
                }
                HStack {
                    if category == .speakers, model.supportsSpeakerRecall {
                        Button("Recall") { model.recallSpeakers() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                            .accessibilityIdentifier("scarecrow.speaker-recall.button")
                    }
                    Spacer()
                    if selected != nil {
                        Button("Delete", role: .destructive) { confirmsAnnotationDelete = true }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                            .disabled(!editable || model.isAnnotationMutationInFlight)
                            .accessibilityIdentifier("scarecrow.annotation-pane.delete")
                    }
                    Button(isNew && category.flagsMomentWhenEmpty && isEmpty ? "Flag This Moment" : "Save") {
                        saveAnnotation(category, selected: selected)
                    }
                    .disabled(
                        !editable
                            || model.isAnnotationMutationInFlight
                            || (category == .speakers ? !participantRows.canSave(via: route) : !isNew && isEmpty)
                    )
                    // Return in a Participants row moves to the next row, so Save takes Command-Return.
                    .keyboardShortcut(category == .speakers ? KeyboardShortcut(.return, modifiers: .command) : nil)
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .accessibilityIdentifier("scarecrow.annotation-pane.save")
                }
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.annotation-pane.detail")
    }

    /// Only Name, Context and Participants can be prepared before Record.
    func canEditAnnotation(_ category: ScarecrowMacAnnotationCategory) -> Bool {
        switch category {
        case .speakers: model.canEditParticipants
        case .name, .context: model.canAnnotate || model.canStagePrecallInfo
        default: model.canAnnotate
        }
    }

    /// Context also contains the next-recording type picker.
    func canOpenAnnotationPane(_ category: ScarecrowMacAnnotationCategory) -> Bool {
        (category == .context && model.canStageMeetingType) || canEditAnnotation(category)
    }

    func openAnnotationPane(_ category: ScarecrowMacAnnotationCategory) {
        guard canOpenAnnotationPane(category) else {
            annotationPane.close()
            showsInactiveAnnotationAlert = true
            return
        }
        if category == .name, let existing = model.savedAnnotations.first(where: { $0.command == "name" }) {
            selectAnnotation(existing)
            return
        }
        let reopeningDraft = annotationPane.selectedCategory == nil && draftCategory == category
        annotationPane.open(category)
        guard !reopeningDraft else { return }
        // Participants that are staged or failed to send come back for editing, else the list
        // already saved this session does: never a blank list that would replace it.
        if category == .speakers {
            switch ScarecrowParticipantRows.prefillSource(
                staged: model.stagedParticipants, saved: model.savedAnnotations, canAnnotate: model.canAnnotate
            ) {
            case let .saved(latest): selectAnnotation(latest)
            case let .staged(staged): beginNewAnnotation(category); participantRows = .init(note: staged)
            case .empty: beginNewAnnotation(category)
            }
            return
        }
        beginNewAnnotation(category)
        if category == .name, !model.effectiveSessionName.isEmpty {
            annotationDraft = model.effectiveSessionName
        } else if category == .context, let staged = model.stagedContext {
            annotationDraft = staged
        }
    }

    private func beginNewAnnotation(_ category: ScarecrowMacAnnotationCategory? = nil) {
        let selection = category ?? annotationPane.selectedCategory ?? .notes
        annotationPane.open(selection)
        selectedAnnotationID = nil
        draftCategory = selection
        annotationDraft = ""
        participantRows = .init()
    }

    func selectAnnotation(_ annotation: ScarecrowMacSavedAnnotation) {
        guard let category = ScarecrowMacAnnotationCategory(command: annotation.command) else { return }
        annotationPane.open(category)
        selectedAnnotationID = annotation.id
        draftCategory = category
        annotationDraft = annotation.text
        // In a live session the rows are the latest Participants note's, the one a save edits
        // and Delete removes (`annotationDeleteTarget`).
        let shown = category == .speakers ? ScarecrowParticipantRows.editTarget(
            selected: annotation, saved: model.savedAnnotations, canAnnotate: model.canAnnotate
        ) : nil
        participantRows = shown.map { .init(note: $0.text) } ?? .init()
    }

    /// Stage, update or create. Name and Participants edit their session's entry when one exists.
    func annotationSaveRoute(
        _ category: ScarecrowMacAnnotationCategory, selected: ScarecrowMacSavedAnnotation?
    ) -> ScarecrowAnnotationSaveRoute {
        if category == .speakers {
            return ScarecrowParticipantRows.saveRoute(
                selected: selected, saved: model.savedAnnotations,
                canAnnotate: model.canAnnotate, canStage: model.canStageParticipants
            )
        }
        if (category == .name || category == .context), model.canStagePrecallInfo {
            return .stage
        }
        let target = selected ?? (category == .name ? model.savedAnnotations.first(where: { $0.command == "name" }) : nil)
        return target.map { .update($0) } ?? .create
    }

    func saveAnnotation(
        _ category: ScarecrowMacAnnotationCategory,
        selected: ScarecrowMacSavedAnnotation? = nil
    ) {
        guard canEditAnnotation(category) else { return }
        if category == .speakers && model.canAnnotate {
            saveParticipants(participantRows)
            return
        }
        let text = category == .speakers ? participantRows.note : annotationDraft
        switch annotationSaveRoute(category, selected: selected) {
        case .stage:
            if category == .speakers { model.stageParticipants(text) }
            else { model.stagePrecallAnnotation(category, text: text) }
            endAnnotationEdit()
        case let .update(target):
            model.updateAnnotation(target, text: text) { _ in endAnnotationEdit() }
        case .create:
            model.createAnnotation(category, text: text) { _ in endAnnotationEdit() }
        }
    }

    /// Save the note first, and send structured metadata only when the draft carries it.
    func saveParticipants(_ rows: ScarecrowParticipantRows) {
        guard model.canAnnotate else { return }
        let target = ScarecrowParticipantRows.latestSaved(in: model.savedAnnotations)
        if let target, ScarecrowParticipantRows(note: target.text).note == rows.note {
            guard rows.hasOrganizationMetadata else { endAnnotationEdit(); return }
            Task { if await model.saveParticipantMetadata(rows) { endAnnotationEdit() } }
            return
        }
        let epoch = model.annotationEpoch; let capture = model.captureEpoch; let session = model.annotationSessionID
        let finish: @MainActor (ScarecrowMacSavedAnnotation) -> Void = { annotation in
            guard rows.hasOrganizationMetadata else { endAnnotationEdit(); return }
            Task {
                if await model.saveParticipantMetadataAfterAnnotation(rows, annotation: annotation,
                    epoch: epoch, capture: capture, session: session) { endAnnotationEdit() }
            }
        }
        if let target { model.updateAnnotation(target, text: rows.note, onSuccess: finish) }
        else { model.createAnnotation(.speakers, text: rows.note, onSuccess: finish) }
    }

    private var contextMeetingTypeSection: some View {
        let canStage = model.canStageMeetingType
        let isRecording = model.canAnnotate
        let selection: ScarecrowMeetingType? = canStage
            ? model.nextMeetingType
            : (isRecording ? (model.recordingMeetingType ?? .general) : model.recordingMeetingType)
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text(canStage ? "Meeting type for the next recording" : "Meeting type for this recording")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            ScarecrowMeetingTypePicker(
                selection: selection,
                enabled: canStage || isRecording,
                identifierPrefix: "scarecrow.annotation-pane.meetingType",
                accessibilityLabel: canStage
                    ? "Meeting type for next recording"
                    : "Meeting type for this recording"
            ) { type in
                if canStage {
                    model.stageMeetingType(type)
                } else if isRecording {
                    model.changeRecordingMeetingType(type)
                }
            }
            if let selection {
                Text(selection.summaryFocusHint)
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.annotation-pane.meetingTypeHint")
            } else {
                Text("The meeting type for this recording is unavailable.")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.annotation-pane.meetingTypeUnavailable")
            }
            if canStage, model.stagedMeetingType != nil {
                Button("Use saved default") { model.clearStagedMeetingType() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.annotation-pane.meetingType.useDefault")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.annotation-pane.meetingTypeSection")
    }

    private func endAnnotationEdit() {
        annotationPane.close()
        selectedAnnotationID = nil
        draftCategory = nil
        annotationDraft = ""
        participantRows = .init()
    }

    /// The note Delete removes: for Participants the note the editor shows and a save edits
    /// (`ScarecrowParticipantRows.editTarget`); for every other category the selected note.
    static func annotationDeleteTarget(
        selected: ScarecrowMacSavedAnnotation?, saved: [ScarecrowMacSavedAnnotation], canAnnotate: Bool
    ) -> ScarecrowMacSavedAnnotation? {
        guard let selected, ScarecrowMacAnnotationCategory(command: selected.command) == .speakers else {
            return selected
        }
        return ScarecrowParticipantRows.editTarget(selected: selected, saved: saved, canAnnotate: canAnnotate)
    }

    func deleteSelectedAnnotation() {
        let selected = model.savedAnnotations.first { $0.id == selectedAnnotationID }
        guard let annotation = Self.annotationDeleteTarget(
            selected: selected, saved: model.savedAnnotations, canAnnotate: model.canAnnotate) else { return }
        model.deleteAnnotation(annotation) {
            beginNewAnnotation(annotationPane.selectedCategory)
        }
    }

    func resetAnnotationPaneForSessionBoundary(startsFreshSession: Bool = false) {
        // Participants typed before Record belong to the session that is starting; keep the draft.
        let keepsParticipantsDraft = startsFreshSession && draftCategory == .speakers
            && selectedAnnotationID == nil
        annotationPane.close()
        selectedAnnotationID = nil
        if !keepsParticipantsDraft {
            annotationDraft = ""
            draftCategory = nil
            participantRows = .init()
        }
        confirmsAnnotationDelete = false
        showsInactiveAnnotationAlert = false
    }

    private func formatElapsed(_ value: Double) -> String {
        Self.formatElapsed(value)
    }

    static func formatElapsed(_ value: Double) -> String {
        ScarecrowTranscriptBucket.elapsedLabel(value)
    }

    var textSize: ScarecrowMacTextSize {
        ScarecrowMacTextSize(rawValue: textSizeRawValue) ?? .defaultChoice
    }
}
