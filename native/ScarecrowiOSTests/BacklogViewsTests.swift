import SwiftUI
import XCTest

fileprivate extension View {
    /// Primitives (`Text`, `Button`, ...) declare `Body == Never` and trap at
    /// runtime if `body` is touched, so the type check has to happen before the
    /// access rather than inside a `try?`.
    var probeBody: Any? { Body.self == Never.self ? nil : body }
}

/// Reflection over a constructed view value, which is how this file observes
/// what the backlog screen offers without a UI test target.
///
/// `.accessibilityIdentifier` wraps its view in
/// `ModifiedContent<_, AccessibilityAttachmentModifier>` and stores the string
/// inside the modifier, so a `Mirror` walk finds it — and stops finding it the
/// moment the modifier is deleted, which is what gives the assertions below
/// their teeth.
private enum ViewProbe {
    /// 60, chosen by measurement rather than taste: the deepest identifier here
    /// (`backlog-transfer` and its two neighbours, under a `List` and a
    /// `Section`) first appears between 20 and 40, and the set stops growing
    /// after that — 40, 60 and 120 all return the same six in the populated
    /// state.  The margin is nearly free and the ceiling is not: the walk costs
    /// ~0.0s at 60 and ~8.5s at 120, because it descends into Combine
    /// publishers hanging off the observed object.
    ///
    /// Deliberately not asserted on.  A test that failed on reaching the cap
    /// would be red for every one of those publisher paths while the view was
    /// perfectly fine.
    static let cap = 60

    static func reachableStrings(_ value: Any) -> Set<String> {
        var found = Set<String>()
        walk(value, depth: 0, into: &found)
        return found
    }

    private static func walk(_ value: Any, depth: Int, into found: inout Set<String>) {
        guard depth <= cap else { return }
        if let string = value as? String {
            found.insert(string)
            return
        }
        if let view = value as? any View, let body = view.probeBody {
            walk(body, depth: depth + 1, into: &found)
        }
        for child in Mirror(reflecting: value).children {
            walk(child.value, depth: depth + 1, into: &found)
        }
    }
}

/// What the backlog screen offers, and — the half that carries the safety — what
/// it refuses to offer in a state that cannot support it.
///
/// **`BacklogAccessibilityID.delete` is not covered here, and that is a
/// measured absence rather than an oversight.** It sits inside a `ForEach`
/// content closure, which this walk cannot call. The `ForEach` itself is
/// reached and reflected normally — an identifier attached to it is found, and
/// so is the `data` its rows would be built from. It gets that far and no
/// further. `ForEach` declares
/// `Body == Never`, so there is no body to descend into, and its only route to
/// a row is the `content` child — which `Mirror` hands back as a closure
/// value, not a view. Nothing here can call it, so the row is never built and
/// none of its identifiers exist to be found. The row type is even fully known
/// statically (`(String) -> ModifiedContent<Text, AccessibilityAttachmentModifier>`)
/// and still unreachable, because it exists only as a function's return type.
///
/// The wall is *not* `.swipeActions`. Action builders materialise into the
/// modifier and reflect perfectly well — pinned below. The wall is the
/// `ForEach`, and it stands in front of every row on this screen.
///
/// So an "absent for a non-deletable row" assertion written here would have
/// passed because the walk never reached the row, not because the button was
/// withheld — a green test standing guard over nothing. That withholding is
/// pinned instead by `CatalogEntry.isDeletable` in `BacklogViewModelTests`,
/// which is reached by ordinary calls. If a future SwiftUI starts materialising
/// `ForEach` content, the reach test below turns red; that is the signal to
/// bring the delete pair up here.
@MainActor
final class BacklogViewsTests: XCTestCase {
    private let root = URL(fileURLWithPath: "/tmp/backlog-views")

    private final class FakeSource: SessionCatalogSource, @unchecked Sendable {
        var catalogs: [SessionCatalog] = []
        var outcomes: [DeletionOutcome] = []

