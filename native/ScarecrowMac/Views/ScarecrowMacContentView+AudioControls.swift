import AppKit
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    var audioControlsEntry: some View {
        Button { model.showsAudioControls.toggle() } label: {
            Label("Audio", systemImage: "slider.horizontal.3")
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
        .accessibilityLabel("Audio controls")
        .accessibilityIdentifier("scarecrow.audio.entry")
        .popover(isPresented: $model.showsAudioControls) {
            ScarecrowCaptureAudioPopover(model: model)
                .frame(minWidth: 280, idealWidth: 380, maxWidth: 380,
                       minHeight: 320, idealHeight: 480, maxHeight: 560)
        }
    }
}

/// Native controls share the recorder VM used by the dock and its meters.
struct ScarecrowCaptureAudioPopover: View {
    @Environment(\.scarecrowTextScale) private var textScale
    @ObservedObject var model: ScarecrowLocalRecorderViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack {
                Text("Audio").scarecrowFont(ScarecrowFont.section)
                    .accessibilityAddTraits(.isHeader)
                Spacer(minLength: 0)
                action("", id: "refresh", symbolName: "arrow.clockwise",
                       accessibilityLabel: "Refresh audio state",
                       enabled: model.connectionState == .connected && model.capabilities.contains("capture_snapshot")) {
                    model.requestCaptureSnapshot()
                }.frame(width: max(ScarecrowDesign.Metrics.minimumHitTarget,
                                   ScarecrowDesign.Metrics.minimumHitTarget * textScale),
                        height: max(ScarecrowDesign.Metrics.minimumHitTarget,
                                    ScarecrowDesign.Metrics.minimumHitTarget * textScale))
                action("", id: "dismiss", key: "\u{1b}", symbolName: "xmark",
                       accessibilityLabel: "Close audio controls") { model.showsAudioControls = false }
                    .frame(width: max(ScarecrowDesign.Metrics.minimumHitTarget,
                                      ScarecrowDesign.Metrics.minimumHitTarget * textScale),
                           height: max(ScarecrowDesign.Metrics.minimumHitTarget,
                                       ScarecrowDesign.Metrics.minimumHitTarget * textScale))
            }
            ScrollView {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                    channel("Microphone", source: "mic", includesInputPicker: true)
                    Divider()
                    channel("System audio", source: "sys")
                    Divider()
                    appRouting
                    if model.microphonePermissionState != .allowed {
                        notice(model.microphonePermissionState.detail,
                               id: "scarecrow.audio.permission", font: .callout,
                               textColor: NSColor(Color.scarecrowTextSecondary))
                    }
                    if let notice = model.captureNotice { Text(notice).foregroundStyle(Color.scarecrowWarning) }
                }
                .scarecrowFont(.callout)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.trailing, 4)
            }
            .accessibilityIdentifier("scarecrow.audio.scroll")
        }
        .padding(ScarecrowDesign.Spacing.m)
        .foregroundStyle(Color.scarecrowTextPrimary)
        .background(Color.scarecrowSurface)
        .preferredColorScheme(.dark)
        .onExitCommand { model.showsAudioControls = false }
    }

    private func channel(_ title: String, source: String, includesInputPicker: Bool = false) -> some View {
        let muted = source == "mic" ? model.captureSnapshot?.mute?.mic?.applied : model.captureSnapshot?.mute?.sys?.applied
        let pendingMute = source == "mic" ? model.pendingMicMute : model.pendingSystemMute
        let legacyMute = source == "mic" ? model.micMuted : model.systemMuted
        let targetMute = pendingMute ?? muted ?? legacyMute
        let muteState = pendingMute != nil ? "Changing" : muted.map { $0 ? "Muted" : "On" } ?? "Unknown"
        let muteSelected = pendingMute ?? muted ?? false
        let muteAction = targetMute ? "Unmute" : "Mute"
        let selectedGain = model.desiredGain(source: source)
            ?? preset(for: source == "mic" ? model.appliedMicGain : model.appliedSystemGain)
        let gainPending = isGainPending(source: source)
        let gainStatus = gainStatusText(source: source, pending: gainPending)
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text(title).scarecrowFont(.headline)
            if includesInputPicker {
                ScarecrowCaptureInputPicker(model: model).frame(height: max(36, 36 * textScale))
                if let inputStatus = microphoneInputStatus {
                    notice(inputStatus, id: "scarecrow.audio.input.status", font: .caption,
                           textColor: NSColor(Color.scarecrowTextSecondary))
                }
            }
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                action(muteAction, id: "\(source).mute", symbolName: targetMute
                    ? "speaker.slash.fill" : "speaker.wave.2.fill",
                       accessibilityLabel: "\(muteAction) \(source == "mic" ? "microphone" : "system audio")",
                       accessibilityValue: muteState, selected: muteSelected,
                       enabled: model.canSendMute) {
                    model.setMuted(source: source, muted: !(pendingMute ?? muted ?? legacyMute))
                }
                Text(muteState).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityHidden(true)
            }
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                ForEach([ScarecrowCaptureGainPreset.low, .normal, .high], id: \.rawValue) { preset in
                    action(preset.rawValue.capitalized, id: "\(source).gain.\(preset.rawValue)",
                           accessibilityValue: selectedGain == preset ? (gainPending ? "Selected; updating" : "Selected") : "Not selected",
                           selected: selectedGain == preset,
                           enabled: model.canSetGain) {
                        model.setGain(source: source, preset: preset.rawValue)
                    }
                }
            }
            if let gainStatus {
                Text(gainStatus).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.audio.\(source).gain.status")
            }
        }
    }

    private var appRouting: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if model.supportsCapturePreferences, model.needsCaptureRoutingReset {
                // Only/Except cannot filter here; a saved filter only turns system audio off.
                action("Use all apps", id: "routing.reset-all", symbolName: "speaker.wave.2",
                       enabled: model.canSelectCaptureRoutingMode) { model.selectRoutingMode(.all) }
                    .disabled(!model.canSelectCaptureRoutingMode)
            } else if model.supportsCapturePreferences, model.offeredCaptureRoutingModes.count > 1 {
                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(model.offeredCaptureRoutingModes, id: \.rawValue) { mode in
                        action(mode == .all ? "All" : mode == .include ? "Only selected" : "Except selected",
                               id: "routing.\(mode.rawValue)", selected: model.desiredRoutingMode == mode,
                               enabled: model.canSelectCaptureRoutingMode) { model.selectRoutingMode(mode) }
                            // SwiftUI's environment must also disable the hosted AppKit button.
                            .disabled(!model.canSelectCaptureRoutingMode)
                    }
                }
                if model.canSelectCaptureRoutingMode, model.desiredRoutingMode == .include,
                   model.selectedCaptureApps(mode: .include).isEmpty {
                    notice("Choose apps or select All to include system audio.",
                           id: "scarecrow.audio.routing.empty", font: .caption,
                           textColor: NSColor(Color.scarecrowTextSecondary))
                }
                if model.desiredRoutingMode != .all {
                    Text(model.captureInventoryLabel).foregroundStyle(Color.scarecrowTextSecondary)
                    if let freshness = model.captureInventoryFreshnessNote {
                        notice(freshness, id: "scarecrow.audio.routing.freshness", font: .caption,
                               textColor: NSColor(Color.scarecrowTextSecondary))
                    }
                    ForEach(model.captureApps) { app in
                        let selected = app.bundleID.map {
                            model.selectedCaptureApps(mode: model.desiredRoutingMode).contains($0)
                        } ?? false
                        Toggle(isOn: Binding(get: { selected }, set: { model.selectCaptureApp(app, selected: $0) })) {
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                Text(app.displayName).textSelection(.enabled)
                                Text(model.captureAppCaption(app))
                                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                        .disabled(!model.canEditCapturePreferences || !((selected && app.running == false) || (app.isSelectable && model.isAppInventoryAvailable)))
                        .accessibilityIdentifier("scarecrow.audio.app.\(app.id)")
                    }
                }
            }
            let status = model.captureRoutingStatus
            notice(status.text, id: "scarecrow.audio.routing.status", font: .callout,
                   textColor: NSColor(status.kind == .failed ? Color.scarecrowError : Color.scarecrowTextSecondary))
            if model.desiredRoutingMode != .all, !model.isAppRoutingUnavailable {
                notice(ScarecrowCaptureControlsModel.routingEchoDisclosure,
                       id: "scarecrow.audio.routing.echo", font: .caption,
                       textColor: NSColor(Color.scarecrowTextSecondary))
            }
        }
    }

    private var microphoneInputStatus: String? {
        if model.pendingInputID != nil { return "Switching microphone…" }
        guard model.connectionState == .connected else { return "Microphone unavailable" }
        guard model.hasLoadedInputDevices else { return "Finding microphones…" }
        guard !model.inputDevices.isEmpty else { return "No microphone available" }
        guard let selected = model.selectedInputID else { return "No active microphone" }
        return model.inputDevices.contains { $0.id == selected } ? nil : "Selected microphone unavailable"
    }

    private func preset(for applied: Double?) -> ScarecrowCaptureGainPreset? {
        guard let applied else { return nil }
        return [ScarecrowCaptureGainPreset.low, .normal, .high].first { $0.value == applied }
    }

    private func isGainPending(source: String) -> Bool {
        let queued = source == "mic" ? model.queuedCaptureEdit?.micGain : model.queuedCaptureEdit?.sysGain
        if queued != nil { return true }
        guard model.captureRequest?.command == "capture_preferences_update" else { return false }
        return source == "mic" ? model.captureIntent.micGain != nil : model.captureIntent.sysGain != nil
    }

    private func gainStatusText(source: String, pending: Bool) -> String? {
        if pending { return "Updating gain…" }
        let applied = source == "mic" ? model.appliedMicGain : model.appliedSystemGain
        guard let applied, let appliedPreset = preset(for: applied) else { return "Applied gain unknown" }
        if let desired = model.desiredGain(source: source), desired != appliedPreset {
            return "Applied gain differs from selection"
        }
        return nil
    }

    private func notice(_ text: String, id: String, font: ScarecrowFont = .body,
                        textColor: NSColor? = nil) -> some View {
        ScarecrowCaptureNoticeText(text: text, identifier: id, font: font, textColor: textColor)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func action(_ title: String, id: String, key: String = "", symbolName: String? = nil,
                        accessibilityLabel: String? = nil, accessibilityValue: String? = nil,
                        selected: Bool = false, enabled: Bool = true,
                        perform: @escaping @MainActor () -> Void) -> some View {
        ScarecrowCaptureAction(title: title, identifier: "scarecrow.audio.\(id)", key: key,
                               symbolName: symbolName, accessibilityLabel: accessibilityLabel,
                               accessibilityValue: accessibilityValue, selected: selected,
                               enabled: enabled, perform: perform)
            .frame(maxWidth: .infinity)
            .frame(minHeight: max(ScarecrowDesign.Metrics.minimumHitTarget,
                                 ScarecrowDesign.Metrics.minimumHitTarget * textScale))
    }
}

