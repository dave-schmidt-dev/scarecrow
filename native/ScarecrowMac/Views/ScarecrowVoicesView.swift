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

/// Mac-only Voices Settings card. Disabled states stay visible with their reason.
struct ScarecrowVoicesView: View {
    @ObservedObject var model: ScarecrowVoicesViewModel
    /// Historical speaker names offered for import; empty keeps import disabled.
    var historicalEntries: [ScarecrowVoiceImportEntry] = []
    /// Audio source for a reference label; nil keeps Load Audio disabled with its reason shown.
    var clipSource: (String) -> ScarecrowVoiceClipSource? = { _ in nil }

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
            if model.rows.isEmpty, model.isEnabled { note("No saved voices yet.", "empty") }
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
                            Label(hex, systemImage: row.colorHex == hex ? "checkmark.circle.fill" : "circle.fill")
                        }
                    }
                } label: {
                    Circle().fill(Color(voiceHex: row.colorHex)).frame(width: 16, height: 16)
                }
                .menuStyle(.borderlessButton).fixedSize().disabled(!model.canMutate)
                .accessibilityLabel("Color for \(row.name)")
                .accessibilityIdentifier(ScarecrowVoicesID.color(row.label))
                TextField("Speaker name", text: Binding(
                    get: { model.nameDraft(for: row.label, savedName: row.name) },
                    set: { model.setNameDraft(label: row.label, value: $0) }))
                    .textFieldStyle(.roundedBorder).disabled(!model.isEnabled)
                    .onSubmit {
                        let draft = model.nameDraft(for: row.label, savedName: row.name)
                        Task { await model.rename(label: row.label, to: draft) }
                    }
                    .accessibilityIdentifier(ScarecrowVoicesID.name(row.label))
            }
            Text(model.statusText(for: row)).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("scarecrow.voices.\(row.label).status")
            if row.reference != nil { referenceControls(row) }
        }
    }

    private func referenceControls(_ row: ScarecrowVoiceRow) -> some View {
        let reason = model.playbackDisabledReason(for: row.label)
        let targets = model.library?.labels.filter { $0 != row.label && model.library?.references[$0] == nil } ?? []
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button { model.play(label: row.label) } label: { Label("Play", systemImage: "play.fill") }
                    .buttonStyle(ScarecrowMacActionButtonStyle()).disabled(reason != nil || !model.isEnabled)
                    .accessibilityIdentifier(ScarecrowVoicesID.play(row.label))
                Button { if let source = clipSource(row.label) { Task { await model.loadClip(label: row.label, source: source) } } }
                    label: { Label("Load Audio", systemImage: "arrow.down.circle") }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(!model.canMutate || clipSource(row.label) == nil)
                    .accessibilityIdentifier(ScarecrowVoicesID.load(row.label))
                Menu("Move To") {
                    ForEach(targets, id: \.self) { target in
                        Button(model.library?.names[target] ?? target) {
                            model.requestReassign(label: row.label, target: target)
                        }
                    }
                }
                .disabled(!model.canMutate || targets.isEmpty)
                .accessibilityIdentifier(ScarecrowVoicesID.reassign(row.label))
                Button("Remove", role: .destructive) { model.requestRemoval(label: row.label) }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive)).disabled(!model.canMutate)
                    .accessibilityIdentifier(ScarecrowVoicesID.remove(row.label))
            }
            if model.isEnabled, clipSource(row.label) == nil { note("Reference audio source unavailable.", "\(row.label).loadReason") }
            if let reason, model.isEnabled { note("Playback unavailable: \(reason)", "\(row.label).playReason") }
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
                Button("Preview Historical Names…") { Task { await model.previewImport(historicalEntries) } }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(!model.canMutate || historicalEntries.isEmpty)
                    .accessibilityIdentifier(ScarecrowVoicesID.importPreview)
                if historicalEntries.isEmpty, model.isEnabled { note("No historical names to import.", "import.empty") }
            }
        }
    }
}

/// Owns the model so the Settings screen only composes it; absent capability shows the disabled card.
struct ScarecrowVoicesSettingsHost: View {
    @StateObject private var model: ScarecrowVoicesViewModel
    @StateObject private var peopleModel: ScarecrowPeopleViewModel
    @StateObject private var managementModel: ScarecrowVoiceManagementViewModel
    private let voicesAvailable: Bool
    private let peopleAvailable: Bool
    private let managementAvailable: Bool

    init(bridge: any ScarecrowBridgeServing, capabilities: Set<String>, realWireReceipt: String? = nil) {
        voicesAvailable = capabilities.contains(ScarecrowMacSettingsSibling.voices.requiredCapability)
        peopleAvailable = ScarecrowPeopleCapability.isAvailable(in: capabilities)
        managementAvailable = ScarecrowVoiceReferenceManagementCapability.isAvailable(in: capabilities)
        let client = ScarecrowVoiceClient(transport: bridge)
        _model = StateObject(wrappedValue: ScarecrowVoicesViewModel(
            client: client, realWireReceipt: realWireReceipt))
        _peopleModel = StateObject(wrappedValue: ScarecrowPeopleViewModel(client: client))
        _managementModel = StateObject(wrappedValue: ScarecrowVoiceManagementViewModel(
            client: client, realWireReceipt: realWireReceipt))
    }

    var body: some View {
        ScarecrowSessionCard {
            if voicesAvailable || peopleAvailable {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
                    if voicesAvailable {
                        ScarecrowVoicesView(model: model)
                    }
                    if voicesAvailable && peopleAvailable {
                        Divider()
                    }
                    if peopleAvailable {
                        ScarecrowPeopleSectionView(
                            model: peopleModel,
                            managementModel: managementAvailable ? managementModel : nil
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