        func catalog(protectedDataAvailable: Bool, interrupted: Set<String>) async -> SessionCatalog {
            catalogs.first ?? SessionCatalog(entries: [], root: .listed)
        }

        func delete(
            sessionID: String, protectedDataAvailable: Bool, confirmingLossOfOnlyCopy: Bool
        ) async -> DeletionOutcome {
            outcomes.first ?? .deleted(sessionID: sessionID, reclaimedBytes: 0)
        }
    }

    private func entry(
        _ id: String, _ standing: SessionStanding = .waiting(failures: 0, setAside: false)
    ) -> CatalogEntry {
        CatalogEntry(sessionID: id, directory: root.appendingPathComponent(id), standing: standing)
    }

    private func identifiers(_ backlog: BacklogViewModel) -> Set<String> {
        ViewProbe.reachableStrings(BacklogView(backlog: backlog, interrupted: []))
            .filter { $0.hasPrefix("backlog-") }
    }

    // MARK: - the states, each built through the source rather than assigned

    /// Sessions waiting, an orphan, a live transfer with a metered quote and a
    /// spend, and a notice left by a refused delete.
    private func everythingHappening() async -> BacklogViewModel {
        let source = FakeSource()
        source.catalogs = [SessionCatalog(
            entries: [entry("a")],
            root: .listed,
            orphaned: [OrphanedRow(
                sessionID: "orphan", residentBytes: 10, lastReason: "not on the Mac", recourse: nil
            )]
        )]
        source.outcomes = [.refused("This session is recording right now.")]
        let backlog = BacklogViewModel(source: source, protectedDataReader: { true })
        await backlog.refresh()
        await backlog.requestDelete(entry("a"))
        let activity = TransferActivity()
        activity.record(UploadProgress.uploadingChunk(n: 0, of: 3, sessionID: "a"))
        activity.record(UploadProgress.projectedRemainingBytes(1000, sessionID: "a"))
        activity.record(UploadProgress.cellularBytes(2048))
        await backlog.absorb(activity)
        return backlog
    }

    /// The phone was read and holds nothing.
    private func nothingStored() async -> BacklogViewModel {
        let source = FakeSource()
        source.catalogs = [SessionCatalog(entries: [], root: .listed)]
        let backlog = BacklogViewModel(source: source, protectedDataReader: { true })
        await backlog.refresh()
        return backlog
    }

    /// The phone could not be read. Entries are empty here too — which is the
    /// whole point, because "empty" and "unreadable" arrive at the same list.
    private func couldNotBeRead() async -> BacklogViewModel {
        let backlog = BacklogViewModel(source: nil, protectedDataReader: { true })
        await backlog.refresh()
        return backlog
    }

    // MARK: -

    func testEveryIdentifierIsAttachedInTheStateThatOffersIt() async {
        let happening = identifiers(await everythingHappening())
        let empty = identifiers(await nothingStored())
        let unreadable = identifiers(await couldNotBeRead())

        for (id, found, state) in [
            (BacklogAccessibilityID.list, happening, "a populated backlog"),
            (BacklogAccessibilityID.notice, happening, "a refused delete"),
            (BacklogAccessibilityID.orphans, happening, "a session orphaned in iCloud"),
            (BacklogAccessibilityID.transfer, happening, "a running transfer"),
            (BacklogAccessibilityID.quote, happening, "a metered estimate"),
            (BacklogAccessibilityID.spent, happening, "metered bytes already spent"),
            (BacklogAccessibilityID.empty, empty, "a phone holding nothing"),
            (BacklogAccessibilityID.condition, unreadable, "a phone that could not be read"),
        ] {
            XCTAssertTrue(
                found.contains(id),
                "\(id) is not attached to anything the screen shows for \(state)"
            )
        }
    }

