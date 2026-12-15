import AppKit
import SwiftUI
import ScarecrowShared

/// Single-choice Transcription model card in Settings -> Models.
struct ScarecrowTranscriptionModelView: View {
    @ObservedObject var model: ScarecrowTranscriptionModelViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ScarecrowCaptureNoticeText(
                    text: "Transcription",
                    identifier: "scarecrow.settings.models.transcription.title",
                    font: .section,
                    textColor: NSColor(Color.scarecrowTextPrimary)
                )
                ScarecrowCaptureNoticeText(
                    text: "Changes apply to the next recording.",
                    identifier: "scarecrow.settings.models.transcription.next-session",
                    font: .caption,
                    textColor: NSColor(Color.scarecrowTextSecondary)
                )
            }

            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ForEach(ScarecrowTranscriptionModelChoice.allCases) { choice in
                    optionRow(choice)
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityLabel("Transcription model")
            .accessibilityIdentifier("scarecrow.settings.models.transcription.group")

            if let notice = model.statusNotice {
                ScarecrowCaptureNoticeText(
                    text: notice,
                    identifier: "scarecrow.settings.models.transcription.notice",
                    font: .caption,
                    textColor: NSColor(Color.scarecrowWarning)
                )
            }

            detailsSection
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(ScarecrowDesign.Metrics.standardPadding)
        .background(
            Color.scarecrowSurface,
            in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.cardCornerRadius)
        )
        .overlay(
            RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.cardCornerRadius)
                .stroke(Color.scarecrowBorder, lineWidth: 1)
        )
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.models.transcription")
        .onAppear { model.load() }
    }

    @ViewBuilder
    private func optionRow(_ choice: ScarecrowTranscriptionModelChoice) -> some View {
        let isSelected = model.selected == choice
        let enabled = model.canSelect(choice)
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.s) {
                    radioControl(choice, isSelected: isSelected, enabled: enabled)
                    badges(for: choice)
                    Spacer(minLength: 0)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    radioControl(choice, isSelected: isSelected, enabled: enabled)
                    badges(for: choice)
                }
            }

            ScarecrowCaptureNoticeText(
                text: choice.caption,
                identifier: "scarecrow.settings.models.transcription.caption.\(choice.rawValue)",
                font: .caption,
                textColor: NSColor(Color.scarecrowTextSecondary)
            )

            if choice == .cohereNanoQ4 {
                cohereInstallAccessory
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(ScarecrowDesign.Spacing.s)
        .background(
            Color.scarecrowBackground.opacity(isSelected ? 0.55 : 0.25),
            in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius)
        )
        .overlay(
            RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius)
                .stroke(isSelected ? Color.scarecrowAccent : Color.scarecrowControlBorder, lineWidth: 1)
        )
    }

    private func radioControl(
        _ choice: ScarecrowTranscriptionModelChoice,
        isSelected: Bool,
        enabled: Bool
    ) -> some View {
        ScarecrowTranscriptionRadioControl(
            title: choice.title,
            identifier: "scarecrow.settings.models.transcription.option.\(choice.rawValue)",
            accessibilityLabel: "\(choice.title)\(model.activeChoice == choice ? ", active model" : ""). \(choice.caption)",
            isSelected: isSelected,
            enabled: enabled,
            select: { model.select(choice) },
            moveAdjacent: { moveSelection(from: choice) }
        )
        .naturalWidth()
    }

    @ViewBuilder
    private func badges(for choice: ScarecrowTranscriptionModelChoice) -> some View {
        if model.activeChoice == choice {
            ScarecrowCaptureNoticeText(
                text: "Active: \(choice.title)",
                identifier: "scarecrow.settings.models.transcription.active",
                font: .caption,
                textColor: NSColor(Color.scarecrowAccent)
            )
            .naturalWidth()
        }
        if model.nextRecordingChoice == choice {
            ScarecrowCaptureNoticeText(
                text: "Next recording: \(choice.title)",
                identifier: "scarecrow.settings.models.transcription.next-recording",
                font: .caption,
                textColor: NSColor(Color.scarecrowTextSecondary)
            )
            .naturalWidth()
        }
    }

    /// State, the exact install command (selectable) and Recheck for Cohere.
    @ViewBuilder
    private var cohereInstallAccessory: some View {
        if let state = model.cohereStateText {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ScarecrowCaptureNoticeText(
                    text: state,
                    identifier: "scarecrow.settings.models.transcription.cohere-state",
                    font: .caption,
                    textColor: NSColor(Color.scarecrowWarning)
                )
                if let command = model.installCommand {
                    ScarecrowCaptureNoticeText(
                        text: "Install it from Terminal, then choose Recheck:",
                        identifier: "scarecrow.settings.models.transcription.install-hint",
                        font: .caption,
                        textColor: NSColor(Color.scarecrowTextSecondary)
                    )
                    ScarecrowCaptureNoticeText(
                        text: command,
                        identifier: "scarecrow.settings.models.transcription.install-command",
                        font: .caption,
                        textColor: NSColor(Color.scarecrowTextPrimary),
                        selectable: true
                    )
                }
                ScarecrowTranscriptionActionButton(
                    title: "Recheck",
                    identifier: "scarecrow.settings.models.transcription.recheck",
                    accessibilityLabel: "Recheck whether Cohere Nano Q4 is installed",
                    enabled: !model.isBusy,
                    perform: model.recheck
                )
                .naturalWidth()
            }
        }
    }

    private var detailsSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            ScarecrowTranscriptionActionButton(
                title: model.isDetailsExpanded ? "Hide Details" : "Details",
                identifier: "scarecrow.settings.models.transcription.details",
                accessibilityLabel: model.isDetailsExpanded
                    ? "Hide transcription benchmark details"
                    : "Show transcription benchmark details",
                enabled: true,
                perform: { model.isDetailsExpanded.toggle() }
            )
            .naturalWidth()

            if model.isDetailsExpanded {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    ScarecrowCaptureNoticeText(
                        text: "Live meeting replay word error rate: 30.34% (Parakeet 1.1B), 14.40% (Cohere Nano Q4).",
                        identifier: "scarecrow.settings.models.transcription.details.wer",
                        font: .caption,
                        textColor: NSColor(Color.scarecrowTextSecondary)
                    )
                    ScarecrowCaptureNoticeText(
                        text: "Median short-turn processing: 81 ms (Parakeet 1.1B), 76 ms (Cohere Nano Q4).",
                        identifier: "scarecrow.settings.models.transcription.details.latency",
                        font: .caption,
                        textColor: NSColor(Color.scarecrowTextSecondary)
                    )
                }
                .padding(.leading, ScarecrowDesign.Spacing.s)
            }
        }
    }

    private func moveSelection(from choice: ScarecrowTranscriptionModelChoice) -> ScarecrowTranscriptionModelChoice? {
        let target: ScarecrowTranscriptionModelChoice = (choice == .parakeet11B) ? .cohereNanoQ4 : .parakeet11B
        guard model.canSelect(target) else { return nil }
        model.select(target)
        return target
    }
}

