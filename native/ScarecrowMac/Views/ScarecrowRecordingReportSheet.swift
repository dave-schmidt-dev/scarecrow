import AppKit
import ScarecrowShared
import SwiftUI

struct ScarecrowRecordingReportSheet: View {
    @ObservedObject var model: ScarecrowRecordingReportViewModel
    let row: ScarecrowMacRecordingRow
    let document: ScarecrowRecordingDocument
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            Text("Create Report").scarecrowFont(.headline)
            Picker("Template", selection: $model.templateID) {
                ForEach(model.templates) { template in Text(template.label).tag(template.id) }
            }.accessibilityIdentifier("scarecrow.report.template")
            TextField("Goal (optional)", text: $model.goal)
            TextField("Meeting cadence (optional)", text: $model.cadence)
            Text(model.status).scarecrowFont(.caption).accessibilityIdentifier("scarecrow.report.status")
            if model.isPending {
                HStack { ProgressView(); Button("Cancel") { model.cancel() } }
            } else if model.isLoadingStatus {
                ProgressView()
            }
            if let artifact = model.artifact, !artifact.warnings.isEmpty {
                Text("Some proposed content was omitted because its source or owner could not be verified.")
                    .foregroundStyle(Color.scarecrowTextSecondary).accessibilityIdentifier("scarecrow.report.warning")
            }
            if let error = model.errorMessage {
                Text(error).foregroundStyle(Color.scarecrowError).textSelection(.enabled)
                    .accessibilityIdentifier("scarecrow.report.error")
            }
            HStack {
                Button(model.primaryActionTitle) { Task { await model.primaryAction(row: row, document: document) } }
                    .disabled(!model.canGenerate).accessibilityIdentifier("scarecrow.report.generate")
                if let artifact = model.artifact {
                    Button("Open Report", systemImage: "doc.text") {
                        NSWorkspace.shared.open(artifact.fileURL)
                    }.disabled(model.isPending).accessibilityIdentifier("scarecrow.report.open")
                }
                Button("Save a Copy…", systemImage: "square.and.arrow.down") {
                    Task {
                        let artifact = model.artifact
                        let destination = await ScarecrowRecordingExportSheet.chooseDestination(defaultName: "report.md")
                        await model.saveCopy(to: destination, expected: artifact)
                    }
                }.disabled(model.artifact == nil || model.isPending).accessibilityIdentifier("scarecrow.report.save")
                Spacer()
                Button("Done") { dismiss() }
            }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .padding(24).frame(minWidth: 420)
        .accessibilityIdentifier("scarecrow.report.sheet")
        .task {
            await model.loadTemplates()
            await model.loadStatus(row: row, document: document)
        }
        .onDisappear { model.cancel() }
    }
}
