import AppKit
import AVFAudio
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
                    audioImport: audioImport,
                    capabilities: model.capabilities,
                    runtimeState: model.runtimeState,
                    detail: libraryDetail,
                    audioExport: exports.model,
                    suggestTitle: { recordings.suggestTitle(for: $0, bridge: model.bridge, preferences: model.recordingDefaultsStore) },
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
                        switch row.recoveryDisposition {
                        case .legacyReprocess(let markerDigest):
                            selection = .capture
                            model.reprocessLegacyRecording(
                                sessionID: row.canonicalDirectoryName,
                                markerDigest: markerDigest)
                        case .nativeResume:
                            selection = .capture
                            model.recoverProcessing(sessionID: row.canonicalDirectoryName)
                        case .audioImportResume(let stageID, let intentID, let intentDigest):
                            Task { await audioImport.resume(stageID: stageID, intentID: intentID, intentDigest: intentDigest) }
                        case .phoneImportResume(let directory, let pairID, let intentID, let intentDigest):
                            Task {
                                _ = try? await phoneProcessingAdmission?.resume(
                                    directory: directory,
                                    pairID: pairID,
                                    intentID: intentID,
                                    intentDigest: intentDigest)
                                recordings.refresh()
                            }
                        case .none, .legacyUnavailable, .unavailable, .noRecoverableAudio,
                             .audioImportUnavailable, .phoneImportUnavailable:
                            break
                        }
                    })
            }
            .id(shareExporter.recordingsDirectory.standardizedFileURL)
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
        content(.init(model: model, selectChannel: { channelRow = $0 }))
        .confirmationDialog("Share audio channel", isPresented: Binding(
            get: { channelRow != nil }, set: { if !$0 { channelRow = nil } }),
            titleVisibility: .visible) {
            if let row = channelRow {
                ForEach(row.audioInventory.channels.filter { $0.unavailableReason == nil && !$0.segments.isEmpty }, id: \.name) { channel in
                    Button(ScarecrowRecordingAudioChannel.displayName(for: channel.name)) {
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
