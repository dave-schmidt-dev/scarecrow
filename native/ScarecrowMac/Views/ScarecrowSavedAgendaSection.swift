import ScarecrowShared
import SwiftUI

/// Owns the saved-agenda model for one recording and reloads it only when the recording,
/// the connection or the negotiated capabilities change. Nothing is sent without the capability.
struct ScarecrowSavedAgendaSection: View {
    let address: String
    let navigate: (String) -> Void
    @ObservedObject private var bridge: ScarecrowBridgeClient
    @StateObject private var model: ScarecrowSavedAgendaModel

    init(address: String, bridge: ScarecrowBridgeClient, navigate: @escaping (String) -> Void) {
        self.address = address
        self.navigate = navigate
        _bridge = ObservedObject(wrappedValue: bridge)
        let service = ScarecrowBridgeSavedAgendaService(bridge: bridge)
        _model = StateObject(wrappedValue: ScarecrowSavedAgendaModel(
            address: address, service: service, isSupported: false))
    }

    private var supported: Bool {
        bridge.connectionState == .connected
            && bridge.negotiatedCapabilities.contains(ScarecrowBridgeSavedAgendaService.capability)
    }

    private var requestContext: String {
        "\(address)|\(bridge.connectionRevision)|\(supported)"
    }

    var body: some View {
        ScarecrowLoadingSection(context: requestContext) {
            model.configure(address: address, isSupported: supported)
            await model.load()
        } content: {
            ScarecrowSavedAgendaView(model: model, navigate: navigate)
        }
    }
}

/// Read-only agenda results on a saved recording. Renders nothing when the recording has no
/// agenda, while the first load runs, or without support.
struct ScarecrowSavedAgendaView: View {
    @ObservedObject var model: ScarecrowSavedAgendaModel
    let navigate: (String) -> Void

    var body: some View {
        if let agenda = model.visibleAgenda {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("Agenda").scarecrowFont(.section).accessibilityAddTraits(.isHeader)
                ForEach(agenda.items) { item in
                    ScarecrowSavedAgendaItemRow(
                        item: item, coverageAvailable: agenda.coverageAvailable, navigate: navigate)
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.recording.agenda")
        } else if model.hasFailed {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text("The agenda could not be read.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.recording.agenda.error")
                Button("Retry") { Task { await model.retry() } }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.recording.agenda.retry")
            }
        }
    }
}

/// What a saved agenda item shows, given whether coverage was computed for the recording.
@MainActor
enum ScarecrowSavedAgendaPresentation {
    /// With coverage, the resolved state. Without it, only the owner's own check mark; nil is a plain circle.
    static func visualState(
        for item: ScarecrowSavedAgendaItem, coverageAvailable: Bool
    ) -> ScarecrowAgendaVisualState? {
        if coverageAvailable {
            return ScarecrowAgendaVisualState.resolve(manual: item.manual, state: item.state)
        }
        return item.manual == .done ? .checkedOff : nil
    }

    /// "about N min" with coverage; nil without it.
    static func duration(for item: ScarecrowSavedAgendaItem, coverageAvailable: Bool) -> String? {
        coverageAvailable ? ScarecrowAgendaRow.durationLabel(seconds: item.seconds) : nil
    }
}

/// One saved agenda item: state symbol, text, priority star, time and a collapsed evidence list.
private struct ScarecrowSavedAgendaItemRow: View {
    let item: ScarecrowSavedAgendaItem
    let coverageAvailable: Bool
    let navigate: (String) -> Void
    @State private var isEvidenceExpanded = false

    private var prefix: String { "scarecrow.recording.agenda.\(item.id)" }

    private var visualState: ScarecrowAgendaVisualState? {
        ScarecrowSavedAgendaPresentation.visualState(for: item, coverageAvailable: coverageAvailable)
    }

    var body: some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
            stateSymbol
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(item.text)
                    .scarecrowFont(.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("\(prefix).text")
                if coverageAvailable { coverageMetadata }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if item.priority {
                Image(systemName: "star.fill")
                    .foregroundStyle(Color.scarecrowAccent)
                    .help("Priority")
                    .accessibilityLabel("Priority")
                    .accessibilityIdentifier("\(prefix).priority")
            }
        }
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(prefix)
    }

    @ViewBuilder
    private var stateSymbol: some View {
        if let visualState {
            Image(systemName: visualState.symbolName)
                .foregroundStyle(visualState.tint)
                .frame(width: 20, height: 20)
                .help(visualState.label)
                .accessibilityLabel(visualState.label)
                .accessibilityIdentifier("\(prefix).state")
        } else {
            Image(systemName: "circle")
                .foregroundStyle(Color.scarecrowTextMuted)
                .frame(width: 20, height: 20)
                .accessibilityHidden(true)
        }
    }

    @ViewBuilder
    private var coverageMetadata: some View {
        let duration = ScarecrowSavedAgendaPresentation.duration(for: item, coverageAvailable: coverageAvailable)
        if duration != nil || !item.evidence.isEmpty {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                if let duration {
                    Text(duration)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("\(prefix).time")
                }
                if !item.evidence.isEmpty { evidenceToggle }
            }
        }
        if isEvidenceExpanded && !item.evidence.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(Array(item.evidence.enumerated()), id: \.offset) { _, line in evidenceRow(line) }
            }
        }
    }

    private var evidenceToggle: some View {
        Button {
            isEvidenceExpanded.toggle()
        } label: {
            Label("\(item.evidence.count)", systemImage: isEvidenceExpanded ? "chevron.up" : "chevron.down")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .buttonStyle(.plain)
        .help(isEvidenceExpanded ? "Hide evidence" : "Show evidence")
        .accessibilityLabel(
            isEvidenceExpanded
                ? "Hide evidence (\(item.evidence.count))" : "Show evidence (\(item.evidence.count))")
        .accessibilityIdentifier("\(prefix).evidenceToggle")
    }

    @ViewBuilder
    private func evidenceRow(_ line: ScarecrowSavedAgendaEvidence) -> some View {
        let stamp = ScarecrowAgendaPanel.formatTimestamp(line.elapsed)
        if line.available, let text = line.text {
            Button { navigate(line.entryID) } label: {
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.xs) {
                    Text(stamp)
                        .scarecrowFont(.caption.monospacedDigit())
                        .foregroundStyle(Color.scarecrowTextMuted)
                    Text(text)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help("Show in transcript")
            .accessibilityLabel("\(stamp) \(text)")
            .accessibilityHint("Shows this line in the transcript")
            .accessibilityIdentifier("\(prefix).evidence")
        } else {
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.xs) {
                Text(stamp)
                    .scarecrowFont(.caption.monospacedDigit())
                    .foregroundStyle(Color.scarecrowTextMuted)
                Text("No longer in the transcript")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("\(prefix).evidence.unavailable")
        }
    }
}
