import SwiftUI
import ScarecrowShared

struct ScarecrowReferencesSection: View {
    @ObservedObject var model: ScarecrowEnrichmentModel
    var navigate: ((ScarecrowReference) -> Void)? = nil
    @State private var showsRejected = false
    @SceneStorage private var pendingArchive: String

    init(model: ScarecrowEnrichmentModel, restorationScope: String = "detail", navigate: ((ScarecrowReference) -> Void)? = nil) {
        self.model = model; self.navigate = navigate
        _pendingArchive = SceneStorage(wrappedValue: "", "scarecrow.references.decisions.pending." + restorationScope)
    }

    var body: some View {
        if model.isSupported && model.isApplicable {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack {
                    Text("References").scarecrowFont(.section).accessibilityAddTraits(.isHeader)
                    Spacer()
                    if model.isBusy {
                        ScarecrowMotifView(motif: .waitCompact, isDecorative: true)
                        Text("Updating…").scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    } else {
                        Button { model.reload() } label: { Image(systemName: "arrow.clockwise") }
                            .buttonStyle(.plain).help("Reload references").accessibilityLabel("Reload references")
                    }
                }
                if let error = model.errorMessage {
                    Text(verbatim: error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                    if model.pendingReferenceID != nil {
                        HStack {
                            Button("Retry action") { Task { await model.retryPending() } }
                            Button("Discard retry") { model.discardRetry() }
                        }.disabled(model.isBusy)
                    }
                }
                if model.snapshot?.status == "stale" {
                    Text("The transcript changed. These references need reconciliation.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    Button("Refresh references") { Task { await model.reconcile() } }.disabled(model.isBusy)
                } else if model.snapshot?.status == "incomplete" || model.workStatus == "incomplete" {
                    Text("Some references may be missing. Saved decisions are kept.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    Button("Refresh references") { Task { await model.reconcile() } }.disabled(model.isBusy)
                } else if model.workStatus == "unavailable" {
                    Text("The catalog is unavailable. Recording can continue.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                }
                if model.items.isEmpty && !model.isBusy && model.errorMessage == nil {
                    Text("No references yet. Add names in Settings → Recording defaults.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                }
                ForEach(model.items.filter { $0.state != .rejected }) { item in row(item) }
                let rejected = model.items.filter { $0.state == .rejected }
                if !rejected.isEmpty {
                    DisclosureGroup("Rejected (\(rejected.count))", isExpanded: $showsRejected) {
                        ForEach(rejected) { item in row(item) }
                    }
                }
                if model.hasMore {
                    Button("More references") { Task { await model.loadMore() } }.disabled(model.isBusy)
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.references")
            .onAppear { model.restorePending(pendingArchive) }
            .onChange(of: model.pendingArchive) { _, archive in pendingArchive = archive }
        }
    }
    private func row(_ item: ScarecrowReference) -> some View {
        ScarecrowReferenceRow(item: item,
            isBusy: model.isBusy || model.pendingReferenceID != nil,
            stale: model.snapshot?.status == "stale", navigate: navigate,
            decide: { action in Task { await model.decide(item, action: action) } })
    }
}
