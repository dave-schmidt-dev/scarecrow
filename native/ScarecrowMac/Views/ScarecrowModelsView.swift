import AppKit
import Combine
import SwiftUI
import UniformTypeIdentifiers
import ScarecrowShared

/// Models controls remain visible while readiness evidence scrolls independently.
///
/// Settings hosts the content inline: the Settings page is the only scrolling
/// container, so readiness rows grow with the page instead of sitting inside a
/// fixed-height inner scroll view. The standalone mount keeps its bounded
/// readiness scroll for the Models render fixtures.
struct ScarecrowModelsView: View {
    @Environment(\.scarecrowTextScale) private var textScale
    @ObservedObject var model: ScarecrowModelsViewModel
    let scrollsReadiness: Bool
    @State private var showsHelp = false
    private let freshnessTick = Timer.publish(every: 1, on: .main, in: .common).autoconnect()

    init(model: ScarecrowModelsViewModel, scrollsReadiness: Bool = true) {
        self.model = model
        self.scrollsReadiness = scrollsReadiness
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            HStack {
                Text("Models").scarecrowFont(ScarecrowFont.display)
                Spacer()
                Button { showsHelp.toggle() } label: { Image(systemName: "questionmark.circle") }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Models help")
                    .popover(isPresented: $showsHelp) {
                        Text("Refresh checks readiness without loading or downloading models. Saved GGUF references do not activate models or change work already in progress.")
                            .padding().frame(width: 280)
                    }
                action(model.isRefreshing ? "Refreshing…" : "Refresh", "refresh",
                       enabled: !model.isRefreshing, emphasis: .prominent, perform: model.refresh)
                    .fixedSize(horizontal: true, vertical: false)
            }
            if let transcription = model.transcription {
                ScarecrowTranscriptionModelView(model: transcription)
            }
            ggufSelection
            if let template = model.summaryTemplate { ScarecrowSummarySettingsView(model: template) }
            if let connection = model.connection { ScarecrowModelConnectionView(model: connection) }
            if scrollsReadiness {
                ScrollView {
                    readinessRows.scrollTargetLayout()
                }
                .scrollPosition(id: $model.visibleRole)
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("models.readiness.scroll")
            } else {
                readinessRows
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("models.readiness.inline")
            }
        }
        .scarecrowFont(ScarecrowFont.body)
        .foregroundStyle(Color.scarecrowTextPrimary)
        .padding(ScarecrowDesign.Spacing.m)
        .onReceive(freshnessTick) { _ in model.expireEvidence() }
        .onAppear { model.reloadSelection() }
        .onDisappear { model.cancelRefresh(); model.cancelSelection() }
    }

    private var readinessRows: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if let asset = model.inspectedGGUF ?? model.selectedGGUF?.asset {
                DisclosureGroup("Reference details") {
                    Text(asset.name ?? "Name: Unknown")
                    Text("Architecture: \(asset.architecture)")
                    Text("Quantization: \(asset.quantization ?? "Unknown")")
                    Text("License metadata: \(asset.license ?? "Unknown")")
                    Text("Verified size: \(asset.sizeBytes) bytes")
                    Text(asset.path).textSelection(.enabled)
                    if model.inspectedGGUF == asset, model.selectedGGUF?.asset != asset {
                        Text("Candidate not saved. Verify it before replacing the current selection.")
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    if let selection = model.selectedGGUF, selection.asset == asset {
                        Text(selection.loadVerified
                             ? "Verified for local processing."
                             : "Saved reference; load compatibility is unknown.")
                            .foregroundStyle(selection.loadVerified ? Color.scarecrowTextPrimary : Color.scarecrowTextSecondary)
                        Text("New jobs use this selection. Running jobs keep their current model.")
                            .scarecrowFont(ScarecrowFont.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
            }
            ForEach(model.rows) { row in
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    ScarecrowCaptureNoticeText(text: roleTitle(row.role),
                        identifier: "models.role-heading.\(row.role.rawValue)", font: .section,
                        textColor: NSColor(Color.scarecrowTextPrimary))
                    ScarecrowCaptureNoticeText(text: "Status: \(row.state.title)",
                        identifier: "component-status-\(row.role.rawValue)")
                    identity("Configured", row.configured)
                    evidence("Asset observed", row.observation?.asset)
                    evidence("Runtime observed", row.observation?.runtime)
                    if let dependency = row.observation?.dependency { Text("Dependency: \(dependency)") }
                    ScarecrowCaptureNoticeText(text: row.state.action,
                        identifier: "component-action-\(row.role.rawValue)", font: .body,
                        textColor: NSColor(Color.scarecrowTextSecondary))
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(ScarecrowDesign.Metrics.standardPadding)
                .background(Color.scarecrowSurface, in: RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius))
                .id(row.role)
            }
        }
    }

    private func roleTitle(_ role: ScarecrowComponentRole) -> String {
        switch role {
        case .transcription: return "Transcription · \(model.activeTranscriptionTitle)"
        case .diarization: return "Speaker detection · pyannote"
        case .voiceIdentification: return "Voice matching · WeSpeaker"
        default: return role.title
        }
    }

    private func action(_ title: String, _ id: String, enabled: Bool = true,
                        emphasis: ScarecrowModelsAction.Emphasis = .standard,
                        perform: @escaping @MainActor () -> Void) -> some View {
        ScarecrowModelsAction(title: title, identifier: "models.gguf.\(id)", key: "", emphasis: emphasis,
                              enabled: enabled, perform: perform)
            .frame(minWidth: 72, minHeight: 32)
            .disabled(!enabled)
    }

    private func chooseModelFile() {
        model.chooseGGUF { completion in
            ScarecrowModelsFilePicker.present(nil, completion: completion)
        }
    }

    private var ggufSelection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Summarizer reference").scarecrowFont(ScarecrowFont.section)
                .accessibilityAddTraits(.isHeader)
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                ScarecrowModelsPathInput(path: $model.ggufPath).frame(height: 24 * textScale)
                action("Choose…", "choose", enabled: model.canChooseGGUF, perform: chooseModelFile)
                    .fixedSize(horizontal: true, vertical: false)
            }
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                action("Inspect", "inspect", enabled: model.canSelectGGUF && model.ggufPath.hasPrefix("/")) {
                    model.inspectGGUF(path: model.ggufPath)
                }
                action("Verify & Save", "save", enabled: model.canQualifyGGUF,
                       perform: model.qualifyAndSaveGGUF)
            }
            Text(model.selectionProgress)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("models.gguf.progress")
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                action("Verify", "verify", enabled: model.canSelectGGUF && model.selectedGGUF?.asset != nil
                       && model.selectedGGUF?.invalidated != true, perform: model.verifyGGUF)
                action("Reload", "reload", enabled: model.canSelectGGUF, perform: model.reloadSelection)
                if model.hasUndoGGUF {
                    action("Undo", "undo", enabled: model.canUndoGGUF, perform: model.undoGGUF)
                }
            }
        }
    }

    private func identity(_ label: String, _ value: ScarecrowComponentIdentity?) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("\(label): \(value?.modelID ?? "Unknown")")
                .textSelection(.enabled)
            if let value, !value.details.isEmpty {
                Text(value.details)
                    .scarecrowFont(ScarecrowFont.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    .textSelection(.enabled)
            }
        }
    }

    private func evidence(_ label: String, _ value: ScarecrowComponentEvidence?) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            identity(label, value?.identity)
            if let value {
                Text("\(value.source) · \(value.observedAt.formatted())")
                    .scarecrowFont(ScarecrowFont.caption).foregroundStyle(Color.scarecrowTextSecondary)
            }
        }
    }
}

