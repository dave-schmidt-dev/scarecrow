import AppKit
import SwiftUI
import ScarecrowShared
import UniformTypeIdentifiers

struct ScarecrowRecordingLibraryView: View {
    @ObservedObject var library: ScarecrowMacRecordingsViewModel
    @StateObject private var audioImport: ScarecrowMacAudioImportViewModel
    @StateObject private var trash: ScarecrowRecordingTrash
    @State private var confirmsTrash: ScarecrowMacRecordingRow?
    @State private var confirmsRestore: ScarecrowRecordingTrash.Pending?
    @State private var confirmsRemoved: ScarecrowRecordingTrash.Pending?
    @StateObject private var detail: ScarecrowRecordingDetailViewModel
    @ObservedObject private var audioExport: ScarecrowRecordingExportViewModel
    private var exportPending: Bool { audioExport.isPending }
    let runtimeState: ScarecrowBridgeRuntimeState
    let autoRefresh: Bool
    let client: ScarecrowRecordingDocumentClient
    let capabilities: Set<String>
    @StateObject private var voiceCache = ScarecrowVoiceReviewCache()
    let suggestTitle: (ScarecrowMacRecordingRow) -> Void
    let rename: (ScarecrowMacRecordingRow) -> Void
    let editDetails: (ScarecrowMacRecordingRow) -> Void
    let share: (ScarecrowMacRecordingRow) -> Void
    let recover: (ScarecrowMacRecordingRow) -> Void
    private var selectedID: String? {
        get { library.selectedRecording }
        nonmutating set { library.selectRecording(newValue) }
    }
    @State private var landedReviewTimedOut = false
    private var searchText: String { library.query }

