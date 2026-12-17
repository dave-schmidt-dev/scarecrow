"""Structural contracts for the native annotation editor and acknowledged saves."""

from pathlib import Path

from tests.mac_source import MAC_DIR, mac_source


def participants_editor_source() -> str:
    """Return the Participants rows editor and its shared warning labels."""
    return (MAC_DIR / "Views/ScarecrowParticipantRowsEditor.swift").read_text()


def annotation_section(source: str) -> str:
    """Return annotation pane behavior and durable annotation model."""
    start = source.index("public enum ScarecrowMacAnnotationCategory")
    end = source.index("    private func formatElapsed", start)
    return source[start:end]


def compact_swift(source: str) -> str:
    """Ignore source whitespace when checking a Swift expression's structure."""
    return "".join(source.split())


def test_annotation_pane_is_persistent_and_has_the_required_controls() -> None:
    """Capture keeps inline annotation editor controls in its reachable layout."""
    source = mac_source()
    annotation = annotation_section(source)

    assert "annotationEditorSheet" not in source
    assert ".sheet(item: $annotation" not in source
    assert "annotationEditor" in source
    for identifier in (
        "scarecrow.annotation-pane",
        "scarecrow.annotation-pane.detail",
        "scarecrow.annotation-pane.add",
        "scarecrow.annotation-pane.editor",
        "scarecrow.annotation-pane.save",
        "scarecrow.annotation-pane.delete",
        "scarecrow.annotation-pane.close",
        "scarecrow.annotation-pane.error",
    ):
        assert identifier in annotation
    assert "scarecrow.annotation-pane.category" not in annotation
    assert "categoryBinding" not in annotation
    assert "Text(category.title)" in annotation
    assert "annotationDetail(category)" in annotation
    assert "annotationPane.open(category)" in annotation
    assert "ScarecrowAnnotationTextEditor(" in annotation
    assert "text: $annotationDraft" in annotation
    assert "saveAnnotation(category, selected: selected)" in annotation
    assert "markedText: textView.hasMarkedText()" in source
    assert "if markedText || shift { return .nativeEditing }" in source
    assert "case .submit:" in source
    assert "parent.onSubmit()" in source
    save = annotation[
        annotation.index("    func saveAnnotation(") : annotation.index(
            "    func deleteSelectedAnnotation"
        )
    ]
    # Participants save their rows as the canonical note; other categories their text.
    assert (
        "let text = category == .speakers ? participantRows.note : annotationDraft"
        in save
    )
    # Three routes, each ending the edit only once the save is accepted: staged before
    # Record (no session to write to), an update, or a create. The pane closes in one
    # place, reached from each route.
    stage = save[save.index("case .stage:") : save.index("case let .update(target):")]
    assert "model.stageParticipants(text)" in stage
    assert "endAnnotationEdit()" in stage
    assert (
        "model.updateAnnotation(target, text: text) { _ in endAnnotationEdit() }"
        in save
    )
    assert (
        "model.createAnnotation(category, text: text) { _ in endAnnotationEdit() }"
        in save
    )
    assert save.count("annotationPane.close()") == 1
    end = save[save.index("    private func endAnnotationEdit()") :]
    assert "participantRows = .init()" in end
    route = annotation[annotation.index("    func annotationSaveRoute(") :]
    route = route[: route.index("    func saveAnnotation(")]
    assert "ScarecrowParticipantRows.saveRoute(" in route
    assert (
        "canAnnotate: model.canAnnotate, canStage: model.canStageParticipants" in route
    )
    rows_model = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMac/Models/ScarecrowParticipantRows.swift"
    ).read_text()
    assert "if selected == nil, !canAnnotate, canStage { return .stage }" in rows_model
    # A save in a live session edits the latest Participants note, whose update makes
    # the recorder re-apply the roster, instead of adding a second note; selecting any
    # Participants note shows that note's rows.
    assert (
        "if let target = editTarget(selected: selected, saved: saved, "
        "canAnnotate: canAnnotate)" in rows_model
    )
    assert "canAnnotate ? latestSaved(in: saved) ?? selected : selected" in rows_model
    select = annotation[annotation.index("    func selectAnnotation(") :]
    select = select[: select.index("    func annotationSaveRoute(")]
    assert "ScarecrowParticipantRows.editTarget(" in select
    assert "selectedAnnotationID = annotation.id" in select
    # Delete removes the Participants note the editor shows and a save edits.
    delete = annotation[annotation.index("    func deleteSelectedAnnotation(") :]
    delete = delete[: delete.index("    func resetAnnotationPaneForSessionBoundary(")]
    assert "guard let annotation = Self.annotationDeleteTarget(" in delete
    # The pane header's time belongs to that same note, not an older selected one.
    detail = annotation[annotation.index("    private func annotationDetail(") :]
    detail = detail[
        : detail.index('.accessibilityIdentifier("scarecrow.annotation-pane.metadata")')
    ]
    assert "if let shown = Self.annotationDeleteTarget(" in detail
    assert "Text(formatElapsed(shown.elapsed))" in detail
    assert "formatElapsed(selected.elapsed)" not in detail
    target = annotation[annotation.index("    static func annotationDeleteTarget(") :]
    target = target[: target.index("    func deleteSelectedAnnotation(")]
    assert "ScarecrowParticipantRows.editTarget(" in target
    assert (
        "saved.last { $0.command == ScarecrowMacAnnotationCategory.speakers.command }"
        in rows_model
    )
    model = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMac/ViewModels"
        / "ScarecrowLocalRecorderViewModel+Annotations.swift"
    ).read_text()
    for start, end, callback in (
        (
            "    public func createAnnotation(",
            "    /// Shows a success notice",
            "onSuccess(annotation)",
        ),
        (
            "    public func updateAnnotation(",
            "    public func deleteAnnotation(",
            "onSuccess(updated)",
        ),
    ):
        operation = model[model.index(start) : model.index(end)]
        assert (
            operation.index("try await bridge.send")
            < operation.index("guard requestEpoch == annotationEpoch")
            < operation.index(callback)
            < operation.index("} catch {")
        )
        assert "onSuccess(" not in operation.split("} catch {", 1)[1]
    assert "confirmsAnnotationDelete" in annotation
    assert "ScarecrowMacTimelineItem.merge" in source
    assert "annotationRowCell" in source
    row = source[
        source.index("    private func annotationRowCell") : source.index(
            "    /// One column of one timestamp row"
        )
    ]
    assert ".overlay(alignment: .top)" in row
    assert ".overlay(alignment: .bottom)" in row


