import SwiftUI
import ScarecrowShared

struct ScarecrowEnrichmentSettingsSection: View {
    @ObservedObject var model: ScarecrowEnrichmentConfigurationModel
    @State private var showsCatalog = false
    @SceneStorage("scarecrow.references.settings.pending") private var pendingArchive = ""
    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Toggle("Suggest catalog references", isOn: Binding(get: { model.isEnabled }, set: { enabled in
                    Task { _ = await model.setMode(enabled ? .localCatalog : .off) }
                }))
                .disabled(!model.isSupported || model.isBusy || model.hasPending || model.configuration?.settingsStatus == "invalid")
                .accessibilityIdentifier("scarecrow.settings.references.enabled")
                ScarecrowSettingsInfoButton(
                    subject: "Suggest catalog references",
                    message: ScarecrowSettingsHelp.catalogReferences,
                    identifier: "scarecrow.settings.references.enabled.info")
            }
            HStack {
                Button("Edit reference catalog…") { showsCatalog = true }
                    .buttonStyle(ScarecrowMacActionButtonStyle()).disabled(!model.isSupported)
                if model.isBusy { ScarecrowMotifView(motif: .waitSave, isDecorative: true) }
            }
            if !model.isSupported {
                Text("Connect a recorder that supports references.").scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            } else if model.configuration?.catalogCount == 0 && model.configuration?.catalogStatus != "invalid" {
                Text("Add references to your catalog to begin.").scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            }
            if let error = model.errorMessage {
                Text(verbatim: error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                HStack {
                    if model.hasPending {
                        Button("Retry save") { Task { _ = await model.retryPending() } }
                        Button("Discard retry") { model.discardRetry() }
                    } else { Button("Reload") { model.reload() } }
                }.disabled(model.isBusy)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.references")
        .onAppear { model.restorePending(pendingArchive) }
        .onChange(of: model.pendingArchive) { _, archive in pendingArchive = archive }
        .sheet(isPresented: $showsCatalog) { ScarecrowEnrichmentCatalogEditor(model: model) }
    }
}
