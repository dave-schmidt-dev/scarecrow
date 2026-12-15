import AppKit
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// The pane's top anchor. Switching tasks returns one pane to its first row.
    static let settingsPaneTopID = "scarecrow.settings.pane.top"

    /// The persisted task resolved to a real section.
    var settingsSection: ScarecrowSettingsSection {
        ScarecrowSettingsSection.resolve(settingsSectionRawValue)
    }

    var settingsSectionBinding: Binding<ScarecrowSettingsSection> {
        Binding(
            get: { ScarecrowSettingsSection.resolve(settingsSectionRawValue) },
            set: { settingsSectionRawValue = $0.rawValue })
    }

    /// One persistent task selector above one readable content pane.
    ///
    /// The selector sits outside the content scroll view so it stays reachable
    /// from any scroll position. Only the selected task's card is composed, and
    /// the Models readiness evidence grows inside this page instead of keeping
    /// a fixed-height inner scroll view.
    var settingsScreen: some View {
        GeometryReader { bounds in
            let sidebar = bounds.size.width >= 960 && bounds.size.height >= 540
            let layout = sidebar
                ? AnyLayout(HStackLayout(alignment: .top, spacing: 0))
                : AnyLayout(VStackLayout(alignment: .leading, spacing: 0))
            layout {
                ScarecrowSettingsSectionNavigation(
                    selection: settingsSectionBinding,
                    microphoneDenied: model.microphonePermissionState == .denied,
                    vertical: sidebar)
                    .frame(maxWidth: Self.settingsContentMaxWidth, alignment: .leading)
                    .frame(maxWidth: sidebar ? 225 : .infinity, alignment: .leading)
                    .padding(.horizontal, ScarecrowDesign.Spacing.xl)
                    .padding(.top, ScarecrowDesign.Spacing.xl)
                    .padding(.bottom, ScarecrowDesign.Spacing.l)
                Color.scarecrowBorder
                    .frame(width: sidebar ? 1 : nil, height: sidebar ? nil : 1)
                    .accessibilityHidden(true)
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: 0) {
                            Color.clear
                                .frame(height: 0)
                                .id(Self.settingsPaneTopID)
                            settingsSectionContent
                        }
                        .frame(maxWidth: Self.settingsContentMaxWidth, alignment: .leading)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(ScarecrowDesign.Spacing.xl)
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
                    .onChange(of: settingsSection) { _, _ in
                        proxy.scrollTo(Self.settingsPaneTopID, anchor: .top)
                    }
                }
            }
        }
        .background(Color.scarecrowBackground)
        .alert("Source recording unavailable", isPresented: $showsUnavailableClipSource) {
            Button("Open Recordings") {
                recordings.selectRecording(nil)
                selection = .recordings
            }
            Button("Close", role: .cancel) {}
        } message: {
            Text("Scarecrow could not find this recording in your library.")
        }
        .confirmationDialog(
            "Remove the saved iPhone pairing?",
            isPresented: Binding(
                get: { pendingPairingRemoval != nil },
                set: { if !$0 { pendingPairingRemoval = nil } }),
            titleVisibility: .visible,
            presenting: pendingPairingRemoval
        ) { action in
            Button(action == .rePair ? "Remove and Re-pair" : "Forget iPhone", role: .destructive) {
                resolvePairingRemoval(confirmed: true)
            }
            Button("Cancel", role: .cancel) { resolvePairingRemoval(confirmed: false) }
        } message: { action in
            Text(action == .rePair
                 ? "The saved pairing will be removed. You’ll need to confirm a new code on both devices."
                 : "The saved pairing will be removed. Direct transfers will require pairing again.")
        }
        .onAppear {
            nearby.refresh()
            recordings.refresh()
            model.refreshMicrophonePermission()
        }
    }

    @ViewBuilder
    private var settingsSectionContent: some View {
        switch settingsSection {
        case .appearance:
            appearanceSettingsCard
        case .recordingDefaults:
            ScarecrowRecordingDefaultsSettingsCard(model: model)
        case .models:
            modelsSettingsCard
        case .voicesAndPeople:
            ScarecrowVoicesSettingsHost(
                models: settingsVoiceModels, capabilities: model.capabilities,
                onOpenRecordings: {
                    recordings.cancelOpenRequest()
                    recordings.selectRecording(nil)
                    selection = .recordings
                },
                onOpenSourceRecording: { address in
                    recordings.requestOpen(address: address, tab: "Transcript") {
                        showsUnavailableClipSource = true
                    }
                })
        case .deviceAndTransfer:
            settingsCard(for: .deviceAndTransfer)
        case .recordings:
            settingsCard(for: .recordings)
        case .access:
            settingsCard(for: .access)
        }
    }

    private var deviceAndTransferCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.deviceAndTransfer)
                Text("Receives recordings from your paired iPhone over Nearby.")
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                deviceDetails
                if case .confirming(let code) = nearby.state {
                    Text(code)
                        .scarecrowFont(.title.monospacedDigit().weight(.bold))
                        .accessibilityIdentifier("scarecrow.pairingCode")
                    Text("Confirm only if this exact 8-digit code is visible on the iPhone.")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    HStack {
                        Button("Confirm") { nearby.confirm() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                            .accessibilityIdentifier("scarecrow.pairing.confirm")
                        Button("Doesn’t Match", role: .destructive) { nearby.deny() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    }
                } else if nearby.state == .paired {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Button("Re-pair") {
                            pendingPairingRemoval = .rePair
                        }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                        Button("Forget iPhone", role: .destructive) {
                            pendingPairingRemoval = .forget
                        }
                            .buttonStyle(
                                ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    }
                } else {
                    Button("Pair an iPhone") { nearby.startPairing() }
                        .disabled(nearby.state == .pairing)
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .accessibilityIdentifier("scarecrow.pairing.start")
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.deviceAndTransfer")
    }

    private func resolvePairingRemoval(confirmed: Bool) {
        ScarecrowPairingRemoval.resolve(
            &pendingPairingRemoval, confirmed: confirmed,
            rePair: { nearby.forget(); nearby.startPairing() },
            forget: { nearby.forget() })
    }

    private var deviceDetails: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            LabeledContent("This Mac", value: ProcessInfo.processInfo.hostName)
            LabeledContent("Paired iPhone", value: nearby.peerDisplayName ?? "Not paired")
            LabeledContent("Connection", value: nearby.status)
                .accessibilityIdentifier("scarecrow.pairing.status")
            if let pairedAt = nearby.pairedAt {
                LabeledContent(
                    "Paired",
                    value: pairedAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Paired", value: "Not paired")
            }
            if let lastSeenAt = nearby.lastSeenAt {
                LabeledContent(
                    "Last direct contact",
                    value: lastSeenAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Last direct contact", value: "None yet")
            }
        }
        .labeledContentStyle(ScarecrowSettingsRowStyle())
    }

    private var modelsSettingsCard: some View {
        Self.modelsSettingsCard(model: componentsModel)
            // The card's Active model is the recording's snapshot: read it again
            // when a recording starts or ends.
            .onChange(of: model.runtimeState) { _, _ in componentsModel.transcription?.load() }
    }

    /// The production Settings composition is shared by mounted render fixtures.
    ///
    /// Settings hosts readiness rows inline so the page is the only scroll
    /// container. Standalone fixtures may opt into the bounded readiness scroll.
    static func modelsSettingsCard(
        model: ScarecrowModelsViewModel,
        scrollsReadiness: Bool = false
    ) -> some View {
        ScarecrowSessionCard {
            ScarecrowModelsView(model: model, scrollsReadiness: scrollsReadiness)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.models")
    }

    private var appearanceSettingsCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Image(systemName: "textformat.size")
                        .foregroundStyle(Color.scarecrowAccent)
                        .accessibilityHidden(true)
                    Text("Appearance")
                        .scarecrowFont(ScarecrowFont.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .accessibilityAddTraits(.isHeader)
                }
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("Text size")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    ForEach(ScarecrowMacTextSize.allCases) { option in
                        Button(option.title) { textSizeRawValue = option.rawValue }
                            .accessibilityIdentifier("scarecrow.settings.textSize.\(option.rawValue)")
                            .buttonStyle(
                                ScarecrowMacActionButtonStyle(
                                    emphasis: textSizeRawValue == option.rawValue
                                        ? .prominent
                                        : .standard))
                            .accessibilityAddTraits(
                                textSizeRawValue == option.rawValue
                                    ? [.isSelected] : [])
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("scarecrow.settings.textSize")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.appearance")
    }

    @ViewBuilder
    private func settingsCard(for card: ScarecrowDesign.SettingsCard) -> some View {
        switch card {
        case .deviceAndTransfer:
            deviceAndTransferCard
        case .recordings:
            recordingsSettingsCard
        case .access:
            accessCard
        }
    }

    private var recordingsSettingsCard: some View {
        let summary = ScarecrowMacLibrarySummary(
            rows: recordings.rows,
            recordingsDirectory: recordingsDirectory)
        return ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.recordings)
                if recordings.isRefreshing {
                    ProgressView("Loading local library…")
                        .accessibilityIdentifier("scarecrow.settings.library-loading")
                } else {
                    LabeledContent("Local recordings", value: summary.recordingCount.formatted())
                    LabeledContent("Local audio", value: libraryByteSummary(summary))
                }
                LabeledContent("Folder") {
                    Text(summary.recordingsDirectory.path)
                        .textSelection(.enabled)
                        .multilineTextAlignment(.leading)
                }
                Button("Choose Folder…") { chooseRecordingsDirectory() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(
                        !model.canChangeRecordingsDirectory
                            || nearby.isTransferActive
                            || ScarecrowMacLibraryLocation.hasEnvironmentOverride()
                    )
                    .accessibilityIdentifier("scarecrow.settings.library-choose-folder")
                if ScarecrowMacLibraryLocation.hasEnvironmentOverride() {
                    Text("This launch’s folder is set by SCARECROW_DEFAULT_RECORDINGS_DIR.")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                } else if nearby.isTransferActive {
                    Text("Wait for the current phone transfer to finish before changing folders.")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                Text("Recordings stay in their current folder until you move or delete them; choosing a new folder does not move existing recordings.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .labeledContentStyle(ScarecrowSettingsRowStyle())
            .accessibilityIdentifier("scarecrow.settings.library-summary")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.recordings")
    }

    func libraryByteSummary(_ summary: ScarecrowMacLibrarySummary) -> String {
        let known = ByteCountFormatter.string(fromByteCount: summary.totalLocalBytes, countStyle: .file)
        guard summary.unknownSizeCount > 0 else { return known }
        return "\(known) + \(summary.unknownSizeCount) unknown"
    }

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.access)
                if captureAccess != .microphoneDenied {
                    ScarecrowMacAccessRow(
                        label: captureAccess.label,
                        detail: captureAccess.detail,
                        symbolName: captureAccess.symbolName,
                        identifier: "scarecrow.recorderStatus")
                }
                ScarecrowMacAccessRow(
                    label: "Microphone: \(model.microphonePermissionState.label)",
                    detail: model.microphonePermissionState.detail,
                    symbolName: model.microphonePermissionState.symbolName,
                    identifier: "scarecrow.settings.microphonePermission")
                if model.isRequestingMicrophonePermission {
                    ProgressView("Requesting microphone access…")
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-progress")
                } else if model.microphonePermissionState == .notRequested {
                    Button("Allow Microphone") { model.requestMicrophonePermission() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-allow")
                } else if model.microphonePermissionState == .denied {
                    Button("Open Microphone Settings") { ScarecrowMacSystemSettings.openMicrophonePrivacy() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .accessibilityIdentifier("scarecrow.settings.microphonePermission-settings")
                }
                ScarecrowMacAccessRow(
                    label: "System Audio Recording",
                    detail: Self.systemAudioPermissionGuidance,
                    symbolName: "speaker.wave.2.circle",
                    identifier: "scarecrow.settings.systemAudioPermission")
                Button("Open System Settings") { openSystemSettings() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.settings.systemAudioPermission-settings")
                if case .degraded = model.connectionState {
                    retryRecorderButton
                } else if model.connectionState == .disconnected {
                    retryRecorderButton
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.access")
    }

    private var retryRecorderButton: some View {
        Button("Retry Recorder") { model.retryConnection() }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .accessibilityIdentifier("scarecrow.settings.retryRecorder")
    }

    /// The header badge; the view model owns the derivation beside the Start gate.
    var recorderAccess: ScarecrowRecorderAccess { model.recorderAccess }
}

/// Consume the requested action before invoking its owner, including repeated submissions.
enum ScarecrowPairingRemoval {
    case rePair, forget

    static func resolve(_ pending: inout Self?, confirmed: Bool,
                        rePair: () -> Void, forget: () -> Void) {
        let action = pending
        pending = nil
        guard confirmed, let action else { return }
        switch action {
        case .rePair: rePair()
        case .forget: forget()
        }
    }
}