def test_participants_warnings_show_wherever_participants_are_edited() -> None:
    """Both typed reply warnings reach the Participants pane and the Capture notices."""
    source = mac_source()
    annotation = annotation_section(source)
    transcript = source[
        source.index("    var transcript: some View {") : source.index(
            "    private func scrollTranscriptToLatest"
        )
    ]

    assert '"participants_over_limit", "roster_unavailable"' in source
    assert (
        '"Participants were saved, but speaker labels could not switch to this list. '
        'Try saving again."' in source
    )
    assert "ifcategory==.speakers{participantsWarningLabels}" in compact_swift(
        annotation
    )
    assert "participantsWarningLabels\n" in transcript
    for identifier in (
        "scarecrow.participants.overLimit",
        "scarecrow.participants.rosterUnavailable",
    ):
        assert f'identifier: "{identifier}"' in participants_editor_source()
    assert "participantsRosterUnavailable = false" in source


def test_speaker_chip_truncates_long_names_and_keeps_the_full_name() -> None:
    """A long roster name ends in an ellipsis; help and VoiceOver keep all of it."""
    source = mac_source()
    chip = source[
        source.index("struct ScarecrowSpeakerChipLabel") : source.index(
            "struct ScarecrowSpeakerHeaderLayout"
        )
    ]
    assert ".lineLimit(1)" in chip
    assert ".truncationMode(.tail)" in chip

    turn_row = source[
        source.index("public struct ScarecrowSpeakerTurnRow") : source.index(
            "struct ScarecrowTranscriptRowLayout"
        )
    ]
    # The tooltip keeps the full name; an eligible chip offers the one-click add.
    assert '.help(showsSpeakerLabel ? chipHelp : "")' in turn_row
    assert (
        "quickAddsOnClick ? ScarecrowQuickAddParticipant.help(name: turn.speakerName)"
        " : turn.speakerName" in turn_row
    )
    assert ".accessibilityLabel(turn.speakerName)" in turn_row
    block_start = source.index("struct ScarecrowSpeakerBlockRow")
    # Bound the slice to this struct; later files in the source are not the row.
    block_end = source.find("\nstruct ", block_start + 1)
    block_row = source[block_start : block_end if block_end != -1 else len(source)]
    block_help = ': "\\(block.first.speakerName). Edit speaker or original turns")'
    assert block_help in block_row
    assert ".accessibilityLabel(block.first.speakerName)" in block_row
    # No fixed width on the chip: it would overflow the reading column.
    assert "fixedSize(horizontal: true, vertical: false)" not in turn_row
    assert "fixedSize(horizontal: true, vertical: false)" not in block_row

    roster_view = (MAC_DIR / "Views/ScarecrowSpeakerPopover+Roster.swift").read_text()
    member_label = (
        MAC_DIR / "Views/ScarecrowSpeakerRosterMemberLabel.swift"
    ).read_text()
    roster_content = roster_view[roster_view.index("var rosterContent:") :]
    assert ".lineLimit(1)" in member_label
    assert ".truncationMode(.tail)" in member_label
    assert ".help(member.name)" in roster_content
    assert ".accessibilityLabel(member.name)" in roster_content
    assert (
        ".frame(maxWidth: ScarecrowSpeakerPopover.rosterMaximumWidth * textScale"
        in roster_content
    )


