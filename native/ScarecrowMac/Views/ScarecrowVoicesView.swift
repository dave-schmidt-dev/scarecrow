import SwiftUI
import ScarecrowShared

private extension Color {
    /// Identity colors arrive as `#rrggbb`; anything else falls back to the muted text color.
    init(voiceHex hex: String?) {
        guard let hex, hex.count == 7, hex.hasPrefix("#"), let value = UInt32(hex.dropFirst(), radix: 16) else {
            self = .scarecrowTextMuted
            return
        }
        self.init(red: Double((value >> 16) & 0xff) / 255, green: Double((value >> 8) & 0xff) / 255,
                  blue: Double(value & 0xff) / 255)
    }
}

/// Mac-only Voices Settings card. Actions appear when their required inputs exist.
struct ScarecrowVoicesView: View {
    @ObservedObject var model: ScarecrowVoicesViewModel
    /// Historical speaker names offered for import; an empty list hides Preview.
    var historicalEntries: [ScarecrowVoiceImportEntry] = []
    /// Audio source for a reference label; nil hides Load Audio and explains its availability.
    var clipSource: (String) -> ScarecrowVoiceClipSource? = { _ in nil }
    /// False when the surrounding Voices & People task already lists saved people.
    /// A "No saved voices yet" line beside those people would contradict the task.
    var showsEmptySummary: Bool = true
    /// Managed People owns the editable preferred name; the legacy name stays readable here.
    var managesPeople: Bool = false

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Image(systemName: ScarecrowMacSettingsSibling.voices.symbolName)
                    .foregroundStyle(Color.scarecrowAccent).accessibilityHidden(true)
                Text(ScarecrowMacSettingsSibling.voices.title)
                    .scarecrowFont(ScarecrowFont.section).foregroundStyle(Color.scarecrowTextPrimary)
                if model.isBusy { ScarecrowMotifView(motif: .waitCompact, size: 16, isDecorative: true) }
            }
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.isHeader)
            if model.library != nil, !model.isEnabled { note(ScarecrowVoicesViewModel.disabledNotice, "disabled") }
            Toggle("Remember voices after I confirm a name", isOn: Binding(
                get: { model.rememberOn }, set: { value in Task { await model.setRemember(value) } }))
                .toggleStyle(.switch).disabled(!model.canMutate)
                .accessibilityIdentifier(ScarecrowVoicesID.remember)
            if model.rows.isEmpty, model.isEnabled, showsEmptySummary {
                note("No saved voices yet.", "empty")
            }
            ForEach(model.rows) { row in identityRow(row) }
            if !model.tentativeRows.isEmpty { tentativeSection }
            importSection
            if let notice = model.notice {
                Text(notice).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.voices.notice")
            }
        }
        .task { await model.refresh() }
        .confirmationDialog("Remove this voice reference?", isPresented: Binding(
            get: { model.pendingRemoval != nil }, set: { if !$0 { model.cancelPending() } })) {
            Button("Remove Reference", role: .destructive) { Task { await model.confirmRemoval() } }
            Button("Cancel", role: .cancel) { model.cancelPending() }
        } message: { Text(ScarecrowVoicesViewModel.removalNotice) }
        .confirmationDialog("Move this voice reference?", isPresented: Binding(
            get: { model.pendingReassign != nil }, set: { if !$0 { model.cancelPending() } })) {
            Button("Move Reference") { Task { await model.confirmReassign() } }
            Button("Cancel", role: .cancel) { model.cancelPending() }
        } message: { Text("Only this reference changes identity. Past recordings keep their names.") }
    }

    private func note(_ text: String, _ id: String) -> some View {
        Text(text).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier("scarecrow.voices.\(id)")
    }

    private func identityRow(_ row: ScarecrowVoiceRow) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Menu {
                    ForEach(ScarecrowMacSettings.identityColors, id: \.self) { hex in
                        Button { Task { await model.setColor(label: row.label, hex: hex) } } label: {
                            Label {
                                Text(Self.colorName(for: hex))
                            } icon: {
                                Circle().fill(Color(voiceHex: hex)).frame(width: 12, height: 12)
                                    .overlay {
                                        if row.colorHex == hex {
                                            Image(systemName: "checkmark")
                                                .font(.system(size: 8, weight: .bold))
                                                .foregroundStyle(Color.scarecrowBackground)
                                        }
                                    }
                            }
                        }
                    }
                } label: {
                    Circle().fill(Color(voiceHex: row.colorHex)).frame(width: 16, height: 16)
                }
                .menuStyle(.borderlessButton).fixedSize().disabled(!model.canMutate)
                .accessibilityLabel("\(Self.colorName(for: row.colorHex)) color for \(row.name)")
                .accessibilityIdentifier(ScarecrowVoicesID.color(row.label))
                if managesPeople {
                    Text(row.name).scarecrowFont(ScarecrowFont.label)
                        .accessibilityIdentifier("scarecrow.voices.\(row.label).display-name")
                } else {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        TextField("Speaker name", text: Binding(
                            get: { model.nameDraft(for: row.label, savedName: row.name) },
                            set: { model.setNameDraft(label: row.label, value: $0) }))
                            .textFieldStyle(.roundedBorder).disabled(!model.isEnabled)
                            .onSubmit {
                                let draft = model.nameDraft(for: row.label, savedName: row.name)
                                Task { await model.rename(label: row.label, to: draft) }
                            }
                            .accessibilityIdentifier(ScarecrowVoicesID.name(row.label))
                        if let draft = model.nameDrafts[row.label], draft != row.name {
                            Text("Unsaved name")
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowWarning)
                                .accessibilityIdentifier("scarecrow.voices.\(row.label).unsaved")
                        }
                    }
                }
            }
            Text(Self.statusText(for: row)).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("scarecrow.voices.\(row.label).status")
            if row.reference != nil { referenceControls(row) }
        }
    }

    private func referenceControls(_ row: ScarecrowVoiceRow) -> some View {
        let source = clipSource(row.label)
        let reason = model.playbackDisabledReason(for: row.label)
        let targets = model.library?.labels.filter { $0 != row.label && model.library?.references[$0] == nil } ?? []
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                if reason == nil, model.isEnabled {
                    Button { model.play(label: row.label) } label: { Label("Play", systemImage: "play.fill") }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .accessibilityIdentifier(ScarecrowVoicesID.play(row.label))
                }
                if let source {
                    Button { Task { await model.loadClip(label: row.label, source: source) } }
                        label: { Label("Load Audio", systemImage: "arrow.down.circle") }
                        .buttonStyle(ScarecrowMacActionButtonStyle()).disabled(!model.canMutate)
                        .accessibilityIdentifier(ScarecrowVoicesID.load(row.label))
                }
                if !targets.isEmpty {
                    Menu("Move To") {
                        ForEach(targets, id: \.self) { target in
                            Button(model.library?.names[target] ?? target) {
                                model.requestReassign(label: row.label, target: target)
                            }
                        }
                    }
                    .disabled(!model.canMutate)
                    .accessibilityIdentifier(ScarecrowVoicesID.reassign(row.label))
                }
                Button("Remove", role: .destructive) { model.requestRemoval(label: row.label) }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive)).disabled(!model.canMutate)
                    .accessibilityIdentifier(ScarecrowVoicesID.remove(row.label))
            }
            if model.isEnabled, source == nil {
                note("Audio actions are unavailable for this saved sample.", "\(row.label).audioUnavailable")
            } else if let reason, model.isEnabled {
                let message = reason == ScarecrowVoicesViewModel.noClipReason
                    ? "Load the saved audio before playing it."
                    : "Playback is unavailable for this saved sample."
                note(message, "\(row.label).playReason")
            }
        }
    }

    static func statusText(for row: ScarecrowVoiceRow) -> String {
        guard let reference = row.reference else { return "Name only · no voice sample saved" }
        if reference.isPending { return "Waiting for review before matching" }
        if reference.isUsedForMatching { return "Ready for voice matching" }
        return "Saved for history only"
    }

    static func colorName(for hex: String?) -> String {
        guard let hex else { return "Gray" }
        switch hex {
        case ScarecrowDesign.Colors.accentHex: return "Gold"
        case ScarecrowDesign.Colors.infoHex: return "Blue"
        case ScarecrowDesign.Colors.successHex: return "Green"
        case ScarecrowDesign.Colors.warningHex: return "Orange"
        case ScarecrowDesign.Colors.recordingHex: return "Coral"
        case ScarecrowDesign.Colors.accentStrongHex: return "Light gold"
        default: return "Custom"
        }
    }

    private var tentativeSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Tentative review").scarecrowFont(ScarecrowFont.label).foregroundStyle(Color.scarecrowTextMuted)
            ForEach(model.tentativeRows) { row in
                let reason = model.confirmDisabledReason(for: row.label)
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Confirm \(row.name)") { Task { await model.confirmTentative(label: row.label) } }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent)).disabled(reason != nil)
                        .accessibilityIdentifier(ScarecrowVoicesID.confirm(row.label))
                    if let reason { Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                        .fixedSize(horizontal: false, vertical: true) }
                }
            }
        }
        .accessibilityElement(children: .contain).accessibilityIdentifier("scarecrow.voices.tentative")
    }

    private var importSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let plan = model.importPlan {
                note("Import \(plan.add.count) new names; \(plan.conflicts.count) conflicting names stay unchanged.",
                     "import.plan")
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Import Names") { Task { await model.confirmImport() } }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .disabled(!model.canMutate || plan.add.isEmpty)
                        .accessibilityIdentifier("scarecrow.voices.import.confirm")
                    Button("Cancel") { model.cancelImport() }.buttonStyle(ScarecrowMacActionButtonStyle())
                }
            } else {
                if !historicalEntries.isEmpty {
                    Button("Preview Historical Names…") { Task { await model.previewImport(historicalEntries) } }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(!model.canMutate)
                        .accessibilityIdentifier(ScarecrowVoicesID.importPreview)
                }
            }
        }
    }
}

