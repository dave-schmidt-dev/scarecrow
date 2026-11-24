import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

extension ScarecrowiOSContentView {
    var recordingsScreen: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if case .unavailable(let message) = model.recordingCatalogState {
                        ScarecrowSessionCard {
                            VStack(alignment: .leading, spacing: 8) {
                                Label("Recordings unavailable", systemImage: "exclamationmark.triangle")
                                    .font(ScarecrowDesign.Typography.section)
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                Text(message)
                                    .font(ScarecrowDesign.Typography.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recordings.unavailable")
                    } else if model.recordingCatalogState == .loading && model.recordings.isEmpty {
                        ProgressView("Loading recordings")
                            .frame(maxWidth: .infinity, alignment: .center)
                            .accessibilityIdentifier("scarecrow.recordings.loading")
                    } else if model.recordings.isEmpty {
                        ScarecrowSessionCard {
                            VStack(alignment: .leading, spacing: 8) {
                                Label("No recordings yet", systemImage: "waveform")
                                    .font(ScarecrowDesign.Typography.section)
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                Text("Completed and pending captures will appear here after you record them.")
                                    .font(ScarecrowDesign.Typography.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recordings.empty")
                    } else {
                        LazyVStack(spacing: 12) {
                            if model.pendingDeliveryCount > 0 {
                                retryAllButton
                            }
                            ForEach(model.recordings) { recording in
                                NavigationLink {
                                    savedRecordingDetail(recording)
                                } label: {
                                    recordingRow(recording)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                }
                .padding()
            }
            .scrollIndicators(.hidden)
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .task { await model.refreshRecordings() }
            .onDisappear { model.closeSavedRecording() }
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.recordings.pageIdentifier)
    }

    private var retryAllButton: some View {
        Button {
            Task { await model.retryAllPending() }
        } label: {
            Label(
                model.isDeliveringPending ? "Sending to Mac…" : "Retry all (\(model.pendingDeliveryCount))",
                systemImage: "arrow.clockwise")
                .frame(maxWidth: .infinity)
        }
        .buttonStyle(.borderedProminent)
        .tint(Color.scarecrowAccent)
        .disabled(model.isDeliveringPending)
        .accessibilityIdentifier("scarecrow.recordings.retryAll")
    }

    private func recordingRow(_ recording: ScarecrowRecordingCatalogItem) -> some View {
        ScarecrowSessionCard {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: recording.location == .both || recording.location == .mac ? "checkmark.circle.fill" : "waveform")
                    .foregroundStyle(Color.scarecrowAccent)
                VStack(alignment: .leading, spacing: 5) {
                    Text(recording.displayTitle ?? recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    if recording.displayTitle != nil {
                        Text(recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                    Text(ByteCountFormatter.string(fromByteCount: recording.audioByteCount, countStyle: .file))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(Color.scarecrowTextMuted)
                    HStack(spacing: 8) {
                        Label(recording.location.rawValue, systemImage: "internaldrive")
                            .accessibilityIdentifier("scarecrow.recording.location.\(recording.sessionID)")
                        Text(recording.transferBadge.rawValue)
                            .foregroundStyle(recording.state == .failed ? Color.scarecrowError : Color.scarecrowAccent)
                            .accessibilityIdentifier("scarecrow.recording.transfer.\(recording.sessionID)")
                    }
                    .font(ScarecrowDesign.Typography.body)
                    if let details = recording.details {
                        Text(details)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .lineLimit(2)
                    }
                    if recording.state == .failed, let lastError = recording.lastError {
                        Text(lastError)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .lineLimit(2)
                    }
                    if recording.state == .failed, recording.enabledActions.contains(.retryToMac) {
                        Button("Retry") {
                            Task { await model.retryUpload(sessionID: recording.sessionID) }
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.scarecrowAccent)
                        .accessibilityIdentifier("scarecrow.recording.retry.\(recording.sessionID)")
                    }
                }
                Spacer(minLength: 0)
            }
        }
        .contextMenu {
            if recording.enabledActions.contains(.rename) {
                Button("Rename", systemImage: "pencil") {
                    metadataEditor.begin(recording, field: .title)
                }
            }
            if recording.enabledActions.contains(.editDetails) {
                Button("Edit Details", systemImage: "note.text") {
                    metadataEditor.begin(recording, field: .details)
                }
            }
            if recording.enabledActions.contains(.shareAudio) {
                Button("Share Audio", systemImage: "square.and.arrow.up") {
                    share(recording)
                }
            }
            if recording.enabledActions.contains(.sendToMac) {
                Button("Send to Mac", systemImage: "arrow.up.circle") {
                    Task { await model.retryUpload(sessionID: recording.sessionID) }
                }
            }
            if recording.enabledActions.contains(.retryToMac) {
                Button("Retry to Mac", systemImage: "arrow.clockwise") {
                    Task { await model.retryUpload(sessionID: recording.sessionID) }
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.\(recording.sessionID)")
    }

    private func share(_ recording: ScarecrowRecordingCatalogItem) {
        Task {
            do {
                let sourceURL = try await model.shareableRecordingAssetURL(sessionID: recording.sessionID)
                let record = try await modelRecording(recording)
                sharedAudio = SharePayload(url: try await shareExporter.export(record: record, sourceURL: sourceURL))
            } catch {
                shareError = error.localizedDescription
            }
        }
    }

    private func modelRecording(_ item: ScarecrowRecordingCatalogItem) async throws -> ScarecrowRecordingLibraryRecord {
        let transferState: ScarecrowRecordingTransferState = switch item.transferBadge {
        case .readyToSend: .waiting
        case .sending: .sending
        case .waitingForMac: .awaitingReceipt
        case .onMac: .sent
        case .needsRetry, .cannotSend: .needsRetry
        }
        return ScarecrowRecordingLibraryRecord(
            sessionID: item.sessionID,
            createdAt: item.createdAt,
            audioByteCount: item.audioByteCount,
            audioSHA256: "validated-by-library",
            displayTitle: item.displayTitle,
            details: item.details,
            hasVerifiedIPhoneAsset: item.location == .iPhone || item.location == .both,
            hasVerifiedMacAsset: item.location == .mac || item.location == .both,
            transferState: transferState)
    }

    func recordingMetadataEditor(_ target: ScarecrowRecordingMetadataEditor.Target) -> some View {
        let recording = target.recording
        let showsDetailsContext = target.field == .details
        let prompt = showsDetailsContext ? "Recording details" : "Recording name"
        return NavigationStack {
            Form {
                if showsDetailsContext {
                    Section("Selected recording") {
                        Text(recording.displayTitle ?? "Untitled recording")
                            .font(.headline)
                        LabeledContent(
                            "Recorded",
                            value: recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                        LabeledContent("Location", value: recording.location.rawValue)
                    }
                    Section("Details") {
                        ZStack(alignment: .topLeading) {
                            if metadataEditor.draft.isEmpty {
                                Text("Add context, topics, or follow-up notes for this recording.")
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 8)
                                    .allowsHitTesting(false)
                            }
                            TextEditor(text: $metadataEditor.draft)
                                .frame(minHeight: 160)
                                .accessibilityLabel(prompt)
                        }
                    }
                } else {
                    TextEditor(text: $metadataEditor.draft)
                        .frame(minHeight: 160)
                        .accessibilityLabel(prompt)
                }
                if let error = metadataEditor.errorMessage {
                    Section {
                        Label(error, systemImage: "exclamationmark.triangle")
                            .foregroundStyle(Color.scarecrowError)
                            .accessibilityIdentifier("scarecrow.recording.metadata.error")
                    }
                }
            }
            // The draft stays exactly as submitted until the save resolves.
            .disabled(metadataEditor.isSaving)
            .navigationTitle(showsDetailsContext ? "Edit Details" : "Rename Recording")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { metadataEditor.close() }
                        .disabled(metadataEditor.isSaving)
                }
                ToolbarItem(placement: .confirmationAction) {
                    if metadataEditor.isSaving {
                        ProgressView()
                            .accessibilityLabel("Saving")
                    } else {
                        Button("Save") {
                            Task { await metadataEditor.save(using: model) }
                        }
                        .accessibilityIdentifier("scarecrow.recording.metadata.save")
                    }
                }
            }
        }
        .interactiveDismissDisabled(metadataEditor.isSaving)
        .preferredColorScheme(.dark)
        .accessibilityIdentifier("scarecrow.recording.metadata.\(recording.sessionID)")
    }

    var settingsScreen: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(Self.settingsCards) { card in
                        settingsCard(for: card)
                    }
                }
                .padding()
            }
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .onAppear { nearby.refresh() }
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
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

    private var deviceAndTransferCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.deviceAndTransfer)
                Text("Recordings go only to your paired Mac over Nearby. If it is not nearby, they wait on this iPhone and send when it is.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                VStack(alignment: .leading, spacing: 4) {
                    Text("This iPhone name").font(.caption.weight(.semibold))
                    TextField(
                        "This iPhone name",
                        text: Binding(
                            get: { nearby.localDisplayNameDraft },
                            set: { nearby.updateLocalDisplayNameDraft($0) }))
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { nearby.commitLocalDisplayNameDraft() }
                        .accessibilityIdentifier("scarecrow.pairing.localDisplayName")
                    Text("Shown on your Mac")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    if nearby.state == .paired {
                        Text("Re-pair updates the name on your Mac.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
                deviceDetails
                if case .confirming(let code) = nearby.state {
                    Text(code)
                        .font(.title.monospacedDigit().weight(.bold))
                        .accessibilityIdentifier("scarecrow.pairingCode")
                    Text("Confirm only if the same 8-digit code is visible on the Mac.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    HStack {
                        Button("Confirm") { nearby.confirm() }
                            .buttonStyle(.borderedProminent)
                            .accessibilityIdentifier("scarecrow.pairing.confirm")
                        Button("Doesn’t Match", role: .destructive) { nearby.deny() }
                            .buttonStyle(.bordered)
                    }
                } else if nearby.state == .paired {
                    HStack {
                        Button("Re-pair") { pendingPairingRemoval = .rePair }
                        Button("Forget Mac", role: .destructive) { pendingPairingRemoval = .forget }
                    }
                    .buttonStyle(.bordered)
                } else {
                    Button("Set Up Nearby Transfer") { nearby.startPairing() }
                        .disabled(nearby.state == .discovering)
                        .buttonStyle(.borderedProminent)
                        .accessibilityIdentifier("scarecrow.pairing.start")
                }
            }
        }
        .accessibilityIdentifier(ScarecrowiOSSettingsSurface.nearbyTransfer.accessibilityIdentifier)
        .confirmationDialog(
            "Remove the saved Mac pairing?",
            isPresented: Binding(
                get: { pendingPairingRemoval != nil },
                set: { if !$0 { pendingPairingRemoval = nil } }),
            titleVisibility: .visible,
            presenting: pendingPairingRemoval
        ) { action in
            Button(action == .rePair ? "Remove and Re-pair" : "Forget Mac", role: .destructive) {
                resolvePairingRemoval(confirmed: true)
            }
            .accessibilityIdentifier("scarecrow.pairing.removal.confirm")
            Button("Cancel", role: .cancel) { resolvePairingRemoval(confirmed: false) }
        } message: { action in
            Text(action == .rePair
                 ? "The saved pairing will be removed. You’ll need to confirm a new code on both devices."
                 : "The saved pairing will be removed. Recordings will wait on this iPhone until you pair again.")
        }
    }

    private func resolvePairingRemoval(confirmed: Bool) {
        ScarecrowPairingRemoval.resolve(
            &pendingPairingRemoval, confirmed: confirmed,
            rePair: { nearby.forget(); nearby.startPairing() },
            forget: { nearby.forget() })
    }

    private var recordingsSettingsCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.recordings)
                LabeledContent("Local recordings", value: localRecordings.count.formatted())
                LabeledContent(
                    "Local audio",
                    value: ByteCountFormatter.string(
                        fromByteCount: localAudioByteCount,
                        countStyle: .file))
                Text(recordingStorageDetail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .font(.caption)
        }
        .accessibilityIdentifier("scarecrow.settings.recordings")
    }

    private var localRecordings: [ScarecrowRecordingCatalogItem] {
        model.recordings.filter { $0.location == .iPhone || $0.location == .both }
    }

    private var localAudioByteCount: Int64 {
        localRecordings.reduce(0) { $0 + $1.audioByteCount }
    }

    private var recordingStorageDetail: String {
        switch model.recordingCatalogState {
        case .loading:
            return "Checking local recording storage."
        case .unavailable:
            return "Local storage details will appear when the recording catalog is available."
        case .available where localRecordings.isEmpty:
            return "New recordings stay on this iPhone until transfer to your Mac is confirmed."
        case .available:
            return "\(localRecordings.count) recording\(localRecordings.count == 1 ? "" : "s") remain on this iPhone until transfer is confirmed."
        }
    }

    private var deviceDetails: some View {
        VStack(alignment: .leading, spacing: 7) {
            LabeledContent("Paired Mac", value: nearby.peerDisplayName ?? "Not paired")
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
        .font(.caption)
        .foregroundStyle(Color.scarecrowTextSecondary)
    }

    func settingsCardTitle(_ card: ScarecrowDesign.SettingsCard) -> some View {
        HStack(spacing: 8) {
            Image(systemName: card.symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text(card.title)
                .font(ScarecrowDesign.Typography.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .accessibilityElement(children: .combine)
    }
}
