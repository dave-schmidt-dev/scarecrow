import XCTest

/// The decision that stands between the app and a crash.
///
/// `CKContainer(identifier:)` with an id the entitlements do not carry crashes
/// at `__allocating_init` -- measured, not assumed.  Every case below is a value
/// that must resolve to "no container" rather than being handed to that call.
final class CloudKitAvailabilityTests: XCTestCase {
    private func identifier(_ value: Any?) -> String? {
        CloudKitAvailability.containerIdentifier { key in
            key == CloudKitAvailability.containerKey ? value : nil
        }
    }

    func test_a_configured_container_is_used() {
        XCTAssertEqual(identifier("iCloud.com.zerodelta.scarecrow"), "iCloud.com.zerodelta.scarecrow")
    }

    func test_no_key_at_all_means_no_container() {
        XCTAssertNil(identifier(nil))
    }

    /// The case a build produces on its own.  `INFOPLIST_KEY_X = ""` and an
    /// unsubstituted `$(VAR)` both leave a key that is present and blank, which
    /// `as? String` accepts happily -- so "the key is there" is not the question
    /// to ask, and asking it is how the crash gets reached.
    func test_a_present_but_blank_value_is_the_absence_of_a_container() {
        XCTAssertNil(identifier(""))
        XCTAssertNil(identifier("   "))
        XCTAssertNil(identifier("\n\t "))
    }

    func test_a_value_of_the_wrong_type_is_not_coerced_into_one() {
        XCTAssertNil(identifier(42))
        XCTAssertNil(identifier(["iCloud.com.zerodelta.scarecrow"]))
    }

    func test_surrounding_whitespace_is_trimmed_rather_than_sent_as_part_of_the_id() {
        XCTAssertEqual(identifier("  iCloud.com.zerodelta.scarecrow\n"), "iCloud.com.zerodelta.scarecrow")
    }

    /// The lookup is asked for one key and must not answer from another.
    func test_the_answer_comes_from_the_documented_key() {
        let found = CloudKitAvailability.containerIdentifier { key in
            key == "SomeOtherKey" ? "iCloud.wrong" : nil
        }
        XCTAssertNil(found)
    }
}

/// The cached path cost, driven without an `NWPath` -- a type no test can build.
final class NetworkCostTests: XCTestCase {
    func test_an_unknown_path_is_assumed_to_cost_money() {
        XCTAssertTrue(
            NetworkCost().isExpensive,
            """
            Before any update the app does not know what it is on. Assuming Wi-Fi \
            under-counts cellular bytes, and an under-count is invisible: the user \
            sees a smaller number with no way to tell it is wrong.
            """
        )
    }

    func test_the_cached_answer_follows_the_last_update() {
        let cost = NetworkCost()
        cost.update(isExpensive: false)
        XCTAssertFalse(cost.isExpensive)
        cost.update(isExpensive: true)
        XCTAssertTrue(cost.isExpensive)
    }

    /// `start()` documents itself as idempotent, and the second call leaves
    /// through an early return that has to put the lock back on its way out.
    ///
    /// Dropping that unlock does not fail here and does not crash: `start()`
    /// returns perfectly happily, and it is the *next* reader that blocks
    /// forever -- in production, the uploader asking mid-transfer. So the
    /// assertion is that a read still completes, and it is made from another
    /// queue on purpose. Asked on this thread it would take the whole suite
    /// down with it rather than failing, and a hang is not a verdict.
    func test_starting_twice_leaves_the_lock_released() {
        let cost = NetworkCost()
        let queue = DispatchQueue(label: "scarecrow.netcost.test")
        cost.start(queue: queue)
        cost.start(queue: queue)

        let read = expectation(description: "a reader got an answer back")
        DispatchQueue.global().async {
            _ = cost.isExpensive
            read.fulfill()
        }
        wait(for: [read], timeout: 2)
    }
}