/// Owns stable voice models and composes only the runtime capabilities in Settings.
struct ScarecrowVoicesSettingsHost: View {
    @ObservedObject private var voices: ScarecrowVoicesViewModel
    @ObservedObject private var people: ScarecrowPeopleViewModel
    private let management: ScarecrowVoiceManagementViewModel
    private let capabilities: Set<String>
    private let onOpenSourceRecording: ((String) -> Void)?
    private let onOpenRecordings: (() -> Void)?

    init(models: ScarecrowSettingsVoiceModels, capabilities: Set<String>, onOpenRecordings: (() -> Void)? = nil,
         onOpenSourceRecording: ((String) -> Void)? = nil) {
        self.onOpenSourceRecording = onOpenSourceRecording
        self.onOpenRecordings = onOpenRecordings
        _voices = ObservedObject(wrappedValue: models.voices)
        _people = ObservedObject(wrappedValue: models.people)
        management = models.management
        self.capabilities = capabilities
    }

    /// Isolated-mount convenience. Production Settings passes one long-lived
    /// `ScarecrowSettingsVoiceModels` so drafts survive task changes; this init
    /// builds a fresh owner for render and card fixtures.
    init(bridge: any ScarecrowBridgeServing, capabilities: Set<String>,
         realWireReceipt: String? = nil) {
        self.init(
            models: ScarecrowSettingsVoiceModels(
                bridge: bridge, realWireReceipt: realWireReceipt),
            capabilities: capabilities)
    }

