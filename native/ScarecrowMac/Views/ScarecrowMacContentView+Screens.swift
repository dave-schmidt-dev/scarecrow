import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    var recordingsScreen: some View {
        destinationContainer(.recordings) {
            ScarecrowAudioExportHost(exporter: shareExporter, library: recordings) { exports in
                ScarecrowRecordingLibraryView(
                    library: recordings,
                    client: ScarecrowRecordingDocumentClient(bridge: model.bridge, recordingsDirectory: recordingsDirectory),
                    capabilities: model.capabilities,
                    runtimeState: model.runtimeState,
                    shadowSuggestions: { address, entryID in
                        model.shadowSuggestions(recordingAddress: address, entryID: entryID)
                    },
                    rename: { metadataEditor.beginRename($0) },
                    editDetails: { metadataEditor.beginEditDetails($0) },
                    share: { row in
                        let channels = row.audioInventory.channels.filter { $0.unavailableReason == nil && !$0.segments.isEmpty }
                        if channels.isEmpty {
                            exports.share(row, channelName: "mic")
                        } else if channels.count == 1, let channel = channels.first {
                            exports.share(row, channelName: channel.name)
                        } else {
                            exports.selectChannel(for: row)
                        }
                    },
                    recover: { row in
                        selection = .capture
                        switch row.recoveryDisposition {
                        case .legacyReprocess(let markerDigest):
                            model.reprocessLegacyRecording(
                                sessionID: row.canonicalDirectoryName,
                                markerDigest: markerDigest)
                        case .nativeResume:
                            model.recoverProcessing(sessionID: row.canonicalDirectoryName)
                        case .none, .legacyUnavailable, .unavailable:
                            break
                        }
                    })
                    .disabled(exports.model.isPending)
            }
            .id(shareExporter.recordingsDirectory.standardizedFileURL)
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

    var settingsScreen: some View {
        ScrollView {
            LazyVGrid(
                columns: [
                    GridItem(
                        .adaptive(minimum: 380, maximum: 660),
                        spacing: ScarecrowDesign.Spacing.l,
                        alignment: .top)
                ],
                alignment: .leading,
                spacing: ScarecrowDesign.Spacing.l
            ) {
                appearanceSettingsCard
                ScarecrowRecordingDefaultsSettingsCard(model: model)
                modelsSettingsCard
                ScarecrowVoicesSettingsHost(bridge: model.bridge, capabilities: model.capabilities)
                ForEach(Self.settingsCards) { card in
                    settingsCard(for: card)
                }
            }
            .frame(maxWidth: Self.settingsContentMaxWidth * 3, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(24)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
        .onAppear {
            nearby.refresh()
            recordings.refresh()
            model.refreshMicrophonePermission()
        }
    }

    private var modelsSettingsCard: some View {
        Self.modelsSettingsCard(model: componentsModel)
    }

    /// The production Settings composition is shared by mounted render fixtures.
    static func modelsSettingsCard(model: ScarecrowModelsViewModel) -> some View {
        ScarecrowSessionCard {
            ScarecrowModelsView(model: model).frame(height: 560)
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
                }
                Text("Text size applies throughout Scarecrow.")
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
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

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.access)
                Text("Review the local recorder and capture input Scarecrow uses on this Mac.")
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                ScarecrowMacAccessRow(
                    label: recorderAccess.label,
                    detail: recorderAccess.detail,
                    symbolName: recorderAccess.symbolName,
                    identifier: "scarecrow.recorderStatus")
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
                ScarecrowMacAccessRow(
                    label: captureAccess.label,
                    detail: captureAccess.detail,
                    symbolName: captureAccess.symbolName,
                    identifier: "scarecrow.captureInputStatus")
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

    var recorderAccess: (label: String, detail: String, symbolName: String) {
        switch model.connectionState {
        case .connected:
            if let error = model.errorMessage, !error.isEmpty {
                return ("NEEDS ACTION", error, "exclamationmark.triangle")
            }
            switch model.runtimeState {
            case .recording: return ("ACTIVE", model.status, "record.circle")
            case .paused: return ("PAUSED", model.status, "pause.circle")
            case .processing: return ("PROCESSING", model.status, "gearshape.2")
            case .error: return ("NEEDS ACTION", model.status, "exclamationmark.triangle")
            default: break
            }
            if model.isStarting || model.isRequestingMicrophonePermission {
                return ("PREPARING", model.status, "hourglass")
            }
            if let notice = model.captureRoutingStartNotice {
                return ("CHECK AUDIO", notice, "slider.horizontal.3")
            }
            if !model.supportsCapturePreferences {
                return ("CONNECTED", "Capture readiness unverified", "link")
            }
            if model.needsCaptureRoutingReset {
                return ("MIC ONLY", ScarecrowLocalRecorderViewModel.routingUnavailableNotice, "mic")
            }
            if model.desiredRoutingMode == .include, model.selectedCaptureApps(mode: .include).isEmpty {
                return ("MIC ONLY", "System audio off: no apps selected", "mic")
            }
            if model.desiredRoutingMode != .all, model.captureSnapshot?.routing?.state != "active" {
                return ("CHECK AUDIO", model.captureRoutingScopeNotice ?? model.captureRoutingLabel, "slider.horizontal.3")
            }
            return ("READY", model.status, "checkmark.circle")
        case .connecting, .restarting:
            return ("CONNECTING", model.status, "arrow.triangle.2.circlepath")
        case .disconnected:
            return ("NEEDS ACTION", model.status, "bolt.horizontal.circle")
        case .degraded:
            return ("NEEDS ACTION", model.errorMessage ?? model.status, "exclamationmark.triangle")
        }
    }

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

/// Owns pending state at the library navigation boundary without changing its stored selection.
private struct ScarecrowAudioExportHost<Content: View>: View {
    @StateObject private var model: ScarecrowRecordingExportViewModel
    @ObservedObject var library: ScarecrowMacRecordingsViewModel
    @State private var channelRow: ScarecrowMacRecordingRow?
    let content: (ScarecrowAudioExportActions) -> Content

    init(exporter: ScarecrowMacShareExporter, library: ScarecrowMacRecordingsViewModel,
         @ViewBuilder content: @escaping (ScarecrowAudioExportActions) -> Content) {
        _model = StateObject(wrappedValue: ScarecrowRecordingExportViewModel(exporter: exporter))
        self.library = library; self.content = content
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if model.isPending {
                HStack {
                    ProgressView("Preparing audio…")
                    Button("Cancel") { model.cancel() }
                }.accessibilityIdentifier("scarecrow.recordings.share.pending")
            }
            if let error = model.errorMessage {
                Text(error).foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.recordings.share.error")
            }
            content(.init(model: model, selectChannel: { channelRow = $0 }))
        }
        .confirmationDialog("Share audio channel", isPresented: Binding(
            get: { channelRow != nil }, set: { if !$0 { channelRow = nil } }),
            titleVisibility: .visible) {
            if let row = channelRow {
                ForEach(row.audioInventory.channels.filter { $0.unavailableReason == nil && !$0.segments.isEmpty }, id: \.name) { channel in
                    Button(channel.name == "mic" ? "Microphone" : "System Audio") {
                        channelRow = nil; model.share(row, channelName: channel.name)
                    }
                }
            }
            Button("Cancel", role: .cancel) { channelRow = nil }
        }
        .sheet(item: $model.payload) { payload in
            VStack(spacing: ScarecrowDesign.Spacing.l) {
                Text("Share Audio").scarecrowFont(.headline)
                ShareLink(items: payload.urls) { Label("Open Share Sheet", systemImage: "square.and.arrow.up") }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                Button("Done") { model.payload = nil }
            }.padding(24)
        }
        .onChange(of: library.selectedRecording) { _, _ in channelRow = nil; model.navigationChanged() }
        .onDisappear { channelRow = nil; model.navigationChanged() }
    }
}

@MainActor
private struct ScarecrowAudioExportActions {
    let model: ScarecrowRecordingExportViewModel
    let selectChannel: (ScarecrowMacRecordingRow) -> Void
    func selectChannel(for row: ScarecrowMacRecordingRow) { selectChannel(row) }
    func share(_ row: ScarecrowMacRecordingRow, channelName: String) { model.share(row, channelName: channelName) }
}
