import XCTest
@testable import ScarecrowShared

final class ScarecrowHexTests: XCTestCase {
    func testAcceptsExactlySixtyFourLowercaseHexDigits() {
        XCTAssertTrue(ScarecrowHex.isLowercaseSHA256(String(repeating: "a", count: 64)))
        XCTAssertTrue(ScarecrowHex.isLowercaseSHA256(String(repeating: "0123456789abcdef", count: 4)))
    }

    func testRejectsUppercaseOtherLengthsAndNonHex() {
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(String(repeating: "A", count: 64)))
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(String(repeating: "a", count: 63)))
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(String(repeating: "a", count: 65)))
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(String(repeating: "g", count: 64)))
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(""))
        // 64 grapheme clusters but not 64 hex digits: the last "a" carries a combining accent.
        XCTAssertFalse(ScarecrowHex.isLowercaseSHA256(String(repeating: "a", count: 63) + "a\u{301}"))
    }
}
