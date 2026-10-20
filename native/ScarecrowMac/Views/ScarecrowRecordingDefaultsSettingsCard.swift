import ScarecrowShared
import SwiftUI

struct ScarecrowRecordingDefaultsSettingsCard: View {
    @ObservedObject private var model: ScarecrowLocalRecorderViewModel
    @State private var micRows: ScarecrowParticipantRows
    @State private var savedMicNames: [String]
    @State private var micSaveError: String?
    @State private var meetingTypeDraft: ScarecrowMeetingType
    @State private var savedMeetingType: ScarecrowMeetingType
    @State private var automaticTitles: Bool
    @State private var didRestoreMicDraft = false
    @State private var didRestoreMeetingTypeDraft = false
    @SceneStorage("scarecrow.settings.recordingDefaults.micDraft") private var micDraftRestoration = ""
    @SceneStorage("scarecrow.settings.recordingDefaults.micError") private var micErrorRestoration = ""
    @SceneStorage("scarecrow.settings.recordingDefaults.meetingTypeDraft")
    private var meetingTypeDraftRestoration = ""

    init(model: ScarecrowLocalRecorderViewModel) {
        self.model = model
        _automaticTitles = State(initialValue: model.recordingDefaultsStore.automaticTitles)
        let names = model.defaultMicSpeakers
        _micRows = State(initialValue: Self.rows(for: names))
        _savedMicNames = State(initialValue: names)
        _meetingTypeDraft = State(initialValue: model.defaultMeetingType)
        _savedMeetingType = State(initialValue: model.defaultMeetingType)
    }

    private var draftMicNames: [String] {
        micRows.rows.map { ScarecrowParticipantRows.canonicalName($0.name) }
            .filter { !$0.isEmpty }
    }

    private var hasUnsavedMicChanges: Bool {
        draftMicNames != savedMicNames
    }

    private var canClearMicNames: Bool {
        !model.defaultMicSpeakers.isEmpty || !draftMicNames.isEmpty
    }

