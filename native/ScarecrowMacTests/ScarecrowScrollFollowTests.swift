import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowScrollFollowTests: XCTestCase {
    func testNotificationsBelongOnlyToTheirOwnScrollView() {
        let transcript = NSScrollView()
        let summary = NSScrollView()
        for name in [NSScrollView.willStartLiveScrollNotification, NSScrollView.didLiveScrollNotification,
                     NSScrollView.didEndLiveScrollNotification] {
            let note = Notification(name: name, object: transcript)
            XCTAssertTrue(ScarecrowScrollFollowObserver.owns(note, scrollView: transcript))
            XCTAssertFalse(ScarecrowScrollFollowObserver.owns(note, scrollView: summary))
            XCTAssertFalse(ScarecrowScrollFollowObserver.owns(note, scrollView: nil))
            let sourceID = ObjectIdentifier(transcript)
            XCTAssertTrue(ScarecrowScrollFollowObserver.owns(sourceID: sourceID, scrollView: transcript))
            XCTAssertFalse(ScarecrowScrollFollowObserver.owns(sourceID: sourceID, scrollView: summary))
            XCTAssertFalse(ScarecrowScrollFollowObserver.owns(sourceID: nil, scrollView: transcript))
        }
    }

    func testDiscreteWheelAndKeyboardInputOwnOnlyTheFocusedOrPointedPane() {
        let window = NSWindow(contentRect: .init(x: 0, y: 0, width: 600, height: 300),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.contentView = nil; window.close() }
        let root = NSView(frame: window.contentLayoutRect)
        let transcript = NSScrollView(frame: .init(x: 0, y: 0, width: 300, height: 300))
        let summary = NSScrollView(frame: .init(x: 300, y: 0, width: 300, height: 300))
        let first = ScarecrowScrollFollowObserver.Anchor(frame: .init(x: 0, y: 0, width: 300, height: 900))
        let second = ScarecrowScrollFollowObserver.Anchor(frame: .init(x: 0, y: 0, width: 300, height: 900))
        first.paneID = "transcript"; second.paneID = "summary"
        transcript.documentView = first; summary.documentView = second
        root.addSubview(transcript); root.addSubview(summary); window.contentView = root
        let point = CGPoint(x: 150, y: 150)
        XCTAssertTrue(first.acceptsInput(wheel: true, keyCode: 0, location: point, windowNumber: window.windowNumber))
        XCTAssertFalse(second.acceptsInput(wheel: true, keyCode: 0, location: point, windowNumber: window.windowNumber))
        XCTAssertFalse(first.acceptsInput(wheel: true, keyCode: 0, location: point, windowNumber: window.windowNumber + 1))
        let keyboardTarget = NSTextView(frame: .init(x: 0, y: 0, width: 200, height: 80))
        keyboardTarget.isEditable = false
        keyboardTarget.isSelectable = true
        first.addSubview(keyboardTarget)
        XCTAssertTrue(window.makeFirstResponder(keyboardTarget), "Keyboard fixture must establish real pane focus")
        XCTAssertTrue(window.firstResponder === keyboardTarget)
        XCTAssertTrue(first.acceptsInput(wheel: false, keyCode: 125, location: point, windowNumber: window.windowNumber))
        XCTAssertFalse(second.acceptsInput(wheel: false, keyCode: 125, location: point, windowNumber: window.windowNumber))
        XCTAssertFalse(first.acceptsInput(wheel: false, keyCode: 0, location: point, windowNumber: window.windowNumber))
        keyboardTarget.isEditable = true
        XCTAssertFalse(first.acceptsInput(wheel: false, keyCode: 125, location: point, windowNumber: window.windowNumber),
                       "Arrow keys inside an editor are editing input")
        keyboardTarget.isEditable = false
        var firstSignals: [Bool] = [], secondSignals: [Bool] = []
        first.onScroll = { firstSignals.append($0) }; second.onScroll = { secondSignals.append($0) }
        first.onProgrammaticScroll = { firstSignals.append(false) }
        second.onProgrammaticScroll = { secondSignals.append(false) }
        NotificationCenter.default.post(name: NSView.boundsDidChangeNotification, object: transcript.contentView)
        XCTAssertTrue(firstSignals.isEmpty, "Programmatic following does not count as input")
        first.noteUserInput()
        NotificationCenter.default.post(name: NSView.boundsDidChangeNotification, object: transcript.contentView)
        XCTAssertEqual(firstSignals, [true, true])
        XCTAssertTrue(secondSignals.isEmpty)
        ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "summary") {}
        XCTAssertEqual(firstSignals, [true, true], "Other pane's follow does not affect this pane")
        ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {}
        XCTAssertEqual(firstSignals, [true, true, false])
        NotificationCenter.default.post(name: NSView.boundsDidChangeNotification, object: transcript.contentView)
        XCTAssertEqual(firstSignals, [true, true, false], "Explicit programmatic scroll is ignored")
    }

    func testOffBottomAppendManualBottomReturnAndExplicitResume() {
        typealias Follow = ScarecrowTranscriptFollow
        var following = true
        following = Follow.next(isFollowing: following, atBottom: false, userIsScrolling: true)
        XCTAssertFalse(following)
        following = Follow.next(isFollowing: following, atBottom: false, userIsScrolling: false)
        XCTAssertFalse(following, "Append holds the reading position")
        XCTAssertFalse(Follow.next(isFollowing: following, atBottom: true, userIsScrolling: false),
                       "Layout changes do not silently resume follow")
        following = Follow.next(isFollowing: following, atBottom: true, userIsScrolling: true)
        XCTAssertTrue(following)
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.setIsFollowingTranscript(false)
        model.jumpToLatestTranscript()
        XCTAssertTrue(model.isFollowingTranscript)
    }

    func testMountedSwiftUIScrollPaneKeepsPositionAndShowsJumpAction() async throws {
        let state = MountedTranscriptFollowState()
        let host = NSHostingView(rootView: MountedTranscriptFollowFixture(state: state))
        host.frame = .init(x: 0, y: 0, width: 420, height: 220)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await settle(host)

        let anchors = descendants(host).compactMap { $0 as? ScarecrowScrollFollowObserver.Anchor }
        let anchor = try XCTUnwrap(anchors.first, "SwiftUI must mount the production observer in its transcript content")
        let scroll = try XCTUnwrap(anchor.enclosingScrollView,
                                   "The mounted observer must resolve its owning SwiftUI scroll pane")
        let point = scroll.convert(NSPoint(x: scroll.bounds.midX, y: scroll.bounds.midY), to: nil)
        XCTAssertTrue(anchor.acceptsInput(wheel: true, keyCode: 0, location: point,
                                          windowNumber: window.windowNumber))

        // Match the local monitor sequence: accept the pane's input, then let its
        // clip view move and publish a real bounds-change notification.
        anchor.noteUserInput()
        let clip = scroll.contentView
        let before = clip.bounds.origin.y
        clip.scroll(to: .init(x: clip.bounds.origin.x, y: before + 80))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertNotEqual(clip.bounds.origin.y, before, "The synthetic user scroll must move this mounted pane")
        XCTAssertFalse(state.isFollowingTranscript)

        let readingPosition = clip.bounds.origin.y
        state.appendRows()
        await settle(host)
        XCTAssertEqual(clip.bounds.origin.y, readingPosition, accuracy: 1,
                       "Appending while away from the end must retain the mounted pane's reading position")
        XCTAssertTrue(state.jumpButtonIsVisible, "The jump-to-latest control must appear after the user scrolls away")

        try XCTUnwrap(state.jumpAction)()
        await settle(host)
        XCTAssertTrue(state.isFollowingTranscript, "The visible jump action resumes following")
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    private func settle(_ view: NSView) async {
        for _ in 0..<20 {
            settleOnce(view)
            try? await Task.sleep(for: .milliseconds(2))
        }
    }

    private func settleOnce(_ view: NSView) {
        view.layoutSubtreeIfNeeded()
        view.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.002))
    }
}