    init(library: ScarecrowMacRecordingsViewModel, client: ScarecrowRecordingDocumentClient,
         audioImport: ScarecrowMacAudioImportViewModel? = nil,
         autoRefresh: Bool = true, capabilities: Set<String> = [], runtimeState: ScarecrowBridgeRuntimeState = .idle,
         detail: ScarecrowRecordingDetailViewModel? = nil,
         audioExport: ScarecrowRecordingExportViewModel? = nil,
         suggestTitle: @escaping (ScarecrowMacRecordingRow) -> Void = { _ in },
         rename: @escaping (ScarecrowMacRecordingRow) -> Void = { _ in },
         editDetails: @escaping (ScarecrowMacRecordingRow) -> Void = { _ in },
         share: @escaping (ScarecrowMacRecordingRow) -> Void = { _ in },
         recover: @escaping (ScarecrowMacRecordingRow) -> Void = { _ in }) {
        self.library = library; self.client = client; self.capabilities = capabilities; self.autoRefresh = autoRefresh; self.runtimeState = runtimeState
        _audioImport = StateObject(wrappedValue: audioImport ?? ScarecrowMacAudioImportViewModel(
            bridge: client.bridge,
            recordingsRoot: library.recordingsDirectory,
            quota: ScarecrowMacImportQuota(recordingsDirectory: library.recordingsDirectory),
            refreshLibrary: { [weak library] in library?.refresh() }
        ))
        self.suggestTitle = suggestTitle
        self.rename = rename; self.editDetails = editDetails; self.share = share; self.recover = recover
        self.audioExport = audioExport ?? .inert
        _detail = StateObject(wrappedValue: detail ?? ScarecrowRecordingDetailViewModel(client: client))
        _trash = StateObject(wrappedValue: ScarecrowRecordingTrash(client: client))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if let error = trash.errorMessage { Text(error).foregroundStyle(Color.scarecrowError) }
            if trash.pendingAddress != nil { ProgressView("Updating recording location…") }
            ForEach(trash.recovery.filter { $0.isVisible(for: selectedID) }) { pending in
                ScarecrowSessionCard {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        Text(pending.address).scarecrowFont(.headline)
                        Text(pending.detail).foregroundStyle(Color.scarecrowTextSecondary)
                        HStack {
                            if pending.finalOutcome != nil {
                                Button("Finish Recovery") { Task { await trash.finishRelease(pending); library.refresh() } }
                            }
                            Button("Locate…") { locate(pending) }.disabled(pending.record == nil)
                            if ["preparing", "prepared", "moving", "recovery"].contains(pending.state) {
                                Button("Keep Recording") {
                                    Task {
                                        if pending.record == nil { await trash.cancelPreparing(pending) }
                                        else { await trash.keepOriginal(pending) }
                                        library.refresh()
                                    }
                                }
                            }
                            Button("Restore") { confirmsRestore = pending }.disabled(pending.record == nil)
                            Button("Confirm Removed") { confirmsRemoved = pending }
                        }.disabled(trash.pendingAddress != nil).buttonStyle(ScarecrowMacActionButtonStyle())
                    }
                }.accessibilityIdentifier("scarecrow.trash.recovery.\(pending.id)")
            }
            audioImportStatus
            if selectedID != nil {
                if landedReviewTimedOut, detail.selectedTab == "Summary" {
                    ScarecrowReviewTimeoutNotice()
                }
                ScarecrowRecordingDetailView(detail: detail, back: {
                    library.cancelOpenRequest()
                    selectedID = nil; landedReviewTimedOut = false; Task { await detail.select(nil) }
                }, recover: recover, runtimeState: runtimeState,
                   readingAnchor: Binding(get: { library.readingState.detailAnchors[selectedID ?? ""] },
                                          set: { if let anchor = $0, !detail.isLoading { library.setDetailAnchor(anchor, address: selectedID ?? "") } }),
                   participantBridge: client.bridge,
                   priorContextCapabilities: capabilities,
                   recoveryEvidence: (library.recordingsDirectory, library.recoveryPlayer),
                   moveToTrash: { confirmsTrash = $0 },
                   voiceReview: { label in
                    voiceCache.viewModel(capabilities: capabilities, bridge: client.bridge,
                                         recordingID: selectedID ?? "", label: label)
                }, audioPlayback: library.playback, audioLibraryRoot: library.recordingsDirectory)
            } else {
                HStack {
                    Text("Library").scarecrowFont(.title2)
                    Spacer()
                    Button("Import Audio…", systemImage: "waveform.badge.plus") { chooseAudioFile() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                        .disabled(!audioImport.canChooseFile || exportPending)
                        .accessibilityIdentifier("scarecrow.recordings.importAudio")
                    refreshButton
                }
                TextField("Search title or transcript", text: Binding(get: { library.query }, set: { value in library.search(value) }))
                    .textFieldStyle(.roundedBorder)
                    .disabled(exportPending)
                    .accessibilityIdentifier("scarecrow.recordings.search")
                Picker("Filter", selection: $library.filter) {
                    ForEach(ScarecrowMacRecordingsViewModel.Filter.allCases, id: \.self) { Text($0.rawValue).tag($0) }
                }
                .pickerStyle(.menu)
                .disabled(exportPending)
                .accessibilityIdentifier("scarecrow.recordings.filter")
                if library.isRefreshing { ProgressView("Refreshing recordings…") }
                searchProgress
                if let error = library.errorMessage { Text(error).foregroundStyle(Color.scarecrowError) }
                if let error = library.searchError { Text(error).foregroundStyle(Color.scarecrowError) }
                if library.searchIncomplete { Text("Results are incomplete; some recording text could not be searched.").foregroundStyle(Color.scarecrowError) }
                if library.visibleRows.isEmpty && !library.isRefreshing && !library.isSearching {
                    Text(searchText.isEmpty ? "No recordings in this filter." : (library.searchIncomplete ? "No matches in the readable results." : "No matching recordings."))
                        .accessibilityIdentifier("scarecrow.recordings.empty")
                }
                Text(library.matchingCountLabel)
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.recordings.count")
                if let error = library.readingStateError { Text(error).foregroundStyle(Color.scarecrowError) }
                ScrollView {
                    LazyVStack(spacing: ScarecrowDesign.Spacing.s) {
                        ForEach(library.visibleRows) { row in recordingCard(row).id(row.canonicalDirectoryName) }
                    }.scrollTargetLayout().accessibilityIdentifier("scarecrow.recordings.catalog")
                }.frame(minHeight: 240, maxHeight: 600)
                 .scrollPosition(id: Binding(get: { library.readingState.libraryAnchor }, set: { if let anchor = $0, !library.isRefreshing { library.setLibraryAnchor(anchor) } }), anchor: .top)
            }
        }
        .task { if autoRefresh { library.configureSearch(client: client); library.refresh(); await trash.refreshRecovery() } }
        .confirmationDialog("Move recording to Trash?", isPresented: Binding(get: { confirmsTrash != nil }, set: { if !$0 { confirmsTrash = nil } }), titleVisibility: .visible) {
            if let row = confirmsTrash {
                Button("Move to Trash", role: .destructive) {
                    library.stopPlayback(for: row.id)
                    confirmsTrash = nil
                    Task {
                        await trash.trash(row, confirmed: true)
                        library.refresh()
                        if selectedID == row.canonicalDirectoryName, trash.errorMessage == nil {
                            selectedID = nil; await detail.select(nil)
                        }
                    }
                }
            }
            Button("Cancel", role: .cancel) { confirmsTrash = nil }
        } message: { Text(ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: confirmsTrash)) }
        .confirmationDialog("Restore this recording?", isPresented: Binding(get: { confirmsRestore != nil }, set: { if !$0 { confirmsRestore = nil } }), titleVisibility: .visible) {
            if let pending = confirmsRestore {
                Button("Restore") { confirmsRestore = nil; Task { await trash.restore(pending, confirmed: true); library.refresh() } }
            }
            Button("Cancel", role: .cancel) { confirmsRestore = nil }
        } message: { Text("The verified recording returns to its original library address if that address is available.") }
        .confirmationDialog("Confirm this recording was removed?", isPresented: Binding(get: { confirmsRemoved != nil }, set: { if !$0 { confirmsRemoved = nil } }), titleVisibility: .visible) {
            if let pending = confirmsRemoved {
                Button("Confirm Removed", role: .destructive) { confirmsRemoved = nil; Task { await trash.confirmRemoved(pending, confirmed: true); library.refresh() } }
            }
            Button("Cancel", role: .cancel) { confirmsRemoved = nil }
        } message: { Text("Confirm only after you have removed the recording yourself. This action clears its pending recovery state; it does not delete files.") }
        .onAppear {
            if consumeOpenRequest() { return }
            if let selectedID, let row = library.rows.first(where: { $0.canonicalDirectoryName == selectedID }) {
                if detail.row?.canonicalDirectoryName == selectedID {
                    detail.updateRow(row)
                } else {
                    detail.selectedTab = library.readingState.detailTabs[selectedID] ?? "Transcript"
                    Task { await detail.select(row) }
                }
            }
        }
        .onChange(of: detail.selectedTab) { _, tab in
            if let selectedID { library.setDetailTab(tab, address: selectedID) }
        }
        .onDisappear { library.playback.stop(); library.recoveryPlayer.stop(); library.flushReadingState() }
        .onChange(of: library.openRequest) { _, _ in consumeOpenRequest() }
        .onChange(of: runtimeState) { _, _ in if autoRefresh { library.refresh() } }
        .onChange(of: library.recordingsDirectory) { _, directory in
            let refreshedClient = ScarecrowRecordingDocumentClient(bridge: client.bridge, recordingsDirectory: directory)
            detail.reconfigure(client: refreshedClient)
            library.configureSearch(client: refreshedClient)
            Task { await detail.select(nil) }
            landedReviewTimedOut = false
        }
        .onChange(of: library.rows) { _, rows in
            if let selectedID {
                if let row = rows.first(where: { $0.canonicalDirectoryName == selectedID }) {
                    if detail.row?.canonicalDirectoryName == selectedID { detail.updateRow(row) }
                    else {
                        detail.selectedTab = library.readingState.detailTabs[selectedID] ?? "Transcript"
                        Task { await detail.select(row) }
                    }
                } else {
                    self.selectedID = nil
                    landedReviewTimedOut = false
                    Task { await detail.select(nil) }
                }
            }
        }
    }

    @ViewBuilder
    private var audioImportStatus: some View {
        if let message = audioImport.statusMessage {
            ScarecrowSessionCard {
                HStack(spacing: ScarecrowDesign.Spacing.m) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        Text(message).scarecrowFont(.caption)
                            .accessibilityIdentifier("scarecrow.recordings.importStatus")
                        if let progress = audioImport.progressFraction {
                            ProgressView(value: progress)
                                .accessibilityLabel("Audio import progress")
                        } else if audioImport.isBusy {
                            ProgressView()
                        }
                    }
                    Spacer(minLength: 0)
                    if audioImport.canCancel {
                        Button(audioImport.cancelLabel) { audioImport.cancel() }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier("scarecrow.recordings.importCancel")
                    } else if audioImport.canRetry {
                        Button(audioImport.retryLabel) { audioImport.retry() }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                            .accessibilityIdentifier("scarecrow.recordings.importResume")
                    }
                }
            }
        }
    }

    private func chooseAudioFile() {
        let panel = NSOpenPanel()
        panel.title = "Import Audio File"
        panel.prompt = "Import Audio"
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = ["wav", "m4a", "mp3"].compactMap { UTType(filenameExtension: $0) }
        panel.begin { result in
            guard result == .OK, let url = panel.url else { return }
            Task { @MainActor in audioImport.importFile(from: url) }
        }
    }

    private func recordingCard(_ row: ScarecrowMacRecordingRow) -> some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Button {
                    library.cancelOpenRequest()
                    selectedID = row.canonicalDirectoryName
                    landedReviewTimedOut = false
                    Task { await detail.select(row) }
                } label: {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        Text(Self.recordingHeadline(row)).scarecrowFont(.headline)
                        Text(Self.recordingSubtitle(row)).scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowTextMuted)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(exportPending)
                .accessibilityIdentifier("scarecrow.recordings.row.\(row.id).open")
                ScarecrowRowAudioExportStatus(row: row, model: audioExport)
                if row.needsRecovery {
                    ScarecrowRecoveryEvidenceView(row: row, root: library.recordingsDirectory, player: library.recoveryPlayer)
                } else {
                    ScarecrowLibraryPlaybackControls(row: row, root: library.recordingsDirectory, playback: library.playback)
                }
                Text(row.libraryStatusLine).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.recordings.status.\(row.canonicalDirectoryName)")
                if case .noRecoverableAudio(let reason) = row.recoveryDisposition {
                    Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                }
                if case .audioImportUnavailable(let reason) = row.recoveryDisposition {
                    Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                }
                if case .phoneImportUnavailable(let reason) = row.recoveryDisposition {
                    Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                }
                if let phase = row.processingPhase { Text(phase).scarecrowFont(.caption.monospaced()) }
                if let details = row.details { Text(details).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary) }
                if let result = library.searchResults.first(where: { $0.address == row.canonicalDirectoryName }) {
                    Text(result.snippet).scarecrowFont(.caption).lineLimit(3)
                }
                Text(Self.locationLabel(row)).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                if let provenance = row.importedSourceDescription {
                    Text(provenance).scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityIdentifier("scarecrow.recordings.importProvenance.\(row.canonicalDirectoryName)")
                }
                if let badge = row.transferBadge { Text(badge.rawValue).scarecrowFont(.caption) }
                Text(row.artifacts.contains(where: { $0.kind == .summary }) ? "Summary saved" : "No summary saved")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                HStack {
                    Button("Transcript") { open(row, tab: "Transcript") }
                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                        .disabled(exportPending)
                        .accessibilityIdentifier(ScarecrowMacContentView.artifactButtonIdentifier(sessionID: row.id, kind: .transcript))
                        .accessibilityLabel(ScarecrowMacContentView.artifactButtonAccessibilityLabel(sessionID: row.id, kind: .transcript))
                    Button("Summary") { open(row, tab: "Summary") }
                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                        .disabled(exportPending)
                        .accessibilityIdentifier(ScarecrowMacContentView.artifactButtonIdentifier(sessionID: row.id, kind: .summary))
                        .accessibilityLabel(ScarecrowMacContentView.artifactButtonAccessibilityLabel(sessionID: row.id, kind: .summary))
                    Spacer()
                    suggestTitleButton(row).buttonStyle(ScarecrowMacArtifactChipStyle())
                    trashButton(row)
                }
                ForEach(row.artifacts.filter { $0.kind == .html || $0.kind == .pdf }) { artifact in
                    Link("\(artifact.kind.rawValue.uppercased()) · original-source snapshot", destination: artifact.url)
                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                }
            }
        }
        .contextMenu {
            suggestTitleButton(row)
            if row.enabledActions.contains(.rename) { Button("Rename") { rename(row) }.disabled(exportPending) }
            if row.enabledActions.contains(.editDetails) { Button("Edit Details") { editDetails(row) }.disabled(exportPending) }
            if row.enabledActions.contains(.shareAudio) { Button("Share Audio", systemImage: "square.and.arrow.up") { share(row) }.disabled(exportPending) }
            if row.enabledActions.contains(.trash) { Button("Move to Trash…", role: .destructive) { confirmsTrash = row }.disabled(trash.pendingAddress != nil || exportPending) }
            if row.enabledActions.contains(.recover) {
                if case .legacyReprocess = row.recoveryDisposition {
                    Button("Review recovery options") { open(row, tab: "Transcript") }.disabled(exportPending)
                } else if case .nativeResume = row.recoveryDisposition {
                    Button(ScarecrowRecordingDetailView.recoveryLabel(for: row)) { recover(row) }
                        .disabled(recoveryIsBusy || exportPending)
                    } else if case .audioImportResume = row.recoveryDisposition {
                        Button("Resume import") { recover(row) }
                            .disabled(audioImport.isBusy || recoveryIsBusy || exportPending)
                    } else if case .phoneImportResume = row.recoveryDisposition {
                        Button("Resume iPhone processing") { recover(row) }
                            .disabled(recoveryIsBusy || exportPending)
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.\(row.id)")
    }

    @ViewBuilder
    private func suggestTitleButton(_ row: ScarecrowMacRecordingRow) -> some View {
        if library.canSuggestTitle(for: row) {
            Button("Suggest title") { suggestTitle(row) }
                .accessibilityIdentifier("scarecrow.recordings.suggestTitle.\(row.canonicalDirectoryName)")
        }
    }

    /// Move to Trash beside the row it affects; the shared dialog confirms it.
    private func trashButton(_ row: ScarecrowMacRecordingRow) -> some View {
        let reason = ScarecrowMacRecordingsViewModel.trashUnavailableReason(row)
        let enabled = reason == nil && trash.pendingAddress == nil && !exportPending
        return Button { confirmsTrash = row } label: {
            Image(systemName: "trash")
                .foregroundStyle(enabled ? Color.scarecrowError : Color.scarecrowDisabledForeground)
                .frame(width: ScarecrowDesign.Metrics.minimumHitTarget, height: ScarecrowDesign.Metrics.minimumHitTarget)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .help(reason ?? "Move to Trash…")
        .accessibilityLabel("Move to Trash")
        .accessibilityHint(reason ?? "Asks for confirmation. The recording can be recovered from Trash.")
        .accessibilityIdentifier("scarecrow.recordings.trash.\(row.canonicalDirectoryName)")
    }

    private func locate(_ pending: ScarecrowRecordingTrash.Pending) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false; panel.allowsMultipleSelection = false
        panel.begin { result in
            guard result == .OK, let url = panel.url else { return }
            Task { await trash.locate(pending, selected: url); library.refresh() }
        }
    }

    private var refreshButton: some View {
        Button { library.refresh() } label: {
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                ScarecrowMotifView(motif: .refreshArrow, size: 20, isDecorative: true)
                Text("Refresh")
            }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .disabled(library.isRefreshing || exportPending)
        .accessibilityIdentifier("scarecrow.recordings.refresh")
    }

    @ViewBuilder
    private var searchProgress: some View {
        if library.isSearching {
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                ScarecrowMotifView(motif: .waitSearch, size: 20, isDecorative: true)
                Text("Searching corrected transcripts…")
            }
        }
    }

    private var recoveryIsBusy: Bool {
        [.recording, .paused, .processing].contains(runtimeState)
    }

    private func open(_ row: ScarecrowMacRecordingRow, tab: String) {
        library.cancelOpenRequest()
        selectedID = row.canonicalDirectoryName
        landedReviewTimedOut = false
        library.setDetailTab(tab, address: row.canonicalDirectoryName)
        detail.selectedTab = tab
        Task { await detail.select(row) }
    }
    /// Lands on the recording the library was asked to open, on the requested tab.
    @discardableResult
    private func consumeOpenRequest() -> Bool {
        guard let request = library.consumeOpenRequest(),
              let row = library.rows.first(where: { $0.canonicalDirectoryName == request.address }) else { return false }
        selectedID = row.canonicalDirectoryName
        landedReviewTimedOut = request.reviewTimedOut
        library.setDetailTab(request.tab, address: row.canonicalDirectoryName)
        detail.selectedTab = request.tab
        Task { await detail.select(row) }
        return true
    }
    private static func locationLabel(_ row: ScarecrowMacRecordingRow) -> String {
        if row.location == .both { return "Available on Mac and iPhone" }
        return switch row.source {
        case .phone: "From iPhone · saved on this Mac"
        case .imported: "Imported audio · saved on this Mac"
        case .local: "Saved on this Mac"
        }
    }
    private static func recordingHeadline(_ row: ScarecrowMacRecordingRow) -> String {
        row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)
    }
    private static func recordingSubtitle(_ row: ScarecrowMacRecordingRow) -> String {
        guard row.displayTitle != nil else { return row.canonicalDirectoryName }
        return "\(row.recordedAt.formatted(date: .abbreviated, time: .shortened)) · \(row.canonicalDirectoryName)"
    }
}