def test_annotation_pane_preserves_category_behavior_and_readable_guidance() -> None:
    """All utility categories remain reachable without caption-sized explanations."""
    source = mac_source()
    annotation = annotation_section(source)
    utility = source[
        source.index("    var captureUtilityStrip") : source.index(
            "    var audioControlStrip"
        )
    ]
    annotation_strip = utility[utility.index("    var captureAnnotationStrip") :]

    presenter = ".popover(isPresented: annotationPopoverBinding, arrowEdge: .bottom)"
    capture_control_start = source.index("    private var captureControlRow: some View")
    capture_control_end = source.index(
        "    private var recordingRail", capture_control_start
    )
    capture_control = source[capture_control_start:capture_control_end]
    assert source.count(presenter) == 1
    assert capture_control.count(presenter) == 1
    assert (
        "        }\n        .popover(isPresented: annotationPopoverBinding"
        in capture_control
    )
    assert capture_control.count("captureAnnotationStrip") == 1
    assert "captureAnnotationRow(compact: false)" in utility
    assert "captureAnnotationRow(compact: true)" in utility
    assert "annotationButtons(includesParticipants: true)" in annotation_strip
    assert "includesParticipants || $0 != .speakers" in annotation_strip
    assert "captureUtilityStrip" in capture_control
    assert presenter not in utility
    assert ".popover(" not in annotation_strip

    assert (
        "ForEach(ScarecrowMacAnnotationCategory.allCases.filter { $0 != .speakers })"
        in utility
    )
    assert "openAnnotationPane(category)" in utility
    actions_menu_start = utility.index("    private func captureActionsMenu(")
    actions_menu = utility[actions_menu_start:]
    assert "captureActionsMenu(includesAnnotations: false)" in annotation_strip
    assert "captureActionsMenu(includesAnnotations: true)" in utility
    assert "if includesAnnotations" in actions_menu
    assert "openAnnotationPane(category)" in actions_menu
    assert 'accessibilityIdentifier("annotation-\\(category.rawValue)")' in actions_menu
    assert 'Label("Participants", systemImage:' in actions_menu
    assert "openAnnotationPane(.speakers)" in actions_menu
    assert 'accessibilityIdentifier("capture-actions.participants")' in actions_menu
    assert 'accessibilityLabel("Capture actions")' in actions_menu
    assert 'accessibilityIdentifier("capture-actions.menu")' in actions_menu
    assert ".disabled(model.isAnnotationMutationInFlight)" in actions_menu
    assert 'accessibilityIdentifier("annotation-\\(category.rawValue)")' in utility
    buttons = annotation_strip[
        : annotation_strip.index("    private func captureActionsMenu(")
    ]
    assert ".disabled(model.isAnnotationMutationInFlight)" in buttons
    floor_start = source.index("static let captureAnnotationButtonMinimumWidth")
    floor_end = source.index("static let liveSummaryRailWidth", floor_start)
    capture_floor = source[floor_start:floor_end]
    assert "Capture's 352pt transcript reading floor" in capture_floor
    assert "captureAnnotationMenuMinimumWidth" not in capture_floor
    assert "CGFloat(ScarecrowMacAnnotationCategory.allCases.count)" in capture_floor
    assert "captureAnnotationButtonMinimumWidth" in capture_floor
    assert "ScarecrowMacAnnotationCategory.allCases.count - 1" in capture_floor
    for case in (".context", ".task", ".speakers", ".notes", ".name"):
        assert f"case {case}:" in annotation
    assert (
        "var flagsMomentWhenEmpty: Bool { self == .task || self == .context }"
        in annotation
    )
    assert "model.recallSpeakers()" in annotation
    assert 'accessibilityIdentifier("scarecrow.speaker-recall.button")' in annotation
    assert (
        'Button("Use recalled names") { '
        "participantRows = .init(note: model.speakerHints) }" in annotation
    )
    assert "draft:participantRows.note" in compact_swift(annotation)
    assert "ScarecrowParticipantRows(note: model.speakerHints).summary" in annotation
    assert ".scarecrowFont(ScarecrowFont.body)" in annotation
    pane_start = source.index("    func annotationEditor")
    pane_end = source.index("    private func formatElapsed", pane_start)
    pane = source[pane_start:pane_end]
    assert ".scarecrowFont(.caption)" not in pane
    assert ".scarecrowFont(.caption2)" not in pane
    assert "draftCategory" in pane
    assert "reopeningDraft" in pane
    assert "startsFreshSession" in source
    # The reset takes startsFreshSession so a Participants draft typed before Record
    # survives the idle -> recording boundary; a bare call still resets everything.
    assert (
        "func resetAnnotationPaneForSessionBoundary(startsFreshSession: Bool = false)"
        in source
    )
    assert (
        "resetAnnotationPaneForSessionBoundary(startsFreshSession: startsFreshSession)"
        in source
    )
    # Rows replace the typed `mic:… sys:…` syntax: no example is shown anywhere.
    assert "formatHint" not in source
    assert "mic:Dave" not in source
    assert 'case .speakers: return "Name"' in annotation


