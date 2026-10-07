import SwiftUI
import ScarecrowShared

/// Optional local model service. Secondary settings: the embedded model is the default.
struct ScarecrowModelConnectionView: View {
    @ObservedObject var model: ScarecrowModelConnectionViewModel

    var body: some View {
        DisclosureGroup("Local model service") {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    ForEach(ScarecrowModelConnection.Adapter.allCases, id: \.self) { option in
                        Button(option == .ollama ? "Ollama" : "LM Studio") { model.adapter = option }
                            .buttonStyle(ScarecrowMacActionButtonStyle(
                                emphasis: model.adapter == option ? .prominent : .standard))
                            .accessibilityAddTraits(model.adapter == option ? [.isSelected] : [])
                            .accessibilityIdentifier("models.connection.adapter.\(option.rawValue)")
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityLabel("Service")
                TextField("Address (default for the service)", text: $model.endpoint)
                    .textFieldStyle(.roundedBorder)
                    .onChange(of: model.endpoint) { _, _ in model.edited() }
                    .accessibilityIdentifier("models.connection.endpoint")
                if let message = model.endpointMessage {
                    Text(message)
                        .foregroundStyle(Color.scarecrowError)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("models.connection.error")
                }
                TextField("Model", text: $model.model)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("models.connection.model")
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Check") { model.runProbe() }
                        .disabled(!model.canProbe)
                        .accessibilityIdentifier("models.connection.check")
                    Button("Save") { model.save() }
                        .disabled(!model.canSave)
                        .accessibilityIdentifier("models.connection.save")
                    Button("Use embedded") { model.useEmbedded() }
                        .disabled(!model.canUseEmbedded)
                        .accessibilityIdentifier("models.connection.embedded")
                }
                Text(model.statusMessage)
                    .font(ScarecrowDesign.Typography.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("models.connection.status")
                if let probe = model.probe {
                    ForEach(probe.models, id: \.name) { item in
                        Button(item.name) { model.model = item.name }
                            .buttonStyle(.plain)
                            .accessibilityIdentifier("models.connection.model.\(item.name)")
                        if let context = item.contextLength {
                            Text("Loaded context \(context)")
                                .font(ScarecrowDesign.Typography.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                        }
                    }
                    if probe.truncated {
                        Text("List truncated.").font(ScarecrowDesign.Typography.caption)
                    }
                }
            }
        }
        .onAppear { model.load() }
    }
}
