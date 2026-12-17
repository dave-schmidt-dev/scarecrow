import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    var transcript: some View {
        ScarecrowHeldTranscriptPane(model: model) { items, queued in
            transcriptPane(items: items, queued: queued)
        }
    }

    private func transcriptPane(items: [CaptureTimelineItem], queued: Int) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("LIVE TRANSCRIPT")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            if let warning = model.transcriptFormatWarning {
                Text(warning).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.capture.punctuationNotice")
            }
            liveSyncNoticeView
            participantsWarningLabels
            speakerEditsLockedView
            removedLineNoticeView
            ZStack(alignment: .bottom) {
                let hasMirrorTurns = model.captureSpeakerTurns.map { !$0.isEmpty }
                let isTranscriptEmpty = (hasMirrorTurns ?? !model.transcriptLines.isEmpty) == false
                if isTranscriptEmpty && model.savedAnnotations.isEmpty && annotationPane.selectedCategory == nil {
                    transcriptEmptyState
                }
                ScrollViewReader { proxy in
                    VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.m) {
                        ScrollView {
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                                if model.captureSpeakerTurns != nil {
                                    LazyVStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                                        ForEach(items) { item in
                                            switch item {
                                            case .block(let block):
                                                ScarecrowSpeakerBlockRow(
                                                    block: block,
                                                    otherSpeakers: model.liveSpeakers?.pickerSpeakers ?? [],
                                                    lastHumanOpID: model.lastHumanOpID,
                                                    newSpeakerID: model.liveSpeakers?.nextSpeakerID(),
                                                    onSpeakerOp: sessionBoundSpeakerOp(
                                                        sessionID: model.annotationSessionID, epoch: model.annotationEpoch),
                                                    onAddPerson: sessionBoundAddPerson(
                                                        sessionID: model.annotationSessionID, epoch: model.annotationEpoch),
                                                    onEditSpeaker: presentSpeakerEditor,
                                                    onRemoveLine: { id in Task { await model.removeLine(id) } },
                                                    isQuickAddEligible: { model.isQuickAddEligible($0) },
                                                    onQuickAdd: { turn in Task { await model.quickAddParticipant(from: turn) } })
                                                .disabled(model.speakerEditsUnavailableReason != nil)
                                            case .annotation(let annotation):
                                                // Same row layout and elapsed-only time as the turns
                                                // around it; the clock column belongs to the lane grid.
                                                // The top inset lines the time up with the note band's text.
                                                ScarecrowTranscriptRowLayout {
                                                    Text(ScarecrowSpeakerTurnRow.elapsedLabel(annotation.elapsed))
                                                        .scarecrowFont(.caption.monospaced())
                                                        .foregroundStyle(Color.scarecrowTextSecondary)
                                                        .fixedSize()
                                                        .padding(.top, ScarecrowDesign.Spacing.s)
                                                    annotationRowCell(annotation)
                                                }
                                            }
                                        }
                                    }
                                } else {
                                    transcriptRows
                                }
                            }
                            .background(ScarecrowScrollFollowObserver(
                                paneID: "transcript", preservePosition: !model.isFollowingTranscript,
                                onViewportScroll: { scrolling, atBottom in
                                    model.setIsFollowingTranscript(ScarecrowTranscriptFollow.next(
                                        isFollowing: model.isFollowingTranscript, atBottom: atBottom,
                                        userIsScrolling: scrolling))
                                }, onProgrammaticScroll: {
                                    liveTranscriptUserIsScrolling = false
                                }, onScroll: { liveTranscriptUserIsScrolling = $0 }
                            ).allowsHitTesting(false))
                            .accessibilityIdentifier("live-transcript")
                            Color.clear
                                .frame(height: 1)
                                .id("scarecrow.mac.liveTranscript.bottom")
                        }
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                        .onAppear {
                            if model.isFollowingTranscript { scrollTranscriptToLatest(proxy) }
                        }
                        .onChange(of: model.transcriptAppendRevision) { _, newRevision in
                            model.recordTranscriptAppendRevisionObserved(
                                appendRevision: newRevision,
                                lineCount: model.transcriptLines.count)
                            if model.isFollowingTranscript {
                                scrollTranscriptToLatest(proxy)
                            }
                        }
                        .onChange(of: model.liveMirrorsRevision) { _, _ in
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
                        // Keep the control outside the native scroll view so its hit target is not intercepted.
                        VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.s) {
                            let hasContent = (model.captureSpeakerTurns.map { !$0.isEmpty } ?? !model.transcriptLines.isEmpty)
                                || !model.savedAnnotations.isEmpty
                            if !model.isFollowingTranscript && hasContent {
                                Button {
                                    ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {
                                        model.jumpToLatestTranscript()
                                        proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)
                                    }
                                } label: {
                                    HStack(spacing: ScarecrowDesign.Spacing.xs) {
                                        Image(systemName: "arrow.down")
                                        if queued > 0 { Text("\(queued) queued") }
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
                                            .strokeBorder(Color.scarecrowControlBorder)
                                        )
                                    )
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                }
                                .buttonStyle(.plain)
                                .help("Jump to latest")
                                .accessibilityLabel(queued > 0 ? "Jump to latest (\(queued) queued)" : "Jump to latest")
                                .accessibilityIdentifier("scarecrow.mac.liveTranscript.jumpToLatest")
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .trailing)
                    }
                }
            }
            .scarecrowToast(model.toasts)
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .sheet(item: $speakerEditor) { editor in
            VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.m) {
                // A sheet left open when Process starts says why its edits are off.
                ScarecrowSpeakerPopover(viewModel: editor)
                    .disabled(model.speakerEditsUnavailableReason != nil)
                speakerEditsLockedView
                Button("Cancel") { speakerEditor = nil }.keyboardShortcut(.cancelAction).disabled(editor.isSending)
            }.padding(ScarecrowDesign.Spacing.m)
        }
    }

    private func presentSpeakerEditor(_ turns: [ScarecrowSpeakerTurn]) {
        guard speakerEditor == nil, let first = turns.first else { return }
        let session = model.annotationSessionID
        let epoch = model.annotationEpoch
        speakerEditor = ScarecrowSpeakerPopoverViewModel(turn: first,
            otherSpeakers: model.liveSpeakers?.pickerSpeakers ?? [], lastHumanOpID: model.lastHumanOpID,
            onOp: sessionBoundSpeakerOp(sessionID: session, epoch: epoch),
            onAddPerson: sessionBoundAddPerson(sessionID: session, epoch: epoch),
            onSuggestions: sessionBoundVoiceSuggestions(sessionID: session, epoch: epoch),
            onDismiss: { speakerEditor = nil }, originalTurns: turns, sessionID: session)
    }

    private func sessionBoundVoiceSuggestions(
        sessionID: String?, epoch: Int
    ) -> ScarecrowVoiceSuggestionHandler {
        { [self] request in
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
            let reply = try await self.model.fetchVoiceSuggestions(request)
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
            return reply
        }
    }

    private func requireSpeakerEditorSession(_ sessionID: String?, epoch: Int) throws {
        guard let sessionID, model.annotationSessionID == sessionID, model.annotationEpoch == epoch else {
            throw ScarecrowBridgeClientError.commandFailed(
                "The recording changed before the speaker edit was saved.", code: "invalid_state")
        }
    }

    private func sessionBoundSpeakerOp(
        sessionID: String?, epoch: Int
    ) -> ScarecrowSpeakerOpHandler {
        { [self] operation in
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
            _ = try await self.model.sendSpeakerOp(operation)
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
        }
    }

    private func sessionBoundAddPerson(
        sessionID: String?, epoch: Int
    ) -> ScarecrowSpeakerAddPersonHandler {
        { [self] name, source in
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
            let id = try await self.model.addParticipant(name: name, source: source)
            try self.requireSpeakerEditorSession(sessionID, epoch: epoch)
            guard let member = self.model.liveSpeakers?.roster.first(where: { $0.id == id }) else {
                throw ScarecrowBridgeClientError.commandFailed(
                    ScarecrowLocalRecorderViewModel.participantsRosterUnavailableCopy,
                    code: "roster_unavailable")
            }
            return member.asSpeaker
        }
    }

    private func scrollTranscriptToLatest(_ proxy: ScrollViewProxy) {
        ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {
            proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)
        }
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
                Text(model.startHint)
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.vertical, ScarecrowDesign.Spacing.xxl)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("No transcript yet. \(model.startHint)")
        .accessibilityIdentifier("scarecrow.mac.liveTranscript.emptyState")
    }

    enum CaptureTimelineItem: Identifiable, Equatable {
        case block(ScarecrowSpeakerBlock)
        case annotation(ScarecrowMacSavedAnnotation)

        var id: String {
            switch self {
            case .block(let block): return block.id
            case .annotation(let annotation): return "annotation-\(annotation.id.uuidString)"
            }
        }
    }

    /// `breaks` names turns that start a new run (`ScarecrowSpeakerBlock.breaksBefore`).
    static func captureTimelineItems(
        turns: [ScarecrowSpeakerTurn],
        annotations: [ScarecrowMacSavedAnnotation],
        breaks: Set<String> = []
    ) -> [CaptureTimelineItem] {
        let sortedAnnotations = annotations.enumerated().sorted { first, second in
            if first.element.elapsed != second.element.elapsed {
                return first.element.elapsed < second.element.elapsed
            }
            return first.offset < second.offset
        }.map(\.element)

        var runs = ScarecrowSpeakerBlock.Runs()
        var annIndex = 0
        for turn in turns {
            let turnElapsed = turn.elapsed ?? 0
            // An annotation between two lines starts a new run.
            while annIndex < sortedAnnotations.count && sortedAnnotations[annIndex].elapsed < turnElapsed {
                runs.add(sortedAnnotations[annIndex])
                annIndex += 1
            }
            runs.add(turn, breaking: breaks.contains(turn.id))
        }
        for annotation in sortedAnnotations[annIndex...] { runs.add(annotation) }
        return runs.finish()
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
    private var transcriptReadingWidth: CGFloat {
        captureContentWidth - resolvedSidebarWidth - 1 - effectiveLiveSummaryWidth
    }

    @ViewBuilder private var transcriptRows: some View {
        if transcriptReadingWidth < ScarecrowTranscriptRowLayout.inlineMinimumWidth {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ForEach(timelineItems) { item in
                    switch item.content {
                    case .bucket(let row):
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            transcriptTimeCell(row)
                            if !row.microphone.isEmpty { transcriptLaneCell(row.microphone, lane: .microphone) }
                            if !row.events.isEmpty { transcriptLaneCell(row.events, lane: .event) }
                            if !row.system.isEmpty { transcriptLaneCell(row.system, lane: .system) }
                        }
                    case .annotation(let annotation):
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            annotationTimeCell(annotation)
                            annotationRowCell(annotation)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        } else {
            Grid(alignment: .topLeading, horizontalSpacing: Self.transcriptColumnSpacing,
                 verticalSpacing: Self.transcriptRowSpacing) {
                ForEach(timelineItems) { item in timelineGridRow(for: item) }
            }
            .scarecrowFont(ScarecrowFont.body)
            .foregroundStyle(Color.scarecrowTextPrimary)
            .textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .topLeading)
        }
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
}

/// Owns the reading snapshot for exactly one mounted production pane.
@MainActor
private struct ScarecrowHeldTranscriptPane<Content: View>: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    var content: ([ScarecrowMacContentView.CaptureTimelineItem], Int) -> Content
    @State private var held = ScarecrowHeldTranscriptTimeline()
    @State private var heldInput: Input?

    /// What the projection depends on; the revision stands in for the items themselves.
    private struct Input: Equatable {
        var session: String?
        var following: Bool
        var revision: Int
    }

    var body: some View {
        let input = Input(session: model.annotationSessionID, following: model.isFollowingTranscript,
                          revision: model.captureTimelineRevision)
        // An unrelated model change reuses the held projection: no item build or comparison.
        let projection = input == heldInput ? held : held.updating(
            ScarecrowMacContentView.captureTimelineItems(
                turns: model.captureSpeakerTurns ?? [], annotations: model.savedAnnotations,
                breaks: model.captureSpeakerBreaks),
            session: input.session, following: input.following)
        content(projection.items, projection.queuedCount)
            .onAppear { held = projection; heldInput = input }
            .onChange(of: input) { _, _ in held = projection; heldInput = input }
    }
}
