import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

extension ScarecrowiOSContentView {
    var captureRail: some View {
        VStack(spacing: 0) {
            if model.isClosingCapture {
                ProgressView("Finishing recording…")
                    .font(ScarecrowDesign.Typography.body)
                    .padding(8)
                    .accessibilityIdentifier("scarecrow.capture.finishing")
            }
            if model.pendingSaveCount > 0 || model.pendingSaveError != nil {
                HStack(alignment: .center, spacing: 12) {
                    VStack(alignment: .leading, spacing: 4) {
                        if model.pendingSaveCount > 0 {
                            Text("\(model.pendingSaveCount) recording\(model.pendingSaveCount == 1 ? "" : "s") need local recovery")
                        }
                        if let message = model.pendingSaveError { Text(message) }
                    }
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    if model.isRetryingPendingSave {
                        ProgressView()
                            .accessibilityLabel("Recovering saved audio")
                    }
                    Button(model.isRetryingPendingSave ? "Recovering…" : "Retry") {
                        Task { await model.retryPendingSaves() }
                    }
                        .buttonStyle(.bordered)
                        .tint(Color.scarecrowAccent)
                        .disabled(model.isRetryingPendingSave || model.pendingSaveCount == 0)
                        .accessibilityIdentifier("scarecrow.pendingSave.retry")
                }
                .padding(.horizontal)
                .padding(.vertical, 8)
                .accessibilityIdentifier("scarecrow.pendingSave")
            }
            annotationActionRow
                .padding(.horizontal)
                .padding(.vertical, 8)
            recordingRail
        }
        .background(Color.scarecrowBackground)
        .accessibilityIdentifier("scarecrow.captureRail")
    }

