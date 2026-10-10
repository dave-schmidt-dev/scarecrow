import AppKit
import Foundation
import ScarecrowShared
import SwiftUI

/// The Capture destination's trailing live summary. The header names the
/// pane and its recency, the body is a plain reading column, and a drag
/// handle on the leading edge resizes it against Capture's floor.
struct ScarecrowLiveSummaryPanel: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    let width: CGFloat
    let isCollapsed: Bool
    let maximumWidth: CGFloat
    @Binding var storedWidth: Double
    let onToggle: () -> Void

    @State private var dragStartWidth: CGFloat?
    @State private var isHoveringHandle = false

    var body: some View {
        Group {
            if isCollapsed {
                rail
            } else {
                HStack(spacing: 0) {
                    resizeHandle
                    expanded
                }
            }
        }
        .frame(width: width, alignment: .topLeading)
        .frame(maxHeight: .infinity)
        .background(Color.scarecrowSurface)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.liveSummary.panel")
    }

    private var rail: some View {
        VStack(spacing: 0) {
            toggleButton
            Spacer(minLength: 0)
        }
        .padding(.vertical, ScarecrowDesign.Spacing.s)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }

    private var expanded: some View {
        VStack(alignment: .leading, spacing: 0) {
            summaryHeader
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(height: 1)
            ScrollView {
                summaryBody
                    .padding(ScarecrowDesign.Spacing.m)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .textSelection(.enabled)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var summaryHeader: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text("Summary")
                .scarecrowFont(.headline)
                .foregroundStyle(Color.scarecrowTextPrimary)
            Spacer(minLength: 0)
            updatedLabel
            toggleButton
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
    }

    @ViewBuilder
    private var updatedLabel: some View {
        if let updatedAt = model.liveSummary?.updatedAt {
            TimelineView(.periodic(from: Date(), by: 10)) { context in
                Text(Self.updatedText(since: updatedAt, now: context.date))
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .lineLimit(1)
            }
        }
    }

    private var toggleButton: some View {
        Button(action: onToggle) {
            Image(systemName: "sidebar.right")
                .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(
                    width: ScarecrowMacContentView.liveSummaryRailWidth,
                    height: ScarecrowMacContentView.liveSummaryRailWidth)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(isCollapsed ? "Show summary" : "Hide summary")
        .accessibilityLabel(isCollapsed ? "Show summary" : "Hide summary")
        .accessibilityIdentifier("scarecrow.liveSummary.toggle")
    }

    private var resizeHandle: some View {
        Rectangle()
            .fill(Color.clear)
            .frame(width: ScarecrowMacContentView.liveSummaryHandleWidth)
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())
            .onHover { inside in setHandleCursor(active: inside) }
            .onDisappear { setHandleCursor(active: false) }
            .gesture(
                DragGesture(minimumDistance: 1, coordinateSpace: .global)
                    .onChanged { value in
                        let start = dragStartWidth ?? width
                        dragStartWidth = start
                        let proposed = start - value.translation.width
                        storedWidth = Double(min(
                            max(proposed, ScarecrowMacContentView.liveSummaryMinimumWidth),
                            maximumWidth))
                    }
                    .onEnded { _ in dragStartWidth = nil }
            )
            .accessibilityHidden(true)
    }

    /// Pushes and pops the resize cursor exactly once per hover so no path
    /// leaves the stack unbalanced.
    private func setHandleCursor(active: Bool) {
        guard active != isHoveringHandle else { return }
        isHoveringHandle = active
        if active {
            NSCursor.resizeLeftRight.push()
        } else {
            NSCursor.pop()
        }
    }

    @ViewBuilder
    private var summaryBody: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
            if let summary = model.liveSummary {
                statusLine(summary.status)
                if !summary.overview.isEmpty {
                    Text(summary.overview)
                        .scarecrowFont(ScarecrowFont.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.liveSummary.section.overview")
                }
                section("key_points", title: "Key points", items: summary.keyPoints)
                section("decisions", title: "Decisions", items: summary.decisions)
                section("action_items", title: "Action items", items: summary.actionItems)
                section("open_questions", title: "Open questions", items: summary.openQuestions)
            } else if model.canAnnotate {
                Text("The summary appears after about 30 seconds of conversation.")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.liveSummary.empty")
            } else {
                Text("The live summary starts when you record.")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.liveSummary.idle")
            }
        }
    }

    @ViewBuilder
    private func section(_ key: String, title: String, items: [String]) -> some View {
        if !items.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(title)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                ForEach(items.indices, id: \.self) { index in
                    HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                        Text("•")
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        Text(items[index])
                            .scarecrowFont(ScarecrowFont.body)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.liveSummary.section.\(key)")
        }
    }

    @ViewBuilder
    private func statusLine(_ status: String) -> some View {
        if let message = Self.statusMessage(status) {
            Text(message)
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("scarecrow.liveSummary.status")
        }
    }

    static func statusMessage(_ status: String) -> String? {
        switch status {
        case "invalid_output": return "Last update failed; showing the previous summary."
        case "annotations_unavailable": return "Notes and tasks could not be folded in this time."
        case "attribution_may_lag": return "Speaker changes may take a while to show here."
        default: return nil
        }
    }

    static func updatedText(since updatedAt: Date, now: Date) -> String {
        let seconds = max(0, Int(now.timeIntervalSince(updatedAt)))
        if seconds < 60 { return "Updated \(seconds)s ago" }
        return "Updated \(seconds / 60)m ago"
    }
}

extension ScarecrowMacContentView {
    /// The Capture destination's trailing live summary column, divider
    /// included. Composed only here so Recordings and Settings keep full width.
    @ViewBuilder
    var liveSummaryTrailingColumn: some View {
        HStack(spacing: 0) {
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(width: 1)
            ScarecrowLiveSummaryPanel(
                model: model,
                width: effectiveLiveSummaryWidth,
                isCollapsed: isLiveSummaryRail,
                maximumWidth: liveSummaryMaximumAvailableWidth,
                storedWidth: $storedLiveSummaryWidth,
                onToggle: { isLiveSummaryCollapsed.toggle() })
        }
    }
}
