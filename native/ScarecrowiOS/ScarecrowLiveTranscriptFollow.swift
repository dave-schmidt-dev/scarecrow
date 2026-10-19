import CoreGraphics

/// Decides when the iPhone live transcript scrolls to new text. Matches the Mac
/// `ScarecrowTranscriptFollow` policy: following ends only when the reader scrolls
/// away from the live edge, and resumes when they scroll back to it or tap Jump to
/// latest. Growth from appended text never ends it, so updates cannot fight a reader.
public struct ScarecrowLiveTranscriptFollow: Equatable, Sendable {
    /// Points short of the content end that still count as the live edge.
    public static let bottomTolerance: CGFloat = 24

    public private(set) var isFollowing = true
    /// True while the reader's finger drives the scroll view (dragging or decelerating).
    public private(set) var userIsScrolling = false

    public init() {}

    /// Whether the end of the content is within the visible rect, give or take the tolerance.
    public static func isAtLiveEdge(contentHeight: CGFloat, visibleMaxY: CGFloat) -> Bool {
        contentHeight - visibleMaxY <= bottomTolerance
    }

    public mutating func scrollInteractionChanged(userIsScrolling: Bool) {
        self.userIsScrolling = userIsScrolling
    }

    public mutating func liveEdgeChanged(atLiveEdge: Bool) {
        if atLiveEdge {
            isFollowing = isFollowing || userIsScrolling
        } else if userIsScrolling {
            isFollowing = false
        }
    }

    /// Called on every transcript change; returns whether to scroll to the end. An emptied
    /// transcript is a new capture, which starts at the live edge.
    public mutating func transcriptChanged(isEmpty: Bool) -> Bool {
        if isEmpty { isFollowing = true }
        return isFollowing
    }

    /// Jump to latest: follow again; the view then scrolls to the end.
    public mutating func jumpToLatest() { isFollowing = true }
}
