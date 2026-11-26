import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

public struct ScarecrowiOSContentView: View {
    /// Exposed for contract tests so both native shells keep one Settings order.
    public static let settingsCards = ScarecrowDesign.settingsCards

    public static func showsIdleCaptureGuide(for state: ScarecrowiOSCaptureState) -> Bool {
        state == .idle
    }

    struct SharePayload: Identifiable {
        let id = UUID()
        let url: URL
    }

    @ObservedObject var model: ScarecrowiOSViewModel
    @StateObject var nearby: ScarecrowiOSNearbyViewModel
    @StateObject var phoneResults: ScarecrowPhoneResultsController
    @State private var selection: ScarecrowiOSRootDestination = .capture
    @State var activeAnnotationEditor: ScarecrowAnnotationAction?
    @StateObject var metadataEditor = ScarecrowRecordingMetadataEditor()
    @State var pendingPairingRemoval: ScarecrowPairingRemoval?
    @State var liveTranscriptFollow = ScarecrowLiveTranscriptFollow()
    @State var sharedAudio: SharePayload?
    @State var shareError: String?
    @State var isStartControlExpanded: Bool
    @State var startControlPolicy = ScarecrowCaptureActionPolicy()
    @Environment(\.accessibilityReduceMotion) var reduceMotion
    @Environment(\.scenePhase) private var scenePhase
    @ScaledMetric(relativeTo: .largeTitle) private var idleGuidanceBaseSize: CGFloat = 56
    let shareExporter = ScarecrowShareExporter()
    /// Upper bound on how long the collapse animation may run before the
    /// watchdog assumes its completion handler was dropped and starts anyway.
    /// Comfortably longer than the 0.35s collapse so it never races a normal run.
    static let startControlWatchdogNanoseconds: UInt64 = 1_200_000_000
    /// How far past the tap the watchdog may still start the recorder. Suspending
    /// the app holds the sleeping task, so a resume can arrive arbitrarily late.
    static let startControlWatchdogDeadline: TimeInterval = 2

    public init(model: ScarecrowiOSViewModel) {
        self.model = model
        _nearby = StateObject(wrappedValue: ScarecrowiOSNearbyViewModel())
        _phoneResults = StateObject(wrappedValue: ScarecrowPhoneResultsController(uploader: model.uploader))
        _isStartControlExpanded = State(initialValue: Self.showsIdleCaptureGuide(for: model.captureState))
    }

