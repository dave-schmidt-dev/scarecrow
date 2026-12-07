import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    var destinationSwitcher: some View {
        HStack(spacing: 0) {
            HStack(spacing: 0) {
                Spacer(minLength: ScarecrowMacContentView.trafficLightInset)
                sidebarToggle
                Spacer(minLength: 0)
            }
            .padding(.trailing, 10)
            .frame(width: sidebarHeaderColumnWidth, alignment: .leading)

            HStack(spacing: ScarecrowDesign.Spacing.m) {
                Image("BrandMark")
                    .resizable()
                    .scaledToFit()
                    .frame(width: 36, height: 36)
                    .accessibilityHidden(true)
                Text("Scarecrow")
                    .scarecrowFont(.system(.title2, design: .default, weight: .bold))
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Text(currentDestination.title)
                    .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.header.destination")
            }
                .frame(maxWidth: .infinity, alignment: .leading)
                .allowsHitTesting(false)

            Label(recorderAccess.label, systemImage: recorderAccess.symbolName)
                .scarecrowFont(.system(.caption, design: .monospaced, weight: .bold))
                .foregroundStyle(
                    model.connectionState == .connected
                        ? Color.scarecrowAccent : Color.scarecrowTextSecondary)
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .trailing)
                .accessibilityIdentifier("scarecrow.header.recorderStatus")
                .allowsHitTesting(false)
        }
        .padding(.trailing, 16)
        .padding(.vertical, 10)
        .background(ScarecrowWindowHeaderSurface())
        .background(Color.scarecrowSurface)
        .overlay(alignment: .leading) {
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(width: 1)
                .offset(x: sidebarHeaderColumnWidth)
                .opacity(showsSidebarLabels ? 1 : 0)
                .allowsHitTesting(false)
        }
        .overlay(alignment: .bottom) {
            Rectangle().fill(Color.scarecrowBorder).frame(height: 1).allowsHitTesting(false)
        }
        .animation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion), value: resolvedSidebarWidth)
    }

    /// Switches the destination sidebar between the icon rail and labeled width.
    /// It never hides the sidebar.
    ///
    /// The window runs with a hidden title bar and no toolbar -- an empty
    /// toolbar band was rejected once already, and hiding the band takes the
    /// close/minimize/zoom buttons with it -- so the toggle lives in the
    /// expanded sidebar header or beside the brand when collapsed.
    private var sidebarToggle: some View {
        Button {
            withAnimation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion)) {
                let current = resolvedSidebarWidth
                if showsSidebarLabels { labeledSidebarWidth = Double(current) }
                storedSidebarWidth = Double(Self.toggledSidebarWidth(
                    current: current, lastLabeled: CGFloat(labeledSidebarWidth)))
            }
        } label: {
            Image(systemName: "sidebar.leading")
                .scarecrowFont(.system(.title2, design: .default, weight: .semibold))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(
                    width: ScarecrowDesign.Metrics.minimumHitTarget,
                    height: ScarecrowDesign.Metrics.minimumHitTarget)
                .contentShape(Rectangle())
        }
        .offset(y: Self.trafficLightControlOffset)
        .buttonStyle(.plain)
        .help(showsSidebarLabels ? "Collapse to icons" : "Show sidebar labels")
        .accessibilityLabel(showsSidebarLabels ? "Collapse to icons" : "Show sidebar labels")
        .accessibilityIdentifier("scarecrow.header.sidebarToggle")
    }

    /// Drags the boundary between the sidebar and the workspace. Released
    /// below the label threshold, the sidebar snaps to the icon rail rather
    /// than resting at an in-between width that truncates every label.
    var sidebarResizeHandle: some View {
        Rectangle()
            .fill(Color.clear)
            .frame(width: 8)
            .contentShape(Rectangle())
            .onHover { inside in
                setSidebarHandleCursor(active: inside)
            }
            .onDisappear { setSidebarHandleCursor(active: false) }
            .gesture(
                DragGesture(minimumDistance: 1, coordinateSpace: .global)
                    .onChanged { value in
                        let start = sidebarDragStartWidth ?? resolvedSidebarWidth
                        sidebarDragStartWidth = start
                        sidebarDragWidth = Self.liveSidebarDragWidth(
                            start: start, translation: value.translation.width)
                    }
                    .onEnded { _ in
                        let finished = sidebarDragWidth ?? resolvedSidebarWidth
                        sidebarDragStartWidth = nil
                        if finished >= Self.sidebarLabelThreshold { labeledSidebarWidth = Double(finished) }
                        withAnimation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion, snap: true)) {
                            storedSidebarWidth = Double(Self.releasedSidebarWidth(finished: finished))
                            sidebarDragWidth = nil
                        }
                    }
            )
            .accessibilityHidden(true)
    }

    /// Pushes and pops the resize cursor exactly once per hover, so no path
    /// can leave the stack unbalanced.
    private func setSidebarHandleCursor(active: Bool) {
        guard active != isHoveringSidebarHandle else { return }
        isHoveringSidebarHandle = active
        if active {
            NSCursor.resizeLeftRight.push()
        } else {
            NSCursor.pop()
        }
    }

    /// Capture, Recordings and Settings, in a sidebar rather than the header.
    /// At rail width the row is the symbol alone; the title stays as the
    /// tooltip and the accessibility label, so nothing is lost with the words.
    var destinationSidebar: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(Self.availableDestinations) { destination in
                Button {
                    selection = destination
                } label: {
                    Group {
                        if showsSidebarLabels {
                            Label {
                                Text(destination.title)
                            } icon: {
                                destinationSidebarIcon(for: destination)
                            }
                                .frame(maxWidth: .infinity, alignment: .leading)
                        } else {
                            destinationSidebarIcon(for: destination)
                                .frame(maxWidth: .infinity, alignment: .center)
                        }
                    }
                    .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                    .padding(.horizontal, showsSidebarLabels ? 12 : 4)
                    .padding(.vertical, 9)
                    .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                    .background(
                        selection == destination ? Color.scarecrowAccent : Color.clear,
                        in: RoundedRectangle(cornerRadius: 8))
                    .foregroundStyle(
                        selection == destination
                            ? Color.scarecrowAccentInk : Color.scarecrowTextSecondary)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .focused(
                    $captureFocusTarget,
                    equals: Self.navigationFocusTarget(for: destination))
                .help(destination.title)
                .accessibilityLabel(destination.title)
                .accessibilityIdentifier(destination.navigationIdentifier)
            }
            Spacer(minLength: 0)
            Text(Self.versionLabel(info: Bundle.main.infoDictionary))
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .frame(maxWidth: .infinity, alignment: showsSidebarLabels ? .leading : .center)
                .padding(.horizontal, showsSidebarLabels ? 12 : 0)
                .textSelection(.enabled)
                .accessibilityLabel("Version \(Self.versionLabel(info: Bundle.main.infoDictionary))")
                .accessibilityIdentifier("scarecrow.sidebar.version")
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 12)
        .frame(width: resolvedSidebarWidth, alignment: .topLeading)
        .background(Color.scarecrowSurface)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.sidebar")
    }

    private var currentDestination: ScarecrowDesign.Destination { selection ?? .capture }

    var captureScreen: some View {
        captureWorkspace
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier(ScarecrowDesign.Destination.capture.pageIdentifier)
    }

    private func legacyRecoveryActionNotice(_ notice: ScarecrowLegacyRecoveryNotice) -> some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(Color.scarecrowError)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(notice.message)
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Button("Review recordings") {
                    recordings.cancelOpenRequest()
                    recordings.selectRecording(nil)
                    recordings.filter = .recovery
                    selection = .recordings
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .accessibilityIdentifier("scarecrow.recovery.review-recordings")
            }
            Spacer(minLength: 0)
            Button {
                recordings.dismissRecoveryNotice()
            } label: {
                Image(systemName: "xmark")
                    .frame(width: ScarecrowDesign.Metrics.minimumHitTarget,
                           height: ScarecrowDesign.Metrics.minimumHitTarget)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("Dismiss until another recording is interrupted")
            .accessibilityLabel("Dismiss")
            .accessibilityHint("Hides this notice until another recording is interrupted.")
            .accessibilityIdentifier("scarecrow.recovery.dismiss")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recovery.notice")
    }

    private var captureWorkspace: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureControlRow

                if model.canStop || (model.connectionState == .connected
                    && [.idle, .stopped, .discarded].contains(model.runtimeState)
                    && (model.supportsCapturePreferences || model.canSendMute || model.canSendLegacyGain)) {
                    audioControlStrip
                        .frame(maxWidth: .infinity, alignment: .center)
                }
                startReadinessCaption

                if let notice = model.legacyRecoveryNotice, !recordings.isRecoveryNoticeDismissed {
                    legacyRecoveryActionNotice(notice)
                }

                if case .degraded = model.connectionState {
                    recorderRecovery
                } else if model.showsConnectionProgress || model.isRequestingMicrophonePermission
                            || model.isStarting {
                    recorderConnectionStatus
                } else {
                    if model.showsMicrophoneDeniedNotice { microphoneDeniedBanner }
                    if let notice = model.recorderNotice, notice.kind == .agendaWrapUp {
                        agendaWrapUpCapsule(notice.message)
                    }
                    // The banner carries the mic copy; any other error keeps its own capsule.
                    let isLegacyRecoveryNotice = model.legacyRecoveryNotice.map {
                        model.recorderNotice?.kind == .legacyRecovery($0)
                    } ?? false
                    let isMicrophoneDeniedNotice = model.recorderNotice?.kind == .microphonePermissionDenied
                    let isAgendaWrapUpNotice = model.recorderNotice?.kind == .agendaWrapUp
                    if let error = model.errorMessage, !isLegacyRecoveryNotice, !isAgendaWrapUpNotice,
                       !(model.showsMicrophoneDeniedNotice && isMicrophoneDeniedNotice) {
                        recorderActionError(error)
                    }
                }
                if let notice = model.annotationNotice {
                    annotationStatusNotice(notice, isError: model.annotationNoticeIsError)
                }
                if model.isCheckingLegacyRecording {
                    ProgressView("Checking recording for reprocessing…")
                        .scarecrowFont(.caption)
                        .accessibilityIdentifier("scarecrow.recovery.admission-progress")
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 12))

            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ScarecrowProcessStepsOverlay(
                    model: model,
                    progress: processingProgressCaption,
                    reduceMotion: reduceMotion,
                    isHidden: $isProcessingStepsPanelHidden,
                    onOpenRecording: openFailedRecording)
                if model.reviewTimedOut {
                    expiredReviewPage
                } else if let request = model.pendingDecision,
                   request.kind.caseInsensitiveCompare("summary") == .orderedSame {
                    summaryReviewPage(request)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let request = model.pendingDecision {
                    speakerReviewPage(request)
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                } else {
                    transcript
                        .frame(maxHeight: .infinity)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .overlay(alignment: .topLeading) {
                if model.shouldShowPriorContextBanner {
                    ScarecrowPriorContextBanner(model: model.priorContextModel)
                        .frame(maxWidth: 620, alignment: .leading)
                        .padding(.leading, ScarecrowDesign.Spacing.m)
                        .offset(y: ScarecrowDesign.Spacing.m)
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onChange(of: model.processingSteps.isEmpty) { _, isEmpty in
            if isEmpty { isProcessingStepsPanelHidden = false }
        }
        .onChange(of: model.runtimeState) { _, state in
            if state == .processing || state == .recording { isProcessingStepsPanelHidden = false }
        }
    }

    /// A run that has not reported a step yet shows the caption, and Skip or
    /// Discard is acknowledged at once: the step list only changes when the
    /// active step ends.
    private var processingProgressCaption: String? {
        if let progress = model.processingProgress, model.runtimeState == .processing,
           model.processingSteps.isEmpty || model.pendingProcessingControl != nil {
            return progress
        }
        return nil
    }

    /// Fit the complete labeled row first. The fallback retains the same
    /// trailing ring on the metrics row, so paused actions cannot move it.
    private var captureControlRow: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.m) {
                captureMetricsStrip
                    .fixedSize(horizontal: true, vertical: false)
                captureAnnotationStrip
                Spacer(minLength: 0)
                if model.canResume || model.runtimeState == .processing {
                    recordingTerminalActions
                        .fixedSize(horizontal: true, vertical: false)
                }
                recordingControl(accessibilityIdentifier: "scarecrow.captureRing")
                    .fixedSize(horizontal: true, vertical: false)
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                recordingRail
                captureUtilityStrip
            }
        }
        .popover(isPresented: annotationPopoverBinding, arrowEdge: .bottom) {
            if let category = annotationPane.selectedCategory {
                annotationEditor(category)
                    .frame(width: 380)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var recordingRail: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.m) {
                captureMetricsStrip
                    .frame(maxWidth: .infinity, alignment: .leading)
                recordingControl(accessibilityIdentifier: "scarecrow.captureRing")
                    .fixedSize(horizontal: true, vertical: false)
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureMetricsStrip
                HStack(spacing: ScarecrowDesign.Spacing.m) {
                    Spacer(minLength: 0)
                    recordingControl(accessibilityIdentifier: "scarecrow.captureRing")
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("recording-rail")
    }

    /// Terminal actions use the annotation row, leaving the ring footprint fixed.
    @ViewBuilder
    var recordingTerminalActions: some View {
        HStack(spacing: ScarecrowDesign.Spacing.m) {
            if model.canResume {
                Button("Process") { model.stop() }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .accessibilityIdentifier("process")
            }

            if model.runtimeState == .processing {
                Button("Skip Processing") { model.skipProcessing() }
                    .disabled(model.pendingProcessingControl != nil)
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("skip-processing")
                Button("Discard Recording", role: .destructive) {
                    confirmsDiscard = true
                }
                .disabled(model.pendingProcessingControl == "discard")
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                .accessibilityIdentifier("discard-processing")
            } else if model.supportsQuickStop && model.canResume {
                Button("Skip Summary") { model.stopWithoutSummary() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("stop-without-summary")
            }
            if model.runtimeState != .processing && model.canResume {
                Button("Discard", role: .destructive) { confirmsDiscard = true }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                    .accessibilityIdentifier("discard")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("recording-actions")
    }

    private var captureRingAction: ScarecrowMacCaptureRingAction? {
        ScarecrowMacCaptureRingAction.resolve(
            canPause: model.canPause, canResume: model.canResume, canStart: model.canStart,
            isPausePending: model.isPausing)
    }

    private func recordingControl(accessibilityIdentifier: String) -> some View {
        let action = captureRingAction
        let isEnabled = action != nil && !model.isStarting && !model.isPausing
        let isIdleStart = action == .start || (action == nil && model.isStarting)
        let isLive = model.canStop
        let isPausePending = model.isPausing
        let isStartPresentation = isIdleStart
        let controlDiameter = (action ?? .start).controlDiameter
        let foreground = (isEnabled || isPausePending)
            ? ((isLive || isStartPresentation) ? Color.scarecrowAccentInk : Color.scarecrowTextPrimary)
            : (isStartPresentation ? Color.scarecrowAccentInk : Color.scarecrowDisabledForeground)
        let background: Color
        if isStartPresentation {
            background = Color.scarecrowAccent
        } else if isPausePending {
            background = Color.scarecrowRecording
        } else if !isEnabled {
            background = Color.scarecrowDisabledBackground
        } else if isLive {
            background = Color.scarecrowRecording
        } else {
            background = Color.scarecrowSurface
        }
        let border: Color = isStartPresentation
            ? Color.scarecrowAccent
            : ((isEnabled || isPausePending)
                ? (isLive ? Color.scarecrowRecording : Color.scarecrowAccent)
                : Color.scarecrowDisabledForeground)
        let accessibilityLabel = ScarecrowMacCaptureRingAction.accessibilityLabel(
            for: action, isStartPending: model.isStarting, isPausePending: model.isPausing)

        return Button {
            switch action {
            case .start: model.start()
            case .pause: model.pause()
            case .resume: model.resume()
            case nil: break
            }
        } label: {
            VStack(spacing: ScarecrowDesign.Spacing.xs) {
                captureRingSymbol(action, isIdleStart: isIdleStart)
                Text(ScarecrowMacCaptureRingAction.title(
                    for: action, isStartPending: model.isStarting, isPausePending: model.isPausing))
                    .scarecrowFont(isIdleStart
                        ? .system(.headline, design: .default, weight: .semibold)
                        : ScarecrowFont.eyebrow)
            }
            .foregroundStyle(foreground)
            .frame(width: controlDiameter, height: controlDiameter)
            .background(background)
            .clipShape(Circle())
            .overlay(Circle().stroke(border, lineWidth: 2))
        }
        .buttonStyle(.plain)
        .disabled(!isEnabled)
        .frame(width: controlDiameter, height: controlDiameter)
        .focused($captureFocusTarget, equals: .startAction)
        .accessibilityIdentifier(accessibilityIdentifier)
        .accessibilityLabel(accessibilityLabel)
        .animation(
            ScarecrowDesign.Motion.animation(.easeInOut(duration: 0.18), reduceMotion: reduceMotion),
            value: model.runtimeState)
    }

    @discardableResult
    func selectAgendaFromWrapUpBanner() -> ScarecrowTrailingPane {
        selection = .capture
        storedTrailingPane = ScarecrowTrailingPane.agenda.rawValue
        isLiveSummaryCollapsed = false
        model.clearRecorderNotice(kind: .agendaWrapUp)
        return .agenda
    }

    private func agendaWrapUpCapsule(_ message: String) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "exclamationmark.triangle.fill")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowWarning)
                .accessibilityHidden(true)
            Text(message)
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
            Button("Show agenda") {
                selectAgendaFromWrapUpBanner()
            }
            .buttonStyle(ScarecrowMacArtifactChipStyle())
            .accessibilityIdentifier("scarecrow.agenda.wrapUpBanner.showAgenda")
            Spacer(minLength: 0)
            Button {
                model.dismissAgendaWrapUpNotice()
            } label: {
                Image(systemName: "xmark")
                    .scarecrowFont(.caption)
            }
            .buttonStyle(.plain)
            .foregroundStyle(Color.scarecrowTextMuted)
            .help("Dismiss")
            .accessibilityLabel("Dismiss")
            .accessibilityIdentifier("scarecrow.agenda.wrapUpBanner.dismiss")
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowBackground, in: Capsule())
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.agenda.wrapUpBanner")
    }

}
