import ScarecrowShared
import SwiftUI

struct ScarecrowRecordingDefaultsSettingsCard: View {
    @ObservedObject private var model: ScarecrowLocalRecorderViewModel
    @State private var micRows: ScarecrowParticipantRows
    @State private var savedMicNames: [String]
    @State private var savedPersonNames: [String] = []
    @State private var micIdentityDraft: String
    @State private var savedMicIdentity: String
    @State private var micSaveError: String?
    @State private var meetingTypeDraft: ScarecrowMeetingType
    @State private var savedMeetingType: ScarecrowMeetingType
    @State private var automaticTitles: Bool
    @State private var automaticReports: Bool
    @State private var automaticReportTemplateID: String
    @State private var automaticReportTemplates: [ScarecrowReportTemplate] = []
    @State private var isLoadingReportTemplates = false
    @State private var reportTemplateLoadFailed = false
    @State private var didRestoreMicDraft = false
    @State private var didRestoreMicIdentityDraft = false
    @State private var didRestoreMeetingTypeDraft = false
    @SceneStorage("scarecrow.settings.recordingDefaults.micDraft") private var micDraftRestoration = ""
    @SceneStorage("scarecrow.settings.recordingDefaults.micError") private var micErrorRestoration = ""
    @SceneStorage("scarecrow.settings.recordingDefaults.micIdentityDraft")
    private var micIdentityDraftRestoration = ""
    @SceneStorage("scarecrow.settings.recordingDefaults.meetingTypeDraft")
    private var meetingTypeDraftRestoration = ""

    init(model: ScarecrowLocalRecorderViewModel) {
        self.model = model
        _automaticTitles = State(initialValue: model.recordingDefaultsStore.automaticTitles)
        _automaticReports = State(initialValue: model.recordingDefaultsStore.automaticReports)
        _automaticReportTemplateID = State(initialValue: model.recordingDefaultsStore.automaticReportTemplate)
        let names = model.defaultMicSpeakers
        _micRows = State(initialValue: Self.rows(for: names))
        _savedMicNames = State(initialValue: names)
        _micIdentityDraft = State(initialValue: model.defaultMicSpeakerIdentity ?? "")
        _savedMicIdentity = State(initialValue: model.defaultMicSpeakerIdentity ?? "")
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

    private var hasUnsavedMicSectionChanges: Bool {
        hasUnsavedMicChanges || micIdentityDraft != savedMicIdentity
    }

    private var canClearMicSection: Bool {
        !model.defaultMicSpeakers.isEmpty || !draftMicNames.isEmpty
            || !savedMicIdentity.isEmpty || !micIdentityDraft.isEmpty
    }

    private func labelWithInfo(_ title: String, message: String, identifier: String) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text(title)
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            ScarecrowSettingsInfoButton(subject: title, message: message, identifier: identifier)
        }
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

                ScarecrowSettingsInfoToggle(
                    title: "Automatically title completed recordings",
                    isOn: $automaticTitles,
                    message: ScarecrowSettingsHelp.automaticTitles,
                    identifier: "scarecrow.settings.recordingDefaults.automaticTitles")
                    .onChange(of: automaticTitles) { _, enabled in model.recordingDefaultsStore.saveAutomaticTitles(enabled) }
                ScarecrowSettingsInfoToggle(
                    title: "Automatically generate Markdown reports",
                    isOn: $automaticReports,
                    message: "When transcript and speaker decisions are resolved, locally generate a structured Markdown report.",
                    identifier: "scarecrow.settings.recordingDefaults.automaticReports")
                    .onChange(of: automaticReports) { _, enabled in model.recordingDefaultsStore.saveAutomaticReports(enabled) }
                if automaticReports {
                    if !automaticReportTemplates.isEmpty {
                        Picker("Report template", selection: $automaticReportTemplateID) {
                            ForEach(automaticReportTemplates) { template in
                                Text(template.label).tag(template.id)
                            }
                        }
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.automaticReportTemplate")
                        .onChange(of: automaticReportTemplateID) { _, templateID in
                            model.recordingDefaultsStore.saveAutomaticReportTemplate(templateID)
                        }
                    } else if isLoadingReportTemplates {
                        Text("Loading report templates…")
                            .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    } else {
                        HStack(spacing: ScarecrowDesign.Spacing.s) {
                            Text(reportTemplateLoadFailed ? "Report templates could not be loaded." : "Connect to choose a report template.")
                                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                            Button("Retry") { Task { await loadAutomaticReportTemplates() } }
                                .disabled(isLoadingReportTemplates)
                                .accessibilityIdentifier("scarecrow.settings.recordingDefaults.automaticReportTemplate.retry")
                        }
                    }
                }
                if model.supportsPriorContext {
                    ScarecrowPriorContextSettingsToggle()
                }
                Divider().overlay(Color.scarecrowBorder)

                // One microphone section: the name for unmatched Mic audio,
                // then the older voice-match tie-break list, saved together.
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    labelWithInfo("Usually at the microphone",
                                  message: ScarecrowSettingsHelp.micIdentity,
                                  identifier: "scarecrow.settings.recordingDefaults.micIdentity.info")
                    HStack {
                        TextField("Name", text: $micIdentityDraft)
                            .textFieldStyle(.roundedBorder)
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.micIdentity")
                        if !savedPersonNames.isEmpty {
                            Menu("Saved people") {
                                ForEach(savedPersonNames, id: \.self) { name in
                                    Button(name) { micIdentityDraft = name }
                                }
                            }
                            .fixedSize()
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.savedPeople")
                        }
                    }

