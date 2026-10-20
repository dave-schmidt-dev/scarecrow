import Foundation

/// Digest-shape checks shared by the wire types that carry a SHA-256 as text.
public enum ScarecrowHex {
    /// True for exactly 64 lowercase ASCII hex digits, the form the recorder writes a SHA-256 in.
    /// Uppercase digits and any other length are rejected.
    public static func isLowercaseSHA256(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy { ($0 >= 48 && $0 <= 57) || ($0 >= 97 && $0 <= 102) }
    }
}