def test_annotation_pane_allows_only_supported_precall_staging() -> None:
    """Name, Context and Participants stage while other actions need a session."""
    source = mac_source()
    annotation = annotation_section(source)

    assert (
        "public var canAnnotate: Bool { runtimeState == .recording "
        "|| runtimeState == .paused }" in source
    )
    # Only supported precall categories are editable while idle.
    assert "guard canEditAnnotation(category) else {" in annotation
    eligibility = annotation[
        annotation.index("func canEditAnnotation(") : annotation.index(
            "func canOpenAnnotationPane("
        )
    ]
    assert "case .speakers: model.canEditParticipants" in eligibility
    assert (
        "case .name, .context: model.canAnnotate || model.canStagePrecallInfo"
        in eligibility
    )
    assert "default: model.canAnnotate" in eligibility
    assert "annotationPane.close()" in annotation
    assert "showsInactiveAnnotationAlert = true" in annotation
    assert (
        '.alert("Start a recording", isPresented: $showsInactiveAnnotationAlert)'
        in source
    )
    assert 'Text("Annotations are attached to the active recording.")' in source
    assert "|| state == .processing" in source
    # Six controls are fenced on a live session. Five of them (New, Use recalled
    # names, the Name field, the text editor, Delete) go through `editable`, which lets
    # supported precall categories through while idle; the two editor views
    # take it as `enabled:`.
    # Recall stays live-session only.
    busy_disabled = (
        ".disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)"
    )
    editable_disabled = ".disabled(!editable || model.isAnnotationMutationInFlight)"
    assert annotation.count(busy_disabled) == 1
    assert annotation.count(editable_disabled) == 5
    enabled = "enabled: editable && !model.isAnnotationMutationInFlight"
    assert annotation.count(enabled) == 2
    recall_start = annotation.index('Button("Recall") { model.recallSpeakers() }')
    assert busy_disabled in annotation[recall_start : recall_start + 300]
    assert "|| model.isAnnotationMutationInFlight" in annotation
    detail_start = annotation.index("private func annotationDetail")
    detail_end = annotation.index("func canEditAnnotation", detail_start)
    detail = annotation[detail_start:detail_end]
    context_picker = detail.index("if category == .context {")
    editable_gate = detail.index("if editable {")
    editable_content = detail[editable_gate:]
    assert context_picker < editable_gate
    assert "if category.flagsMomentWhenEmpty, isNew {" in editable_content
    assert "let editable = canEditAnnotation(category)" in detail
    assert "ScarecrowAnnotationTextEditor(" in editable_content
    assert 'Button("Delete", role: .destructive)' in editable_content
    assert (
        "Button(isNew && category.flagsMomentWhenEmpty && isEmpty ? "
        '"Flag This Moment" : "Save")' in editable_content
    )

    # Context may open while idle for next-session type and note staging;
    # durable annotation updates remain behind the save-route dispatch.
    assert (
        "(category == .context && model.canStageMeetingType) || "
        "canEditAnnotation(category)" in annotation
    )
    context_picker_body = annotation[
        annotation.index("private var contextMeetingTypeSection") : annotation.index(
            "private func endAnnotationEdit"
        )
    ]
    assert "let canStage = model.canStageMeetingType" in context_picker_body
    assert "enabled: canStage || isRecording" in context_picker_body
    assert "model.stageMeetingType(type)" in context_picker_body
    assert "model.createAnnotation" not in context_picker_body
    assert "model.updateAnnotation" not in context_picker_body
    open_start = annotation.index("func openAnnotationPane(")
    open_end = annotation.index("private func beginNewAnnotation", open_start)
    open_pane = annotation[open_start:open_end]
    assert "beginNewAnnotation(category)" in open_pane
    begin_new = annotation[
        open_end : annotation.index("func selectAnnotation(", open_end)
    ]
    assert "selectedAnnotationID = nil" in begin_new
    save_start = annotation.index("func saveAnnotation(")
    save_end = annotation.index("private var contextMeetingTypeSection", save_start)
    save = annotation[save_start:save_end]
    assert "case .stage:" in save
    assert "model.stagePrecallAnnotation(category, text: text)" in save
    guard = "guard canEditAnnotation(category) else { return }"
    assert save.index(guard) < save.index("model.updateAnnotation(")
    assert save.index(guard) < save.index("model.createAnnotation(")
    assert (
        "if category == .speakers {"
        in annotation[annotation.index("func annotationSaveRoute(") : save_start]
    )
    controls = (
        MAC_DIR / "ViewModels/ScarecrowLocalRecorderViewModel+Controls.swift"
    ).read_text()
    assert (
        "public var canStageMeetingType: Bool {\n        "
        "canStageParticipants && !isStarting" in controls
    )
    assert "guard canStageMeetingType else { return }" in controls