    private var voicesAvailable: Bool {
        capabilities.contains(ScarecrowMacSettingsSibling.voices.requiredCapability)
    }
    private var peopleAvailable: Bool {
        ScarecrowPeopleCapability.isAvailable(in: capabilities)
    }
    private var managementAvailable: Bool {
        ScarecrowVoiceReferenceManagementCapability.isAvailable(in: capabilities)
    }

    var body: some View {
        ScarecrowSessionCard {
            if voicesAvailable || peopleAvailable {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
                    if voicesAvailable {
                        ScarecrowVoicesView(
                            model: voices,
                            showsEmptySummary: people.people.isEmpty && !people.isBusy,
                            managesPeople: peopleAvailable)
                    }
                    if voicesAvailable && peopleAvailable {
                        Divider()
                    }
                    if peopleAvailable {
                        ScarecrowPeopleSectionView(
                            model: people,
                            managementModel: managementAvailable ? management : nil,
                            onOpenRecordings: onOpenRecordings,
                            onOpenSourceRecording: onOpenSourceRecording
                        )
                    }
                }
            } else {
                Text("Voices is unavailable until the speech runtime offers it.")
                    .scarecrowFont(ScarecrowFont.body).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.voices.unavailable")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowMacSettingsSibling.voices.pageIdentifier)
    }
}
