import SwiftUI
import ScarecrowShared

/// Reuses a recording name without committing until the enclosing decision is accepted.
struct ScarecrowSpeakerNameChoices: View {
    let title: String
    let choices: [String]
    @Binding var name: String
    let identifier: String
    @FocusState private var editingName: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if !choices.isEmpty {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 120), alignment: .leading)],
                          alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    ForEach(choices, id: \.self) { choice in
                        Button {
                            name = choice
                            editingName = false
                        } label: {
                            HStack {
                                Text(choice).fixedSize(horizontal: false, vertical: true)
                                if ScarecrowParticipantRows.identity(name) == ScarecrowParticipantRows.identity(choice) {
                                    Image(systemName: "checkmark")
                                }
                            }
                        }
                        .accessibilityIdentifier("\(identifier).choice.\(choice)")
                    }
                    Button("Add another") {
                        name = ""
                        editingName = true
                    }
                    .accessibilityIdentifier("\(identifier).add-another")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
            }
            TextField(title, text: $name)
                .textFieldStyle(.roundedBorder)
                .focused($editingName)
                .accessibilityIdentifier(identifier)
        }
    }
}