/// Native AppKit radio button with arrow-key and Space/Return selection.
struct ScarecrowTranscriptionRadioControl: NSViewRepresentable {
    let title: String
    let identifier: String
    let accessibilityLabel: String
    let isSelected: Bool
    let enabled: Bool
    let select: @MainActor () -> Void
    let moveAdjacent: @MainActor () -> ScarecrowTranscriptionModelChoice?

    final class RadioButton: NSButton {
        var selectAction: (@MainActor () -> Void)?
        var moveAdjacentAction: (@MainActor () -> ScarecrowTranscriptionModelChoice?)?
        var pinnedSelected = false

        override var acceptsFirstResponder: Bool { isEnabled }

        @objc func invoke() {
            state = pinnedSelected ? .on : .off
            guard isEnabled else { return }
            selectAction?()
        }

        override func accessibilityPerformPress() -> Bool {
            guard isEnabled else { return false }
            selectAction?()
            return true
        }

        override func keyDown(with event: NSEvent) {
            guard isEnabled else {
                super.keyDown(with: event)
                return
            }
            if event.characters == " " || event.characters == "\r" {
                selectAction?()
                return
            }
            // Arrow keys: Left (123), Right (124), Down (125), Up (126).
            if [123, 124, 125, 126].contains(Int(event.keyCode)) {
                if let target = moveAdjacentAction?(),
                   let root = window?.contentView {
                    let targetID = "scarecrow.settings.models.transcription.option.\(target.rawValue)"
                    if let sibling = Self.findButton(identifier: targetID, in: root) {
                        window?.makeFirstResponder(sibling)
                    }
                }
                return
            }
            super.keyDown(with: event)
        }

        private static func findButton(identifier: String, in view: NSView) -> RadioButton? {
            if let radio = view as? RadioButton, radio.identifier?.rawValue == identifier {
                return radio
            }
            for child in view.subviews {
                if let found = findButton(identifier: identifier, in: child) {
                    return found
                }
            }
            return nil
        }
    }