private struct ScarecrowLibraryPlaybackControls: View {
    let row: ScarecrowMacRecordingRow
    let root: URL
    @ObservedObject var playback: ScarecrowRecordingPlayback
    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(row.audioInventory.channels, id: \.name) { channel in
                HStack {
                    channelButton(channel.name, title: Self.channelTitle(channel.name))
                        .disabled(channel.unavailableReason != nil)
                    if let reason = channel.unavailableReason { Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError) }
                }
            }
            if let mixed = row.audioInventory.mixed {
                // Unavailable on most recordings: the reason lives in the help popover, not a caption.
                channelButton(ScarecrowRecordingMixedAlignment.channelName, title: "Mixed")
                    .disabled(mixed.mix == nil)
                    .help(mixed.unavailableReason ?? "Play Mic and System together")
                    .accessibilityHint(mixed.unavailableReason ?? "Plays Mic and System together on one timeline.")
            }
            if playback.recordingID == row.canonicalDirectoryName {
                if let duration = playback.duration, duration > 0 {
                    Slider(value: Binding(get: { min(playback.position, duration) }, set: { playback.seek(to: $0) }), in: 0...duration)
                        .disabled(!playback.canSeek).accessibilityLabel("Recorded audio position")
                    Text("\(playback.position.formatted(.number.precision(.fractionLength(1)))) / \(duration.formatted(.number.precision(.fractionLength(1)))) seconds")
                        .scarecrowFont(.caption.monospaced())
                } else { Text("Seeking unavailable while audio duration is unknown.").scarecrowFont(.caption) }
                if let error = playback.error { Text(error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError) }
                Button("Stop", systemImage: "stop.fill") { playback.stop() }.buttonStyle(ScarecrowMacArtifactChipStyle())
            }
            if let reason = row.audioInventory.unavailableReason { Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted) }
        }
    }
    private func channelButton(_ name: String, title: String) -> some View {
        let selected = playback.recordingID == row.canonicalDirectoryName && playback.channelName == name
        return Button {
            if selected {
                if playback.isPlaying { playback.pause() } else { playback.resume() }
            } else {
                playback.play(recordingID: row.canonicalDirectoryName, session: root.appendingPathComponent(row.canonicalDirectoryName),
                              libraryRoot: root, channelName: name)
            }
        } label: {
            Label(title, systemImage: selected && playback.isPlaying ? "pause.fill" : "play.fill")
        }.buttonStyle(ScarecrowMacArtifactChipStyle())
         .accessibilityIdentifier("scarecrow.recordings.play.\(row.canonicalDirectoryName).\(name)")
    }

    private static func channelTitle(_ name: String) -> String {
        switch name {
        case "mic": "Mic"
        case "sys": "System"
        case "imported": "Imported"
        default: name.capitalized
        }
    }
}