    private var recordingRail: some View {
        ScarecrowRecordingRail(
            isRecording: model.captureState == .recording,
            isExpanded: isStartControlExpanded,
            isEnabled: (model.captureState == .recording || model.isReadyToRecord || isSuccessful)
                && !startControlPolicy.isPending && !model.isClosingCapture,
            elapsed: timerText,
            accessibilityIdentifier: "scarecrow.captureRing",
            action: primaryCaptureAction
        ) {
            HStack(spacing: 8) {
                if model.captureState == .recording {
                    Button(model.isRecordingPaused ? "Resume" : "Pause") {
                        model.isRecordingPaused ? model.resumeRecording() : model.pauseRecording()
                    }
                    .buttonStyle(.bordered)
                    .tint(Color.scarecrowAccent)
                    .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                    .accessibilityIdentifier(model.isRecordingPaused
                        ? "scarecrow.resumeRecording"
                        : "scarecrow.pauseRecording")
                }
            }
        } trailing: {
            Text(timerText)
                .font(.body.monospacedDigit())
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .background(Color.scarecrowBackground)
        .accessibilityIdentifier("scarecrow.recordingRail")
    }

    private func primaryCaptureAction() {
        if model.captureState == .recording {
            Task { await model.stopRecordingAndUpload() }
        } else {
            if isSuccessful { model.refreshForNewCapture() }
            handleStartPolicy(.startTapped(
                reduceMotion: reduceMotion,
                watchdogDeadline: Date().addingTimeInterval(Self.startControlWatchdogDeadline)))
        }
    }

    private func handleStartPolicy(_ event: ScarecrowCaptureActionPolicy.Event) {
        for effect in startControlPolicy.handle(event) {
            switch effect {
            case .collapseImmediately:
                isStartControlExpanded = false
            case let .beginCollapseAnimation(attempt):
                withAnimation(
                    .smooth(duration: 0.35),
                    completionCriteria: .logicallyComplete
                ) {
                    isStartControlExpanded = false
                } completion: {
                    handleStartPolicy(.animationCompleted(attempt: attempt))
                }
            case let .scheduleWatchdog(attempt):
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: Self.startControlWatchdogNanoseconds)
                    handleStartPolicy(.watchdogExpired(attempt: attempt, now: Date()))
                }
            case let .requestRecorderHandoff(attempt):
                handleStartPolicy(.recorderHandoff(
                    attempt: attempt,
                    captureIsIdle: model.captureState == .idle))
            case .startRecorder:
                model.startRecording()
            }
        }
    }

    var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.access)
                Text("Review recording access and nearby delivery.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                ScarecrowAccessRow(
                    label: model.accountState == .available ? "READY" : "NEEDS ACTION",
                    detail: "Nearby delivery does not require iCloud",
                    symbolName: "checkmark.circle",
                    identifier: "scarecrow.icloudStatus")
                ScarecrowAccessRow(
                    label: model.microphoneState == .authorized ? "READY" : "NEEDS ACTION",
                    detail: model.microphoneState == .authorized ? "Microphone is ready" : "Microphone permission needed",
                    symbolName: model.microphoneState == .authorized ? "checkmark.circle" : "mic.slash",
                    identifier: "scarecrow.microphoneStatus")
                if model.microphoneState != .authorized {
                    Button("Allow Microphone") {
                        Task { await model.requestMicrophoneAccess() }
                    }
                    .buttonStyle(.bordered)
                    .tint(Color.scarecrowAccent)
                    .accessibilityIdentifier("scarecrow.allowMicrophone")
                }
            }
        }
        .accessibilityIdentifier(ScarecrowiOSSettingsSurface.access.accessibilityIdentifier)
    }

    @ViewBuilder
    var captureCard: some View {
        if model.captureState == .recording || model.isRecordingPaused {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 14) {
                    if let notice = model.captureNotice {
                        ScarecrowCaptureNoticeRow(notice: notice)
                    }
                    captureTransitionHistory
                    liveTranscriptDisplay
                    Text(model.audioCaptureProgressText)
                        .font(ScarecrowDesign.Typography.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.audioCaptureProgress")
                    audioMeterDisplay
                    if model.isRecordingPaused {
                        Text("Recording is paused.")
                            .font(ScarecrowDesign.Typography.body)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        } else if case .uploading = model.deliveryState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Text(uploadStatus)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .accessibilityIdentifier("scarecrow.processingStatus")
                    if let progress = model.progress {
                        ProgressView(value: progress.fraction)
                            .tint(Color.scarecrowAccent)
                            .accessibilityIdentifier("scarecrow.uploadProgress")
                        Text("\(Int(progress.fraction * 100))%")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
            }
        } else if case .failure(let message) = model.captureState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Label("Capture needs attention", systemImage: "exclamationmark.triangle")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text(message)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    if !model.canRetry {
                        Text("Open Settings to review microphone access.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
            }
        } else if case .failure(_, let message) = model.deliveryState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Label("Delivery needs attention", systemImage: "exclamationmark.triangle")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text(message)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
            }
        }
    }

    @ViewBuilder
    private var captureTransitionHistory: some View {
        let summaries = model.captureTransitionSummaries
        if !summaries.isEmpty {
            VStack(alignment: .leading, spacing: 6) {
                Text("CAPTURE CHANGES")
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.1)
                    .foregroundStyle(Color.scarecrowTextMuted)
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        ForEach(summaries) { summary in
                            HStack(alignment: .top, spacing: 8) {
                                Image(systemName: summary.kind == .routeChange
                                    ? "arrow.triangle.2.circlepath"
                                    : "mic.slash")
                                    .foregroundStyle(Color.scarecrowAccent)
                                    .accessibilityHidden(true)
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(summary.title)
                                        .font(ScarecrowDesign.Typography.body.weight(.semibold))
                                        .foregroundStyle(Color.scarecrowTextPrimary)
                                    Text(summary.detail)
                                        .font(ScarecrowDesign.Typography.caption)
                                        .foregroundStyle(Color.scarecrowTextSecondary)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .accessibilityElement(children: .combine)
                            .accessibilityIdentifier("scarecrow.captureTransition.\(summary.id)")
                        }
                    }
                }
                .frame(maxHeight: 112)
                .accessibilityIdentifier("scarecrow.captureTransitionHistory")
            }
        }
    }

    private var audioMeterDisplay: some View {
        if model.captureState == .recording || model.isRecordingPaused {
            return AnyView(
                VStack(alignment: .leading, spacing: 6) {
                    Text("AUDIO LEVEL")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .tracking(1.1)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    GeometryReader { geometry in
                        ZStack(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowBorder)
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowAccent)
                                .frame(width: geometry.size.width * ScarecrowAudioMeter.displayLevel(
                                    forLinearPeak: model.audioLevelMeter))
                        }
                    }
                    .frame(height: 8)
                    .frame(maxWidth: 210)
                }
            )
        }
        return AnyView(EmptyView())
    }

    private var liveTranscriptDisplay: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("LIVE TRANSCRIPT")
                .font(ScarecrowDesign.Typography.eyebrow)
                .tracking(1.1)
                .foregroundStyle(Color.scarecrowTextMuted)
            Text(model.speechStatusText)
                .font(ScarecrowDesign.Typography.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("scarecrow.speechStatus")
            ScrollViewReader { transcriptProxy in
                ZStack(alignment: .bottomTrailing) {
                    ScrollView {
                        Text(model.liveTranscriptDisplayText.isEmpty ? "Listening..." : model.liveTranscriptDisplayText)
                            .font(.title3)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .frame(maxWidth: .infinity, alignment: .topLeading)
                            .padding(12)
                        Color.clear
                            .frame(height: 1)
                            .id("scarecrow.liveTranscript.bottom")
                    }
                    .onScrollPhaseChange { _, phase in
                        // Only the reader's own drag or fling can end following; growth and
                        // our programmatic scrolls never do.
                        liveTranscriptFollow.scrollInteractionChanged(
                            userIsScrolling: phase == .tracking || phase == .interacting || phase == .decelerating)
                    }
                    .onScrollGeometryChange(for: Bool.self) { geometry in
                        ScarecrowLiveTranscriptFollow.isAtLiveEdge(
                            contentHeight: geometry.contentSize.height, visibleMaxY: geometry.visibleRect.maxY)
                    } action: { _, atLiveEdge in
                        liveTranscriptFollow.liveEdgeChanged(atLiveEdge: atLiveEdge)
                    }
                    .onChange(of: model.liveTranscriptDisplayText) { _, text in
                        if liveTranscriptFollow.transcriptChanged(isEmpty: text.isEmpty) {
                            transcriptProxy.scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)
                        }
                    }
                    if !liveTranscriptFollow.isFollowing && !model.liveTranscriptDisplayText.isEmpty {
                        Button {
                            liveTranscriptFollow.jumpToLatest()
                            withAnimation(reduceMotion ? nil : .easeOut(duration: 0.2)) {
                                transcriptProxy.scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)
                            }
                        } label: {
                            Label("Jump to latest", systemImage: "arrow.down")
                                .font(.caption.weight(.semibold))
                                .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                                .padding(.horizontal, 12)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.scarecrowAccent)
                        .padding(8)
                        .accessibilityIdentifier("scarecrow.liveTranscript.jumpToLatest")
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .layoutPriority(1)
            .background(Color.scarecrowBackground)
            .cornerRadius(6)
            .accessibilityIdentifier("scarecrow.liveTranscript")
            if let confirmation = model.lastSpokenCommandConfirmation {
                Label(confirmation, systemImage: "checkmark.circle")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.lastSpokenCommand")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var annotationActionRow: some View {
        HStack(spacing: 8) {
            ForEach(ScarecrowAnnotationAction.allCases) { action in
                Button {
                    model.beginAnnotationEditor(action)
                    activeAnnotationEditor = action
                } label: {
                    VStack(spacing: 2) {
                        Image(systemName: action.symbolName)
                        Text(action.title)
                            .font(.caption2)
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: ScarecrowDesign.Metrics.minimumHitTarget)
                }
                .buttonStyle(.bordered)
                .tint(Color.scarecrowAccent)
                .accessibilityLabel(action.title)
                .accessibilityIdentifier(action.accessibilityIdentifier)
            }
        }
        .accessibilityIdentifier("scarecrow.annotationActions")
    }

    @ViewBuilder
    func annotationEditor(for action: ScarecrowAnnotationAction) -> some View {
        NavigationStack {
            Form {
                switch action {
                case .speaker:
                    Section("Speaker hints") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 140)
                            .accessibilityIdentifier("scarecrow.annotationSpeakerHints")
                    }
                case .context:
                    Section("Context") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationContext")
                    }
                case .task:
                    Section("Tasks") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationTasks")
                    }
                case .note:
                    Section("Notes") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationNotes")
                    }
                }
            }
            .scrollContentBackground(.hidden)
            .background(Color.scarecrowBackground)
            .navigationTitle(action.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        model.commitAnnotationEditor(action)
                        activeAnnotationEditor = nil
                    }
                        .accessibilityIdentifier("scarecrow.annotationEditor.done")
                }
            }
        }
        .presentationDetents([.medium])
        .preferredColorScheme(.dark)
    }

    private var timerText: String {
        let totalSeconds = max(0, Int(model.elapsedSeconds.rounded(.down)))
        return String(format: "%02d:%02d", totalSeconds / 60, totalSeconds % 60)
    }

    private var uploadStatus: String {
        model.progress?.message ?? "Preparing recording"
    }

    private var isSuccessful: Bool {
        if case .success = model.deliveryState { return true }
        return false
    }
}

private struct ScarecrowAccessRow: View {
    let label: String
    let detail: String
    let symbolName: String
    let identifier: String

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(label)
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.1)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(identifier)
        .accessibilityLabel(label)
        .accessibilityValue(detail)
    }
}