    var body: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                title
                Text("These defaults apply to new recordings. Capture’s Context panel can override the meeting type for one recording.")
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)

                ScarecrowEnrichmentSettingsSection(model: model.enrichmentConfiguration)
                Divider().overlay(Color.scarecrowBorder)

                Toggle("Automatically title completed recordings", isOn: $automaticTitles)
                    .accessibilityIdentifier("scarecrow.settings.recordingDefaults.automaticTitles")
                    .onChange(of: automaticTitles) { _, enabled in model.recordingDefaultsStore.saveAutomaticTitles(enabled) }
                Text("Uses the selected local model. Manual titles are always kept.")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                if model.supportsPriorContext {
                    Divider().overlay(Color.scarecrowBorder)
                    ScarecrowPriorContextSettingsToggle()
                }
                Divider().overlay(Color.scarecrowBorder)

                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    Text("Default mic speakers")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text("Prefers these people when saved voice profiles match equally well. Scarecrow still detects other speakers.")
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(savedMicDescription)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.savedMicNames")

                    ScarecrowParticipantRowsEditor(
                        rows: $micRows,
                        enabled: true,
                        fixedSide: .mic
                    )

                    if hasUnsavedMicChanges {
                        Text("Unsaved mic-speaker changes")
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.micDraftStatus")
                    }
                    if let micSaveError {
                        Text(micSaveError)
                            .scarecrowFont(.callout)
                            .foregroundStyle(Color.scarecrowError)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.micError")
                    }

                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Button("Save") { saveMicNames() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                            .disabled(!hasUnsavedMicChanges)
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.saveMic")
                        Button("Clear") { clearMicNames() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .disabled(!canClearMicNames)
                            .accessibilityLabel("Clear saved mic speakers")
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.clearMic")
                    }
                }

                Divider().overlay(Color.scarecrowBorder)

                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    Text("Default meeting type")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text("Choose the summary focus for future recordings.")
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    ScarecrowMeetingTypePicker(
                        selection: meetingTypeDraft,
                        enabled: true,
                        identifierPrefix: "scarecrow.settings.recordingDefaults.meetingType",
                        accessibilityLabel: "Default meeting type"
                    ) { type in
                        meetingTypeDraft = type
                    }
                    Text(meetingTypeDraft == savedMeetingType
                        ? "Saved default: \(model.defaultMeetingType.title)"
                        : "Saved default: \(model.defaultMeetingType.title) · Unsaved change")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.meetingTypeDraftStatus")
                    Text(meetingTypeDraft.summaryFocusHint)
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.meetingTypeHint")
                    Button("Save") { saveMeetingType() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .disabled(meetingTypeDraft == savedMeetingType)
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.saveMeetingType")
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.recordingDefaults")
        .onAppear(perform: restoreMicDraft)
        .onAppear(perform: restoreMeetingTypeDraft)
        .onChange(of: micRows.note) { _, note in
            guard draftMicNames != savedMicNames else {
                micDraftRestoration = ""
                return
            }
            micDraftRestoration = "draft:\(note)"
        }
        .onChange(of: meetingTypeDraft) { _, type in
            meetingTypeDraftRestoration = type == savedMeetingType ? "" : type.rawValue
        }
        .onChange(of: model.defaultMicSpeakers) { _, names in
            guard draftMicNames == savedMicNames else { return }
            savedMicNames = names
            micRows = Self.rows(for: names)
            micSaveError = nil
            micErrorRestoration = ""
        }
        .onChange(of: model.defaultMeetingType) { _, type in
            guard meetingTypeDraft == savedMeetingType else { return }
            meetingTypeDraft = type
            savedMeetingType = type
            meetingTypeDraftRestoration = ""
        }
    }

    private var title: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "record.circle")
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text("Recording defaults")
                .scarecrowFont(ScarecrowFont.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityAddTraits(.isHeader)
        }
    }

    private var savedMicDescription: String {
        model.defaultMicSpeakers.isEmpty
            ? "Saved default: none"
            : "Saved default: \(model.defaultMicSpeakers.joined(separator: ", "))"
    }

    private func saveMicNames() {
        do {
            try model.saveDefaultMicSpeakers(draftMicNames)
            savedMicNames = model.defaultMicSpeakers
            micRows = Self.rows(for: savedMicNames)
            micSaveError = nil
            micErrorRestoration = ""
            micDraftRestoration = ""
        } catch {
            micSaveError = error.localizedDescription
            micErrorRestoration = error.localizedDescription
        }
    }

    private func clearMicNames() {
        do {
            try model.saveDefaultMicSpeakers([])
            savedMicNames = model.defaultMicSpeakers
            micRows = Self.rows(for: savedMicNames)
            micSaveError = nil
            micErrorRestoration = ""
            micDraftRestoration = ""
        } catch {
            micSaveError = error.localizedDescription
            micErrorRestoration = error.localizedDescription
        }
    }

    private func restoreMicDraft() {
        guard !didRestoreMicDraft else { return }
        didRestoreMicDraft = true
        micSaveError = micErrorRestoration.isEmpty ? nil : micErrorRestoration
        guard micDraftRestoration.hasPrefix("draft:") else { return }
        let note = String(micDraftRestoration.dropFirst("draft:".count))
        let names = ScarecrowParticipantRows.parse(note)
            .filter { $0.side == .mic }
            .map(\.name)
        guard names != model.defaultMicSpeakers else {
            micDraftRestoration = ""
            return
        }
        micRows = Self.rows(for: names)
    }

    private func restoreMeetingTypeDraft() {
        guard !didRestoreMeetingTypeDraft else { return }
        didRestoreMeetingTypeDraft = true
        guard let type = ScarecrowMeetingType(rawValue: meetingTypeDraftRestoration) else {
            meetingTypeDraftRestoration = ""
            return
        }
        guard type != model.defaultMeetingType else {
            meetingTypeDraftRestoration = ""
            return
        }
        meetingTypeDraft = type
    }

    private func saveMeetingType() {
        model.setDefaultMeetingType(meetingTypeDraft)
        savedMeetingType = model.defaultMeetingType
        meetingTypeDraftRestoration = ""
    }

    private static func rows(for names: [String]) -> ScarecrowParticipantRows {
        ScarecrowParticipantRows(rows: names.isEmpty
            ? [ScarecrowParticipantRow(side: .mic)]
            : names.map { ScarecrowParticipantRow(name: $0, side: .mic) })
    }
}

struct ScarecrowMeetingTypePicker: View {
    let selection: ScarecrowMeetingType?
    let enabled: Bool
    let identifierPrefix: String
    let accessibilityLabel: String
    let onSelect: (ScarecrowMeetingType) -> Void

    var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ForEach(ScarecrowMeetingType.allCases) { type in
                Button(type.title) { onSelect(type) }
                    .buttonStyle(ScarecrowMacActionButtonStyle(
                        emphasis: selection == type ? .prominent : .standard
                    ))
                    .disabled(!enabled)
                    .accessibilityAddTraits(selection == type ? [.isSelected] : [])
                    .accessibilityIdentifier("\(identifierPrefix).\(type.rawValue)")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel(accessibilityLabel)
        .accessibilityIdentifier(identifierPrefix)
    }
}

extension ScarecrowMeetingType {
    var summaryFocusHint: String {
        switch self {
        case .general:
            "General keeps the summary flexible across topics."
        case .classSession:
            "Class prioritizes tests, homework, terms, and study resources."
        case .work:
            "Work prioritizes decisions, tasks, owners, deadlines, and coordination."
        }
    }
}