/// AppKit actions supply normal keyboard/accessibility activation even in offscreen hosts.
struct ScarecrowCaptureAction: NSViewRepresentable {
    let title: String
    let identifier: String
    let key: String
    var symbolName: String? = nil
    var accessibilityLabel: String? = nil
    var accessibilityValue: String? = nil
    var selected = false
    let enabled: Bool
    let perform: @MainActor () -> Void

    final class Button: NSButton {
        var perform: (@MainActor () -> Void)?
        var isSelected = false
        override var acceptsFirstResponder: Bool { isEnabled }
        @objc func invoke() { perform?() }
        override func accessibilityPerformPress() -> Bool {
            guard isEnabled else { return false }
            performClick(nil)
            return true
        }
        override func keyDown(with event: NSEvent) {
            if event.characters == " " || event.characters == "\r" { performClick(nil) }
            else { super.keyDown(with: event) }
        }
    }
    func makeNSView(context: Context) -> Button {
        let button = Button(title: title, target: nil, action: #selector(Button.invoke))
        button.target = button
        button.isBordered = false
        button.wantsLayer = true
        button.font = ScarecrowFont.system(size: 12).nsFont(scale: context.environment.scarecrowTextScale)
        button.lineBreakMode = .byTruncatingMiddle
        button.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return button
    }
    func updateNSView(_ button: Button, context: Context) {
        button.title = title
        button.font = ScarecrowFont.system(size: 12).nsFont(scale: context.environment.scarecrowTextScale)
        button.image = symbolName.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: accessibilityLabel) }
        button.imagePosition = title.isEmpty ? .imageOnly : .imageLeading
        button.identifier = .init(identifier)
        button.setAccessibilityIdentifier(identifier)
        button.setAccessibilityLabel(accessibilityLabel ?? title)
        button.setAccessibilityValue(accessibilityValue as NSString?)
        button.keyEquivalent = key
        button.keyEquivalentModifierMask = []
        button.isEnabled = enabled
        button.isSelected = selected
        button.perform = perform
        button.layer?.cornerRadius = ScarecrowDesign.Metrics.controlCornerRadius
        button.layer?.borderWidth = 1
        button.layer?.backgroundColor = nsColor(selected && enabled ? Color.scarecrowAccent
            : enabled ? Color.scarecrowSurface : Color.scarecrowDisabledBackground).cgColor
        button.layer?.borderColor = nsColor(selected && enabled ? Color.scarecrowAccent
            : enabled ? Color.scarecrowControlBorder : Color.scarecrowBorder).cgColor
        button.contentTintColor = nsColor(selected && enabled ? Color.scarecrowAccentInk
            : enabled ? Color.scarecrowTextPrimary : Color.scarecrowDisabledForeground)
    }

    private func nsColor(_ color: Color) -> NSColor { NSColor(color) }
}

