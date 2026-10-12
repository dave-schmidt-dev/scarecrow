import CoreGraphics

/// Decides when the live transcript auto-scrolls to new lines.
///
/// Follow mode ends only when the owner scrolls (a live scroll that leaves the
/// bottom) and resumes when the bottom is visible again or the owner jumps to
/// latest. Layout changes caused by appended lines never end it, and neither
/// does our own programmatic scroll, so frequent updates cannot fight a reader.
public enum ScarecrowTranscriptFollow {
    /// Points past the viewport edge within which the sentinel still counts as the live edge.
    public static let bottomTolerance: CGFloat = 24

    /// Whether the 1pt sentinel after the last row is at (or near) the viewport bottom.
    public static func isAtBottom(sentinelMinY: CGFloat, viewportHeight: CGFloat) -> Bool {
        guard viewportHeight > 0 else { return true }
        return sentinelMinY < viewportHeight + bottomTolerance
    }

    /// The follow state after the bottom sentinel moved.
    public static func next(
        isFollowing: Bool,
        atBottom: Bool,
        userIsScrolling: Bool
    ) -> Bool {
        if atBottom { return isFollowing || userIsScrolling }
        return userIsScrolling ? false : isFollowing
    }
}
