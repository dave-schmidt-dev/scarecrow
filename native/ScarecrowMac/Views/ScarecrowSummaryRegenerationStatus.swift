import SwiftUI
import ScarecrowShared

struct ScarecrowSummaryRegenerationStatus: View {
    @ObservedObject var coordinator: ScarecrowSummaryRegenerationCoordinator
    let namespace: String
    let address: String
    let revision: Int
    let inputDigest: String
    let offersRegenerate: Bool
    let regenerate: () -> Void
    let cancel: () -> Void

    private var operation: ScarecrowSummaryRegenerationCoordinator.Operation? {
        coordinator.operation(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
    }

    var body: some View {
        Group {
            if let operation {
                switch operation.state {
                case .queued, .running:
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        ScarecrowMotifView(motif: .waitGenerate, size: 20, isDecorative: true)
                        Text(operation.message).scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        Spacer(minLength: ScarecrowDesign.Spacing.s)
                        Button("Cancel", action: cancel)
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .standard))
                            .disabled(operation.intentDigest == nil)
                            .accessibilityIdentifier("scarecrow.summaryRegeneration.cancel")
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.summaryRegeneration.progress")
                case .cancelling, .checking, .refreshing:
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        ProgressView().controlSize(.small)
                        Text(operation.message).scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    .accessibilityIdentifier("scarecrow.summaryRegeneration.progress")
                case .unknown:
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Text(operation.message).scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        Spacer(minLength: ScarecrowDesign.Spacing.s)
                        if operation.intentDigest != nil,
                           operation.ownerState == "admitted" || operation.ownerState == "deferred" {
                            Button("Resume summary") {
                                coordinator.resume(namespace: namespace, address: address,
                                    revision: revision, inputDigest: inputDigest)
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier("scarecrow.summaryRegeneration.resume")
                        } else {
                            Button(operation.intentDigest == nil ? "Retry request" : "Check status") {
                                coordinator.checkStatus(namespace: namespace, address: address,
                                    revision: revision, inputDigest: inputDigest)
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier(operation.intentDigest == nil
                                ? "scarecrow.summaryRegeneration.retryRequest"
                                : "scarecrow.summaryRegeneration.checkStatus")
                        }
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.summaryRegeneration.unknown")
                case .preserved:
                    actionRow(message: operation.message, title: "Regenerate summary")
                case .failed:
                    actionRow(message: operation.message, title: "Retry regeneration")
                case .cancelled:
                    actionRow(message: operation.message, title: "Regenerate summary")
                case .completed:
                    Label(operation.message, systemImage: "checkmark.circle")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.summaryRegeneration.completed")
                }
            } else if offersRegenerate {
                HStack {
                    Text("Your selected human or unknown summary remains selected.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    Spacer(minLength: ScarecrowDesign.Spacing.s)
                    Button("Regenerate summary", action: regenerate)
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .accessibilityIdentifier("scarecrow.summaryRegeneration.start")
                }
            }
        }
    }

    private func actionRow(message: String, title: String) -> some View {
        HStack {
            Text(message).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            Spacer(minLength: ScarecrowDesign.Spacing.s)
            Button(title, action: regenerate)
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .accessibilityIdentifier("scarecrow.summaryRegeneration.retry")
        }
    }
}