struct ScarecrowCaptureInputPicker: NSViewRepresentable {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    final class Picker: NSPopUpButton {
        var choose: (@MainActor (Int) -> Void)?
        @objc func changed() { choose?(selectedTag()) }
        override func keyDown(with event: NSEvent) {
            if isEnabled, numberOfItems > 0, event.keyCode == 125 || event.keyCode == 126 {
                let delta = event.keyCode == 125 ? 1 : -1
                selectItem(at: min(max(indexOfSelectedItem + delta, 0), numberOfItems - 1))
                changed()
            } else { super.keyDown(with: event) }
        }
    }
    func makeNSView(context: Context) -> Picker {
        let picker = Picker(frame: .zero, pullsDown: false)
        picker.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        picker.target = picker
        picker.action = #selector(Picker.changed)
        picker.setAccessibilityIdentifier("scarecrow.audio.input")
        picker.setAccessibilityLabel("Microphone input")
        picker.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return picker
    }
    func updateNSView(_ picker: Picker, context: Context) {
        picker.font = ScarecrowFont.body.nsFont(scale: context.environment.scarecrowTextScale)
        picker.removeAllItems()
        for device in model.inputDevices {
            picker.addItem(withTitle: device.name)
            picker.lastItem?.tag = device.id
        }
        if let selected = model.pendingInputID ?? model.selectedInputID { picker.selectItem(withTag: selected) }
        picker.isEnabled = model.canSwitchInput
        picker.choose = { model.switchInput(to: $0) }
    }
}

