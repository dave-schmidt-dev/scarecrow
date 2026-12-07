import AppKit
import ScarecrowShared
import SwiftUI
import UniformTypeIdentifiers

/// Popover for setting or clearing the agenda's `planned_end` time.
struct ScarecrowAgendaEndsAtPopover: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    @Binding var isPresented: Bool
    @State private var draftDate = Date()

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            Text("Meeting ends at")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            DatePicker(
                "Ends at",
                selection: $draftDate,
                displayedComponents: .hourAndMinute
            )
            .labelsHidden()
            .accessibilityLabel("Ends at")
            .accessibilityIdentifier("scarecrow.agenda.endsAt.picker")
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Clear") {
                    _ = model.setAgendaPlannedEnd(nil)
                    isPresented = false
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(!model.canEditAgenda || model.agenda?.plannedEnd == nil)
                .accessibilityIdentifier("scarecrow.agenda.endsAt.clear")
                Spacer(minLength: 0)
                Button("Save") {
                    let anchor = ScarecrowAgendaPanel.plannedEndAnchor(
                        sessionStart: model.sessionStart,
                        elapsed: model.elapsed
                    )
                    let seconds = ScarecrowAgendaPanel.plannedEndSeconds(
                        for: draftDate,
                        anchor: anchor
                    )
                    _ = model.setAgendaPlannedEnd(seconds)
                    isPresented = false
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(!model.canEditAgenda)
                .accessibilityIdentifier("scarecrow.agenda.endsAt.save")
            }
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(width: 240)
        .onAppear {
            let anchor = ScarecrowAgendaPanel.plannedEndAnchor(
                sessionStart: model.sessionStart,
                elapsed: model.elapsed
            )
            if let plannedEnd = model.agenda?.plannedEnd {
                draftDate = anchor.addingTimeInterval(plannedEnd)
            } else {
                draftDate = anchor.addingTimeInterval(max(model.elapsed, 0) + 1800)
            }
        }
    }
}

private struct AgendaImportBanner: Equatable {
    let message: String
    let addedIDs: [String]
}

