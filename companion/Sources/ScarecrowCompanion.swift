import AppKit
import AVFoundation
import CoreAudio
import Foundation
import ServiceManagement

@_silgen_name("ScarecrowTapCapture")
private func ScarecrowTapCapture(_ seconds: Double, _ frames: UnsafeMutablePointer<UInt64>?, _ rms: UnsafeMutablePointer<Double>?) -> Int32

private enum Status: String { case authorized, denied, restricted, notDetermined, granted, unknown }

private func microphoneStatus() -> Status {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized: return .authorized
    case .denied: return .denied
    case .restricted: return .restricted
    case .notDetermined: return .notDetermined
    @unknown default: return .unknown
    }
}

private protocol SystemAudioFrameObserving {
    /// Returns RMS only when frames were actually delivered; nil is unavailable
    /// or no observation, which is intentionally distinct from a zero signal.
    func observeRMS() -> Double?
}

private final class DirectProcessTapObserver: SystemAudioFrameObserving {
    func observeRMS() -> Double? {
        var frames: UInt64 = 0
        var rms = 0.0
        guard ScarecrowTapCapture(0.35, &frames, &rms) == noErr, frames > 0 else { return nil }
        return rms
    }
}

private final class SystemAudioProbe {
    private let observer: any SystemAudioFrameObserving
    private let audibleRMSFloor: Double

    init(observer: any SystemAudioFrameObserving = DirectProcessTapObserver(), audibleRMSFloor: Double = 0.0001) {
        self.observer = observer
        self.audibleRMSFloor = audibleRMSFloor
    }

    /// A non-silent observed frame is the sole path to `granted`. Silence
    /// cannot distinguish denial from no playback, so it remains unknown.
    func observed() -> (status: Status, reason: String) {
        guard let rms = observer.observeRMS() else {
            return (.unknown, "no-frames-or-tap-error")
        }
        return rms > audibleRMSFloor
            ? (.granted, "non-silent-frames")
            : (.unknown, "silent-frames")
    }
}

private func statusJSON() -> [String: String] {
    let systemAudio = SystemAudioProbe().observed()
    return [
        "mic": microphoneStatus().rawValue,
        "sysaudio": systemAudio.status.rawValue,
        "sysaudio_reason": systemAudio.reason,
    ]
}

private final class CompanionController: NSObject, NSApplicationDelegate {
    private let micLabel = NSTextField(labelWithString: "")
    private let sysLabel = NSTextField(labelWithString: "")
    private let detailLabel = NSTextField(wrappingLabelWithString: "")
    private var window: NSWindow!

    func applicationDidFinishLaunching(_ notification: Notification) {
        let requestMic = NSButton(title: "Request Microphone", target: self, action: #selector(requestMicrophone))
        let probeSystemAudio = NSButton(title: "Probe System Audio", target: self, action: #selector(probeSystemAudio))
        let recoverMic = NSButton(title: "Open Microphone Privacy", target: self, action: #selector(openMicrophonePrivacySettings))
        let recoverAudio = NSButton(title: "Open System Audio Privacy", target: self, action: #selector(openSystemAudioPrivacySettings))
        let register = NSButton(title: "Register T-b/T-c Launch Agents", target: self, action: #selector(registerServices))
        let stack = NSStackView(views: [micLabel, sysLabel, detailLabel, requestMic, probeSystemAudio, recoverMic, recoverAudio, register])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.edgeInsets = NSEdgeInsets(top: 20, left: 20, bottom: 20, right: 20)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 470, height: 255),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.title = "Scarecrow Companion — TCC Spike"
        window.contentView = stack
        window.center()
        window.makeKeyAndOrderFront(nil)
        refresh()
    }

    private func refresh(detail: String = "System audio is only granted after non-silent frames are observed.") {
        micLabel.stringValue = "Microphone: \(microphoneStatus().rawValue)"
        let systemAudio = SystemAudioProbe().observed()
        sysLabel.stringValue = "System audio: \(systemAudio.status.rawValue) (\(systemAudio.reason))"
        detailLabel.stringValue = detail
    }

    @objc private func requestMicrophone() {
        AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
            DispatchQueue.main.async { self?.refresh(detail: granted ? "Microphone request completed." : "Microphone request was denied or restricted.") }
        }
    }

    @objc private func probeSystemAudio() {
        let status = SystemAudioProbe().observed()
        refresh(detail: status.status == .granted
            ? "Observed non-silent system-audio frames."
            : "Tap attempted: \(status.reason). It remains unknown; use the System Audio Privacy recovery button if access was denied.")
    }

    @objc private func openMicrophonePrivacySettings() {
        openPrivacySettings("x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone", label: "Microphone")
    }

    @objc private func openSystemAudioPrivacySettings() {
        openPrivacySettings("x-apple.systempreferences:com.apple.preference.security?Privacy_AudioCapture", label: "System Audio Recording")
    }

    private func openPrivacySettings(_ value: String, label: String) {
        let opened = URL(string: value).map { NSWorkspace.shared.open($0) } ?? false
        if !opened {
            NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: "/System/Applications/System Settings.app"),
                                               configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
                DispatchQueue.main.async {
                    self?.refresh(detail: error == nil
                        ? "\(label) privacy deep link failed; opened System Settings fallback."
                        : "\(label) privacy deep link and System Settings fallback failed: \(error!.localizedDescription)")
                }
            }
        } else {
            refresh(detail: "Requested the \(label) Privacy pane. Verify the pane shown; system deep links are best effort.")
        }
    }

    @objc private func registerServices() {
        var failures: [String] = []
        for name in ["dev.zdelta.scarecrow.companion.python.plist", "dev.zdelta.scarecrow.companion.helper.plist"] {
            do { try SMAppService.agent(plistName: name).register() }
            catch { failures.append("\(name): \(error.localizedDescription)") }
        }
        refresh(detail: failures.isEmpty ? "T-b/T-c LaunchAgent registration requested." : "Service registration failed: \(failures.joined(separator: "; "))")
    }
}

if CommandLine.arguments.contains("--status-json") || CommandLine.arguments.contains("--mic-status-json") {
    let payload = CommandLine.arguments.contains("--mic-status-json")
        ? ["mic": microphoneStatus().rawValue]
        : statusJSON()
    let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
    exit(0)
}

private let app = NSApplication.shared
private let delegate = CompanionController()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
