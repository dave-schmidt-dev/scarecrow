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
            HStack {
                Text("Completed recordings on this Mac")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Spacer()
                Button("Refresh", systemImage: "arrow.clockwise") { recordings.refresh() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(recordings.isRefreshing)
                    .accessibilityIdentifier("scarecrow.recordings.refresh")
            }
            if recordings.isRefreshing && recordings.rows.isEmpty {
                ProgressView("Refreshing recordings…")
            } else if let error = recordings.errorMessage {
                ScarecrowSessionCard { Text(error) }
            } else if recordings.rows.isEmpty {
                ScarecrowSessionCard {
                    Text("No completed recordings yet.")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.recordings.empty")
                }
            } else {
                LazyVStack(spacing: ScarecrowDesign.Spacing.s) {
                    ForEach(recordings.rows) { row in
                        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                            HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.m) {
                                Image(systemName: row.source == .phone ? "iphone" : "desktopcomputer")
                                    .foregroundStyle(Color.scarecrowAccent)
                                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                    Text(Self.recordingHeadline(row))
                                        .font(.headline)
                                    Text(Self.recordingSubtitle(row))
                                        .font(.system(.caption, design: .monospaced))
                                        .foregroundStyle(Color.scarecrowTextMuted)
                                    if let details = row.details {
                                        Text(details)
                                            .font(.caption)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                    }
                                    if row.processingState != .complete {
                                        Text(Self.recordingRecoveryLabel(
                                            row.processingState,
                                            runtimeState: model.runtimeState))
                                            .font(.caption)
                                            .foregroundStyle(Color.scarecrowError)
                                    }
                                    if !row.artifacts.isEmpty {
                                        HStack(spacing: ScarecrowDesign.Spacing.m) {
                                            ForEach(row.artifacts) { artifact in
                                                if artifact.kind == .transcript || artifact.kind == .summary {
                                                    Button(artifact.kind.rawValue.capitalized) {
                                                        artifactViewer = .init(artifact: artifact)
                                                    }
                                                    .buttonStyle(ScarecrowMacArtifactChipStyle())
                                                    .accessibilityIdentifier(
                                                        Self.artifactButtonIdentifier(
                                                            sessionID: row.id,
                                                            kind: artifact.kind))
                                                    .accessibilityLabel(
                                                        Self.artifactButtonAccessibilityLabel(
                                                            sessionID: row.id,
                                                            kind: artifact.kind))
                                                } else {
                                                    Link(artifact.kind.rawValue.capitalized, destination: artifact.url)
                                                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                                                }
                                            }
                                        }
                                        .font(.caption)
                                    }
                                }
                                Spacer()
                                VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.xs) {
                                    Text(row.location.rawValue)
                                        .font(ScarecrowDesign.Typography.caption)
                                        .foregroundStyle(Color.scarecrowTextMuted)
                                        .accessibilityIdentifier("scarecrow.recording.location.\(row.id)")
                                    if let transferBadge = row.transferBadge {
                                        Text(transferBadge.rawValue)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                            .accessibilityIdentifier("scarecrow.recording.transfer.\(row.id)")
                                    }
                                    if let bytes = row.byteCount {
                                        Text(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))
                                            .font(ScarecrowDesign.Typography.caption)
                                            .foregroundStyle(Color.scarecrowTextSecondary)
                                    }
                                }
                            }
                        }
                        .contextMenu {
                            if row.enabledActions.contains(.rename) {
                                Button("Rename") {
                                    editDraft = row.displayTitle ?? ""
                                    renameTarget = row
                                }
                            }
                            if row.enabledActions.contains(.editDetails) {
                                Button("Edit Details") {
                                    editDraft = row.details ?? ""
                                    detailsTarget = row
                                }
                            }
                            if row.enabledActions.contains(.shareAudio) {
                                Button("Share Audio", systemImage: "square.and.arrow.up") { share(row) }
                            }
                            if row.processingState != .complete,
                               model.runtimeState != .processing,
                               row.enabledActions.contains(.reprocess) || row.enabledActions.contains(.recover) {
                                Button(Self.recoveryActionLabel(row.processingState)) {
                                    selection = .capture
                                    model.recoverProcessing(sessionID: row.canonicalDirectoryName)
                                }
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recording.\(row.id)")
                    }
                }
                .accessibilityIdentifier("scarecrow.recordings.catalog")
            }
        }
        .task { recordings.refresh() }
    }

    /// A recording's own timestamp reads better than the folder name macOS
    /// gives it, but the folder name is the session's lookup key -- it is what
    /// `recoverProcessing(sessionID:)` takes and what the owner sees in Finder.
    /// So the date leads and the key survives on the line below.
    private static func recordingRecoveryLabel(
        _ state: ScarecrowMacRecordingRow.ProcessingState,
        runtimeState: ScarecrowBridgeRuntimeState
    ) -> String {
        switch state {
        case .complete:
            return ""
        case .awaitingDecision:
            return "Awaiting a decision"
        case .interrupted:
            return runtimeState == .processing ? "Processing" : "Processing interrupted"
        case .interruptedRecording:
            return "Interrupted during recording — review recovery"
        case .interruptedRecordingManual:
            return "Interrupted during recording — manual recovery required"
        }
    }

    private static func recoveryActionLabel(
        _ state: ScarecrowMacRecordingRow.ProcessingState
    ) -> String {
        switch state {
        case .awaitingDecision: return "Resume Decision"
        case .interruptedRecording: return "Review Recovery"
        case .interruptedRecordingManual: return "Review Recovery"
        case .complete, .interrupted: return "Reprocess"
        }
    }

    private static func recordingHeadline(_ row: ScarecrowMacRecordingRow) -> String {
        row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)
    }

    private static func recordingSubtitle(_ row: ScarecrowMacRecordingRow) -> String {
        guard row.displayTitle != nil else { return row.canonicalDirectoryName }
        let stamp = row.recordedAt.formatted(date: .abbreviated, time: .shortened)
        return "\(stamp)  ·  \(row.canonicalDirectoryName)"
    }

    func share(_ row: ScarecrowMacRecordingRow) {
        let exporter = shareExporter
        Task {
            do {
                sharedAudio = ScarecrowMacSharePayload(url: try await Task.detached {
                    try exporter.export(row)
                }.value)
            } catch {
                recordings.reportActionError("Recording audio could not be shared.")
            }
        }
    }

    private var deviceAndTransferCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.deviceAndTransfer)
                Text("Direct transfer goes to your paired iPhone first; iCloud takes over only when it is unavailable.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                deviceDetails
                if case .confirming(let code) = nearby.state {
                    Text(code)
                        .font(.title.monospacedDigit().weight(.bold))
                        .accessibilityIdentifier("scarecrow.pairingCode")
                    Text("Confirm only if this exact 8-digit code is visible on the iPhone.")
                        .font(.caption)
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
                        Button("Re-pair") { nearby.forget(); nearby.startPairing() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                        Button("Forget iPhone", role: .destructive) { nearby.forget() }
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
        .accessibilityIdentifier("scarecrow.settings.deviceAndTransfer")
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
                ForEach(Self.settingsCards) { card in
                    settingsCard(for: card)
                }
            }
            .frame(maxWidth: Self.settingsContentMaxWidth * 3, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(24)
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
        .onAppear {
            nearby.refresh()
            recordings.refresh()
            model.refreshMicrophonePermission()
        }
    }

    private var appearanceSettingsCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Image(systemName: "textformat.size")
                        .foregroundStyle(Color.scarecrowAccent)
                        .accessibilityHidden(true)
                    Text("Appearance")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                }
                Text("Text size applies throughout Scarecrow.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("Text size")
                        .font(ScarecrowDesign.Typography.label)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    ForEach(ScarecrowMacTextSize.allCases) { option in
                        Button(option.title) { textSizeRawValue = option.rawValue }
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
                .accessibilityIdentifier("scarecrow.settings.textSize")
            }
        }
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
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                } else if nearby.isTransferActive {
                    Text("Wait for the current phone transfer to finish before changing folders.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                Text("Recordings stay in their current folder until you move or delete them; choosing a new folder does not move existing recordings.")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .labeledContentStyle(ScarecrowSettingsRowStyle())
            .accessibilityIdentifier("scarecrow.settings.library-summary")
        }
        .accessibilityIdentifier("scarecrow.settings.recordings")
    }

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                settingsCardTitle(.access)
                Text("Review the local recorder and capture input Scarecrow uses on this Mac.")
                    .font(ScarecrowDesign.Typography.body)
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
                    Button("Open System Settings") { openSystemSettings() }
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