def test_annotation_model_uses_durable_ids_and_append_only_mutations() -> None:
    """The local projection changes only after its matching bridge command succeeds."""
    source = mac_source()
    model_start = source.index("public final class ScarecrowLocalRecorderViewModel")
    model_end = source.index("public struct ScarecrowMacRecordingRow", model_start)
    model = source[model_start:model_end]

    assert "public let id: UUID" in source
    assert '"annotation_id": annotation.id.uuidString' in model
    assert 'try await bridge.send(command: "annotation_update"' in model
    assert 'try await bridge.send(command: "annotation_delete"' in model
    assert '"operation_id": UUID().uuidString' in model
    assert '"source": annotation.source' in model
    assert "savedAnnotations.append(annotation)" in model
    assert "savedAnnotations[index] = updated" in model
    assert "savedAnnotations.removeAll { $0.id == annotation.id }" in model
    assert "transcriptLines = []\n        savedAnnotations = []" in model


def test_annotation_mutations_show_progress_and_disable_every_mutation_control() -> (
    None
):
    """One model-owned busy state fences commands and every pane mutation control."""
    source = mac_source()
    annotation = annotation_section(source)
    model_start = source.index("public final class ScarecrowLocalRecorderViewModel")
    model_end = source.index("public struct ScarecrowMacRecordingRow", model_start)
    model = source[model_start:model_end]

    assert "@Published public internal(set) var isAnnotationMutationInFlight" in model
    assert "@Published public internal(set) var annotationMutationLabel" in model
    # createAnnotation now returns Bool (true when a send began) so staged Participants
    # can tell a refused send from a started one; the busy fence is unchanged.
    assert (
        'guard beginAnnotationMutation(label: "Saving…") else { return false }' in model
    )
    assert 'guard beginAnnotationMutation(label: "Updating…") else { return }' in model
    assert 'guard beginAnnotationMutation(label: "Deleting…") else { return }' in model
    assert model.count("defer { finishAnnotationMutation() }") == 3
    assert "guard !isAnnotationMutationInFlight else { return false }" in model

    progress_start = annotation.index("if let label = model.annotationMutationLabel")
    progress_end = annotation.index("HStack {", progress_start)
    progress = annotation[progress_start:progress_end]
    assert (
        "ScarecrowMotifView(motif: .waitCompact, size: 16, isDecorative: true)"
        in progress
    )
    assert "Text(label)" in progress
    assert 'accessibilityIdentifier("scarecrow.annotation-pane.progress")' in progress
    assert ".accessibilityHidden(true)" not in progress
    motif = (MAC_DIR / "Views/ScarecrowMotifView.swift").read_text()
    assert ".accessibilityHidden(isDecorative)" in motif
    # Five controls fence on `editable` (live session, or Participants while idle);
    # Recall remains live-session only. All six keep the mutation-in-flight fence.
    assert (
        annotation.count(
            ".disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)"
        )
        == 1
    )
    assert (
        annotation.count(".disabled(!editable || model.isAnnotationMutationInFlight)")
        == 5
    )
    assert annotation.count(".disabled(model.isAnnotationMutationInFlight)") >= 3
    assert "|| model.isAnnotationMutationInFlight" in annotation


