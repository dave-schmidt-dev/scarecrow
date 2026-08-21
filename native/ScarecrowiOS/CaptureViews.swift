import SwiftUI

/// Phone-shaped session surface.  Deliberately not the Mac `SessionView`: that
/// one is sized for a window (`minWidth: 520`) and lives beside a `MenuBarExtra`
/// and a `Settings` scene, neither of which exists on iOS.
public struct CaptureView: View {
    @ObservedObject private var model: SessionModel

    public init(model: SessionModel) {
        self.model = model
    }

    public var body: some View {
        VStack(spacing: 24) {
            Text("Scarecrow")
                .font(.largeTitle.weight(.semibold))
                .frame(maxWidth: .infinity, alignment: .leading)

            Text(model.status.message)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .accessibilityIdentifier(SessionAccessibilityID.status)

            if let progress = model.status.progress {
                ProgressView(value: progress)
                    .accessibilityIdentifier(SessionAccessibilityID.progress)
            }

            Spacer()

            if model.canStart {
                Button("Start recording") { model.startRecording() }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier(SessionAccessibilityID.start)
            } else {
                Button("Stop") { model.stopRecording() }
                    .buttonStyle(.borderedProminent)
                    .disabled(!model.canStop)
                    .accessibilityIdentifier(SessionAccessibilityID.stop)
            }
        }
        .padding(28)
        .preferredColorScheme(.dark)
    }
}
