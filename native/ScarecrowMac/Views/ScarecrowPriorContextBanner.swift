import SwiftUI
import ScarecrowShared

/// Shows next-Start series selection or safe live discovery status.
struct ScarecrowPriorContextBanner: View {
    @ObservedObject var model: ScarecrowPriorContextModel
    @State private var newSeriesName = ""

    var body: some View {
        Group {
            if !model.isSupported {
                unsupportedNotice
            } else if model.seriesModel.isPreStart {
                preStartSeriesPicker
            } else if model.showsLiveDiscovery {
                liveDiscovery
            }
        }
        .frame(maxWidth: 620, alignment: .leading)
        .padding(.leading, ScarecrowDesign.Spacing.m)
        .offset(y: ScarecrowDesign.Spacing.m)
    }

    private var unsupportedNotice: some View {
        notice("This recorder does not support connected recordings or remembered series.",
               id: "scarecrow.priorContext.unsupported")
    }

    private var preStartSeriesPicker: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack {
                Label("Remembered series", systemImage: "link")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Spacer()
                if model.seriesModel.isSaving {
                    ProgressView("Saving series…")
                        .controlSize(.small)
                        .accessibilityIdentifier("scarecrow.priorContext.series.saving")
                } else if model.seriesModel.isLoading {
                    ProgressView().controlSize(.small)
                        .accessibilityIdentifier("scarecrow.priorContext.series.loading")
                } else {
                    Button("Refresh") { Task { await model.seriesModel.refresh() } }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .focusable(false)
                }
            }

