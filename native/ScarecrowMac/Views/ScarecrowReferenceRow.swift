import SwiftUI
import ScarecrowShared

struct ScarecrowReferenceRow: View {
    let item: ScarecrowReference
    let isBusy: Bool
    let stale: Bool
    var navigate: ((ScarecrowReference) -> Void)?
    let decide: (String) -> Void
    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            HStack(alignment: .top) {
                Text(verbatim: item.title).scarecrowFont(.label).textSelection(.enabled)
                Spacer(minLength: 4)
                if item.state == .proposed {
                    Button { decide("accept") } label: { Image(systemName: "checkmark") }
                        .help("Accept reference").accessibilityLabel("Accept reference")
                        .disabled(isBusy || stale || item.mappingStatus == "detached" || !item.catalogAvailable)
                    Button { decide("reject") } label: { Image(systemName: "xmark") }
                        .help("Reject reference").accessibilityLabel("Reject reference").disabled(isBusy || stale)
                } else {
                    Text(item.state == .accepted ? "Accepted" : "Rejected").scarecrowFont(.caption)
                    Button("Undo") { decide("undo") }.disabled(isBusy || stale)
                }
            }.buttonStyle(ScarecrowMacActionButtonStyle())
            HStack(alignment: .firstTextBaseline) {
                Text(verbatim: ["Transcript", item.surface.caseInsensitiveCompare(item.title) == .orderedSame ? nil : item.surface, item.timestamp].compactMap { $0 }.joined(separator: " · "))
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                if let navigate, ["exact", "shifted"].contains(item.mappingStatus) && !stale {
                    Button { navigate(item) } label: { Image(systemName: "text.magnifyingglass") }
                        .buttonStyle(.plain).help("Show transcript line").accessibilityLabel("Show transcript line")
                }
            }
            if let url = item.url {
                Text(verbatim: url).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary).textSelection(.enabled)
            }
            if !item.metadata.isEmpty {
                DisclosureGroup("Details") {
                    ForEach(item.metadata.keys.sorted(), id: \.self) { key in
                        Text(verbatim: "\(key): \(item.metadata[key] ?? "")").scarecrowFont(.caption).textSelection(.enabled)
                    }
                }
            }
            if let warning = item.warning {
                Text(verbatim: warning).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            }
        }
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .accessibilityIdentifier("scarecrow.references.item.\(item.id)")
    }
}
