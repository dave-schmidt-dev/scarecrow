import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac
import ScarecrowShared

/// Audit round 2 section A: record commands, VoiceOver announcements, keyboard reach.
@MainActor
final class ScarecrowRecordingAccessibilityTests: XCTestCase {
    // MARK: Announcements

    func testRuntimeAnnouncementsCoverEveryStateChange() {
        let cases: [(ScarecrowBridgeRuntimeState, ScarecrowBridgeRuntimeState, String?)] = [
            (.idle, .recording, "Recording started"),
            (.stopped, .recording, "Recording started"),
            (.paused, .recording, "Recording resumed"),
            (.recording, .paused, "Recording paused"),
            (.paused, .processing, "Recording stopped. Processing"),
            (.processing, .stopped, "Processing finished"),
            (.recording, .stopped, "Recording stopped"),
            (.paused, .discarded, "Recording discarded"),
            (.recording, .error, "Recorder error"),
            (.stopped, .idle, nil),
            (.recording, .recording, nil),
            (.idle, .idle, nil),
        ]
        for (old, new, expected) in cases {
            XCTAssertEqual(ScarecrowRecordingAnnouncement.runtime(from: old, to: new), expected, "\(old) -> \(new)")
        }
    }

    func testErrorAnnouncementSkipsClearedAndBlankMessages() {
        XCTAssertEqual(ScarecrowRecordingAnnouncement.error("Microphone access is off"), "Error: Microphone access is off")
        XCTAssertNil(ScarecrowRecordingAnnouncement.error(nil))
        XCTAssertNil(ScarecrowRecordingAnnouncement.error("  \n"))
    }

    func testRecorderSpeaksEachChangeOnceAndNeverARepeat() {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        var spoken: [String] = []
        model.announce = { spoken.append($0) }

        model.runtimeState = .idle
        model.runtimeState = .recording
        model.runtimeState = .recording
        model.runtimeState = .paused
        model.runtimeState = .recording
        model.errorMessage = "Disk is full"
        model.errorMessage = "Disk is full"
        model.errorMessage = nil
        model.runtimeState = .processing

        XCTAssertEqual(spoken, [
            "Recording started", "Recording paused", "Recording resumed",
            "Error: Disk is full", "Recording stopped. Processing",
        ])
    }

    // MARK: Record commands

    func testCommandAvailabilityFollowsTheCaptureRail() {
        func enabled(_ command: ScarecrowMacRecordingCommand, _ state: ScarecrowBridgeRuntimeState,
                     starting: Bool = false, pausing: Bool = false) -> Bool {
            let model = ScarecrowLocalRecorderViewModel(
                bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
            model.runtimeState = state
            return command.isEnabled(
                canStart: state == .idle || state == .stopped, canPause: model.canPause && !pausing,
                canResume: model.canResume, isStarting: starting, isPausing: pausing)
        }
        XCTAssertTrue(enabled(.start, .idle))
        XCTAssertFalse(enabled(.start, .idle, starting: true))
        XCTAssertFalse(enabled(.start, .recording))
        XCTAssertTrue(enabled(.pause, .recording))
        XCTAssertFalse(enabled(.pause, .recording, pausing: true))
        XCTAssertFalse(enabled(.pause, .paused))
        // Stop and Process is the rail's Process button: paused only.
        XCTAssertTrue(enabled(.process, .paused))
        XCTAssertFalse(enabled(.process, .recording))
        XCTAssertFalse(enabled(.process, .idle))
        XCTAssertTrue(enabled(.resume, .paused))
        XCTAssertFalse(enabled(.resume, .paused, pausing: true))
        XCTAssertFalse(enabled(.resume, .processing))
    }

    func testShortcutsAllCarryCommandAndPauseAndResumeShareOneSlot() {
        for command in ScarecrowMacRecordingCommand.allCases {
            XCTAssertTrue(command.modifiers.contains(.command), "\(command.title) must not steal plain typing")
        }
        XCTAssertEqual(ScarecrowMacRecordingCommand.pause.key, ScarecrowMacRecordingCommand.resume.key)
        XCTAssertEqual(ScarecrowMacRecordingCommand.pauseOrResume(canResume: true), .resume)
        XCTAssertEqual(ScarecrowMacRecordingCommand.pauseOrResume(canResume: false), .pause)
        let reserved: Set<String> = ["q", "w", "h", "m", ".", ","]
        let distinct = Set(ScarecrowMacRecordingCommand.allCases.map { "\($0.modifiers.rawValue)\($0.key.character)" })
        XCTAssertEqual(distinct.count, 3, "Start, Pause or Resume, and Stop and Process each get their own shortcut")
        for command in ScarecrowMacRecordingCommand.allCases {
            XCTAssertFalse(reserved.contains(String(command.key.character)))
        }
    }

    // MARK: Keyboard reach

    func testRemoveLineIsReachableWithoutHovering() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        var removed: [String] = []
        let turn = ScarecrowSpeakerTurn(
            id: "line_9", elapsed: 3, source: "mic", text: "ok", speakerID: "ls:1",
            speakerName: "A", parentEntryID: nil, colorIndex: 0)
        let host = mount(ScarecrowSpeakerTurnRow(turn: turn, onRemoveLine: { removed.append($0) }))
        await ScarecrowHostingAccessibility.drain(host)

        // The row's own identifier wins over its children's, so find the button by role and label.
        let found = ScarecrowHostingAccessibility.elements(in: host).first {
            ScarecrowHostingAccessibility.value($0, "accessibilityRole") as? String == NSAccessibility.Role.button.rawValue
                && ScarecrowHostingAccessibility.value($0, "accessibilityLabel") as? String == "Remove line"
        }
        let button = try XCTUnwrap(found, "Remove line stays in the accessibility tree while the pointer is away")
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(button), true)
        XCTAssertEqual(removed, ["line_9"])
    }

    func testInlineEditStartsFromAButtonPress() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let detail = ScarecrowRecordingDetailViewModel(
            load: { _ in throw ScarecrowBridgeClientError.invalidFrame },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        let host = mount(ScarecrowRecordingInlineEditor(detail: detail, kind: "summary", text: "Weekly sync"))
        await ScarecrowHostingAccessibility.drain(host)

        let found = await ScarecrowHostingAccessibility.element("scarecrow.recording.inline.summary.text", in: host)
        let button = try XCTUnwrap(found)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(button), true,
                       "The edit action is exposed as a press")
    }

    private func mount<V: View>(_ view: V) -> NSView {
        let host = NSHostingView(rootView: AnyView(view.frame(width: 520).environment(\.colorScheme, .dark)))
        host.frame = NSRect(x: 0, y: 0, width: 520, height: 240)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }
        return host
    }
}