            if model.seriesModel.capabilityState == .checking {
                Text("Checking remembered-series support…")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            } else if model.seriesModel.catalog.status == "unknown_schema" {
                Text("This series registry uses a newer format. Choices are read-only.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.priorContext.series.unknownSchema")
            } else if model.seriesModel.catalog.status == "corrupt" {
                Text("The series registry could not be read. Existing recordings are unchanged.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.priorContext.series.corrupt")
            } else if model.seriesModel.capabilityState == .unsupported {
                Text("This recorder does not support remembered series. Connected-recording links remain available during capture.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.priorContext.series.unsupported")
            } else {
                Picker("Series for next capture", selection: selectionBinding) {
                    Text("No series").tag("")
                    ForEach(model.seriesModel.catalog.series) { item in
                        Text(item.enabled
                             ? "\(item.name) · \(item.memberCount)"
                             : "\(item.name) · Off")
                            .tag(item.id)
                    }
                }
                .labelsHidden()
                .disabled(model.seriesModel.isSaving || model.seriesModel.isLoading)
                .accessibilityIdentifier("scarecrow.priorContext.series.default")

                Text("New recordings include context from up to three earlier completed calls in this series.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)

                if let item = model.seriesModel.selectedSeries {
                    Toggle("Use \(item.name) for future captures", isOn: enabledBinding)
                        .toggleStyle(.switch)
                        .disabled(model.seriesModel.isSaving)
                        .accessibilityIdentifier("scarecrow.priorContext.series.enabled")
                }

                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    TextField("New series name", text: $newSeriesName)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("scarecrow.priorContext.series.newName")
                    Button("Create") {
                        Task {
                            if await model.seriesModel.createSeries(name: newSeriesName) {
                                newSeriesName = ""
                            }
                        }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(newSeriesName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                              || model.seriesModel.isSaving)
                    .accessibilityIdentifier("scarecrow.priorContext.series.create")
                }
            }

            if model.seriesModel.requiresPreparation && !model.seriesModel.isLoading {
                Label("Preparing the selected series before Start…", systemImage: "clock")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
            if model.seriesModel.selectedSeriesID != nil
                || model.seriesModel.requiresPreparation
                || model.seriesModel.startsWithoutSeries {
                Button(model.seriesModel.startsWithoutSeries
                       ? "Use remembered series for this capture"
                       : "Start without series this time") {
                    model.seriesModel.setStartsWithoutSeries(!model.seriesModel.startsWithoutSeries)
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.seriesModel.isSaving)
                .accessibilityIdentifier("scarecrow.priorContext.series.startWithoutSeries")
                if model.seriesModel.startsWithoutSeries {
                    Text("This capture will not inherit remembered recordings.")
                        .scarecrowFont(ScarecrowFont.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityIdentifier("scarecrow.priorContext.series.skippedForCapture")
                }
            }
            if let message = model.seriesModel.message {
                Text(message)
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.priorContext.series.status")
            }
            if let stage = model.seriesModel.stage, stage.pending > 0 {
                Text("\(stage.pending) earlier call(s) are pending identity or summary checks.")
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.priorContext.series.pending")
            }
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius))
        .overlay(RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius).strokeBorder(Color.scarecrowBorder))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.priorContext.series.preStart")
    }

    private var liveDiscovery: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            if let candidate = model.suggestion {
                suggestionRow(candidate)
            } else if let message = model.discoveryMessage {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Image(systemName: "link")
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityHidden(true)
                    Text(message)
                        .scarecrowFont(ScarecrowFont.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Button("Browse earlier recordings") {
                        Task { await model.seriesModel.browseEarlier() }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .focusable(false)
                    .disabled(model.seriesModel.capabilityState != .supported || model.seriesModel.isBrowsing)
                    .accessibilityIdentifier("scarecrow.priorContext.browse")
                }
            }

            if model.seriesModel.isResolving {
                ProgressView("Checking remembered recordings…")
                    .controlSize(.small)
                    .accessibilityIdentifier("scarecrow.priorContext.resolve.progress")
            }
            if model.seriesModel.isBrowsing {
                ProgressView("Checking eligible earlier recordings…")
                    .controlSize(.small)
                    .accessibilityIdentifier("scarecrow.priorContext.browse.progress")
            }
            ForEach(model.seriesModel.browseCandidates) { candidate in
                manualCandidateRow(candidate)
            }
            if let error = model.errorMessage {
                Text(error)
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowError)
            }
            if let status = model.seriesModel.message {
                Text(status)
                    .scarecrowFont(ScarecrowFont.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius))
        .overlay(RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius).strokeBorder(Color.scarecrowBorder))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.priorContext.banner")
    }

    private func suggestionRow(_ candidate: ScarecrowPriorContextCandidate) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: "link")
                .foregroundStyle(Color.scarecrowTextMuted)
                .accessibilityHidden(true)
            Text("This looks connected to \(Self.describe(candidate))")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .lineLimit(2)
                .truncationMode(.middle)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button("Connect") { Task { await model.connect() } }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .focusable(false)
                .disabled(model.isDeciding)
                .accessibilityIdentifier("scarecrow.priorContext.banner.connect")
            Button("Not related") { Task { await model.notRelated() } }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .focusable(false)
                .disabled(model.isDeciding)
                .accessibilityIdentifier("scarecrow.priorContext.banner.notRelated")
            Button("Browse") { Task { await model.seriesModel.browseEarlier() } }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .focusable(false)
                .disabled(model.seriesModel.capabilityState != .supported || model.seriesModel.isBrowsing)
                .accessibilityLabel("Browse earlier recordings")
                .accessibilityIdentifier("scarecrow.priorContext.browse")
            Button { model.close() } label: { Image(systemName: "xmark") }
                .buttonStyle(.plain)
                .focusable(false)
                .foregroundStyle(Color.scarecrowTextMuted)
                .help("Hide for this recording")
                .accessibilityLabel("Hide suggestion")
                .accessibilityIdentifier("scarecrow.priorContext.banner.close")
        }
    }

    private func manualCandidateRow(_ candidate: ScarecrowPriorContextCandidate) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text(Self.describe(candidate))
                .scarecrowFont(ScarecrowFont.caption)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button("Connect") { Task { await model.connectManually(candidate) } }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .focusable(false)
                .disabled(model.isDeciding)
            Button("Not related") { Task { await model.notRelatedManually(candidate) } }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .focusable(false)
                .disabled(model.isDeciding)
        }
        .accessibilityIdentifier("scarecrow.priorContext.browse.row.\(candidate.targetKey)")
    }

    private var selectionBinding: Binding<String> {
        Binding(
            get: { model.seriesModel.selectedSeriesID ?? "" },
            set: { model.seriesModel.chooseDefault($0.isEmpty ? nil : $0) })
    }

    private var enabledBinding: Binding<Bool> {
        Binding(
            get: { model.seriesModel.selectedSeries?.enabled ?? false },
            set: { model.seriesModel.setSelectedSeriesEnabled($0) })
    }

    private func notice(_ text: String, id: String) -> some View {
        Text(text)
            .scarecrowFont(ScarecrowFont.caption)
            .foregroundStyle(Color.scarecrowTextMuted)
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius))
            .overlay(RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius).strokeBorder(Color.scarecrowBorder))
            .accessibilityIdentifier(id)
    }

    /// "Title, date" with a fallback for an untitled recording.
    static func describe(_ candidate: ScarecrowPriorContextCandidate) -> String {
        let title = candidate.title.isEmpty ? "an earlier recording" : candidate.title
        return candidate.date.isEmpty ? title : "\(title), \(candidate.date)"
    }
}
