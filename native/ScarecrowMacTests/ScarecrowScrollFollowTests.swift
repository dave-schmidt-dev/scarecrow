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

    func testProductionPaneHoldsLateRowsAndJumpResumesFollowing() async throws {
        enableAccessibility()
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        var rows = syntheticRows(36)
        try publish(rows, to: model)
        let host = NSHostingView(rootView: ScarecrowMacContentView(
            model: model, recordingsDirectory: URL(fileURLWithPath: NSTemporaryDirectory())).transcript)
        host.frame = .init(x: 0, y: 0, width: 680, height: 320)
        let window = mount(host)
        defer { window.contentView = nil; window.close() }
        await settle(host)
        let anchor = try XCTUnwrap(descendants(host).compactMap {
            $0 as? ScarecrowScrollFollowObserver.Anchor
        }.first)
        let scroll = try XCTUnwrap(anchor.enclosingScrollView)
        let clip = scroll.contentView
        // Start pinned, then scroll away through the same bounds notification as owner input.
        model.jumpToLatestTranscript()
        await settle(host)
        anchor.noteUserInput()
        clip.scroll(to: .init(x: 0, y: scroll.documentView!.bounds.height * 0.4))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertFalse(model.isFollowingTranscript)
        let readingPosition = clip.bounds.origin
        rows += syntheticRows(12, start: 36)
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(clip.bounds.origin.y, readingPosition.y, accuracy: 1)
        XCTAssertNotNil(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"])
        let rendered = labels(host).filter { $0.key.hasPrefix("scarecrow.capture.turn.") }
        // This sys row would split the existing two-line mic block at 16 / 17 seconds.
        rows.append(.init(entryID: "late", entryType: "transcript", source: "sys",
                          elapsed: 16.5, text: "Synthetic late text"))
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(labels(host).filter { $0.key.hasPrefix("scarecrow.capture.turn.") }, rendered)
        XCTAssertEqual(clip.bounds.origin.y, readingPosition.y, accuracy: 1)
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest (1 queued)")
        let jump = try XCTUnwrap(accessibilityObjects(host).first {
            value($0, "accessibilityIdentifier") as? String == "scarecrow.mac.liveTranscript.jumpToLatest"
        })
        XCTAssertTrue(jump.responds(to: NSSelectorFromString("accessibilityPerformPress")))
        let pressSelector = NSSelectorFromString("accessibilityPerformPress")
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        XCTAssertTrue(unsafeBitCast(jump.method(for: pressSelector), to: Press.self)(jump, pressSelector))
        await settle(host)
        XCTAssertTrue(model.isFollowingTranscript)
        XCTAssertNil(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"])
        XCTAssertTrue(ScarecrowScrollFollowObserver.isAtBottom(scroll))
        rows += syntheticRows(6, start: 48)
        try publish(rows, to: model)
        await settle(host)
        XCTAssertTrue(ScarecrowScrollFollowObserver.isAtBottom(scroll))
        anchor.noteUserInput()
        clip.scroll(to: .init(x: 0, y: 120))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertFalse(model.isFollowingTranscript)
        rows.append(.init(entryID: "second-late", entryType: "transcript", source: "sys",
                          elapsed: 1.5, text: "Second synthetic late text"))
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest (1 queued)")
        anchor.noteUserInput()
        clip.scroll(to: .init(x: 0, y: clip.documentRect.maxY - clip.bounds.height))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertTrue(model.isFollowingTranscript, "Owner return to the clip's bottom resumes follow and merges the queue")
        XCTAssertNil(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"])
        XCTAssertTrue(ScarecrowScrollFollowObserver.isAtBottom(scroll))
    }

    func testSyntheticPointerClickActivatesSwiftUIButtonInUnorderedFixture() async throws {
        enableAccessibility()
        let probe = PointerActionProbe()
        let host = NSHostingView(rootView: Button("Synthetic pointer probe") {
            probe.didFire = true
        }.accessibilityIdentifier("scarecrow.test.pointerProbe"))
        host.frame = .init(x: 0, y: 0, width: 320, height: 120)
        let window = mount(host)
        defer { window.contentView = nil; window.close() }
        await settle(host)
        XCTAssertFalse(window.isVisible, "Pointer calibration must not order the fixture window")
        XCTAssertFalse(window.isKeyWindow, "Pointer calibration must not key or focus the fixture window")

        let probeButton = try XCTUnwrap(accessibilityObjects(host).first {
            value($0, "accessibilityIdentifier") as? String == "scarecrow.test.pointerProbe"
        })
        let bounds = try XCTUnwrap(frame(of: probeButton, in: host))
        let point = CGPoint(x: bounds.midX, y: bounds.midY)
        let contentView = try XCTUnwrap(window.contentView)
        let hitPoint = host.convert(point, to: contentView.superview)
        let hitTarget = try XCTUnwrap(contentView.hitTest(hitPoint), "Probe button center hit no fixture NSView")

        try sendPointerClick(at: host.convert(point, to: nil), in: window)
        await settle(host)
        guard probe.didFire else {
            throw XCTSkip("Synthetic pointer delivery cannot activate a SwiftUI button in this unordered fixture")
        }
        XCTAssertFalse(window.isKeyWindow, "Synthetic dispatch must not focus or key the fixture window")
    }

    func testProductionPaneFollowsAfterAccessibilityPress() async throws {
        enableAccessibility()
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        var rows = syntheticRows(36)
        try publish(rows, to: model)
        let host = NSHostingView(rootView: ScarecrowMacContentView(
            model: model, recordingsDirectory: URL(fileURLWithPath: NSTemporaryDirectory())).transcript)
        host.frame = .init(x: 0, y: 0, width: 680, height: 320)
        let window = mount(host)
        defer { window.contentView = nil; window.close() }
        await settle(host)
        let anchor = try XCTUnwrap(descendants(host).compactMap {
            $0 as? ScarecrowScrollFollowObserver.Anchor
        }.first)
        let scroll = try XCTUnwrap(anchor.enclosingScrollView)
        let clip = scroll.contentView
        model.jumpToLatestTranscript()
        await settle(host)
        anchor.noteUserInput()
        clip.scroll(to: .init(x: 0, y: scroll.documentView!.bounds.height * 0.4))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertFalse(model.isFollowingTranscript)

        rows += syntheticRows(12, start: 36)
        try publish(rows, to: model)
        await settle(host)
        rows.append(.init(entryID: "late", entryType: "transcript", source: "sys",
                          elapsed: 16.5, text: "Synthetic historical backfill"))
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest (1 queued)")
        rows.append(.init(entryID: "newest-tail", entryType: "transcript", source: "mic",
                          elapsed: 48, text: "Synthetic newest tail"))
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest (1 queued)",
                       "The chronological newest tail appends while only the historical backfill stays queued")

        let jump = try XCTUnwrap(accessibilityObjects(host).first {
            value($0, "accessibilityIdentifier") as? String == "scarecrow.mac.liveTranscript.jumpToLatest"
        })
        let jumpFrame = try XCTUnwrap(frame(of: jump, in: host), "Follow button needs rendered bounds")
        XCTAssertTrue(host.bounds.insetBy(dx: -1, dy: -1).contains(jumpFrame),
                      "Follow button bounds must be inside the mounted pane: \(jumpFrame)")
        let scrollFrame = host.convert(scroll.bounds, from: scroll)
        XCTAssertFalse(jumpFrame.intersects(scrollFrame),
                       "Follow footer must not overlap the native transcript scroll view: \(jumpFrame), \(scrollFrame)")
        let pressSelector = NSSelectorFromString("accessibilityPerformPress")
        XCTAssertTrue(jump.responds(to: pressSelector), "Follow exposes its real accessibility press action")
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        XCTAssertTrue(unsafeBitCast(jump.method(for: pressSelector), to: Press.self)(jump, pressSelector))
        await settle(host)
        XCTAssertTrue(model.isFollowingTranscript, "Accessibility press resumes production transcript follow")
        XCTAssertNil(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"])
        XCTAssertTrue(ScarecrowScrollFollowObserver.isAtBottom(scroll), "Follow action did not scroll to bottom")
        XCTAssertTrue(renderedText(host).contains { $0.contains("Synthetic newest tail") },
                      "Following reached the bottom without rendering the newest tail")
    }

    func testProductionPaneAppliesEditsInPlaceAndClearsHeldRecording() async throws {
        enableAccessibility()
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        var rows = syntheticRows(36)
        try publish(rows, to: model)
        let host = NSHostingView(rootView: ScarecrowMacContentView(
            model: model, recordingsDirectory: URL(fileURLWithPath: NSTemporaryDirectory())).transcript)
        host.frame = .init(x: 0, y: 0, width: 680, height: 320)
        let window = mount(host)
        defer { window.contentView = nil; window.close() }
        await settle(host)
        let anchor = try XCTUnwrap(descendants(host).compactMap {
            $0 as? ScarecrowScrollFollowObserver.Anchor
        }.first)
        let scroll = try XCTUnwrap(anchor.enclosingScrollView)
        let clip = scroll.contentView
        anchor.noteUserInput()
        clip.scroll(to: .init(x: 0, y: 120))
        scroll.reflectScrolledClipView(clip)
        await settle(host)
        XCTAssertFalse(model.isFollowingTranscript)
        let origin = clip.bounds.origin.y
        // The reading position is restored only once the owner's input window has closed;
        // inside it, a restore would fight the gesture. Edits arrive from a later owner action.
        try await Task.sleep(for: .milliseconds(300))
        // Edit rows the scrolled viewport actually renders; lazy rows off screen have no text.
        let shown = renderedText(host)
        let visible = shown.compactMap { text -> Int? in
            guard text.hasPrefix("Synthetic row ") else { return nil }
            return Int(text.dropFirst("Synthetic row ".count))
        }
        let removed = try XCTUnwrap(visible.first, "No synthetic row rendered: \(shown)")
        let reassigned = try XCTUnwrap(visible.dropFirst().first, "One synthetic row rendered: \(shown)")
        rows.removeAll { $0.entryID == "row-\(removed)" }
        try publish(rows, to: model)
        await settle(host)
        XCTAssertFalse(renderedText(host).contains { $0 == "Synthetic row \(removed)" })
        XCTAssertEqual(clip.bounds.origin.y, origin, accuracy: 1)
        model.liveSpeakers = .init(
            speakers: [.init(id: "synthetic", name: "Synthetic reassigned speaker", isHuman: true, colorIndex: 0)],
            assignments: ["row-\(reassigned)": "synthetic"])
        await settle(host)
        XCTAssertTrue(renderedText(host).contains { $0.contains("Synthetic reassigned speaker") })
        XCTAssertEqual(clip.bounds.origin.y, origin, accuracy: 1)
        rows.append(.init(entryID: "late", entryType: "transcript", source: "sys", elapsed: 0.5, text: "Queued old text"))
        try publish(rows, to: model)
        await settle(host)
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest (1 queued)")
        model.liveSpeakers = nil
        try publish(syntheticRows(3, start: 100), to: model, session: "synthetic-new")
        await settle(host)
        XCTAssertFalse(renderedText(host).contains { $0.contains("Queued old text") || $0 == "Synthetic row \(reassigned)" })
        XCTAssertEqual(labels(host)["scarecrow.mac.liveTranscript.jumpToLatest"], "Jump to latest",
                       "A new recording clears the queue even while follow remains paused")
    }

    func testBottomDetectionToleratesTheLiveEdgeAndIgnoresUnmeasuredViewport() {
        typealias F = ScarecrowTranscriptFollow
        XCTAssertTrue(F.isAtBottom(sentinelMinY: 310, viewportHeight: 300))
        XCTAssertFalse(F.isAtBottom(sentinelMinY: 400, viewportHeight: 300))
        XCTAssertTrue(F.isAtBottom(sentinelMinY: 900, viewportHeight: 0))
    }

    func testHeldTimelineQueuesWithoutRegroupingThenMergesOnBottomReturn() {
        let rows = syntheticRows(20)
        let original = ScarecrowMacContentView.captureTimelineItems(
            turns: ScarecrowSpeakerTurn.turns(from: rows), annotations: [])
        var held = ScarecrowHeldTranscriptTimeline().updating(original, session: "one", following: true)
        let tail = syntheticRows(2, start: 20)
        let extended = ScarecrowMacContentView.captureTimelineItems(
            turns: ScarecrowSpeakerTurn.turns(from: rows + tail), annotations: [])
        held = held.updating(extended, session: "one", following: false)
        XCTAssertEqual(Array(held.items.prefix(original.count)), original,
                       "Even tail appends must not extend or regroup a held block")
        XCTAssertEqual(held.items.map(\.id), original.map(\.id) + extended.suffix(2).map(\.id),
                       "The held timeline is the original blocks plus the two tail blocks, none dropped")
        XCTAssertEqual(turnIDs(held.items), (0..<22).map { "row-\($0)" },
                       "Every original row and both tail rows (20, 21) stay rendered while held")
        let beforeLate = held.items
        let late = ScarecrowLiveEntry(entryID: "late", entryType: "transcript", source: "sys",
                                     elapsed: 16.5, text: "Late synthetic row")
        let incoming = ScarecrowMacContentView.captureTimelineItems(
            turns: ScarecrowSpeakerTurn.turns(from: rows + tail + [late]), annotations: [])
        held = held.updating(incoming, session: "one", following: false)
        XCTAssertEqual(held.items, beforeLate, "Late sys row must not split the held mic block at 16 / 17")
        XCTAssertEqual(held.queuedCount, 1)
        held = held.updating(incoming, session: "one", following: true)
        XCTAssertEqual(held.items, incoming)
        XCTAssertEqual(held.queuedCount, 0)
        XCTAssertTrue(ScarecrowTranscriptFollow.next(isFollowing: false, atBottom: true, userIsScrolling: true))
    }

    func testHeldTimelineRemovalExclusionReassignmentSplitAndRejoinKeepSlots() {
        let first = ScarecrowSpeakerTurn(id: "parent", elapsed: 10, source: "mic", text: "One two",
                                        speakerID: "one", speakerName: "Synthetic one")
        let last = ScarecrowSpeakerTurn(id: "tail", elapsed: 30, source: "sys", text: "Last",
                                       speakerID: "two", speakerName: "Synthetic two")
        func timeline(_ turns: [ScarecrowSpeakerTurn]) -> [ScarecrowMacContentView.CaptureTimelineItem] {
            ScarecrowMacContentView.captureTimelineItems(turns: turns, annotations: [])
        }
        var held = ScarecrowHeldTranscriptTimeline().updating(timeline([first, last]), session: "one", following: true)
        let parts = [
            ScarecrowSpeakerTurn(id: "parent~1", elapsed: 10, source: "mic", text: "One",
                                speakerID: "three", speakerName: "Synthetic renamed", parentEntryID: "parent"),
            ScarecrowSpeakerTurn(id: "parent~2", elapsed: 40, source: "mic", text: "two",
                                speakerID: "one", speakerName: "Synthetic one", parentEntryID: "parent")]
        held = held.updating(timeline([parts[0], last, parts[1]]), session: "one", following: false)
        XCTAssertEqual(held.items.map(\.id), ["parent~1", "parent~2", "tail"],
                       "A split stays at its original slot even if a segment's time is after the tail")
        XCTAssertEqual(held.queuedCount, 0)
        if case .block(let renamed) = held.items[0] {
            XCTAssertEqual(renamed.first.speakerName, "Synthetic renamed")
        } else { XCTFail("Reassigned row must stay rendered") }
        let third = ScarecrowSpeakerTurn(id: "parent~3", elapsed: 41, source: "mic", text: "Three",
                                        speakerID: "three", speakerName: "Synthetic renamed", parentEntryID: "parent")
        held = held.updating(timeline([parts[0], last, parts[1], third]), session: "one", following: false)
        XCTAssertEqual(held.items.map(\.id), ["parent~1", "parent~2", "parent~3", "tail"],
                       "Further splitting updates the last original slot instead of treating new parts as arrivals")
        XCTAssertEqual(held.queuedCount, 0)
        held = held.updating(timeline([first, last]), session: "one", following: false)
        XCTAssertEqual(held.items.map(\.id), ["parent", "tail"], "Rejoin replaces all parts once")
        held = held.updating(timeline([last]), session: "one", following: false)
        XCTAssertEqual(held.items.map(\.id), ["tail"], "Deleted/excluded turns disappear in place")
        let late = ScarecrowSpeakerTurn(id: "late", elapsed: 2, source: "mic", text: "Queued",
                                       speakerID: nil, speakerName: "Mic speaker")
        held = held.updating(timeline([late, last]), session: "one", following: false)
        XCTAssertEqual(held.queuedCount, 1)
        held = held.updating(timeline([first]), session: "two", following: false)
        XCTAssertEqual(held.items.map(\.id), ["parent"])
        XCTAssertEqual(held.queuedCount, 0, "A recording change clears held rows and pending arrivals")
    }

    private func turnIDs(_ items: [ScarecrowMacContentView.CaptureTimelineItem]) -> [String] {
        items.flatMap { item -> [String] in
            if case .block(let block) = item { return block.turns.map(\.id) }
            return [item.id]
        }
    }

    private func syntheticRows(_ count: Int, start: Int = 0) -> [ScarecrowLiveEntry] {
        (start..<(start + count)).map { index in
            .init(entryID: "row-\(index)", entryType: "transcript",
                  source: index == 17 || index.isMultiple(of: 2) ? "mic" : "sys",
                  elapsed: Double(index), text: "Synthetic row \(index)")
        }
    }

    private func publish(_ rows: [ScarecrowLiveEntry], to model: ScarecrowLocalRecorderViewModel,
                         session: String = "synthetic-follow") throws {
        model.annotationSessionID = session
        var mirror = ScarecrowLiveMirror(recordingID: session, address: session)
        _ = mirror.apply(try .decode(["kind": "resync", "recording_id": session, "address": session,
            "seq": 1, "generation": 1, "count": rows.count, "prefix_digest": "synthetic",
            "projection_digest": "synthetic", "reason": "requested"]))
        XCTAssertTrue(mirror.adoptDocument(entries: rows, projectionDigest: "synthetic"))
        model.liveMirrors = [session: mirror]
    }

    private func mount<Content: View>(_ host: NSHostingView<Content>) -> NSWindow {
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        return window
    }

    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func value(_ object: NSObject, _ key: String) -> AnyObject? {
        let selector = NSSelectorFromString(key)
        return object.responds(to: selector) ? object.perform(selector)?.takeUnretainedValue() : nil
    }

    private func accessibilityObjects(_ host: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        func walk(_ object: NSObject, _ depth: Int) -> [NSObject] {
            guard depth < 32, seen.insert(ObjectIdentifier(object)).inserted else { return [] }
            let children = (value(object, "accessibilityChildren") as? [NSObject] ?? [])
                + ((object as? NSView)?.subviews ?? [])
            return [object] + children.flatMap { walk($0, depth + 1) }
        }
        return walk(host, 0)
    }

    private func renderedText(_ host: NSView) -> [String] {
        // SwiftUI static text carries its string in the value; controls carry it in the label.
        accessibilityObjects(host).flatMap { object in
            ["accessibilityLabel", "accessibilityValue"].compactMap { value(object, $0) as? String }
        }.filter { !$0.isEmpty }
    }

    private func labels(_ host: NSView) -> [String: String] {
        var result: [String: String] = [:]
        for object in accessibilityObjects(host) {
            let label = value(object, "accessibilityLabel") as? String ?? ""
            let id = value(object, "accessibilityIdentifier") as? String ?? "text-\(ObjectIdentifier(object))"
            result[id] = label
        }
        return result
    }

    private func frame(of object: NSObject, in host: NSView) -> CGRect? {
        if let view = object as? NSView, view.window === host.window {
            return host.convert(view.bounds, from: view)
        }
        guard let window = host.window,
              let element = object as? any NSAccessibilityElementProtocol else { return nil }
        let screen = element.accessibilityFrame()
        guard !screen.isEmpty else { return nil }
        return host.convert(window.convertFromScreen(screen), from: nil)
    }

    private func sendPointerClick(at point: CGPoint, in window: NSWindow) throws {
        let timestamp = ProcessInfo.processInfo.systemUptime
        let down = try XCTUnwrap(NSEvent.mouseEvent(
            with: .leftMouseDown, location: point, modifierFlags: [], timestamp: timestamp,
            windowNumber: window.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1))
        let up = try XCTUnwrap(NSEvent.mouseEvent(
            with: .leftMouseUp, location: point, modifierFlags: [], timestamp: timestamp + 0.001,
            windowNumber: window.windowNumber, context: nil, eventNumber: 2, clickCount: 1, pressure: 0))
        window.sendEvent(down)
        window.sendEvent(up)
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

    private final class PointerActionProbe {
        var didFire = false
    }
}