/// Wrapping native static text gives Audio disclosures directly inspectable AX identity.
struct ScarecrowCaptureNoticeText: NSViewRepresentable {
    let text: String
    let identifier: String
    var font: ScarecrowFont = .body
    var textColor: NSColor? = nil
    /// Lets the reader select and copy the text (a command to run, for example).
    var selectable = false
    final class Label: NSTextField {
        // SwiftUI lays out the alignment rect. The default label insets extend
        // native drawing two points beyond each horizontal edge of that rect.
        override var alignmentRectInsets: NSEdgeInsets { .init() }
    }
    func makeNSView(context: Context) -> NSTextField {
        let field = Label(wrappingLabelWithString: text)
        field.font = font.nsFont(scale: context.environment.scarecrowTextScale)
        field.textColor = textColor ?? .labelColor
        field.maximumNumberOfLines = 0
        field.isSelectable = selectable
        field.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return field
    }
    func updateNSView(_ field: NSTextField, context: Context) {
        field.stringValue = text
        field.textColor = textColor ?? .labelColor
        field.font = font.nsFont(scale: context.environment.scarecrowTextScale)
        field.identifier = .init(identifier)
        field.setAccessibilityIdentifier(identifier)
        field.setAccessibilityLabel(text)
    }
    func sizeThatFits(_ proposal: ProposedViewSize, nsView: NSTextField, context: Context) -> CGSize? {
        let width = max(1, proposal.width ?? 280)
        let rect = (text as NSString).boundingRect(
            with: CGSize(width: width, height: .greatestFiniteMagnitude),
            options: [.usesLineFragmentOrigin, .usesFontLeading],
            attributes: [.font: nsView.font ?? NSFont.preferredFont(forTextStyle: .body)])
        return CGSize(width: width, height: ceil(rect.height) + 4)
    }
}
