import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// Status line shown while the live transcript resynchronizes.
    @ViewBuilder var liveSyncNoticeView: some View {
        if let notice = model.liveSyncNotice {
            Text(notice)
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityLabel(notice)
                .accessibilityIdentifier("scarecrow.mac.liveTranscript.syncNotice")
        }
    }

    /// Read-only note that voice suggestions exist; nothing is named or hidden.
    @ViewBuilder var liveSuggestionNoticeView: some View {
        if model.liveSuggestionCount > 0 {
            Text("\(model.liveSuggestionCount) voice suggestions — \(ScarecrowShadowSuggestion.notApplied)")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityIdentifier("scarecrow.mac.liveTranscript.suggestionNotice")
        }
    }

    var transcript: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("LIVE TRANSCRIPT")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            liveSyncNoticeView
            liveSuggestionNoticeView
            ZStack(alignment: .bottom) {
                let hasMirrorTurns = model.captureSpeakerTurns.map { !$0.isEmpty }
                let isTranscriptEmpty = (hasMirrorTurns ?? !model.transcriptLines.isEmpty) == false
                if isTranscriptEmpty && model.savedAnnotations.isEmpty && annotationPane.selectedCategory == nil {
                    transcriptEmptyState
                }
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                            if let turns = model.captureSpeakerTurns {
                                LazyVStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                                    ForEach(captureTimelineItems(turns: turns, annotations: model.savedAnnotations)) { item in
                                        switch item {
                                        case .turn(let turn, let continues):
                                            ScarecrowSpeakerTurnRow(
                                                turn: turn,
                                                isContinuation: continues,
                                                otherSpeakers: (model.liveSpeakers?.speakers ?? [])
                                                    .filter { $0.id != turn.speakerID },
                                                lastHumanOpID: model.lastHumanOpID,
                                                newSpeakerID: model.liveSpeakers?.nextSpeakerID(),
                                                onSpeakerOp: { _ = try await model.sendSpeakerOp($0) })
                                        case .annotation(let annotation):
                                            HStack(alignment: .top, spacing: Self.transcriptColumnSpacing) {
                                                annotationTimeCell(annotation)
                                                annotationRowCell(annotation)
                                            }
                                        }
                                    }
                                }
                            } else {
                                transcriptRows
                            }
                        }
                        .accessibilityIdentifier("live-transcript")
                        Color.clear
                            .frame(height: 1)
                            .id("scarecrow.mac.liveTranscript.bottom")
                            .background(
                                GeometryReader { geometry in
                                    Color.clear.preference(
                                        key: ScarecrowTranscriptBottomFrameKey.self,
                                        value: geometry.frame(in: .named("scarecrowLiveTranscriptViewport")))
                                })
                    }
                    .background(
                        GeometryReader { geometry in
                            Color.clear.preference(
                                key: ScarecrowTranscriptViewportHeightKey.self,
                                value: geometry.size.height)
                        })
                    .coordinateSpace(name: "scarecrowLiveTranscriptViewport")
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .onPreferenceChange(ScarecrowTranscriptBottomFrameKey.self) { frame in
                        liveTranscriptBottomSentinelFrame = frame
                    }
                    .onPreferenceChange(ScarecrowTranscriptViewportHeightKey.self) { height in
                        liveTranscriptViewportHeight = height
                    }
                    .onChange(of: liveTranscriptBottomSentinelFrame) { _, frame in
                        updateTranscriptFollow(sentinelMinY: frame.minY)
                    }
                    .onReceive(NotificationCenter.default.publisher(
                        for: NSScrollView.willStartLiveScrollNotification)) { _ in
                        liveTranscriptUserIsScrolling = true
                    }
                    .onReceive(NotificationCenter.default.publisher(
                        for: NSScrollView.didEndLiveScrollNotification)) { _ in
                        liveTranscriptUserIsScrolling = false
                        updateTranscriptFollow(sentinelMinY: liveTranscriptBottomSentinelFrame.minY)
                    }
                    .onChange(of: model.transcriptAppendRevision) { _, newRevision in
                        model.recordTranscriptAppendRevisionObserved(
                            appendRevision: newRevision,
                            lineCount: model.transcriptLines.count)
                        if model.isFollowingTranscript {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .onChange(of: model.liveMirrors) { _, _ in
                        if model.isFollowingTranscript {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .onChange(of: model.savedAnnotations.count) { _, _ in
                        if model.isFollowingTranscript {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .onChange(of: model.isFollowingTranscript) { _, following in
                        if following {
                            scrollTranscriptToLatest(proxy)
                        }
                    }
                    .safeAreaInset(edge: .bottom, spacing: ScarecrowDesign.Spacing.m) {
                        VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.s) {
                            let hasContent = (model.captureSpeakerTurns.map { !$0.isEmpty } ?? !model.transcriptLines.isEmpty)
                                || !model.savedAnnotations.isEmpty
                            if !model.isFollowingTranscript && hasContent {
                                Button {
                                    model.jumpToLatestTranscript()
                                } label: {
                                    HStack(spacing: ScarecrowDesign.Spacing.xs) {
                                        Image(systemName: "arrow.down")
                                        Text("Jump to latest")
                                    }
                                    .scarecrowFont(ScarecrowFont.label)
                                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                                    .padding(.vertical, ScarecrowDesign.Spacing.s)
                                    .background(
                                        RoundedRectangle(
                                            cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                                            style: .continuous
                                        )
                                        .fill(Color.scarecrowSurface)
                                        .overlay(
                                            RoundedRectangle(
                                                cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                                                style: .continuous
                                            )
                                            .strokeBorder(Color.scarecrowBorder)
                                        )
                                    )
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityIdentifier("scarecrow.mac.liveTranscript.jumpToLatest")
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .trailing)
                    }
                }
            }
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func updateTranscriptFollow(sentinelMinY: CGFloat) {
        model.setIsFollowingTranscript(ScarecrowTranscriptFollow.next(
            isFollowing: model.isFollowingTranscript,
            atBottom: ScarecrowTranscriptFollow.isAtBottom(
                sentinelMinY: sentinelMinY, viewportHeight: liveTranscriptViewportHeight),
            userIsScrolling: liveTranscriptUserIsScrolling))
    }

    private func scrollTranscriptToLatest(_ proxy: ScrollViewProxy) {
        proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)
    }

    /// The resting state of the transcript card. It occupies the full height of
    /// the scroll view so the card reads as deliberately empty rather than as a
    /// view that failed to draw its contents.
    private var transcriptEmptyState: some View {
        VStack(spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: "waveform")
                .font(.system(size: 28, weight: .light))
                .foregroundStyle(Color.scarecrowTextMuted)
            VStack(spacing: ScarecrowDesign.Spacing.xs) {
                Text("No transcript yet")
                    .scarecrowFont(ScarecrowFont.section)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text("Press Start to capture this Mac.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.vertical, ScarecrowDesign.Spacing.xxl)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("No transcript yet. Press Start to capture this Mac.")
        .accessibilityIdentifier("scarecrow.mac.liveTranscript.emptyState")
    }

    private enum CaptureTimelineItem: Identifiable {
        case turn(ScarecrowSpeakerTurn, continues: Bool)
        case annotation(ScarecrowMacSavedAnnotation)

        var id: String {
            switch self {
            case .turn(let turn, _): return turn.id
            case .annotation(let annotation): return "annotation-\(annotation.id.uuidString)"
            }
        }
    }

    private func captureTimelineItems(
        turns: [ScarecrowSpeakerTurn],
        annotations: [ScarecrowMacSavedAnnotation]
    ) -> [CaptureTimelineItem] {
        let sortedAnnotations = annotations.enumerated().sorted { first, second in
            if first.element.elapsed != second.element.elapsed {
                return first.element.elapsed < second.element.elapsed
            }
            return first.offset < second.offset
        }.map(\.element)

        var items: [CaptureTimelineItem] = []
        items.reserveCapacity(turns.count + sortedAnnotations.count)
        var annIndex = 0

        for turn in turns {
            let turnElapsed = turn.elapsed ?? 0
            while annIndex < sortedAnnotations.count && sortedAnnotations[annIndex].elapsed < turnElapsed {
                items.append(.annotation(sortedAnnotations[annIndex]))
                annIndex += 1
            }
            // An annotation between two lines starts a new run.
            var previous: ScarecrowSpeakerTurn?
            if case .turn(let last, _) = items.last { previous = last }
            items.append(.turn(turn, continues: turn.continues(previous)))
        }

        while annIndex < sortedAnnotations.count {
            items.append(.annotation(sortedAnnotations[annIndex]))
            annIndex += 1
        }

        return items
    }

    /// Stacked elapsed recording time over wall-clock time, as the TUI shows it.
    private func transcriptTimeCell(_ row: ScarecrowTranscriptBucket) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(ScarecrowTranscriptBucket.elapsedLabel(row.startElapsed))
                .foregroundStyle(Color.scarecrowTextSecondary)
            if let start = model.sessionStart {
                Text(
                    ScarecrowTranscriptBucket.clockLabel(
                        start.addingTimeInterval(row.startElapsed))
                )
                .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .scarecrowFont(ScarecrowFont.eyebrow)
        .monospacedDigit()
        .frame(width: Self.transcriptTimeColumnWidth, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private var timelineItems: [ScarecrowMacTimelineItem] {
        ScarecrowMacTimelineItem.merge(
            buckets: model.transcriptRows,
            annotations: model.savedAnnotations
        )
    }

    /// Time-bucketed rows keep late-arriving mic and system batches beside the
    /// recording position they belong to. Saved annotations are interleaved as
    /// slim rows spanning the transcript columns.
    private var transcriptRows: some View {
        Grid(
            alignment: .topLeading,
            horizontalSpacing: Self.transcriptColumnSpacing,
            verticalSpacing: Self.transcriptRowSpacing
        ) {
            ForEach(timelineItems) { item in
                timelineGridRow(for: item)
            }
        }
        .scarecrowFont(ScarecrowFont.body)
        .foregroundStyle(Color.scarecrowTextPrimary)
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    @ViewBuilder
    private func timelineGridRow(for item: ScarecrowMacTimelineItem) -> some View {
        switch item.content {
        case .bucket(let row):
            GridRow {
                transcriptTimeCell(row)
                transcriptLaneCell(row.microphone, lane: .microphone)
                transcriptLaneCell(row.events, lane: .event)
                transcriptLaneCell(row.system, lane: .system)
            }
        case .annotation(let annotation):
            GridRow {
                annotationTimeCell(annotation)
                annotationRowCell(annotation)
                    .gridCellColumns(3)
            }
        }
    }

    private func annotationTimeCell(_ annotation: ScarecrowMacSavedAnnotation) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(ScarecrowTranscriptBucket.elapsedLabel(annotation.elapsed))
                .foregroundStyle(Color.scarecrowTextSecondary)
            if let start = model.sessionStart {
                Text(
                    ScarecrowTranscriptBucket.clockLabel(
                        start.addingTimeInterval(annotation.elapsed))
                )
                .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .scarecrowFont(ScarecrowFont.eyebrow)
        .monospacedDigit()
        .frame(width: Self.transcriptTimeColumnWidth, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private func annotationRowCell(_ annotation: ScarecrowMacSavedAnnotation) -> some View {
        let isSelected = selectedAnnotationID == annotation.id
        return Button {
            selectAnnotation(annotation)
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                Text(annotation.categoryTag)
                    .scarecrowFont(ScarecrowFont.eyebrow)
                    .foregroundStyle(Color.scarecrowAccent)
                Text(annotation.displayBody)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(
                        annotation.isFlaggedMoment
                            ? Color.scarecrowTextSecondary
                            : Color.scarecrowTextPrimary
                    )
                Spacer(minLength: 0)
            }
            .padding(.horizontal, ScarecrowDesign.Spacing.s)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .background(
                Color.scarecrowAccent.opacity(isSelected ? 0.14 : 0.06)
            )
            .overlay(alignment: .top) {
                Color.scarecrowAccent.opacity(0.27).frame(height: 1)
            }
            .overlay(alignment: .bottom) {
                Color.scarecrowAccent.opacity(0.27).frame(height: 1)
            }
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("scarecrow.annotation-pane.item.\(annotation.id.uuidString)")
        .accessibilityLabel(annotation.displayLine)
    }

    /// One column of one timestamp row. Cells stay unpadded and unboxed so
    /// decoder chunk boundaries do not become card-like visual blocks.
    private func transcriptLaneCell(
        _ texts: [String], lane: ScarecrowTranscriptLane
    ) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(texts.indices, id: \.self) { index in
                Text(texts[index])
                    .multilineTextAlignment(.leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .scarecrowFont(transcriptLaneFont(for: lane))
                    .foregroundStyle(transcriptLaneForeground(for: lane))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityLabel(
                        ScarecrowTranscriptLine(lane: lane, text: texts[index]).displayText)
            }
        }
        .frame(
            maxWidth: lane == .event ? Self.transcriptEventColumnWidth : .infinity,
            alignment: .topLeading)
    }

    private func transcriptLaneForeground(for lane: ScarecrowTranscriptLane) -> Color {
        switch lane {
        case .microphone, .system: Color.scarecrowTextPrimary
        case .event: Color.scarecrowTextSecondary
        }
    }

    private func transcriptLaneFont(for lane: ScarecrowTranscriptLane) -> ScarecrowFont {
        switch lane {
        case .microphone, .system: ScarecrowFont.body
        case .event: ScarecrowFont.eyebrow
        }
    }

    /// Renders a single line of markdown inline, falling back to the raw text.
    /// Used where a block renderer would impose paragraph spacing on one line.
    @ViewBuilder
    func inlineMarkdown(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    func summaryReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(alignment: .firstTextBaseline) {
                    Text("SUMMARY REVIEW")
                        .scarecrowFont(ScarecrowFont.eyebrow)
                        .foregroundStyle(Color.scarecrowAccent)
                    Spacer()
                    // The summary is markdown, so it is rendered by default and
                    // edited on request: a bare TextEditor showed the owner raw
                    // syntax on the one screen where the prose matters most.
                    Button(isEditingSummary ? "Done" : "Edit") {
                        isEditingSummary.toggle()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.summary-edit-toggle")
                    .disabled(model.isAwaitingSummaryRevision)
                }
                inlineMarkdown(request.prompt)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                if isEditingSummary {
                    TextEditor(text: $model.decisionText)
                        .scarecrowFont(ScarecrowFont.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .scrollContentBackground(.hidden)
                        .padding(10)
                        .background(Color.scarecrowBackground)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                        .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                            Color.scarecrowBorder, lineWidth: 1))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .accessibilityIdentifier("scarecrow.summary-editor")
                        .disabled(model.isAwaitingSummaryRevision)
                } else {
                    ScrollView {
                        // Renders the live editable body, so an edit made in the
                        // editor round-trips straight into the preview.
                        ScarecrowSummaryMarkdownView(markdown: model.decisionText)
                            .padding(10)
                    }
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .accessibilityIdentifier("scarecrow.summary-preview")
                }
                Text("Revision instructions")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                TextEditor(text: $model.summaryRevisionInstructions)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .scrollContentBackground(.hidden)
                    .padding(8)
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(minHeight: 64, maxHeight: 96)
                    .accessibilityIdentifier("scarecrow.summary-revision.instructions")
                    .disabled(model.isAwaitingSummaryRevision)
                if model.isAwaitingSummaryRevision {
                    ProgressView("Generating revised summary…")
                        .accessibilityIdentifier("scarecrow.summary-revision.progress")
                }
                HStack {
                    Button("Send for Revision") { model.sendSummaryForRevision() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                    Spacer()
                    Button("Accept") { model.acceptSummary() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                }
                .disabled(model.isAwaitingSummaryRevision)
            }
        }
        .accessibilityIdentifier("scarecrow.summary-review")
        // Every summary review opens rendered, never in whatever mode the
        // previous review was left in.
        .onAppear { isEditingSummary = false }
    }

}
