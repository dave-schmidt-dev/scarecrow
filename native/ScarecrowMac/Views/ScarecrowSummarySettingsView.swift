import SwiftUI
import ScarecrowShared

/// Summary template editor; the validation verdict from the recorder shows inline.
struct ScarecrowSummarySettingsView: View {
    @ObservedObject var model: ScarecrowSummaryTemplateViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Summary template").scarecrowFont(ScarecrowFont.section)
                .accessibilityAddTraits(.isHeader)
            TextEditor(text: $model.draft)
                .scarecrowFont(.body.monospaced())
                .frame(minHeight: 96, maxHeight: 160)
                .accessibilityIdentifier("models.summaryTemplate.editor")
            if let message = model.validationMessage {
                Text(message)
                    .foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("models.summaryTemplate.error")
            }
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Save template") { model.save() }
                    .disabled(!model.canSave)
                    .accessibilityIdentifier("models.summaryTemplate.save")
                Button("Use built-in") { model.useBuiltIn() }
                    .disabled(!model.canUseBuiltIn)
                    .accessibilityIdentifier("models.summaryTemplate.builtIn")
            }
            Text(model.statusMessage)
                .scarecrowFont(ScarecrowFont.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("models.summaryTemplate.status")
        }
        .onAppear { model.load() }
    }
}
