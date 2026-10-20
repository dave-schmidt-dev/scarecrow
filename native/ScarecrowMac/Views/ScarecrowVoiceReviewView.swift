import SwiftUI
import ScarecrowShared

/// Name confirmation for one speaker label. Remember is OFF by default and never acts on toggle.
struct ScarecrowVoiceReviewView: View {
    @ObservedObject var model: ScarecrowVoiceReviewViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                TextField("Speaker name", text: $model.name)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.voice.name")
                Toggle("Remember voice", isOn: $model.rememberOn)
                    .toggleStyle(.switch)
                    .accessibilityIdentifier("scarecrow.voice.remember")
            }
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button(model.confirmTitle) { Task { await model.confirm() } }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(!model.canConfirm)
                    .accessibilityIdentifier("scarecrow.voice.confirm")
                if model.phase == .working { ScarecrowMotifView(motif: .waitCompact, size: 16, isDecorative: true) }
            }
            if let text = model.statusText {
                Text(text)
                    .scarecrowFont(.caption)
                    .foregroundStyle(statusColor)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.voice.status")
            }
        }
        .task { await model.loadPreference() }
    }

    private var statusColor: Color {
        if case .failed = model.phase { return Color.scarecrowError }
        return Color.scarecrowTextSecondary
    }
}
