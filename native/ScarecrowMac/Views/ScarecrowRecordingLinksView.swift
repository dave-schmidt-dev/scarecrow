import SwiftUI
import ScarecrowShared

/// Connected earlier recordings on a saved recording: one chip per confirmed link with an ×
/// to remove (Undo for 8 s), then undecided suggestions as pending rows.
///
/// Why a recording matched sits in the chip's help text, not inline. The row wraps, so it
/// holds in narrow windows.
struct ScarecrowRecordingLinksView: View {
    @ObservedObject var model: ScarecrowRecordingLinksModel

    var body: some View {
        if model.isSupported && (!model.confirmed.isEmpty || !model.pending.isEmpty
                                 || model.undoable != nil || model.errorMessage != nil
                                 || !model.linksComplete) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                if !model.linksComplete {
                    Label("Connection results are partial.", systemImage: "clock")
                        .scarecrowFont(ScarecrowFont.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityIdentifier("scarecrow.recording.links.partial")
                }
                if !model.confirmed.isEmpty {
                    ScarecrowLinkChipFlow(spacing: ScarecrowDesign.Spacing.xs) {
                        ForEach(model.confirmed) { link in chip(link) }
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.recording.links.chips")
                }
                if let removed = model.undoable {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Text("Link to \(Self.describe(removed.title, removed.date)) removed")
                            .scarecrowFont(ScarecrowFont.label)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Button("Undo") { Task { await model.undoRemove() } }
                            .buttonStyle(ScarecrowMacArtifactChipStyle())
                            .accessibilityIdentifier("scarecrow.recording.links.undo")
                    }
                }
                ForEach(model.pending) { candidate in pendingRow(candidate) }
                if let error = model.errorMessage {
                    Text(error)
                        .scarecrowFont(ScarecrowFont.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.recording.links.error")
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.recording.links")
        }
    }

    private func chip(_ link: ScarecrowPriorContextLink) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.xs) {
            Image(systemName: "link")
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityHidden(true)
            if link.inherited {
                Text("Inherited")
                    .scarecrowFont(ScarecrowFont.eyebrow)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.recording.links.inherited")
            }
            Text(Self.describe(link.title, link.date))
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(link.available ? Color.scarecrowTextPrimary : Color.scarecrowTextMuted)
                .lineLimit(1)
                .truncationMode(.middle)
            Button { Task { await model.remove(link) } } label: { Image(systemName: "xmark") }
                .buttonStyle(.plain)
                .foregroundStyle(Color.scarecrowTextMuted)
                .disabled(model.busyKeys.contains(link.targetKey))
                .accessibilityLabel("Remove link to \(Self.describe(link.title, link.date))")
                .accessibilityIdentifier("scarecrow.recording.links.remove.\(link.targetKey)")
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.s)
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: Capsule())
        .overlay(Capsule().strokeBorder(Color.scarecrowBorder))
        .help(link.inherited
              ? "Inherited through \(link.viaTitle ?? "an earlier recording"). Its decisions and open tasks are used when this recording is summarized."
              : link.available
                ? "Its decisions and open tasks are used when this recording is summarized."
                : "Not available right now (moved to Trash or still processing).")
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.links.chip.\(link.targetKey)")
    }

    private func pendingRow(_ candidate: ScarecrowPriorContextCandidate) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text("Connected to \(Self.describe(candidate.title, candidate.date))?")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .lineLimit(2)
                .truncationMode(.middle)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button("Connect") { Task { await model.connect(candidate) } }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(model.busyKeys.contains(candidate.targetKey))
                .accessibilityIdentifier("scarecrow.recording.links.pending.connect.\(candidate.targetKey)")
            Button("Not related") { Task { await model.notRelated(candidate) } }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.busyKeys.contains(candidate.targetKey))
                .accessibilityIdentifier("scarecrow.recording.links.pending.notRelated.\(candidate.targetKey)")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.links.pending.\(candidate.targetKey)")
    }

    static func describe(_ title: String, _ date: String) -> String {
        let name = title.isEmpty ? "an earlier recording" : title
        return date.isEmpty ? name : "\(name), \(date)"
    }
}

/// The "Suggest connected recordings" Settings toggle (default on).
struct ScarecrowPriorContextSettingsToggle: View {
    @AppStorage(ScarecrowPriorContextPreference.key) private var isOn = true

    var body: some View {
        ScarecrowSettingsInfoToggle(
            title: "Suggest connected recordings",
            isOn: $isOn,
            message: ScarecrowSettingsHelp.connectedRecordings,
            identifier: "scarecrow.settings.priorContext.suggest")
    }
}

/// Lays chips left to right and wraps to new rows as the width runs out.
struct ScarecrowLinkChipFlow: Layout {
    var spacing: CGFloat

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = arrange(width: proposal.width ?? .infinity, subviews: subviews)
        let width = rows.map(\.width).max() ?? 0
        let height = rows.map(\.height).reduce(0, +) + spacing * CGFloat(max(0, rows.count - 1))
        return CGSize(width: width, height: height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        var y = bounds.minY
        for row in arrange(width: bounds.width, subviews: subviews) {
            var x = bounds.minX
            for index in row.indices {
                let size = subviews[index].sizeThatFits(.unspecified)
                let width = min(size.width, bounds.width)
                subviews[index].place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(width: width, height: size.height))
                x += width + spacing
            }
            y += row.height + spacing
        }
    }

    private struct Row { var indices: [Int] = []; var width: CGFloat = 0; var height: CGFloat = 0 }

    private func arrange(width limit: CGFloat, subviews: Subviews) -> [Row] {
        var rows: [Row] = []
        var row = Row()
        for index in subviews.indices {
            let size = subviews[index].sizeThatFits(.unspecified)
            let width = min(size.width, limit)
            let next = row.indices.isEmpty ? width : row.width + spacing + width
            if !row.indices.isEmpty, next > limit {
                rows.append(row)
                row = Row()
            }
            row.width = row.indices.isEmpty ? width : row.width + spacing + width
            row.height = max(row.height, size.height)
            row.indices.append(index)
        }
        if !row.indices.isEmpty { rows.append(row) }
        return rows
    }
}
