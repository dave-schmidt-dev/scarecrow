import AppKit
import SwiftUI

/// Observes input and viewport changes belonging only to the enclosing scroll pane.
struct ScarecrowScrollFollowObserver: NSViewRepresentable {
    var paneID = ""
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
        return view
    }
    func updateNSView(_ view: Anchor, context: Context) {
        view.paneID = paneID
        view.onProgrammaticScroll = onProgrammaticScroll
        view.onScroll = onScroll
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
                            self.onScroll?(scrolling || self.inputIsActive)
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
                              sourceID == ObjectIdentifier(clip), self.inputIsActive || self.liveScrolling else { return }
                        self.onScroll?(true)
                    }
                })
            enclosingScrollView?.contentView.postsBoundsChangedNotifications = true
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
            onScroll?(true)
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(250))
                guard let self, self.inputGeneration == generation else { return }
                self.inputIsActive = false
                self.onScroll?(self.liveScrolling)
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
