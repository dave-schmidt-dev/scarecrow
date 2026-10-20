import SwiftUI
import ScarecrowShared

struct ScarecrowEnrichmentCatalogEditor: View {
    @ObservedObject var model: ScarecrowEnrichmentConfigurationModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft: ScarecrowCatalogEntry?
    @State private var aliasText = ""
    @State private var urlText = ""
    @State private var details: [Detail] = []
    @State private var localError: String?
    @State private var draftRevision = 0
    @SceneStorage("scarecrow.references.catalog.draft") private var restoredDraft = ""
    struct Detail: Identifiable, Codable { let id = UUID(); var key: String; var value: String }

    struct Draft: Codable {
        var entry: ScarecrowCatalogEntry
        var aliases: String
        var url: String
        var details: [Detail]
        var revision: Int
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack {
                Text("Reference catalog").scarecrowFont(.section)
                Spacer()
                Button("Done") { saveDraftRestoration(); dismiss() }
            }
            if let error = model.errorMessage {
                Text(verbatim: error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                HStack {
                    if model.hasPending {
                        Button("Retry save") { Task { if await model.retryPending() { draft = nil; restoredDraft = "" } } }
                        Button("Discard retry") { model.discardRetry() }
                    } else { Button("Reload") { model.reload() } }
                }.disabled(model.isBusy)
            }
            if let error = localError { Text(verbatim: error).foregroundStyle(Color.scarecrowError) }
            if model.configuration?.catalogStatus == "invalid" {
                Text("The catalog could not be read. Its original file is kept. Reload after repairing it.")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        ForEach(model.entries) { entry in
                            HStack {
                                Button { edit(entry) } label: { Text(verbatim: entry.displayName) }.buttonStyle(.plain)
                                Spacer()
                                Button { Task { await model.remove(entry) } } label: { Image(systemName: "minus.circle") }
                                    .help("Remove reference").accessibilityLabel("Remove \(entry.displayName)")
                            }.disabled(model.isBusy || model.hasPending || draft != nil)
                        }
                        if model.entries.isEmpty { Text("Your catalog is empty.").foregroundStyle(Color.scarecrowTextSecondary) }
                    }
                }.frame(minHeight: 60, maxHeight: 180)
                Button("Add reference") { edit(.init()) }.disabled(model.isBusy || model.hasPending || draft != nil)
                if model.removedEntry != nil {
                    Button("Undo removal") { Task { await model.undoRemoval() } }.disabled(model.isBusy || model.hasPending || draft != nil)
                }
                if draft != nil {
                    Divider()
                    ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            TextField("Name", text: Binding(get: { draft?.displayName ?? "" }, set: { draft?.displayName = $0 }))
                            Text("Aliases, one per line. Leave blank to match the name.").scarecrowFont(.caption)
                            TextEditor(text: $aliasText).frame(minHeight: 48, maxHeight: 90)
                            TextField("HTTPS URL (optional)", text: $urlText)
                            ForEach($details) { $detail in
                                HStack(alignment: .top) {
                                    TextField("Detail", text: $detail.key)
                                    TextField("Value", text: $detail.value, axis: .vertical)
                                    Button { details.removeAll { $0.id == detail.id } } label: { Image(systemName: "minus.circle") }
                                        .accessibilityLabel("Remove detail")
                                }
                            }
                            Button("Add detail") { details.append(.init(key: "", value: "")) }.disabled(details.count >= 32)
                            HStack {
                                Button("Save") { save() }.disabled(model.isBusy || model.hasPending || draft?.displayName.isEmpty != false)
                                Button("Cancel edit") { draft = nil; restoredDraft = "" }.disabled(model.hasPending)
                            }
                        }.disabled(model.hasPending)
                    }
                }
            }
        }
        .padding(ScarecrowDesign.Spacing.l)
        .frame(minWidth: 360, idealWidth: 480, maxWidth: 700, minHeight: 320, idealHeight: 520)
        .background(Color.scarecrowBackground)
        .accessibilityIdentifier("scarecrow.references.catalog")
        .onAppear(perform: restoreDraft)
        .onDisappear(perform: saveDraftRestoration)
        .onChange(of: draft) { _, _ in saveDraftRestoration() }
        .onChange(of: aliasText) { _, _ in saveDraftRestoration() }
        .onChange(of: urlText) { _, _ in saveDraftRestoration() }
        .onChange(of: details.map { [$0.key, $0.value] }) { _, _ in saveDraftRestoration() }
    }
    private func edit(_ value: ScarecrowCatalogEntry) {
        draft = value; aliasText = value.aliases.joined(separator: "\n"); urlText = value.url ?? ""
        details = value.metadata.keys.sorted().map { .init(key: $0, value: value.metadata[$0] ?? "") }
        draftRevision = model.configuration?.catalogRevision ?? 0
        localError = nil
    }
    private func save() {
        guard var value = draft else { return }
        let keys = details.map(\.key)
        guard Set(keys).count == keys.count, keys.allSatisfy({ !$0.isEmpty }) else {
            localError = "Each detail needs a different, nonempty name."; return
        }
        value.aliases = aliasText.isEmpty ? [value.displayName] : aliasText.components(separatedBy: "\n").filter { !$0.isEmpty }
        value.url = urlText.isEmpty ? nil : urlText
        value.metadata = Dictionary(uniqueKeysWithValues: details.map { ($0.key, $0.value) })
        do { _ = try ScarecrowCatalogEntry.decode(value.dictionary) }
        catch { localError = "Check the name, aliases, HTTPS URL and detail lengths."; return }
        draft = value; saveDraftRestoration()
        Task { if await model.save(value, expectedRevision: draftRevision) { draft = nil; restoredDraft = "" } }
    }
    private func saveDraftRestoration() {
        guard let value = draft, let library = model.configuration?.libraryID else { return }
        let state = Draft(entry: value, aliases: aliasText, url: urlText, details: details, revision: draftRevision)
        guard let data = try? JSONEncoder().encode(state), data.count <= 128*1024 else { return }
        restoredDraft = library + "\n" + data.base64EncodedString()
    }
    private func restoreDraft() {
        guard draft == nil, let library = model.configuration?.libraryID else { return }
        let fields = restoredDraft.split(separator: "\n", maxSplits: 1).map(String.init)
        guard fields.count == 2, fields[0] == library, let data = Data(base64Encoded: fields[1]),
              data.count <= 128*1024, let value = try? JSONDecoder().decode(Draft.self, from: data) else { return }
        draft = value.entry; aliasText = value.aliases; urlText = value.url
        details = value.details; draftRevision = value.revision
        if draftRevision != model.configuration?.catalogRevision {
            localError = "The catalog changed while this draft was saved. Cancel edit and reopen the reference before saving."
        }
    }
}