/// Live and pre-Start agenda editor and coverage tracker in Capture's trailing column.
struct ScarecrowAgendaPanel: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    @Environment(\.undoManager) private var undoManager

    @State private var newItemText = ""
    @State private var editingItemID: String?
    @State private var showsEndsAtPopover = false
    @State private var showsFormatHelp = false
    @State private var isUndoNoticeDismissed = false
    @State private var importBanner: AgendaImportBanner?
    @FocusState private var isAddFieldFocused: Bool

    static var allowedImportContentTypes: [UTType] {
        ["md", "markdown", "txt"].compactMap { UTType(filenameExtension: $0) }
    }

    static func formatTimestamp(_ seconds: Double) -> String {
        let total = seconds.isFinite ? Int(max(0, min(seconds, 359_999))) : 0
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        let secs = total % 60
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, secs)
            : String(format: "%d:%02d", minutes, secs)
    }

    static func horizonFooterText(
        coverage: ScarecrowAgendaCoverageMode,
        horizonElapsed: Double
    ) -> String? {
        guard coverage == .on, horizonElapsed.isFinite, horizonElapsed > 0 else { return nil }
        return "Checked through \(formatTimestamp(horizonElapsed))"
    }

    static func resolveEvidenceLines(
        _ evidence: [ScarecrowAgendaEvidence],
        turns: [ScarecrowSpeakerTurn]?
    ) -> [ScarecrowAgendaEvidenceLine] {
        evidence.prefix(ScarecrowAgendaState.maxEvidenceItems).enumerated().map { index, entry in
            let timestamp = formatTimestamp(entry.elapsed)
            let matchedText: String?
            if let turns {
                if let exact = turns.first(where: { $0.id == entry.entryID }) {
                    let trimmed = exact.displayText.trimmingCharacters(in: .whitespacesAndNewlines)
                    matchedText = trimmed.isEmpty ? nil : trimmed
                } else {
                    let splitText = turns
                        .filter { $0.parentEntryID == entry.entryID }
                        .map { $0.displayText.trimmingCharacters(in: .whitespacesAndNewlines) }
                        .filter { !$0.isEmpty }
                        .joined(separator: " ")
                    matchedText = splitText.isEmpty ? nil : splitText
                }
            } else {
                matchedText = nil
            }
            return ScarecrowAgendaEvidenceLine(
                id: "\(index)-\(entry.entryID)",
                timestamp: timestamp,
                transcriptText: matchedText
            )
        }
    }

    static func plannedEndAnchor(
        sessionStart: Date?,
        elapsed: Double,
        now: Date = Date()
    ) -> Date {
        sessionStart ?? now.addingTimeInterval(-(elapsed.isFinite ? max(0, elapsed) : 0))
    }

    static func plannedEndSeconds(
        for targetDate: Date,
        anchor: Date,
        calendar: Calendar = .current
    ) -> Double {
        let components = calendar.dateComponents([.hour, .minute, .second], from: targetDate)
        var candidate = calendar.date(
            bySettingHour: components.hour ?? 0,
            minute: components.minute ?? 0,
            second: components.second ?? 0,
            of: anchor
        ) ?? targetDate
        if candidate < anchor {
            candidate = calendar.date(byAdding: .day, value: 1, to: candidate) ?? candidate
        }
        return max(0, candidate.timeIntervalSince(anchor))
    }

    private var state: ScarecrowAgendaState? { model.agenda }
    private var items: [ScarecrowAgendaItem] { state?.items ?? [] }
    private var coverageMode: ScarecrowAgendaCoverageMode { state?.coverage ?? .off }
    private var canAddMore: Bool {
        model.canEditAgenda && items.count < ScarecrowAgendaDocument.maxItems
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            topBar
            noticesArea
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(height: 1)
            if items.isEmpty {
                emptyState
            } else {
                itemsList
            }
            if let footer = Self.horizonFooterText(
                coverage: coverageMode,
                horizonElapsed: state?.horizonElapsed ?? 0
            ) {
                Rectangle()
                    .fill(Color.scarecrowBorder)
                    .frame(height: 1)
                Text(footer)
                    .scarecrowFont(.caption.monospacedDigit())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                    .padding(.vertical, ScarecrowDesign.Spacing.s)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityIdentifier("scarecrow.agenda.footer")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .onChange(of: model.removedAgendaItem) { _, removed in
            if removed != nil { isUndoNoticeDismissed = false }
        }
        .onChange(of: items) { _, currentItems in
            if let banner = importBanner, !banner.addedIDs.isEmpty {
                let currentIDs = Set(currentItems.map(\.id))
                if banner.addedIDs.allSatisfy({ !currentIDs.contains($0) }) {
                    importBanner = nil
                }
            }
        }
        .onChange(of: state?.sessionID) { _, _ in
            importBanner = nil
        }
    }

    private var topBar: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            TextField("Add item", text: $newItemText)
                .scarecrowFont(ScarecrowFont.body)
                .textFieldStyle(.roundedBorder)
                .focused($isAddFieldFocused)
                .disabled(!canAddMore)
                .onSubmit { addNewItem() }
                .accessibilityLabel("Add item")
                .accessibilityIdentifier("scarecrow.agenda.addField")
            secondaryMenu
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.m)
        .padding(.vertical, ScarecrowDesign.Spacing.s)
    }

    private var secondaryMenu: some View {
        Menu {
            Button("Import…") { chooseAgendaFile() }
                .disabled(!model.canEditAgenda)
                .accessibilityIdentifier("scarecrow.agenda.import")
            Button("Paste list") { pasteAgendaList() }
                .disabled(!model.canEditAgenda)
                .accessibilityIdentifier("scarecrow.agenda.paste")
            Button("Agenda format") { showsFormatHelp = true }
                .accessibilityIdentifier("scarecrow.agenda.formatHelpItem")
            Divider()
            Button("Ends at") { showsEndsAtPopover = true }
                .disabled(!model.canEditAgenda)
            Button("Clear agenda", role: .destructive) {
                editingItemID = nil
                importBanner = nil
                model.clearAgenda()
            }
            .disabled(!model.canEditAgenda || (state?.document.isEmpty ?? true))
        } label: {
            Image(systemName: "ellipsis.circle")
                .scarecrowFont(.system(.body, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .frame(width: 32, height: 32)
                .contentShape(Rectangle())
        }
        .menuStyle(.button)
        .buttonStyle(.plain)
        .menuIndicator(.hidden)
        .help("Agenda options")
        .accessibilityLabel("Agenda options")
        .accessibilityIdentifier("scarecrow.agenda.menu")
        .popover(isPresented: $showsEndsAtPopover, arrowEdge: .bottom) {
            ScarecrowAgendaEndsAtPopover(model: model, isPresented: $showsEndsAtPopover)
        }
        .popover(isPresented: $showsFormatHelp, arrowEdge: .bottom) { ScarecrowAgendaFormatHelp() }
    }

    @ViewBuilder
    private var noticesArea: some View {
        if model.agendaWrapUpWarning != nil
            || model.agendaNotice != nil
            || importBanner != nil
            || (model.canUndoAgendaRemoval && !isUndoNoticeDismissed)
        {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                if let wrapUpWarning = model.agendaWrapUpWarning {
                    HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowWarning)
                            .accessibilityHidden(true)
                        Text(wrapUpWarning)
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .fixedSize(horizontal: false, vertical: true)
                        Spacer(minLength: 0)
                        Button {
                            model.dismissAgendaWrapUpNotice()
                        } label: {
                            Image(systemName: "xmark")
                        }
                        .buttonStyle(.plain)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .help("Dismiss")
                        .accessibilityLabel("Dismiss")
                        .accessibilityIdentifier("scarecrow.agenda.wrapUpWarning.dismiss")
                    }
                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                    .padding(.vertical, ScarecrowDesign.Spacing.s)
                    .background(
                        Color.scarecrowBackground,
                        in: RoundedRectangle(
                            cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                            style: .continuous
                        )
                    )
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.agenda.wrapUpWarning")
                }
                if let notice = model.agendaNotice {
                    Label(notice, systemImage: "exclamationmark.triangle.fill")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .padding(.horizontal, ScarecrowDesign.Spacing.m)
                        .padding(.vertical, ScarecrowDesign.Spacing.xs)
                        .background(Color.scarecrowBackground, in: Capsule())
                        .accessibilityIdentifier("scarecrow.agenda.notice")
                }
                if let banner = importBanner {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Text(banner.message)
                            .scarecrowFont(ScarecrowFont.label)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        if !banner.addedIDs.isEmpty {
                            Button("Undo") {
                                if model.undoAgendaImport(ids: banner.addedIDs) {
                                    importBanner = nil
                                }
                            }
                            .buttonStyle(ScarecrowMacArtifactChipStyle())
                            .disabled(!model.canEditAgenda)
                            .accessibilityIdentifier("scarecrow.agenda.undoImport")
                        }
                        Button {
                            importBanner = nil
                        } label: {
                            Image(systemName: "xmark")
                        }
                        .buttonStyle(.plain)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .help("Dismiss")
                        .accessibilityLabel("Dismiss")
                    }
                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                    .padding(.vertical, ScarecrowDesign.Spacing.xs)
                    .background(Color.scarecrowBackground, in: Capsule())
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.agenda.importNotice")
                }
                if model.canUndoAgendaRemoval && !isUndoNoticeDismissed {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Text("Item removed")
                            .scarecrowFont(ScarecrowFont.label)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        Button("Undo") { _ = model.undoRemoveAgendaItem() }
                            .buttonStyle(ScarecrowMacArtifactChipStyle())
                            .disabled(!model.canEditAgenda)
                            .accessibilityIdentifier("scarecrow.agenda.undoRemove")
                        Button {
                            isUndoNoticeDismissed = true
                        } label: {
                            Image(systemName: "xmark")
                        }
                        .buttonStyle(.plain)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .help("Dismiss")
                        .accessibilityLabel("Dismiss")
                    }
                    .padding(.horizontal, ScarecrowDesign.Spacing.m)
                    .padding(.vertical, ScarecrowDesign.Spacing.xs)
                    .background(Color.scarecrowBackground, in: Capsule())
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("scarecrow.agenda.undoNotice")
                }
            }
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.bottom, ScarecrowDesign.Spacing.s)
        }
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("No agenda items yet")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            Text(ScarecrowAgendaFormatHelp.emptyStateCopy)
                .scarecrowFont(.callout)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("scarecrow.agenda.empty")
    }

    private var itemsList: some View {
        let turns = model.captureSpeakerTurns
        return List {
            ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                let coverage = state?.coverage(for: item.id) ?? .empty
                let evidenceLines = coverageMode == .on
                    ? Self.resolveEvidenceLines(coverage.evidence, turns: turns)
                    : []
                ScarecrowAgendaRow(
                    item: item,
                    coverageMode: coverageMode,
                    itemCoverage: coverage,
                    isCurrent: coverageMode == .on && state?.currentItemID == item.id,
                    canEdit: model.canEditAgenda,
                    canMoveUp: index > 0,
                    canMoveDown: index + 1 < items.count,
                    isEditing: editingItemID == item.id,
                    evidenceLines: evidenceLines,
                    onBeginEdit: { editingItemID = item.id },
                    onCommitEdit: { updatedText in
                        _ = model.editAgendaItem(id: item.id, text: updatedText)
                        editingItemID = nil
                    },
                    onCancelEdit: { editingItemID = nil },
                    onTogglePriority: { _ = model.toggleAgendaItemPriority(id: item.id) },
                    onSetManual: { mark in
                        _ = model.setAgendaItemManualMark(id: item.id, manual: mark)
                    },
                    onMoveUp: { _ = model.moveAgendaItem(from: index, to: index - 1) },
                    onMoveDown: { _ = model.moveAgendaItem(from: index, to: index + 1) },
                    onRemove: {
                        if editingItemID == item.id { editingItemID = nil }
                        _ = model.removeAgendaItem(id: item.id)
                    }
                )
                .listRowInsets(EdgeInsets(
                    top: ScarecrowDesign.Spacing.xs,
                    leading: ScarecrowDesign.Spacing.s,
                    bottom: ScarecrowDesign.Spacing.xs,
                    trailing: ScarecrowDesign.Spacing.s
                ))
                .listRowBackground(Color.clear)
                .listRowSeparator(.hidden)
                .moveDisabled(!model.canEditAgenda || editingItemID != nil)
            }
            .onMove(perform: model.canEditAgenda
                ? { source, destination in model.moveAgendaItems(fromOffsets: source, toOffset: destination) }
                : nil)
        }
        .listStyle(.plain)
        .scrollContentBackground(.hidden)
        .accessibilityIdentifier("scarecrow.agenda.list")
    }

    private func addNewItem() {
        let trimmed = newItemText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, model.addAgendaItem(trimmed) != nil else { return }
        newItemText = ""
        isAddFieldFocused = true
        DispatchQueue.main.async { isAddFieldFocused = true }
    }

    private func chooseAgendaFile() {
        let panel = NSOpenPanel()
        panel.title = "Import Agenda"
        panel.prompt = "Import"
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = Self.allowedImportContentTypes
        panel.begin { result in
            guard result == .OK, let url = panel.url else { return }
            Task { @MainActor in importAgendaFile(from: url) }
        }
    }

    func importAgendaFile(from url: URL) {
        do {
            let parsed = try ScarecrowAgendaMarkdown.parseFile(at: url)
            applyImport(parsed)
        } catch {
            importBanner = nil
            model.agendaNotice = ScarecrowLocalRecorderViewModel.agendaFileUnreadableCopy
        }
    }

    func pasteAgendaList(from pasteboard: NSPasteboard = .general) {
        let text = pasteboard.string(forType: .string) ?? ""
        applyImport(ScarecrowAgendaMarkdown.parse(text))
    }

    private func applyImport(_ parsed: (items: [ScarecrowAgendaItem], skipped: Int)) {
        guard let result = model.importAgenda(parsed, undoManager: undoManager) else { return }
        if result.skipped < 0 {
            importBanner = nil
        } else {
            importBanner = AgendaImportBanner(message: result.notice, addedIDs: result.addedIDs)
        }
    }
}
