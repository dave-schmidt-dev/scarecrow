import ScarecrowShared
import SwiftUI

/// Trailing Capture pane selection persisted under `ScarecrowMacTrailingPane`.
public enum ScarecrowTrailingPane: String, CaseIterable, Identifiable, Sendable {
    case summary
    case agenda

    public static let storageKey = "ScarecrowMacTrailingPane"

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .summary: return "Summary"
        case .agenda: return "Agenda"
        }
    }

    public var accessibilityIdentifier: String {
        "scarecrow.trailingPane.\(rawValue)"
    }
}

/// Tokenized Summary/Agenda switch matching `ScarecrowParticipantRowsEditor`.
struct ScarecrowTrailingPaneSwitch: View {
    @Binding var selection: ScarecrowTrailingPane

    var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(ScarecrowTrailingPane.allCases) { pane in
                Button(pane.title) { selection = pane }
                    .buttonStyle(ScarecrowMacActionButtonStyle(
                        emphasis: selection == pane ? .prominent : .standard))
                    .accessibilityAddTraits(selection == pane ? [.isSelected] : [])
                    .accessibilityIdentifier(pane.accessibilityIdentifier)
            }
        }
        .fixedSize()
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Trailing pane")
        .accessibilityIdentifier("scarecrow.trailingPane")
    }
}
