import SwiftUI
import ScarecrowShared

/// Codepoint evidence remains unchanged; only the displayed highlight expands to graphemes.
enum ScarecrowRichDisplayRange {
    static func range(_ scalars: Range<Int>, in text: String) -> Range<String.Index>? {
        guard scalars.lowerBound >= 0, scalars.upperBound <= text.unicodeScalars.count, !scalars.isEmpty else { return nil }
        let lower = text.unicodeScalars.index(text.unicodeScalars.startIndex, offsetBy: scalars.lowerBound)
        let upper = text.unicodeScalars.index(text.unicodeScalars.startIndex, offsetBy: scalars.upperBound)
        let boundaries = Array(text.indices) + [text.endIndex]
        guard let start = boundaries.last(where: { $0 <= lower }), let end = boundaries.first(where: { $0 >= upper }) else { return nil }
        return start..<end
    }
    static func utf16(_ scalars: Range<Int>, in text: String) -> NSRange? {
        range(scalars, in: text).map { NSRange($0, in: text) }
    }
}

struct ScarecrowRichTranscriptText: View {
    let text: String
    let highlight: Range<Int>?
    var body: some View {
        if let highlight, let range = ScarecrowRichDisplayRange.range(highlight, in: text) {
            Text(String(text[..<range.lowerBound])) + Text(String(text[range])).underline().bold()
                + Text(String(text[range.upperBound...]))
        } else { Text(text) }
    }
}

struct ScarecrowRichSourceMark: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let item: ScarecrowRichItem
    @State private var showsSources = false
    var body: some View {
        Button { showsSources.toggle() } label: { Image(systemName: "text.quote") }
            .buttonStyle(.plain).foregroundStyle(Color.scarecrowTextSecondary)
            .help("Sources for this \(item.kind)").accessibilityLabel("Sources for \(item.text)")
            .accessibilityIdentifier("scarecrow.rich.sources.\(item.id)")
            .popover(isPresented: $showsSources) {
                ScrollView {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                    Text("Sources").scarecrowFont(.headline)
                    ForEach(detail.richTranscript.locations(for: item)) { location in
                        let ref = item.references[location.refIndex]
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            if ref.origin == "prior_summary" {
                                Text(ref.title ?? "Earlier summary").scarecrowFont(.headline)
                                Text("Frozen summary · \(ref.versionID ?? "")").scarecrowFont(.caption)
                                if ref.staleAtAdmission == true { Text("Stale when included").scarecrowFont(.caption) }
                            } else {
                                Text(ref.provenance == "human_addition" ? "Human addition" : ref.provenance == "human_correction" ? "Human correction" : "Transcript")
                                    .scarecrowFont(.caption)
                            }
                            Text(verbatim: ref.quote).textSelection(.enabled)
                            if location.canJump {
                                Button("Show transcript") { showsSources = false; detail.navigateRichSource(location) }
                            } else {
                                Text(ref.origin == "prior_summary" ? "Frozen earlier-summary excerpt. No transcript jump is available." : location.state == "changed" ? "Text changed since this summary." : location.state == "deleted" ? "The source line was removed." : "The source is unavailable.")
                                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                    }
                    if item.references.isEmpty { Text("No verified sources for this item.") }
                }.padding()
                }.frame(width: 380, height: 420)
            }
    }
}

struct ScarecrowRichSummarySection: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let section: ScarecrowSummarySections.Section
    let items: [ScarecrowRichItem]
    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            ScarecrowSummaryMarkdownView(markdown: section.text.components(separatedBy: "\n").first ?? "")
            ForEach(items) { item in
                HStack(alignment: .firstTextBaseline) {
                    ScarecrowSummaryMarkdownView(markdown: (item.section == "key_points" ? "- " : item.kind == "quote" ? "> " : "") + ScarecrowRichArtifact.escape(item.text))
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .contentShape(Rectangle()).onTapGesture { detail.beginSummarySection(section.index) }
                        .focusable().onKeyPress(keys: [.space, .return]) { _ in detail.beginSummarySection(section.index); return .handled }
                        .accessibilityIdentifier(detail.richTranscript.highlightedItem == item.id ? "scarecrow.rich.item.highlighted" : "")
                        .accessibilityAddTraits(.isButton).accessibilityAction { detail.beginSummarySection(section.index) }
                    ScarecrowRichSourceMark(detail: detail, item: item)
                }
                .padding(4)
                .background(detail.richTranscript.highlightedItem == item.id ? Color.scarecrowAccent.opacity(0.12) : Color.clear)
                .id("rich.item."+item.id)
            }
        }.scrollTargetLayout()
    }
}

struct ScarecrowRichReverseMarks: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    @ObservedObject var references: ScarecrowEnrichmentModel
    let entry: ScarecrowRecordingEntry
    @State private var showsItems = false
    @State private var showsReferences = false
    var body: some View {
        let items = detail.verifiedRichArtifact == nil ? [] : detail.richTranscript.items(for: entry.id)
        let catalog = detail.verifiedReferences(for: entry)
        HStack {
            if !items.isEmpty {
                Button { showsItems.toggle() } label: { Image(systemName: "text.quote") }
                    .buttonStyle(.plain).help("Summary items citing this line")
                    .accessibilityLabel("Summary items citing this line")
                    .accessibilityIdentifier("scarecrow.rich.reverse.\(entry.id)")
                    .popover(isPresented: $showsItems) {
                        ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            Text("Cited in summary").scarecrowFont(.headline)
                            ForEach(items) { item in
                                Button(item.text) { showsItems = false; detail.navigateRichItem(item, from: entry) }
                            }
                        }.padding()
                        }.frame(width: 360, height: 360)
                    }
            }
            if !catalog.isEmpty {
                Button { showsReferences.toggle() } label: { Image(systemName: "book") }
                    .buttonStyle(.plain).help("Catalog references in this line")
                    .accessibilityLabel("Catalog references in this line")
                    .accessibilityIdentifier("scarecrow.rich.catalog.\(entry.id)")
                    .popover(isPresented: $showsReferences) {
                        ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            Text("Catalog references").scarecrowFont(.headline)
                            ForEach(catalog) { ref in
                                Text(ref.title).bold(); Text(verbatim: ref.surface)
                                Text(ref.state.rawValue).scarecrowFont(.caption)
                            }
                        }.padding()
                        }.frame(width: 360, height: 360)
                    }
            }
        }.foregroundStyle(Color.scarecrowTextSecondary)
    }
}
