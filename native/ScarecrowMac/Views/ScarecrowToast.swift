import SwiftUI
import ScarecrowShared

/// One short, self-dismissing message.
public struct ScarecrowToastMessage: Equatable, Identifiable, Sendable {
    public enum Style: Equatable, Sendable { case success, warning, error }

    public let id: UUID
    public let text: String
    public let style: Style

    public init(_ text: String, style: Style = .success, id: UUID = UUID()) {
        self.id = id
        self.text = text
        self.style = style
    }
}

/// Holds the current toast and clears it after `duration`. A newer toast replaces an older
/// one and restarts the timer, so a stale timer can never dismiss the newer message.
@MainActor
public final class ScarecrowToastCenter: ObservableObject {
    @Published public private(set) var current: ScarecrowToastMessage?
    /// How long a toast stays. Injectable so tests need not wait for the real delay.
    public var duration: Duration = .milliseconds(2500)
    private var dismissTask: Task<Void, Never>?

    public init() {}

    /// Shows `message`, announces it to VoiceOver and schedules its dismissal.
    public func show(_ message: ScarecrowToastMessage) {
        dismissTask?.cancel()
        current = message
        ScarecrowMacAccessibilityAnnouncer.post(message.text)
        let id = message.id
        let wait = duration
        dismissTask = Task { [weak self] in
            try? await Task.sleep(for: wait)
            guard !Task.isCancelled else { return }
            self?.dismiss(id: id)
        }
    }

    /// Clears the toast, or only the one with `id` when given.
    public func dismiss(id: UUID? = nil) {
        guard id == nil || current?.id == id else { return }
        dismissTask?.cancel()
        dismissTask = nil
        current = nil
    }
}

/// The toast pill. Fades in and out; no other motion.
public struct ScarecrowToastView: View {
    public let message: ScarecrowToastMessage

    public init(message: ScarecrowToastMessage) { self.message = message }

    static func symbol(for style: ScarecrowToastMessage.Style) -> String {
        switch style {
        case .success: return "checkmark.circle.fill"
        case .warning: return "exclamationmark.triangle.fill"
        case .error: return "xmark.octagon.fill"
        }
    }

    static func tint(for style: ScarecrowToastMessage.Style) -> Color {
        switch style {
        case .success: return Color.scarecrowSuccess
        case .warning: return Color.scarecrowWarning
        case .error: return Color.scarecrowError
        }
    }

    public var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: Self.symbol(for: message.style))
                .foregroundStyle(Self.tint(for: message.style))
                .accessibilityHidden(true)
            Text(message.text)
                .scarecrowFont(ScarecrowFont.caption)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Self.tint(for: message.style).opacity(0.6), lineWidth: 1))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(message.text)
        .accessibilityIdentifier("scarecrow.capture.toast")
    }
}

/// Overlay that shows the center's current toast at the bottom of its host.
public struct ScarecrowToastOverlay: ViewModifier {
    @ObservedObject var center: ScarecrowToastCenter

    public func body(content: Content) -> some View {
        content.overlay(alignment: .bottom) {
            if let message = center.current {
                ScarecrowToastView(message: message)
                    .padding(.bottom, ScarecrowDesign.Spacing.m)
                    .transition(.opacity)
                    .allowsHitTesting(false)
            }
        }
        .animation(.easeInOut(duration: 0.2), value: center.current)
    }
}

extension View {
    /// Overlays `center`'s toast at the bottom of this view.
    public func scarecrowToast(_ center: ScarecrowToastCenter) -> some View {
        modifier(ScarecrowToastOverlay(center: center))
    }
}