/// Native editable input keeps keyboard and automation changes on the same binding.
struct ScarecrowModelsPathInput: NSViewRepresentable {
    @Binding var path: String
    final class Coordinator: NSObject, NSTextFieldDelegate {
        var update: (String) -> Void
        init(update: @escaping (String) -> Void) { self.update = update }
        func controlTextDidChange(_ notification: Notification) {
            if let field = notification.object as? NSTextField { update(field.stringValue) }
        }
    }
    func makeCoordinator() -> Coordinator { Coordinator { path = $0 } }
    func makeNSView(context: Context) -> NSTextField {
        let field = NSTextField(string: path)
        field.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        field.placeholderString = "Path to existing GGUF"
        field.delegate = context.coordinator
        field.setAccessibilityIdentifier("models.gguf.path")
        field.setAccessibilityLabel("Path to existing GGUF")
        field.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return field
    }
    func updateNSView(_ field: NSTextField, context: Context) {
        field.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        if field.stringValue != path { field.stringValue = path }
        context.coordinator.update = { path = $0 }
    }
}

/// A native keyboard/AX action rendered with the shared action tokens.
struct ScarecrowModelsAction: NSViewRepresentable {
    enum Emphasis: Equatable {
        case standard
        case prominent
    }

    let title: String
    let identifier: String
    let key: String
    var emphasis: Emphasis = .standard
    let enabled: Bool
    let perform: @MainActor () -> Void
    final class Button: NSButton {
        var perform: (@MainActor () -> Void)?
        var emphasis: Emphasis = .standard
        override var acceptsFirstResponder: Bool { isEnabled }
        @objc func invoke() { if isEnabled { perform?() } }
        override func accessibilityPerformPress() -> Bool {
            guard isEnabled else { return false }
            performClick(nil); return true
        }
        override func keyDown(with event: NSEvent) {
            if event.characters == " " || event.characters == "\r" { performClick(nil) }
            else { super.keyDown(with: event) }
        }
        override func draw(_ dirtyRect: NSRect) {
            let background = emphasis == .prominent ? Color.scarecrowAccent : Color.scarecrowSurface
            let foreground = emphasis == .prominent ? Color.scarecrowAccentInk : Color.scarecrowTextPrimary
            let border = emphasis == .prominent ? Color.scarecrowAccent : Color.scarecrowControlBorder
            let path = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 8, yRadius: 8)
            NSColor(isEnabled ? background : Color.scarecrowDisabledBackground).setFill()
            path.fill()
            NSColor(isEnabled ? border : Color.scarecrowBorder).setStroke()
            path.lineWidth = 1
            path.stroke()
            let paragraph = NSMutableParagraphStyle(); paragraph.alignment = .center
            let textFont = font ?? NSFont.systemFont(ofSize: 12)
            let height = ceil((title as NSString).size(withAttributes: [.font: textFont]).height)
            let textRect = NSRect(x: 6, y: (bounds.height - height) / 2, width: bounds.width - 12, height: height)
            let textColor = isEnabled ? foreground : Color.scarecrowDisabledForeground
            (title as NSString).draw(in: textRect, withAttributes: [
                .font: font ?? NSFont.systemFont(ofSize: 12), .foregroundColor: NSColor(textColor), .paragraphStyle: paragraph])
            if window?.firstResponder === self {
                NSColor.keyboardFocusIndicatorColor.setStroke()
                let focus = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 8, yRadius: 8)
                focus.lineWidth = 2; focus.stroke()
            }
        }
    }
    func makeNSView(context: Context) -> Button {
        let button = Button(title: title, target: nil, action: #selector(Button.invoke))
        button.target = button; button.font = ScarecrowFont.system(size: 12, weight: .medium).nsFont(scale: context.environment.scarecrowTextScale)
        button.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return button
    }
    func sizeThatFits(_ proposal: ProposedViewSize, nsView: Button, context: Context) -> CGSize? {
        let width = (title as NSString).size(withAttributes: [.font: nsView.font!]).width + 24
        let textHeight = (title as NSString).size(withAttributes: [.font: nsView.font!]).height
        return CGSize(width: proposal.width ?? width, height: max(32, ceil(textHeight) + 16))
    }
    func updateNSView(_ button: Button, context: Context) {
        button.font = ScarecrowFont.system(size: 12, weight: .medium).nsFont(scale: context.environment.scarecrowTextScale)
        button.title = title; button.identifier = .init(identifier)
        button.setAccessibilityIdentifier(identifier); button.setAccessibilityLabel(title)
        button.keyEquivalent = key; button.keyEquivalentModifierMask = []
        button.isEnabled = enabled; button.perform = perform; button.emphasis = emphasis; button.needsDisplay = true
    }
}
@MainActor
enum ScarecrowModelsFilePicker {
    typealias Selection = (@MainActor (@escaping @MainActor (URL?) -> Void) -> Void)?

    static func present(_ selection: Selection, completion: @escaping @MainActor (URL?) -> Void) {
        if let selection {
            selection(completion)
            return
        }
        let panel = NSOpenPanel()
        panel.title = "Choose GGUF Model"
        panel.prompt = "Choose"
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = [UTType(filenameExtension: "gguf") ?? .data]
        panel.begin { result in
            guard result == .OK, let url = panel.url else {
                Task { @MainActor in completion(nil) }
                return
            }
            Task { @MainActor in completion(url) }
        }
    }
}