    func makeNSView(context: Context) -> RadioButton {
        let button = RadioButton(radioButtonWithTitle: title, target: nil, action: #selector(RadioButton.invoke))
        button.target = button
        button.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        button.setContentCompressionResistancePriority(.required, for: .horizontal)
        return button
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: RadioButton, context: Context) -> CGSize? {
        let fitting = nsView.fittingSize
        return CGSize(width: ceil(fitting.width) + 4, height: max(24, ceil(fitting.height) + 4))
    }

    func updateNSView(_ button: RadioButton, context: Context) {
        button.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        button.title = title
        button.pinnedSelected = isSelected
        button.state = isSelected ? .on : .off
        button.isEnabled = enabled
        button.identifier = .init(identifier)
        button.setAccessibilityIdentifier(identifier)
        button.setAccessibilityLabel(accessibilityLabel)
        button.selectAction = select
        button.moveAdjacentAction = moveAdjacent
    }
}

/// Native keyboard/AX action button dedicated to the Transcription card.
struct ScarecrowTranscriptionActionButton: NSViewRepresentable {
    let title: String
    let identifier: String
    let accessibilityLabel: String
    let enabled: Bool
    let perform: @MainActor () -> Void

    final class ActionButton: NSButton {
        var performAction: (@MainActor () -> Void)?

        override var acceptsFirstResponder: Bool { isEnabled }

        @objc func invoke() {
            if isEnabled { performAction?() }
        }

        override func accessibilityPerformPress() -> Bool {
            guard isEnabled else { return false }
            performClick(nil)
            return true
        }

        override func keyDown(with event: NSEvent) {
            if event.characters == " " || event.characters == "\r" {
                performClick(nil)
            } else {
                super.keyDown(with: event)
            }
        }

        override func draw(_ dirtyRect: NSRect) {
            let background = Color.scarecrowSurface
            let foreground = Color.scarecrowTextPrimary
            let border = Color.scarecrowControlBorder
            let path = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 8, yRadius: 8)
            NSColor(isEnabled ? background : Color.scarecrowDisabledBackground).setFill()
            path.fill()
            NSColor(isEnabled ? border : Color.scarecrowBorder).setStroke()
            path.lineWidth = 1
            path.stroke()
            let paragraph = NSMutableParagraphStyle()
            paragraph.alignment = .center
            let textFont = font ?? NSFont.systemFont(ofSize: 12, weight: .medium)
            let height = ceil((title as NSString).size(withAttributes: [.font: textFont]).height)
            let textRect = NSRect(x: 8, y: (bounds.height - height) / 2, width: bounds.width - 16, height: height)
            let textColor = isEnabled ? foreground : Color.scarecrowDisabledForeground
            (title as NSString).draw(in: textRect, withAttributes: [
                .font: textFont,
                .foregroundColor: NSColor(textColor),
                .paragraphStyle: paragraph,
            ])
            if window?.firstResponder === self {
                NSColor.keyboardFocusIndicatorColor.setStroke()
                let focus = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 8, yRadius: 8)
                focus.lineWidth = 2
                focus.stroke()
            }
        }
    }

    func makeNSView(context: Context) -> ActionButton {
        let button = ActionButton(title: title, target: nil, action: #selector(ActionButton.invoke))
        button.target = button
        button.font = ScarecrowFont.system(size: 12, weight: .medium)
            .nsFont(scale: context.environment.scarecrowTextScale)
        button.setContentCompressionResistancePriority(.required, for: .horizontal)
        return button
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: ActionButton, context: Context) -> CGSize? {
        let textFont = nsView.font ?? NSFont.systemFont(ofSize: 12, weight: .medium)
        let size = (title as NSString).size(withAttributes: [.font: textFont])
        let width = max(68, ceil(size.width) + 24)
        return CGSize(width: proposal.width ?? width, height: max(28, ceil(size.height) + 12))
    }

    func updateNSView(_ button: ActionButton, context: Context) {
        button.font = ScarecrowFont.system(size: 12, weight: .medium)
            .nsFont(scale: context.environment.scarecrowTextScale)
        button.title = title
        button.identifier = .init(identifier)
        button.setAccessibilityIdentifier(identifier)
        button.setAccessibilityLabel(accessibilityLabel)
        button.isEnabled = enabled
        button.performAction = perform
        button.needsDisplay = true
    }
}

private extension View {
    /// Keeps a control at its natural width so its label never truncates.
    func naturalWidth() -> some View {
        fixedSize(
            horizontal: true,
            vertical: false)
    }
}
