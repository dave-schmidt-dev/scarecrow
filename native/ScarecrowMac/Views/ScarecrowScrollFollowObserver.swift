import AppKit
import SwiftUI

/// Observes input and viewport changes belonging only to the enclosing scroll pane.
struct ScarecrowScrollFollowObserver: NSViewRepresentable {
    var paneID = ""
    var preservePosition = false
    var onViewportScroll: ((Bool, Bool) -> Void)? = nil
    var onProgrammaticScroll: () -> Void = {}
    var onScroll: (Bool) -> Void
    private static let programmaticNotification = Notification.Name("ScarecrowProgrammaticScroll")
    static func scrollProgrammatically(paneID: String, action: () -> Void) {
        NotificationCenter.default.post(name: programmaticNotification, object: paneID)
        action()
    }
    func makeNSView(context: Context) -> Anchor {
        let view = Anchor()
        view.paneID = paneID
        view.onProgrammaticScroll = onProgrammaticScroll
        view.onScroll = onScroll
        view.onViewportScroll = onViewportScroll
        view.preservePosition = preservePosition
        return view
    }
    func updateNSView(_ view: Anchor, context: Context) {
        view.paneID = paneID
        view.onProgrammaticScroll = onProgrammaticScroll
        view.onScroll = onScroll
        view.onViewportScroll = onViewportScroll
        view.preservePosition = preservePosition
        view.restoreReadingPositionAfterLayout()
    }
    /// Uses the actual document and clip bounds; lazy SwiftUI sentinel geometry can lag.
    static func isAtBottom(_ scroll: NSScrollView) -> Bool {
        let clip = scroll.contentView
        guard clip.bounds.height > 0, let document = scroll.documentView else { return true }
        let remaining = document.isFlipped
            ? clip.documentRect.maxY - clip.bounds.maxY
            : clip.bounds.minY - clip.documentRect.minY
        return remaining <= ScarecrowTranscriptFollow.bottomTolerance
    }
    static func owns(_ notification: Notification, scrollView: NSScrollView?) -> Bool {
        owns(sourceID: (notification.object as? NSScrollView).map(ObjectIdentifier.init), scrollView: scrollView)
    }
    static func owns(sourceID: ObjectIdentifier?, scrollView: NSScrollView?) -> Bool {
        guard let sourceID, let scrollView else { return false }
        return sourceID == ObjectIdentifier(scrollView)
    }
    static func isScrollKey(_ keyCode: UInt16) -> Bool {
        [123, 124, 125, 126, 115, 119, 116, 121, 49].contains(keyCode)
    }