                    labelWithInfo("Preferred when voices match equally",
                                  message: ScarecrowSettingsHelp.micTieBreak,
                                  identifier: "scarecrow.settings.recordingDefaults.micTieBreak.info")
                    ScarecrowParticipantRowsEditor(
                        rows: $micRows,
                        enabled: true,
                        fixedSide: .mic
                    )

                    Text(savedMicDescription)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.settings.recordingDefaults.savedMicNames")
                    if hasUnsavedMicSectionChanges {
                        Text("Unsaved microphone changes")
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
                        Button("Save") { saveMicSection() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                            .disabled(!hasUnsavedMicSectionChanges)
                            .accessibilityIdentifier("scarecrow.settings.recordingDefaults.saveMic")
                        Button("Clear") { clearMicSection() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .disabled(!canClearMicSection)
                            .accessibilityLabel("Clear microphone defaults")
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
        .task(id: ScarecrowPeopleCapability.isAvailable(in: model.capabilities)) {
            savedPersonNames = []
            guard ScarecrowPeopleCapability.isAvailable(in: model.capabilities) else { return }
            let client = ScarecrowVoiceClient(transport: model.bridge)
            guard let result = try? await client.listPeople(), !Task.isCancelled else { return }
            savedPersonNames = Set(result.people.map(\.preferredName)).sorted {
                $0.localizedStandardCompare($1) == .orderedAscending
            }
        }
        .onAppear(perform: restoreMicDraft)
        .onAppear(perform: restoreMicIdentityDraft)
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
        .onChange(of: micIdentityDraft) { _, name in
            micIdentityDraftRestoration = name == savedMicIdentity ? "" : "draft:\(name)"
        }
        .onChange(of: model.defaultMicSpeakers) { _, names in
            guard draftMicNames == savedMicNames else { return }
            savedMicNames = names
            micRows = Self.rows(for: names)
            micSaveError = nil
            micErrorRestoration = ""
        }
        .onChange(of: model.defaultMicSpeakerIdentity) { _, name in
            guard micIdentityDraft == savedMicIdentity else { return }
            micIdentityDraft = name ?? ""
            savedMicIdentity = micIdentityDraft
            micIdentityDraftRestoration = ""
        }
        .onChange(of: model.defaultMeetingType) { _, type in
            guard meetingTypeDraft == savedMeetingType else { return }
            meetingTypeDraft = type
            savedMeetingType = type
            meetingTypeDraftRestoration = ""
        }
        .task { await loadAutomaticReportTemplates() }
    }

    @MainActor
    private func loadAutomaticReportTemplates() async {
        guard !isLoadingReportTemplates else { return }
        isLoadingReportTemplates = true
        defer { isLoadingReportTemplates = false }
        let requestID = UUID().uuidString
        do {
            let response = try await model.bridge.sendDocumentCommand(
                name: "recording_report_templates", payload: [:], requestID: requestID)
            guard response.requestID == requestID,
                  response.command == "recording_report_templates", response.ok else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let templates = try ScarecrowRecordingReportViewModel.decodeTemplates(response.payloadDictionary)
            automaticReportTemplates = templates
            reportTemplateLoadFailed = false
            if !templates.contains(where: { $0.id == automaticReportTemplateID }),
               let selected = templates.first(where: { $0.id == "meeting-report" }) ?? templates.first {
                automaticReportTemplateID = selected.id
                model.recordingDefaultsStore.saveAutomaticReportTemplate(selected.id)
            }
        } catch {
            reportTemplateLoadFailed = true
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
        let name = savedMicIdentity.isEmpty ? "named automatically" : savedMicIdentity
        let preferred = model.defaultMicSpeakers.isEmpty
            ? "none" : model.defaultMicSpeakers.joined(separator: ", ")
        return "Saved: microphone \(name) · preferred \(preferred)"
    }

    /// Saves both microphone defaults with one action; a failure keeps every draft.
    private func saveMicSection() {
        do {
            if micIdentityDraft != savedMicIdentity {
                let trimmed = micIdentityDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                try model.saveDefaultMicSpeakerIdentity(trimmed.isEmpty ? nil : micIdentityDraft)
                micIdentityDraft = model.defaultMicSpeakerIdentity ?? ""
                savedMicIdentity = micIdentityDraft
                micIdentityDraftRestoration = ""
            }
            if hasUnsavedMicChanges {
                try model.saveDefaultMicSpeakers(draftMicNames)
                savedMicNames = model.defaultMicSpeakers
                micRows = Self.rows(for: savedMicNames)
                micDraftRestoration = ""
            }
            micSaveError = nil
            micErrorRestoration = ""
        } catch {
            micSaveError = error.localizedDescription
            micErrorRestoration = error.localizedDescription
        }
    }

    private func clearMicSection() {
        do {
            try model.saveDefaultMicSpeakerIdentity(nil)
            micIdentityDraft = ""
            savedMicIdentity = ""
            micIdentityDraftRestoration = ""
            try model.saveDefaultMicSpeakers([])
            savedMicNames = model.defaultMicSpeakers
            micRows = Self.rows(for: savedMicNames)
            micDraftRestoration = ""
            micSaveError = nil
            micErrorRestoration = ""
        } catch {
            micSaveError = error.localizedDescription
            micErrorRestoration = error.localizedDescription
        }
    }

    private func restoreMicIdentityDraft() {
        guard !didRestoreMicIdentityDraft else { return }
        didRestoreMicIdentityDraft = true
        guard micIdentityDraftRestoration.hasPrefix("draft:") else { return }
        let name = String(micIdentityDraftRestoration.dropFirst("draft:".count))
        guard name != (model.defaultMicSpeakerIdentity ?? "") else {
            micIdentityDraftRestoration = ""
            return
        }
        micIdentityDraft = name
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