@MainActor
private final class MountedTranscriptFollowState: ObservableObject {
    @Published var rows = Array(0..<36)
    @Published var isFollowingTranscript = true
    @Published var jumpButtonIsVisible = false
    var receivedInput = false
    var jumpAction: (() -> Void)?

    func noteScroll(_ scrolling: Bool) {
        receivedInput = true
        isFollowingTranscript = ScarecrowTranscriptFollow.next(
            isFollowing: isFollowingTranscript, atBottom: false, userIsScrolling: scrolling)
    }

    func appendRows() {
        rows.append(contentsOf: (rows.count..<(rows.count + 12)))
    }
}

@MainActor
private struct MountedTranscriptFollowFixture: View {
    @ObservedObject var state: MountedTranscriptFollowState

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    ForEach(state.rows, id: \.self) { row in
                        Text("Transcript row \(row)")
                            .frame(maxWidth: .infinity, minHeight: 26, alignment: .leading)
                    }
                    Color.clear.frame(height: 1).id("transcript-bottom")
                }
                .background(ScarecrowScrollFollowObserver(paneID: "transcript", onProgrammaticScroll: {}) {
                    state.noteScroll($0)
                }.allowsHitTesting(false))
                .accessibilityIdentifier("live-transcript")
            }
            .overlay(alignment: .bottomTrailing) {
                if !state.isFollowingTranscript {
                    Button {
                        ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {
                            proxy.scrollTo("transcript-bottom", anchor: .bottom)
                        }
                        state.isFollowingTranscript = true
                    } label: {
                        Image(systemName: "arrow.down")
                    }
                    .accessibilityLabel("Jump to latest")
                    .accessibilityIdentifier("scarecrow.mac.liveTranscript.jumpToLatest")
                    .onAppear {
                        state.jumpButtonIsVisible = true
                        state.jumpAction = {
                            ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {
                                proxy.scrollTo("transcript-bottom", anchor: .bottom)
                            }
                            state.isFollowingTranscript = true
                        }
                    }
                    .onDisappear {
                        state.jumpButtonIsVisible = false
                        state.jumpAction = nil
                    }
                }
            }
            .onChange(of: state.rows.count) { _, _ in
                if state.isFollowingTranscript {
                    ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "transcript") {
                        proxy.scrollTo("transcript-bottom", anchor: .bottom)
                    }
                }
            }
        }
    }
}