    final class Anchor: NSView {
        var paneID = ""
        var onProgrammaticScroll: (() -> Void)?
        var onScroll: ((Bool) -> Void)?
        var onViewportScroll: ((Bool, Bool) -> Void)?
        var preservePosition = false
        private var readingOrigin: NSPoint?
        /// Where this anchor's own restore left the clip. A bounds notification at exactly this
        /// origin is the restore, however late it is delivered, and never owner input.
        private var restoredOrigin: NSPoint?
        private var inputDocumentRect: NSRect?
        private var inputViewportSize: NSSize?
        private var observations = Observations()
        private var liveScrolling = false
        private var inputGeneration = 0
        private var inputIsActive = false
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            observations = Observations()
            guard window != nil else { return }
            for (name, scrolling) in [(NSScrollView.willStartLiveScrollNotification, true),
                                      (NSScrollView.didLiveScrollNotification, true),
                                      (NSScrollView.didEndLiveScrollNotification, false)] {
                observations.tokens.append(NotificationCenter.default.addObserver(
                    forName: name, object: nil, queue: .main) { [weak self] note in
                        let sourceID = (note.object as? NSScrollView).map(ObjectIdentifier.init)
                        MainActor.assumeIsolated {
                            guard let self, ScarecrowScrollFollowObserver.owns(
                                sourceID: sourceID, scrollView: self.enclosingScrollView) else { return }
                            self.liveScrolling = scrolling
                            if scrolling { self.captureReadingPosition() }
                            self.reportScroll(scrolling || self.inputIsActive)
                        }
                    })
            }
            observations.tokens.append(NotificationCenter.default.addObserver(
                forName: ScarecrowScrollFollowObserver.programmaticNotification, object: nil, queue: .main) { [weak self] note in
                    let pane = note.object as? String
                    MainActor.assumeIsolated {
                        guard let self, pane == self.paneID else { return }
                        self.inputGeneration += 1
                        self.inputIsActive = false
                        self.liveScrolling = false
                        self.restoredOrigin = nil
                        self.onProgrammaticScroll?()
                    }
                })
            observations.inputMonitor = NSEvent.addLocalMonitorForEvents(matching: [.scrollWheel, .keyDown]) { [weak self] event in
                // Copy values before actor isolation; never transfer the NSEvent itself.
                let wheel = event.type == .scrollWheel
                let keyCode: UInt16 = wheel ? 0 : event.keyCode
                let location = event.locationInWindow
                let windowNumber = event.windowNumber
                MainActor.assumeIsolated {
                    guard let self, self.acceptsInput(wheel: wheel, keyCode: keyCode,
                                                     location: location, windowNumber: windowNumber) else { return }
                    self.noteUserInput()
                }
                return event
            }
            // Bounds changes include discrete wheels and keyboard scrolling, which
            // do not reliably issue live-scroll notifications. Appends and scrollTo
            // are ignored unless this pane has observed owner input.
            observations.tokens.append(NotificationCenter.default.addObserver(
                forName: NSView.boundsDidChangeNotification, object: nil, queue: .main) { [weak self] note in
                    let sourceID = (note.object as? NSClipView).map(ObjectIdentifier.init)
                    MainActor.assumeIsolated {
                        guard let self, let clip = self.enclosingScrollView?.contentView,
                              sourceID == ObjectIdentifier(clip),
                              self.inputIsActive || self.liveScrolling,
                              self.isOwnerMove(clip) else { return }
                        self.captureReadingPosition()
                        self.reportScroll(true)
                    }
                })
            enclosingScrollView?.contentView.postsBoundsChangedNotifications = true
        }
        private func captureReadingPosition() {
            guard let clip = enclosingScrollView?.contentView else { return }
            if restoredOrigin != clip.bounds.origin { restoredOrigin = nil }
            readingOrigin = clip.bounds.origin
            inputDocumentRect = clip.documentRect
            inputViewportSize = clip.bounds.size
        }
        /// Whether a clip bounds change seen while the owner is scrolling is the owner's move.
        /// This anchor's own restore and a pure resize (document or viewport changed, origin did
        /// not) are layout. An append can resize the document mid-gesture, so a move off the
        /// bottom still counts as input then; ignoring it would never pause follow.
        private func isOwnerMove(_ clip: NSClipView) -> Bool {
            let origin = clip.bounds.origin
            if let restored = restoredOrigin {
                if origin == restored { return false }
                restoredOrigin = nil
            }
            if clip.documentRect == inputDocumentRect, clip.bounds.size == inputViewportSize { return true }
            guard origin != readingOrigin, let scroll = enclosingScrollView else { return false }
            return !ScarecrowScrollFollowObserver.isAtBottom(scroll)
        }
        private func reportScroll(_ scrolling: Bool) {
            onScroll?(scrolling)
            if let scroll = enclosingScrollView {
                onViewportScroll?(scrolling, ScarecrowScrollFollowObserver.isAtBottom(scroll))
            }
        }
        /// Restore the numeric anchor after SwiftUI changes heights above the reader.
        /// This never scrolls following panes. Owner input supersedes a pending restore, and
        /// live-scroll ticks move the reading position without bumping `inputGeneration`, so the
        /// restore re-checks the input state and targets the position as it is when it runs.
        func restoreReadingPositionAfterLayout() {
            guard preservePosition, readingOrigin != nil else { return }
            let generation = inputGeneration
            DispatchQueue.main.async { [weak self] in
                guard let self, self.preservePosition, self.inputGeneration == generation,
                      !self.inputIsActive, !self.liveScrolling,
                      let origin = self.readingOrigin, let scroll = self.enclosingScrollView else { return }
                let clip = scroll.contentView
                scroll.documentView?.layoutSubtreeIfNeeded()
                let before = clip.bounds.origin
                clip.scroll(to: origin)
                scroll.reflectScrolledClipView(clip)
                if clip.bounds.origin != before { self.restoredOrigin = clip.bounds.origin }
            }
        }
        func acceptsInput(wheel: Bool, keyCode: UInt16, location: CGPoint, windowNumber: Int) -> Bool {
            guard let scroll = enclosingScrollView, scroll.window?.windowNumber == windowNumber else { return false }
            if wheel { return scroll.bounds.contains(scroll.convert(location, from: nil)) }
            guard ScarecrowScrollFollowObserver.isScrollKey(keyCode),
                  let responder = scroll.window?.firstResponder as? NSView,
                  responder === scroll || responder.isDescendant(of: scroll) else { return false }
            if let editor = responder as? NSTextView, editor.isEditable { return false }
            return true
        }
        func noteUserInput() {
            inputGeneration += 1
            let generation = inputGeneration
            inputIsActive = true
            captureReadingPosition()
            reportScroll(true)
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(250))
                guard let self, self.inputGeneration == generation else { return }
                self.inputIsActive = false
                self.reportScroll(self.liveScrolling)
            }
        }
    }
    private final class Observations {
        var tokens: [NSObjectProtocol] = []
        var inputMonitor: Any?
        deinit {
            tokens.forEach(NotificationCenter.default.removeObserver)
            if let inputMonitor { NSEvent.removeMonitor(inputMonitor) }
        }
    }
}
