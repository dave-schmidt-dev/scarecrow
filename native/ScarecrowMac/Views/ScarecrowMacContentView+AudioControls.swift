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
                .frame(width: 400, height: 520)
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
                Spacer(minLength: 0)
                action("Refresh", id: "refresh", enabled: model.connectionState == .connected && model.capabilities.contains("capture_snapshot")) {
                    model.requestCaptureSnapshot()
                }.frame(width: 70 * textScale)
                action("Done", id: "dismiss", key: "\u{1b}") { model.showsAudioControls = false }
                    .frame(width: 60 * textScale)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                    Text("Microphone").scarecrowFont(.headline)
                    ScarecrowCaptureInputPicker(model: model).frame(height: 28 * textScale)
                    Text(model.activeInputLabel).fixedSize(horizontal: false, vertical: true)
                    channel("Microphone", source: "mic")
                    channel("System", source: "sys")
                    Divider()
                    if model.isAppInventoryAvailable {
                        Text("Remembered app routing").scarecrowFont(.headline)
                        notice("Saved preferences only. Runtime filtering unsupported; applied routing and source timing unavailable.", id: "scarecrow.audio.routing.unsupported")
                        HStack {
                            action("Include", id: "mode.include", enabled: model.canEditCapturePreferences) {
                                model.selectRoutingMode(.include)
                            }
                            action("Exclude", id: "mode.exclude", enabled: model.canEditCapturePreferences) {
                                model.selectRoutingMode(.exclude)
                            }
                        }
                        notice(savedRoutingPreferenceLabel, id: "scarecrow.audio.saved-routing")
                        notice(model.captureInventoryLabel, id: "scarecrow.audio.inventory", font: .callout,
                               textColor: NSColor(Color.scarecrowTextPrimary))
                        ForEach(model.captureApps) { app in
                            let mode = model.desiredRoutingMode == .all ? ScarecrowCaptureRoutingMode.exclude : model.desiredRoutingMode
                            let selected = model.selectedCaptureApps(mode: mode).contains(app.bundleID)
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                action((selected ? "✓ " : "") + app.bundleID, id: "app.\(app.bundleID)",
                                       enabled: model.canEditCapturePreferences && (app.isSelectable || selected)
                                        && app.bundleID != "com.zerodelta.scarecrow.mac") {
                                    model.selectCaptureApp(app, selected: !selected)
                                }
                                Text(appLabel(app)).scarecrowFont(.caption).fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        notice("Saved exclusions are not applied during capture.", id: "scarecrow.audio.self-exclusion")
                        notice("Physical microphone can still hear speakers. Saved app preferences do not filter capture.", id: "scarecrow.audio.physical-mic-warning")
                    } else {
                        notice("App filtering isn't available yet. Scarecrow records all system audio.",
                               id: "scarecrow.capture.app-filtering-unavailable", font: .callout,
                               textColor: NSColor(Color.scarecrowTextSecondary))
                    }
                    notice("Microphone permission: \(model.microphonePermissionState.label). Level meters show detected sound.",
                           id: "scarecrow.audio.permission")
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
        .accessibilityIdentifier("scarecrow.audio.popover")
        .onExitCommand { model.showsAudioControls = false }
    }

    private var savedRoutingPreferenceLabel: String {
        switch model.captureSnapshot?.preferences?.routingMode {
        case .all?: "Saved preference: all apps"
        case .include?: "Saved preference: include selected apps"
        case .exclude?: "Saved preference: exclude selected apps"
        case nil: "Saved app preference unavailable"
        }
    }

    private func channel(_ title: String, source: String) -> some View {
        let muted = source == "mic" ? model.captureSnapshot?.mute?.mic?.applied : model.captureSnapshot?.mute?.sys?.applied
        let gain = source == "mic" ? model.appliedMicGain : model.appliedSystemGain
        let pendingMute = source == "mic" ? model.pendingMicMute : model.pendingSystemMute
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            action("\(title) mute: \(muted.map { $0 ? "on" : "off" } ?? "unknown")", id: "\(source).mute", enabled: model.canSendMute) {
                let legacy = source == "mic" ? model.micMuted : model.systemMuted
                model.setMuted(source: source, muted: !(pendingMute ?? muted ?? legacy))
            }
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                ForEach([ScarecrowCaptureGainPreset.low, .normal, .high], id: \.rawValue) { preset in
                    action(preset.rawValue.capitalized, id: "\(source).gain.\(preset.rawValue)",
                           enabled: model.canSetGain) {
                        model.setGain(source: source, preset: preset.rawValue)
                    }
                }
            }
            Text("Desired \(model.desiredGain(source: source)?.rawValue ?? "unknown"); applied \(gain.map { String($0) } ?? "unknown")\(pendingMute == nil ? "" : "; mute pending")")
                .scarecrowFont(.caption).fixedSize(horizontal: false, vertical: true)
        }
    }

    private func notice(_ text: String, id: String, font: ScarecrowFont = .body,
                        textColor: NSColor? = nil) -> some View {
        ScarecrowCaptureNoticeText(text: text, identifier: id, font: font, textColor: textColor)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func appLabel(_ app: ScarecrowCaptureApp) -> String {
        if app.bundleID == "com.zerodelta.scarecrow.mac" { return "Self playback · exclusion unavailable · nonselectable" }
        return "\(app.running == true ? "Running" : app.running == false ? "Not running" : "Running unknown") · output \(app.outputActive.map { $0 ? "active" : "inactive" } ?? "unknown") · eligibility \(app.selectable.map { $0 ? "selectable" : "unavailable" } ?? "unknown")"
    }

    private func action(_ title: String, id: String, key: String = "", enabled: Bool = true,
                        perform: @escaping @MainActor () -> Void) -> some View {
        ScarecrowCaptureAction(title: title, identifier: "scarecrow.audio.\(id)", key: key,
                               enabled: enabled, perform: perform)
            .frame(maxWidth: .infinity).frame(height: 28 * textScale)
    }
}

/// AppKit actions supply normal keyboard/accessibility activation even in offscreen hosts.
struct ScarecrowCaptureAction: NSViewRepresentable {
    let title: String
    let identifier: String
    let key: String
    let enabled: Bool
    let perform: @MainActor () -> Void

    final class Button: NSButton {
        var perform: (@MainActor () -> Void)?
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
        button.bezelStyle = .rounded
        button.font = ScarecrowFont.system(size: 12).nsFont(scale: context.environment.scarecrowTextScale)
        button.lineBreakMode = .byTruncatingMiddle
        button.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return button
    }
    func updateNSView(_ button: Button, context: Context) {
        button.title = title
        button.font = ScarecrowFont.system(size: 12).nsFont(scale: context.environment.scarecrowTextScale)
        button.identifier = .init(identifier)
        button.setAccessibilityIdentifier(identifier)
        button.setAccessibilityLabel(title)
        button.keyEquivalent = key
        button.keyEquivalentModifierMask = []
        button.isEnabled = enabled
        button.perform = perform
    }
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
