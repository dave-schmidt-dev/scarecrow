import ScarecrowShared
import SwiftUI

/// An info icon beside a Settings control that explains it in a popover.
///
/// Hovering shows the same text as a tooltip; clicking opens a popover that
/// stays readable. The explanation is not repeated as visible caption text.
struct ScarecrowSettingsInfoButton: View {
    let subject: String
    let message: String
    let identifier: String
    @State private var isPresented = false
    static let hitSize: CGFloat = 28

    var body: some View {
        Button { isPresented.toggle() } label: {
            Image(systemName: "info.circle")
                .foregroundStyle(Color.scarecrowTextSecondary)
                // The glyph is about 13 pt; the hit area must not be.
                .frame(width: Self.hitSize, height: Self.hitSize)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(message)
        .accessibilityLabel("About \(subject)")
        .accessibilityHint(message)
        .accessibilityIdentifier(identifier)
        .popover(isPresented: $isPresented, arrowEdge: .trailing) {
            Text(message)
                .scarecrowFont(.callout)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(width: 280, alignment: .leading)
                .padding(ScarecrowDesign.Spacing.m)
        }
    }
}

/// A Settings toggle with its info icon on the same line.
struct ScarecrowSettingsInfoToggle: View {
    let title: String
    @Binding var isOn: Bool
    let message: String
    let identifier: String

    var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Toggle(title, isOn: $isOn)
                .accessibilityIdentifier(identifier)
            ScarecrowSettingsInfoButton(subject: title, message: message, identifier: "\(identifier).info")
        }
    }
}

enum ScarecrowSettingsHelp {
    static let catalogReferences = "Looks for names from your reference catalog (people, courses, documents and other entries you add with Edit reference catalog…) in each transcript and suggests linking them. Nothing is suggested until the catalog has entries, and matching uses only your local catalog."
    static let automaticTitles = "When a recording finishes, the selected local model suggests a short title after the date. A name you type yourself is never replaced."
    static let connectedRecordings = "While you record, Scarecrow may offer one earlier recording that looks related, such as the last session of the same class. Nothing is linked unless you accept it. Accepted links give the summary background from the earlier recording."
    static let micIdentity = "New recordings use this name for microphone audio that doesn't match a saved voice. A recognized voice or your own correction can still name someone else. Clear it to let Scarecrow name the mic automatically."
    static let micTieBreak = "When two saved voice profiles match equally well, Scarecrow prefers these people. Other speakers are still detected."
}
