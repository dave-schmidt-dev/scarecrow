import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    func decisionCard(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                Text("\(request.kind.uppercased()) DECISION").scarecrowFont(ScarecrowFont.eyebrow).foregroundStyle(Color.scarecrowAccent)
                inlineMarkdown(request.prompt).foregroundStyle(Color.scarecrowTextPrimary)
                if request.kind.caseInsensitiveCompare("task") == .orderedSame {
                    if let tasks = request.tasks, !tasks.isEmpty {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            ForEach(Array(tasks.enumerated()), id: \.offset) { _, task in
                                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                                    Text("•").foregroundStyle(Color.scarecrowTextSecondary)
                                    inlineMarkdown(task)
                                }
                            }
                        }
                    } else {
                        Text("No task candidates were provided.")
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    Text("Replacement tasks, one per line")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    TextEditor(text: $model.decisionText)
                        .frame(minHeight: 72, maxHeight: 120)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.scarecrowTextSecondary.opacity(0.3)))
                    HStack {
                        Button("Accept") { model.acceptTasks() }
                        Button("Replace Tasks") { model.replaceTasks() }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else if request.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                    if let suggestion = request.suggestion {
                        HStack {
                            Text(suggestion.displayLabel)
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .accessibilityIdentifier("scarecrow.speaker.suggestion")
                            Spacer()
                            Button("Accept Suggestion") {
                                model.acceptSpeakerSuggestion()
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier("scarecrow.speaker.accept-suggestion")
                        }
                    }
                    TextField("Speaker name", text: $model.decisionText)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("scarecrow.speaker.name")
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Skip") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else {
                    TextField("Decision", text: $model.decisionText).textFieldStyle(.roundedBorder)
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Reject") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                }
            }
        }
    }

    /// The icon is the mute target; the meter body is the gain menu. Keeping both
    /// actions on the existing meter row leaves the capture strip compact while
    /// making the active gain visible at a glance.
    func levelGauge(
        _ label: String,
        symbol: String,
        mutedSymbol: String,
        identifier: String,
        muted: Bool,
        gain: String,
        source: String
    ) -> some View {
        ScarecrowMacLevelGauge(
            label: label,
            symbol: symbol,
            mutedSymbol: mutedSymbol,
            identifier: identifier,
            muted: muted,
            gain: gain,
            source: source,
            telemetry: model.telemetry,
            model: model
        )
    }

    private struct ScarecrowMacLevelGauge: View {
        let label: String
        let symbol: String
        let mutedSymbol: String
        let identifier: String
        let muted: Bool
        let gain: String
        let source: String
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry
        @ObservedObject var model: ScarecrowLocalRecorderViewModel

        var body: some View {
            let value = source == "mic" ? telemetry.micLevel : telemetry.systemLevel
            return HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button {
                    model.setMuted(source: source, muted: !muted)
                } label: {
                    Image(systemName: muted ? mutedSymbol : symbol)
                        .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .frame(
                            minWidth: ScarecrowDesign.Metrics.minimumHitTarget,
                            minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(!model.canSendMute)
                .help(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityLabel(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityIdentifier("\(identifier)-toggle")

                ZStack(alignment: .leading) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        HStack(spacing: ScarecrowDesign.Spacing.xs) {
                            Text("\(label) · \(gain.capitalized)")
                            Image(systemName: "chevron.down")
                                .scarecrowFont(.caption2)
                        }
                        .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        ScarecrowMacLevelMeter(level: muted ? 0 : value, isMuted: muted)
                            .frame(width: 184, alignment: .leading)
                    }
                    .frame(width: 184, alignment: .leading)
                    .frame(
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget,
                        alignment: .leading)
                    .allowsHitTesting(false)

                    // A native borderless Menu only renders part of a composite
                    // label on macOS. Keep the visible ladder in SwiftUI and let
                    // the transparent menu target cover the whole gain row.
                    Menu {
                        ForEach(["low", "normal", "high"], id: \.self) { preset in
                            Button(preset.capitalized) { model.setGain(source: source, preset: preset) }
                        }
                    } label: {
                        Color.clear
                            .frame(width: 184, height: ScarecrowDesign.Metrics.minimumHitTarget)
                            .contentShape(Rectangle())
                    }
                    .disabled(!model.canSetGain)
                    .menuStyle(.borderlessButton)
                    .accessibilityLabel("\(label) gain")
                    .accessibilityValue("\(gain.capitalized), \(muted ? "muted" : "active")")
                    .accessibilityIdentifier(identifier)
                }
            }
            .opacity(muted ? 0.55 : 1)
            .frame(minWidth: 184, maxWidth: 280, alignment: .leading)
            .disabled(!model.supportsAudioControls || !model.canStop)
        }
    }

    /// A segmented ladder rather than a continuous bar. A single filled capsule
    /// vanished at idle -- an empty track reads as a divider -- while discrete
    /// segments stay legible unlit, make the clip zone a fixed position rather
    /// than a color change, and need no animation loop to look alive.
    private struct ScarecrowMacLevelMeter: View {
        let level: Double
        var isMuted = false

        private static let segmentCount = 12
        private static let segmentSpacing: CGFloat = 2
        private static let segmentHeight: CGFloat = 8
        /// Segment fractions above these switch the ladder into caution and clip.
        private static let cautionFraction = 0.7
        private static let clipFraction = 0.85

        var body: some View {
            let lit = ScarecrowMacLevelMeterBehavior.litSegments(level, muted: isMuted)
            let peakIndex = ScarecrowMacLevelMeterBehavior.peakIndex(level, muted: isMuted) ?? -1
            return HStack(spacing: Self.segmentSpacing) {
                ForEach(0..<Self.segmentCount, id: \.self) { index in
                    RoundedRectangle(cornerRadius: 1.5, style: .continuous)
                        .fill(Self.segmentColor(
                            index: index, lit: lit, peakIndex: peakIndex, muted: isMuted))
                        // The meter is a fixed-width Menu label. Without a
                        // flexible width proposal, each shape collapses to its
                        // intrinsic width and the ladder disappears.
                        .frame(maxWidth: .infinity)
                }
            }
            .frame(height: Self.segmentHeight)
        }

        private static func segmentColor(
            index: Int, lit: Int, peakIndex: Int, muted: Bool
        ) -> Color {
            if muted { return Color.scarecrowTextMuted.opacity(0.16) }
            let fraction = Double(index + 1) / Double(segmentCount)
            let full: Color
            if fraction > clipFraction {
                full = Color.scarecrowError
            } else if fraction > cautionFraction {
                full = Color.scarecrowAccent
            } else {
                full = Color.scarecrowSuccess
            }
            if index < lit { return full }
            if index == peakIndex { return full.opacity(0.7) }
            return Color.scarecrowTextMuted.opacity(0.22)
        }
    }

    func inlineAnnotationEditor(_ category: ScarecrowMacAnnotationCategory) -> some View {
        annotationDetail(category)
            .background(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .fill(Color.scarecrowSurface)
            )
            .overlay(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .strokeBorder(Color.scarecrowBorder, lineWidth: 1)
            )
            .accessibilityIdentifier("scarecrow.annotation-pane")
    }

    private func annotationDetail(_ category: ScarecrowMacAnnotationCategory) -> some View {
        let selected = model.savedAnnotations.first { $0.id == selectedAnnotationID }
        let isNew = selected == nil
        let isEmpty = annotationDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack(alignment: .firstTextBaseline) {
                Picker("Category", selection: categoryBinding) {
                    ForEach(ScarecrowMacAnnotationCategory.allCases) { option in
                        Text(option.title).tag(option)
                    }
                }
                .pickerStyle(.menu)
                .disabled(model.isAnnotationMutationInFlight)
                .accessibilityIdentifier("scarecrow.annotation-pane.category")

                if let selected {
                    Text("\(selected.categoryTitle) • \(formatElapsed(selected.elapsed))")
                        .scarecrowFont(ScarecrowFont.eyebrow)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.metadata")
                } else {
                    Text("New \(category.title.lowercased()) item")
                        .scarecrowFont(ScarecrowFont.eyebrow)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.annotation-pane.metadata")
                }

                Spacer()

                if selected != nil, category != .name {
                    Button {
                        beginNewAnnotation(category)
                    } label: {
                        Text("New")
                    }
                    .buttonStyle(.plain)
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("New annotation")
                    .accessibilityIdentifier("scarecrow.annotation-pane.add")
                }

                Button("Close") { annotationPane.close() }
                    .buttonStyle(.plain)
                    .disabled(model.isAnnotationMutationInFlight)
                    .accessibilityIdentifier("scarecrow.annotation-pane.close")
            }
            Text(category.purpose)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("scarecrow.annotation-pane.guidance")
            if let hint = category.formatHint {
                Text(hint)
                    .scarecrowFont(.callout.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.annotation-pane.formatHint")
            }
            if model.canAnnotate && category.flagsMomentWhenEmpty && isNew {
                Text("Save an empty draft to flag this moment without text.")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            if category == .speakers, let notice = model.speakerRecallNotice {
                HStack {
                    Text(notice).scarecrowFont(.callout)
                    Spacer()
                    if notice.hasPrefix("Recalled from"), !model.speakerHints.isEmpty {
                        Button("Use recalled names") { annotationDraft = model.speakerHints }
                            .buttonStyle(.plain)
                            .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                            .accessibilityIdentifier("scarecrow.speaker-recall.use")
                    }
                    Button("Dismiss") { model.speakerRecallNotice = nil }
                        .buttonStyle(.plain)
                        .disabled(model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.speaker-recall.dismiss")
                }
                .padding(8)
                .background(Color.scarecrowBackground, in: RoundedRectangle(cornerRadius: 6))
                .accessibilityIdentifier("scarecrow.speaker-recall.notice")
            }
            if category == .name {
                TextField(category.prompt, text: $annotationDraft)
                    .scarecrowFont(ScarecrowFont.body)
                    .textFieldStyle(.roundedBorder)
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityIdentifier("scarecrow.annotation-pane.editor")
                    .onSubmit {
                        guard model.canAnnotate,
                              !model.isAnnotationMutationInFlight,
                              !isEmpty
                        else { return }
                        saveAnnotation(category, selected: selected)
                    }
            } else {
                TextEditor(text: $annotationDraft)
                    .scarecrowFont(ScarecrowFont.body)
                    .frame(minHeight: 70, maxHeight: 140)
                    .overlay(alignment: .topLeading) {
                        if isEmpty {
                            Text(category.prompt)
                                .scarecrowFont(ScarecrowFont.body)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .padding(.horizontal, 5)
                                .padding(.top, 0)
                                .allowsHitTesting(false)
                        }
                    }
                    .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                    .accessibilityLabel("\(category.title) editor")
                    .accessibilityIdentifier("scarecrow.annotation-pane.editor")
            }
            if let notice = model.annotationNotice, model.annotationNoticeIsError {
                annotationStatusNotice(notice, isError: true)
                    .accessibilityIdentifier("scarecrow.annotation-pane.error")
            }
            if let label = model.annotationMutationLabel {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    ProgressView().controlSize(.small)
                    Text(label)
                        .scarecrowFont(.callout)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                .accessibilityIdentifier("scarecrow.annotation-pane.progress")
            }
            HStack {
                if category == .speakers && model.supportsSpeakerRecall {
                    Button("Recall") { model.recallSpeakers() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.speaker-recall.button")
                }
                Spacer()
                if selected != nil {
                    Button("Delete", role: .destructive) { confirmsAnnotationDelete = true }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                        .disabled(!model.canAnnotate || model.isAnnotationMutationInFlight)
                        .accessibilityIdentifier("scarecrow.annotation-pane.delete")
                }
                Button(isNew && category.flagsMomentWhenEmpty && isEmpty ? "Flag This Moment" : "Save") {
                    saveAnnotation(category, selected: selected)
                }
                .disabled(
                    !model.canAnnotate
                        || model.isAnnotationMutationInFlight
                        || (!isNew && isEmpty))
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .accessibilityIdentifier("scarecrow.annotation-pane.save")
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .accessibilityIdentifier("scarecrow.annotation-pane.detail")
    }

    private var categoryBinding: Binding<ScarecrowMacAnnotationCategory> {
        Binding(
            get: { annotationPane.selectedCategory ?? .notes },
            set: { openAnnotationPane($0) })
    }

    func openAnnotationPane(_ category: ScarecrowMacAnnotationCategory) {
        guard model.canAnnotate else {
            annotationPane.close()
            showsInactiveAnnotationAlert = true
            return
        }
        if category == .name, let existing = model.savedAnnotations.first(where: { $0.command == "name" }) {
            selectAnnotation(existing)
            return
        }
        let reopeningDraft = annotationPane.selectedCategory == nil && draftCategory == category
        annotationPane.open(category)
        guard !reopeningDraft else { return }
        beginNewAnnotation(category)
        if category == .name, !model.effectiveSessionName.isEmpty {
            annotationDraft = model.effectiveSessionName
        }
    }

    private func beginNewAnnotation(_ category: ScarecrowMacAnnotationCategory? = nil) {
        let selection = category ?? annotationPane.selectedCategory ?? .notes
        annotationPane.open(selection)
        selectedAnnotationID = nil
        draftCategory = selection
        annotationDraft = ""
    }

    func selectAnnotation(_ annotation: ScarecrowMacSavedAnnotation) {
        guard let category = ScarecrowMacAnnotationCategory(command: annotation.command) else { return }
        annotationPane.open(category)
        selectedAnnotationID = annotation.id
        draftCategory = category
        annotationDraft = annotation.text
    }

    func saveAnnotation(
        _ category: ScarecrowMacAnnotationCategory,
        selected: ScarecrowMacSavedAnnotation? = nil
    ) {
        let target = selected ?? (category == .name ? model.savedAnnotations.first(where: { $0.command == "name" }) : nil)
        if let target {
            model.updateAnnotation(target, text: annotationDraft) { _ in
                annotationPane.close()
                selectedAnnotationID = nil
                draftCategory = nil
                annotationDraft = ""
            }
        } else {
            model.createAnnotation(category, text: annotationDraft) { _ in
                annotationPane.close()
                selectedAnnotationID = nil
                draftCategory = nil
                annotationDraft = ""
            }
        }
    }

    func deleteSelectedAnnotation() {
        guard let annotation = model.savedAnnotations.first(where: { $0.id == selectedAnnotationID }) else { return }
        model.deleteAnnotation(annotation) {
            beginNewAnnotation(annotationPane.selectedCategory)
        }
    }

    func resetAnnotationPaneForSessionBoundary() {
        annotationPane.close()
        selectedAnnotationID = nil
        annotationDraft = ""
        draftCategory = nil
        confirmsAnnotationDelete = false
        showsInactiveAnnotationAlert = false
    }

    private func formatElapsed(_ value: Double) -> String {
        Self.formatElapsed(value)
    }

    static func formatElapsed(_ value: Double) -> String {
        String(format: "%02d:%02d", Int(value) / 60, Int(value) % 60)
    }

    var textSize: ScarecrowMacTextSize {
        ScarecrowMacTextSize(rawValue: textSizeRawValue) ?? .defaultChoice
    }
}
