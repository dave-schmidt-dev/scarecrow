import AppKit
import SwiftUI
import ScarecrowShared

/// Opens one System Settings pane. The URL is a fixed constant and the opener
/// is injectable, so tests check the destination without launching Settings.
@MainActor
public enum ScarecrowMacSystemSettings {
    nonisolated public static let microphonePrivacyURL =
        URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone")

    /// Opens Privacy & Security > Microphone, or the Settings app when the
    /// pane link is refused.
    @discardableResult
    public static func openMicrophonePrivacy(
        open: (URL) -> Bool = { NSWorkspace.shared.open($0) },
        fallback: () -> Void = { openSettingsApp() }
    ) -> Bool {
        if let url = microphonePrivacyURL, open(url) { return true }
        fallback()
        return false
    }

    public static func openSettingsApp() {
        guard let url = NSWorkspace.shared.urlForApplication(
            withBundleIdentifier: "com.apple.systempreferences") else { return }
        NSWorkspace.shared.open(url)
    }
}

extension ScarecrowMacCaptureRingAction {
    /// The ring's caption. A pending Start reads "Starting…" for the whole
    /// wait, which can run to the bridge's 35 s readiness limit.
    public static func title(
        for action: ScarecrowMacCaptureRingAction?, isStartPending: Bool, isPausePending: Bool
    ) -> String {
        if isPausePending { return "Pausing…" }
        if isStartPending, (action ?? .start) == .start { return "Starting…" }
        return (action ?? .start).title
    }

    public static func accessibilityLabel(
        for action: ScarecrowMacCaptureRingAction?, isStartPending: Bool, isPausePending: Bool
    ) -> String {
        if isPausePending { return "Pausing recording" }
        if isStartPending, (action ?? .start) == .start { return "Starting recording" }
        return (action ?? .start).accessibilityLabel
    }
}

extension ScarecrowMacContentView {
    /// The ring's icon, swapped for a spinner while Start is pending. Reduce
    /// Motion gets a still hourglass instead.
    @ViewBuilder
    func captureRingSymbol(_ action: ScarecrowMacCaptureRingAction?, isIdleStart: Bool) -> some View {
        if model.isStarting, (action ?? .start) == .start {
            if reduceMotion {
                Image(systemName: "hourglass")
                    .imageScale(.large)
                    .fontWeight(.semibold)
            } else {
                ProgressView()
                    .controlSize(.small)
                    .tint(Color.scarecrowAccentInk)
            }
        } else {
            Image(systemName: (action ?? .start).symbolName)
                .imageScale(isIdleStart ? .large : .medium)
                .fontWeight(.semibold)
        }
    }

    /// The status capsule's line while Start is pending or the recorder is
    /// connecting.
    var recorderProgressLine: String {
        model.isStarting && !model.isRequestingMicrophonePermission && !model.showsConnectionProgress
            ? "Starting…" : model.status
    }

    /// One caption under the controls: why Start can't run with its fix, or,
    /// when Start can run, which system audio it will record.
    @ViewBuilder
    var startReadinessCaption: some View {
        let reason = model.startCaptionReason
        let isIdle = [.idle, .stopped, .discarded].contains(model.runtimeState)
        if let message = reason?.message ?? (isIdle ? model.captureRoutingScopeNotice : nil) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text(message)
                    .scarecrowFont(.caption)
                    .foregroundStyle(reason == nil && model.captureRoutingStartNotice == nil
                        ? Color.scarecrowTextSecondary : Color.scarecrowWarning)
                    .accessibilityIdentifier("scarecrow.capture.routing-readiness")
                if let remedy = reason?.remedy {
                    Button(remedy.title) {
                        model.performStartRemedy(remedy) {
                            ScarecrowMacSystemSettings.openMicrophonePrivacy()
                        }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.capture.start-remedy")
                } else if model.needsCaptureRoutingReset {
                    // One explicit click restores system audio; nothing rewrites it unasked.
                    Button("Use all apps") { model.selectRoutingMode(.all) }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(!model.canSelectCaptureRoutingMode)
                        .accessibilityIdentifier("scarecrow.capture.routing.reset-all")
                }
            }
        }
    }

    /// Opens the recording whose processing failed, where its recovery panel
    /// offers the next step. Without a folder name, lands on the recovery list.
    ///
    /// With a folder name the destination is left alone: changing it here
    /// would withdraw the pending open, and the matched request switches to
    /// Recordings itself once the catalog lists the folder.
    func openFailedRecording() {
        if let address = model.failedRecordingAddress {
            recordings.requestOpen(address: address, tab: "Transcript")
        } else {
            recordings.cancelOpenRequest()
            recordings.selectRecording(nil)
            recordings.filter = .recovery
            selection = .recordings
        }
    }

    /// Shown after a Start finds microphone access denied: the fix is one
    /// click into the right Settings pane, and the banner can be put away.
    var microphoneDeniedBanner: some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "mic.slash.fill")
                .foregroundStyle(Color.scarecrowError)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(model.errorMessage ?? ScarecrowLocalRecorderViewModel.microphoneDeniedCopy)
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .fixedSize(horizontal: false, vertical: true)
                Button(ScarecrowStartBlockedReason.Remedy.openMicrophoneSettings.title) {
                    ScarecrowMacSystemSettings.openMicrophonePrivacy()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .accessibilityIdentifier("scarecrow.microphone-denied.open-settings")
            }
            Spacer(minLength: 0)
            Button {
                model.dismissMicrophoneDeniedNotice()
            } label: {
                Image(systemName: "xmark")
                    .frame(
                        width: ScarecrowDesign.Metrics.minimumHitTarget,
                        height: ScarecrowDesign.Metrics.minimumHitTarget)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .help("Dismiss")
            .accessibilityLabel("Dismiss")
            .accessibilityIdentifier("scarecrow.microphone-denied.dismiss")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.microphone-denied")
    }
}
