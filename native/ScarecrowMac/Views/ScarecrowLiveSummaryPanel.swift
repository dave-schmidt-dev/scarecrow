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
    @FocusState.Binding var captureFocusTarget: ScarecrowMacContentView.CaptureFocusTarget?
    let onToggle: () -> Void

    @State private var dragStartWidth: CGFloat?
    @State private var isHoveringHandle = false
    @State private var history = ScarecrowSummaryHistory()
    @State private var userIsScrolling = false
    @State private var viewportHeight: CGFloat = 0
    @State private var sentinelMinY: CGFloat = 0

    private static let bottomID = "scarecrow.liveSummary.bottom"
    private static let viewportSpace = "scarecrowLiveSummaryViewport"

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
            if let summary = model.liveSummary, summary.revision > 0 {
                Image(systemName: summary.activity == nil ? "circle.fill" : "arrow.triangle.2.circlepath")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowAccent)
                    .help("Summary updated")
                    .accessibilityLabel("Summary updated")
                    .accessibilityIdentifier("scarecrow.liveSummary.collapsedUpdate")
            }
            Spacer(minLength: 0)
        }
        .padding(.vertical, ScarecrowDesign.Spacing.s)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }

    private var expanded: some View {
        VStack(alignment: .leading, spacing: 0) {
            summaryHeader
            activityLine
            if let summary = model.liveSummary { warningLines(summary) }
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(height: 1)
            followingScrollView
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    /// Follows the newest summary content like the live transcript: scrolling
    /// up pauses following, and reaching the bottom again resumes it.
    private var followingScrollView: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    summaryBody
                        .padding(ScarecrowDesign.Spacing.m)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Color.clear
                        .frame(height: 1)
                        .id(Self.bottomID)
                        .background(
                            GeometryReader { geometry in
                                Color.clear.preference(
                                    key: LiveSummaryBottomFrameKey.self,
                                    value: geometry.frame(in: .named(Self.viewportSpace)).minY)
                            })
                }
                .background(ScarecrowScrollFollowObserver(paneID: "summary", onProgrammaticScroll: {
                    userIsScrolling = false
                }) { scrolling in
                    userIsScrolling = true
                    updateFollow()
                    userIsScrolling = scrolling
                }.allowsHitTesting(false))
            }
            .textSelection(.enabled)
            .background(
                GeometryReader { geometry in
                    Color.clear.preference(
                        key: LiveSummaryViewportHeightKey.self, value: geometry.size.height)
                })
            .coordinateSpace(name: Self.viewportSpace)
            .onPreferenceChange(LiveSummaryBottomFrameKey.self) { minY in
                sentinelMinY = minY
                updateFollow()
            }
            .onPreferenceChange(LiveSummaryViewportHeightKey.self) { height in
                viewportHeight = height
            }
            .onChange(of: revisionKey) { _, _ in
                if history.isFollowing {
                    ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "summary") {
                        proxy.scrollTo(Self.bottomID, anchor: .bottom)
                    }
                }
            }
            .onChange(of: history.isFollowing) { _, following in
                if following {
                    ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "summary") {
                        proxy.scrollTo(Self.bottomID, anchor: .bottom)
                    }
                }
            }
            .onChange(of: model.liveSummary?.sessionID) { _, _ in
                history = ScarecrowSummaryHistory()
            }
            .onAppear {
                if history.isFollowing {
                    ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "summary") {
                        proxy.scrollTo(Self.bottomID, anchor: .bottom)
                    }
                }
            }
            .safeAreaInset(edge: .bottom, spacing: ScarecrowDesign.Spacing.m) {
                if !history.isFollowing && model.liveSummary != nil {
                    jumpToLatestButton
                        .padding(.trailing, ScarecrowDesign.Spacing.m)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                }
            }
        }
    }

    /// Session and revision together, so a new session's first revision still
    /// scrolls even when its number repeats.
    private var revisionKey: String? {
        model.liveSummary.map { "\($0.sessionID)#\($0.revision)" }
    }

    /// Same chrome as the transcript's "Jump to latest" control.
    private var jumpToLatestButton: some View {
        Button {
            history.jumpToLatest()
        } label: {
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                Image(systemName: "arrow.down")
            }
            .scarecrowFont(ScarecrowFont.label)
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .background(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius, style: .continuous
                )
                .fill(Color.scarecrowSurface)
                .overlay(
                    RoundedRectangle(
                        cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius, style: .continuous
                    )
                    .strokeBorder(Color.scarecrowBorder)
                )
            )
            .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .buttonStyle(.plain)
        .help("Jump to latest")
        .accessibilityLabel("Jump to latest")
        .accessibilityIdentifier("scarecrow.liveSummary.jumpToLatest")
    }

    private func updateFollow() {
        guard !history.isExpanded else { return }
        history.isFollowing = ScarecrowTranscriptFollow.next(
            isFollowing: history.isFollowing,
            atBottom: ScarecrowTranscriptFollow.isAtBottom(
                sentinelMinY: sentinelMinY, viewportHeight: viewportHeight),
            userIsScrolling: userIsScrolling)
    }

    @ViewBuilder
    private var activityLine: some View {
        if let activity = model.liveSummary?.activity {
            TimelineView(.periodic(from: Date(), by: 1)) { context in
                Text("\(activity.phaseText) · \(activity.reasonText) · \(ScarecrowLiveSummary.formatElapsed(activity.elapsed(at: context.date)))")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                    .padding(.bottom, ScarecrowDesign.Spacing.s)
                    .accessibilityIdentifier("scarecrow.liveSummary.activity")
            }
        }
    }

    private var summaryHeader: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text("Summary")
                .scarecrowFont(.headline)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityAddTraits(.isHeader)
            Spacer(minLength: 0)
            updatedLabel
            toggleButton
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
    }

    @ViewBuilder
    private var updatedLabel: some View {
        if let summary = model.liveSummary, summary.revision > 0 {
            let updatedAt = summary.updatedAt
            TimelineView(.periodic(from: Date(), by: 10)) { context in
                Text(Self.updatedText(since: updatedAt, now: context.date, compact: width <= 300))
                    .accessibilityLabel(Self.updatedText(since: updatedAt, now: context.date))
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .lineLimit(1)
            }
        }
    }

    private var toggleButton: some View {
        Button(action: onToggle) {
            Image(systemName: isCollapsed ? "chevron.left" : "chevron.right")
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
            .fill(Color.scarecrowSurface)
            .overlay {
                Capsule().fill(Color.scarecrowBorder).frame(width: 3, height: 32)
            }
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
            .contextMenu {
                Button("Reset summary width") { storedWidth = Double(ScarecrowMacContentView.liveSummaryDefaultWidth) }
            }
            .accessibilityLabel("Summary width")
            .accessibilityValue("\(Int(width)) points")
            .accessibilityAdjustableAction { direction in
                adjustWidth(direction == .increment ? 20 : -20)
            }
            .accessibilityAction(named: Text("Reset summary width")) {
                storedWidth = Double(ScarecrowMacContentView.liveSummaryDefaultWidth)
            }
            // Respect macOS keyboard-navigation settings; VoiceOver adjustments remain available above.
            .focusable(interactions: .activate)
            .focused($captureFocusTarget, equals: .summaryResize)
            .onKeyPress(.leftArrow) { adjustWidth(20); return .handled }
            .onKeyPress(.rightArrow) { adjustWidth(-20); return .handled }
            .onKeyPress(.return) {
                storedWidth = Double(ScarecrowMacContentView.liveSummaryDefaultWidth)
                return .handled
            }
            .help(
                "Drag to resize. With keyboard navigation enabled, Tab to the divider and use arrow keys. " +
                    "Return resets the width. VoiceOver adjustment is also available.")
            .accessibilityIdentifier("scarecrow.liveSummary.resize")
    }

    private func adjustWidth(_ delta: CGFloat) {
        storedWidth = Double(min(max(width + delta, ScarecrowMacContentView.liveSummaryMinimumWidth), maximumWidth))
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
            if let summary = model.liveSummary, summary.hasContent {
                if !summary.overview.isEmpty {
                    Text(summary.overview)
                        .scarecrowFont(ScarecrowFont.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.liveSummary.section.overview")
                }
                if !summary.olderKeyPoints.isEmpty {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        Button { history.toggle() } label: {
                            Label(history.isExpanded ? "Hide older key points" : "Older key points (\(summary.olderKeyPoints.count))",
                                  systemImage: history.isExpanded ? "chevron.up" : "chevron.down")
                                .scarecrowFont(.callout)
                        }
                        .buttonStyle(.plain)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.liveSummary.olderHistory")
                        .accessibilityValue(history.isExpanded ? "Expanded; following paused" : "Collapsed")
                        if history.isExpanded {
                            section("older_key_points", title: "Older key points", items: summary.olderKeyPoints)
                        }
                    }
                }
                section("key_points", title: "Key points", items: summary.recentKeyPoints)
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
    private func section(
        _ key: String, title: String, items: [ScarecrowLiveSummaryItem]
    ) -> some View {
        if !items.isEmpty {
            let labelled = ScarecrowLiveSummary.labelIndexes(items)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(title)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .accessibilityAddTraits(.isHeader)
                let rows = zip(ScarecrowLiveSummary.itemIdentities(items), items.indices).map {
                    SummaryRowIdentity(id: $0.0, index: $0.1)
                }
                ForEach(rows) { row in
                    itemRow(items[row.index], showsTime: labelled.contains(row.index))
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityLabel(title)
            .accessibilityIdentifier("scarecrow.liveSummary.section.\(key)")
        }
    }

    /// A bulleted item, preceded by a small elapsed-time label when it starts a
    /// new stretch of the meeting.
    private func itemRow(_ item: ScarecrowLiveSummaryItem, showsTime: Bool) -> some View {
        let t = showsTime ? item.t : nil
        let time = t.map(ScarecrowLiveSummary.formatElapsed)
        return VStack(alignment: .leading, spacing: 0) {
            if let time {
                Text(time)
                    .scarecrowFont(ScarecrowFont.caption.monospacedDigit())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .padding(.top, ScarecrowDesign.Spacing.xs)
            }
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                Text("•")
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text(item.text)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(
            t.map { "\(ScarecrowLiveSummary.spokenElapsed($0)) into the recording: \(item.text)" }
                ?? item.text)
    }

    @ViewBuilder
    private func warningLines(_ summary: ScarecrowLiveSummary) -> some View {
        let noteWarning = summary.annotationRefreshPending || summary.annotationRefreshFailed ? ["annotations_unavailable"] : []
        let flags = Array(Set(summary.warnings + noteWarning + (summary.status == "ok" ? [] : [summary.status]))).sorted()
        if !flags.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(flags, id: \.self) { flag in
                    if let message = flag == "annotations_unavailable"
                        ? Self.annotationMessage(pending: summary.annotationRefreshPending, failed: summary.annotationRefreshFailed)
                        : Self.statusMessage(flag) {
                        Text(message)
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("scarecrow.liveSummary.status.\(flag)")
                    }
                }
            }
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.bottom, ScarecrowDesign.Spacing.s)
        }
    }

    static func annotationMessage(pending: Bool, failed: Bool) -> String {
        if pending && failed { return "Some notes and tasks could not be folded in; others are waiting to refresh." }
        if pending { return "Notes and tasks are waiting to refresh." }
        if failed { return "Some notes and tasks could not be folded in. Edit them to retry." }
        return "Notes and tasks could not be folded in this time."
    }

    static func statusMessage(_ status: String) -> String? {
        switch status {
        case "invalid_output": return "Last update failed; showing the previous summary."
        case "annotations_unavailable": return "Notes and tasks could not be folded in this time."
        case "attribution_may_lag": return "Speaker changes will be reflected in the final summary."
        case "summary_gap": return "Some conversation is missing from these live notes."
        case "transcript_projection_unavailable": return "Transcript changes are waiting to refresh the summary."
        case "summary_transport_unavailable": return "Summary history could not be refreshed; showing the last complete update."
        case "summary_validation_rejected": return "Some live notes were skipped because the model's reply could not be used."
        case "summary_child_unstable": return "Live notes paused: the summary model kept failing. The transcript is unaffected."
        default: return nil
        }
    }

    private struct SummaryRowIdentity: Identifiable {
        let id: String
        let index: Int
    }

    static func updatedText(since updatedAt: Date, now: Date, compact: Bool = false) -> String {
        let seconds = max(0, Int(now.timeIntervalSince(updatedAt)))
        let age = seconds < 60 ? "\(seconds)s" : "\(seconds / 60)m"
        return compact ? age : "Updated \(age) ago"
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
                captureFocusTarget: $captureFocusTarget,
                onToggle: { isLiveSummaryCollapsed.toggle() })
        }
    }
}

private struct LiveSummaryBottomFrameKey: PreferenceKey {
    nonisolated(unsafe) static var defaultValue: CGFloat = .zero
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = nextValue()
    }
}

private struct LiveSummaryViewportHeightKey: PreferenceKey {
    nonisolated(unsafe) static var defaultValue: CGFloat = .zero
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = nextValue()
    }
}