def test_multiline_annotation_editor_draws_a_field_boundary() -> None:
    """The editor and its placeholder must stand apart from same-styled help text."""
    annotation = annotation_section(mac_source())
    start = annotation.index("ScarecrowAnnotationTextEditor(")
    editor = compact_swift(annotation[start : annotation.index(".disabled(", start)])

    assert ".fill(Color.scarecrowSurface)" in editor
    assert ".strokeBorder(Color.scarecrowControlBorder)" in editor


def test_annotation_names_resolve_to_the_last_and_stale_refusals_refresh() -> None:
    """Duplicate Names and recorder refusals follow the durable projection."""
    model = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMac/ViewModels"
        / "ScarecrowLocalRecorderViewModel+Annotations.swift"
    ).read_text()

    # The Name is single-valued on the last saved Name wherever it is read:
    # the create route, the snapshot projection and the Capture header.
    pinned = 'savedAnnotations.last(where: { $0.command == "name" })'
    assert model.count(pinned) == 3

    # A stale refusal is the recorder saying its durable list moved on, so the
    # recorder's own error is shown and the only repair is a snapshot request.
    update = model[
        model.index("    public func updateAnnotation(") : model.index(
            "    /// Appends a delete event"
        )
    ]
    refusal = update[update.index("} catch {") :]
    assert "Self.isStaleRefusal(error)" in refusal
    assert "annotationNotice = error.localizedDescription" in refusal
    assert "refreshAnnotations()" in refusal
    delete = model[
        model.index("    public func deleteAnnotation(") : model.index(
            "    /// Changes the meeting type"
        )
    ]
    refusal = delete[delete.index("} catch {") :]
    assert "Self.isStaleRefusal(error)" in refusal
    assert "annotationNotice = error.localizedDescription" in refusal
    assert "refreshAnnotations()" in refusal

    # The ID stays a UUID, but the legacy 32-hex spelling names the same note
    # instead of dropping it from the snapshot projection.
    snapshot = model[
        model.index("    func applyAnnotationSnapshot(") : model.index(
            "    public var effectiveSessionName"
        )
    ]
    guard_id = "guard let id = Self.annotationID(from: item.id) else { return nil }"
    assert guard_id in snapshot
    assert "static func annotationID(from value: String) -> UUID?" in model
    assert model.index("annotationID(from value: String)") < model.index(
        "public var effectiveSessionName"
    )