    public var body: some View {
        TabView(selection: $selection) {
            ForEach(ScarecrowiOSRootDestination.allCases) { destination in
                rootView(for: destination)
                    .tag(destination)
                    .tabItem {
                        Label(destination.title, systemImage: destination.symbolName)
                            .accessibilityIdentifier(destination.navigationIdentifier)
                    }
            }
        }
        .tint(Color.scarecrowAccent)
        .preferredColorScheme(.dark)
        .onChange(of: model.captureState) { _, state in
            if state == .idle, !startControlPolicy.isPending {
                isStartControlExpanded = true
            }
        }
        .onChange(of: model.deliveryState) { _, state in
            if case .success = state {
                // Nearby delivery records contact freshness in shared defaults.
                // Refresh the settings model as soon as delivery completes.
                nearby.refresh()
            }
        }
        .onChange(of: nearby.state) { _, state in
            // A new pairing makes waiting recordings deliverable right away.
            if state == .paired { model.schedulePendingDelivery() }
        }
        .task {
            await phoneResults.start(onReconnect: { model.schedulePendingDelivery() })
            await phoneResults.activate(deliveryPending: hasPriorityDeliveryWork)
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task { await phoneResults.activate(deliveryPending: hasPriorityDeliveryWork) }
            } else if phase == .background {
                phoneResults.deactivate()
            }
        }
        .onChange(of: phoneResults.refreshingSessionIDs) { _, active in
            if active.isEmpty { nearby.refresh() }
        }
        .onChange(of: hasPriorityDeliveryWork) { _, _ in
            phoneResults.setDeliveryPending(hasPriorityDeliveryWork)
        }
        .sheet(item: $activeAnnotationEditor, onDismiss: {
            model.discardAnnotationEditor()
        }) { action in
            annotationEditor(for: action)
        }
        .sheet(item: Binding(
            get: { metadataEditor.target },
            set: { if $0 == nil { metadataEditor.close() } })
        ) { target in
            recordingMetadataEditor(target)
        }
        .sheet(item: $sharedAudio) { payload in
            ScarecrowSystemShareSheet(items: [payload.url])
        }
        .alert("Recover interrupted recording", isPresented: Binding(
            get: { model.hasIncompleteCaptureForRecovery },
            set: { _ in }
        )) {
            Button("Resume") {
                Task { await model.recoverIncompleteCapture(.resume) }
            }
            Button("Finalize") {
                Task { await model.recoverIncompleteCapture(.finalize) }
            }
            Button("Discard", role: .destructive) {
                Task { await model.recoverIncompleteCapture(.discard) }
            }
        } message: {
            Text(model.errorMessage ?? "Scarecrow found a recording that did not close. Choose whether to resume it, save the captured audio, or discard it.")
        }
        .alert("Audio could not be shared", isPresented: Binding(
            get: { shareError != nil },
            set: { if !$0 { shareError = nil } }
        )) {
            Button("OK", role: .cancel) { shareError = nil }
        } message: {
            Text(shareError ?? "The local recording is unavailable.")
        }
    }

    var hasPriorityDeliveryWork: Bool {
        if case .uploading = model.deliveryState { return true }
        return model.isDeliveringPending
    }

    @ViewBuilder
    private func rootView(for destination: ScarecrowiOSRootDestination) -> some View {
        Group {
            switch destination {
            case .capture:
                NavigationStack {
                    Group {
                        if Self.showsIdleCaptureGuide(for: model.captureState), model.deliveryState == .idle {
                            idleCaptureGuide
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                        } else if model.captureState == .recording || model.isRecordingPaused {
                            VStack(alignment: .leading) {
                                captureCard
                            }
                            .padding()
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                        } else {
                            ScrollView {
                                VStack(alignment: .leading, spacing: 20) {
                                    captureCard
                                    if model.errorMessage != nil, model.canRetry {
                                        ScarecrowSessionCard {
                                            VStack(alignment: .leading, spacing: 10) {
                                                Button("Try again") {
                                                    Task { await model.retryUpload() }
                                                }
                                                .buttonStyle(.borderedProminent)
                                                .tint(Color.scarecrowAccent)
                                                .accessibilityIdentifier("scarecrow.retry")
                                            }
                                        }
                                    }
                                }
                                .padding()
                            }
                            .scrollIndicators(.hidden)
                        }
                    }
                    // Keep the Capture viewport full-width, including after a
                    // successful delivery when `captureCard` is intentionally empty.
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .background(Color.scarecrowBackground.ignoresSafeArea())
                    .safeAreaInset(edge: .bottom, spacing: 0) { captureRail }
                }
            case .recordings:
                recordingsScreen
            case .settings:
                settingsScreen
            }
        }
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    private var idleCaptureGuide: some View {
        GeometryReader { geometry in
            let responsiveSize = min(
                max(geometry.size.width * 0.16, idleGuidanceBaseSize),
                idleGuidanceBaseSize * 1.4)
            VStack(alignment: .leading, spacing: max(18, geometry.size.height * 0.035)) {
                Spacer(minLength: 0)
                Text("Ready when you are.")
                    .font(.system(size: responsiveSize, weight: .bold, design: .rounded))
                    .minimumScaleFactor(0.72)
                    .lineLimit(3)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Text("Tap Start to begin a recording.")
                    .font(.title2.weight(.semibold))
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text("Use Speakers, Context, Tasks, and Notes to keep key details with the recording.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextMuted)
                Spacer(minLength: 0)
            }
            .padding(ScarecrowDesign.Metrics.standardPadding)
            .frame(width: geometry.size.width, height: geometry.size.height, alignment: .leading)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityIdentifier("scarecrow.idleCaptureGuide")
    }
}

private struct ScarecrowSystemShareSheet: UIViewControllerRepresentable {
    let items: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }

    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}
