import AppKit
import SwiftUI
import ScarecrowShared
import UniformTypeIdentifiers

struct ScarecrowRecordingExportSheet: View {
    @ObservedObject var model: ScarecrowRecordingExportViewModel
    let row: ScarecrowMacRecordingRow
    let document: ScarecrowRecordingDocument
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            Text("Export Recording").scarecrowFont(.headline)
            Picker("Format", selection: $model.options.format) {
                Text("Markdown").tag(ScarecrowRecordingExportOptions.Format.md)
                Text("Text").tag(ScarecrowRecordingExportOptions.Format.txt)
                Text("JSON").tag(ScarecrowRecordingExportOptions.Format.json)
                Text("SRT").tag(ScarecrowRecordingExportOptions.Format.srt).disabled(Self.subtitleUnavailableReason(document) != nil)
                Text("WebVTT").tag(ScarecrowRecordingExportOptions.Format.vtt).disabled(Self.subtitleUnavailableReason(document) != nil)
            }.disabled(model.isBusy).accessibilityIdentifier("scarecrow.export.format")
            Grid(alignment: .leading, horizontalSpacing: ScarecrowDesign.Spacing.l) {
                GridRow { Toggle("Speakers", isOn: $model.options.speakers); Toggle("Timestamps", isOn: $model.options.timestamps) }
                GridRow { Toggle("Summary", isOn: $model.options.summary); Toggle("Participants", isOn: $model.options.participants) }
                GridRow { Toggle("Notes", isOn: $model.options.notes); Toggle("Tasks", isOn: $model.options.tasks) }
                GridRow {
                    Toggle("References", isOn: $model.options.references)
                        .disabled([.srt, .vtt].contains(model.options.format))
                        .accessibilityIdentifier("scarecrow.export.references")
                }
            }.disabled(model.isBusy)
            if let reason = Self.subtitleUnavailableReason(document) {
                Text(reason).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            }
            if model.isPending {
                HStack {
                    ProgressView(model.isCancelling ? "Finishing cancellation…" : "Preparing export…")
                    if !model.isCancelling { Button("Cancel") { model.cancel() } }
                }.accessibilityIdentifier("scarecrow.export.pending")
            }
            if let artifact = model.artifact {
                ForEach(artifact.warnings, id: \.self) { warning in
                    Text(Self.warningText(warning)).foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.export.warning.\(warning)")
                }
            }
            if let error = model.errorMessage {
                Text(error).foregroundStyle(Color.scarecrowError).textSelection(.enabled)
                    .accessibilityIdentifier("scarecrow.export.error")
            }
            if let status = model.statusMessage { Text(status).scarecrowFont(.caption) }
            HStack {
                if model.artifact != nil {
                    Button("Regenerate") { model.prepare(row: row, document: document) }
                        .disabled(model.isBusy || ([.srt, .vtt].contains(model.options.format) && Self.subtitleUnavailableReason(document) != nil))
                        .accessibilityIdentifier("scarecrow.export.regenerate")
                } else if !model.isPending {
                    Button("Retry Export") { model.prepare(row: row, document: document) }
                        .disabled(model.isBusy || ([.srt, .vtt].contains(model.options.format) && Self.subtitleUnavailableReason(document) != nil))
                        .accessibilityIdentifier("scarecrow.export.retry")
                }
                Spacer()
                Button("Done") { dismiss() }
            }
            ViewThatFits(in: .horizontal) {
                HStack { saveAction; revealAction; copyAction; shareAction }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    HStack { saveAction; revealAction }
                    HStack { copyAction; shareAction }
                }
            }
            .disabled(model.artifact == nil || model.isBusy)
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .padding(24).frame(minWidth: 420)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.export.sheet")
        .onDisappear { model.navigationChanged() }
        .task(id: model.options) {
            guard model.artifact == nil, !model.isPending, !model.isBusy,
                  !([.srt, .vtt].contains(model.options.format) && Self.subtitleUnavailableReason(document) != nil) else { return }
            model.prepare(row: row, document: document)
        }
    }

    private var saveAction: some View {
        Button("Save a Copy…", systemImage: "square.and.arrow.down") {
            let name = "recording.\(model.options.format.rawValue)"
            model.chooseAndSave { await Self.chooseDestination(defaultName: name) }
        }.accessibilityIdentifier("scarecrow.export.save")
    }

    private var revealAction: some View {
        Button("Reveal", systemImage: "folder") {
            Task {
                if let url = await model.perform(.reveal)?.value {
                    NSWorkspace.shared.activateFileViewerSelecting([url])
                }
            }
        }.accessibilityIdentifier("scarecrow.export.reveal")
    }

    private var copyAction: some View {
        Button("Copy", systemImage: "doc.on.doc") { model.copy(recordingID: row.canonicalDirectoryName) }
            .disabled(model.artifact == nil || model.isBusy)
            .accessibilityIdentifier("scarecrow.export.copy")
    }

    @ViewBuilder private var shareAction: some View {
        if let text = model.shareText {
            ShareLink(item: text) { Label("Share", systemImage: "square.and.arrow.up") }
                .disabled(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                .accessibilityIdentifier("scarecrow.export.share")
        } else {
            Button("Share", systemImage: "square.and.arrow.up") { }
                .disabled(true)
                .accessibilityIdentifier("scarecrow.export.share")
        }
    }

    static func subtitleUnavailableReason(_ document: ScarecrowRecordingDocument) -> String? {
        let entries = document.entries.filter { $0.entryType == "transcript" && !$0.isDeleted && !$0.text.isEmpty }
        if entries.isEmpty || entries.contains(where: { $0.words?.isEmpty != false }) {
            return "Subtitles require original word timing. Text export remains available."
        }
        if entries.contains(where: { $0.isModified }) {
            return "Subtitles are unavailable for edits without word alignment."
        }
        if Set(entries.map(\.source)).count != 1 || !entries.allSatisfy({ ["mic", "sys"].contains($0.source) }) {
            return "Subtitles require one raw audio source with a verified archive clock."
        }
        return nil
    }

    static func warningText(_ warning: String) -> String {
        if warning == "references_unavailable" { return "References are unavailable or out of date and were omitted." }
        if warning == "subtitle_transcript_only" { return "Subtitles contain transcript cues only; summary, notes, tasks and participants are omitted." }
        return warning == "selected_summary_stale"
            ? "The selected summary is out of date after transcript changes. It is included as selected."
            : warning.replacingOccurrences(of: "_", with: " ")
    }

    /// Shared destination UI for canonical exports and local reports. Cancellation returns no URL.
    @MainActor
    static func chooseDestination(defaultName: String) async -> URL? {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = defaultName
        panel.canCreateDirectories = true
        return await withCheckedContinuation { continuation in
            panel.begin { result in continuation.resume(returning: result == .OK ? panel.url : nil) }
        }
    }
}