    /// The absences, which is where the screen's honesty lives.
    func testNothingIsOfferedInAStateThatCannotSupportIt() async {
        let happening = identifiers(await everythingHappening())
        let empty = identifiers(await nothingStored())
        let unreadable = identifiers(await couldNotBeRead())

        // The one worth the most.  A phone that could not be read has no
        // entries, so the naive test `entries.isEmpty` is satisfied — and
        // "Nothing is waiting" printed over an unreadable phone is a claim
        // about sessions nobody looked at, not a report.  The screen guards it
        // with `condition == nil`; this is what holds that guard in place.
        XCTAssertFalse(
            unreadable.contains(BacklogAccessibilityID.empty),
            "\"Nothing is waiting\" was shown for a phone that could not be read, "
                + "which states as fact the one thing that was never checked"
        )
        XCTAssertTrue(
            unreadable.contains(BacklogAccessibilityID.condition),
            "the unreadable phone showed no condition either, so the screen said nothing at all"
        )

        XCTAssertFalse(
            empty.contains(BacklogAccessibilityID.condition),
            "a condition was shown for a phone that was read successfully"
        )
        XCTAssertFalse(
            happening.contains(BacklogAccessibilityID.empty),
            "\"Nothing is waiting\" was shown alongside sessions that are waiting"
        )

        // Nothing has transferred and nothing has failed, so the screen says
        // neither.  A phone at rest showing "0 bytes used on mobile data" reads
        // as a measurement of a metered transfer rather than the absence of one.
        for id in [
            BacklogAccessibilityID.transfer,
            BacklogAccessibilityID.quote,
            BacklogAccessibilityID.spent,
            BacklogAccessibilityID.notice,
            BacklogAccessibilityID.orphans,
        ] {
            XCTAssertFalse(
                empty.contains(id),
                "\(id) was shown for a phone that has nothing stored and nothing transferring"
            )
        }
    }
    // MARK: - the instrument itself

    /// Pins how far the walk reaches, because every claim the doc comment makes
    /// about what is *not* covered rests on it.
    ///
    /// The two halves are one test on purpose. The absence assertion is only
    /// evidence because the presence assertion above it shows the same walk
    /// finding the same kind of identifier attached the same way — without that,
    /// `XCTAssertFalse` here would be green for free.
    ///
    /// A failure is not the screen breaking. It means the reach changed and the
    /// blindness recorded above is now false: go add the assertions it excused.
    func testTheProbeSeesActionBuildersButNotForEachContent() {
        let builder = Text("row").swipeActions(edge: .trailing) {
            Button("Delete") {}.accessibilityIdentifier("probe-in-a-builder")
        }
        XCTAssertTrue(
            ViewProbe.reachableStrings(builder).contains("probe-in-a-builder"),
            "an action builder's content is materialised, so it should be reachable"
        )

        // The controlled pair: same `ForEach`, same modifier, the only
        // difference being which side of the content closure it sits on.
        // Comparing a `ForEach` against some other shape would leave the
        // absence explainable by the shape rather than by the closure.
        let tagged = ForEach(["one"], id: \.self) { _ in Text("row") }
            .accessibilityIdentifier("probe-on-the-foreach")
        XCTAssertTrue(
            ViewProbe.reachableStrings(tagged).contains("probe-on-the-foreach"),
            "the walk does reach the ForEach itself; it is not opaque"
        )

        let rows = ForEach(["one"], id: \.self) { _ in
            Text("row").accessibilityIdentifier("probe-in-a-foreach")
        }
        XCTAssertFalse(
            ViewProbe.reachableStrings(rows).contains("probe-in-a-foreach"),
            "ForEach stores an uncalled closure, so its rows should be unreachable"
        )

        // Sharper still: the walk descends far enough to read the `data` the
        // rows would have been built from, and stops only at the closure.
        let carrying = ForEach(["probe-in-the-data"], id: \.self) { Text($0) }
        XCTAssertTrue(
            ViewProbe.reachableStrings(carrying).contains("probe-in-the-data"),
            "ForEach's data is reflected; the closure is the only thing that is not"
        )
    }

}
