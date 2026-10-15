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
            }.disabled(model.isBusy).accessibilityIdentifier("scarecrow.export.format")
            Grid(alignment: .leading, horizontalSpacing: ScarecrowDesign.Spacing.l) {
                GridRow { Toggle("Speakers", isOn: $model.options.speakers); Toggle("Timestamps", isOn: $model.options.timestamps) }
                GridRow { Toggle("Summary", isOn: $model.options.summary); Toggle("Participants", isOn: $model.options.participants) }
                GridRow { Toggle("Notes", isOn: $model.options.notes); Toggle("Tasks", isOn: $model.options.tasks) }
            }.disabled(model.isBusy)
            if model.isPending {
                HStack {
                    ProgressView("Preparing export…")
                    Button("Cancel") { model.cancel() }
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
                Button(model.artifact == nil ? "Prepare Export" : "Regenerate") { model.prepare(row: row, document: document) }
                    .disabled(model.isBusy)
                    .accessibilityIdentifier("scarecrow.export.prepare")
                Spacer()
                Button("Done") { dismiss() }
            }
            HStack {
                Button("Save a Copy…", systemImage: "square.and.arrow.down") {
                    let name = "recording.\(model.options.format.rawValue)"
                    model.chooseAndSave { await Self.chooseDestination(defaultName: name) }
                }.accessibilityIdentifier("scarecrow.export.save")
                Button("Reveal", systemImage: "folder") {
                    Task {
                        if let url = await model.perform(.reveal)?.value {
                            NSWorkspace.shared.activateFileViewerSelecting([url])
                        }
                    }
                }.accessibilityIdentifier("scarecrow.export.reveal")
                Button("Share", systemImage: "square.and.arrow.up") { model.perform(.share) }
                    .accessibilityIdentifier("scarecrow.export.share")
            }.disabled(model.artifact == nil || model.isBusy)
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .padding(24).frame(minWidth: 420)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.export.sheet")
        .onDisappear { model.navigationChanged() }
        .sheet(item: $model.sharedArtifact) { artifact in
            VStack(spacing: ScarecrowDesign.Spacing.m) {
                ShareLink(item: artifact.fileURL) { Label("Open Share Sheet", systemImage: "square.and.arrow.up") }
                Button("Done") { model.sharedArtifact = nil }
            }.padding(24).buttonStyle(ScarecrowMacActionButtonStyle())
        }
    }

    static func warningText(_ warning: String) -> String {
        warning == "selected_summary_stale"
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
