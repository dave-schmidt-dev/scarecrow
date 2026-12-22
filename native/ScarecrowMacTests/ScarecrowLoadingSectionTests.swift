@testable import ScarecrowMac
import SwiftUI
import XCTest

/// Hosted checks that sections which start empty still load, and take no space until they have content.
@MainActor
final class ScarecrowLoadingSectionTests: XCTestCase {
    private final class AgendaService: ScarecrowSavedAgendaService {
        var isSupported = true
        var requested: [String] = []

        func load(address: String) async throws -> ScarecrowSavedAgenda {
            requested.append(address)
            return .init(present: true, coverageAvailable: true, items: [.init(id: "a1", text: "Budget")])
        }
    }

    /// Hosts one section and waits for its content to be drawn.
    private func assertLoadsFromEmpty(_ section: some View, line: UInt = #line) async {
        let host = NSHostingView(rootView: VStack(spacing: 0) { section }.frame(width: 400))
        let window = NSWindow(contentRect: .init(x: 0, y: 0, width: 400, height: 300),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        host.layoutSubtreeIfNeeded()
        for _ in 0..<200 where host.fittingSize.height == 0 {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertGreaterThan(host.fittingSize.height, 20, "the loaded section is drawn", line: line)
        window.contentView = nil
    }

    func testEmptySectionTakesNoSpace() {
        let model = ScarecrowSavedAgendaModel(address: "a", service: AgendaService(), isSupported: true)
        let host = NSHostingView(rootView: VStack(spacing: 0) {
            ScarecrowLoadingSection(context: "a|1") {} content: { ScarecrowSavedAgendaView(model: model) { _ in } }
        }.frame(width: 400))
        host.layoutSubtreeIfNeeded()
        XCTAssertEqual(host.fittingSize.height, 0)
    }

    func testSavedAgendaLoadsAlthoughItStartsEmpty() async {
        let service = AgendaService()
        let model = ScarecrowSavedAgendaModel(address: "a", service: service, isSupported: true)
        await assertLoadsFromEmpty(ScarecrowLoadingSection(context: "a|1") { await model.load() } content: {
            ScarecrowSavedAgendaView(model: model) { _ in }
        })
        XCTAssertEqual(service.requested, ["a"])
    }

    func testConnectedRecordingsLoadAlthoughTheyStartEmpty() async throws {
        let service = FakePriorContextService()
        service.links = [ScarecrowPriorContextLink(
            targetKey: "rk:" + String(repeating: "d", count: 64), state: .confirmed,
            title: "Planning", date: "2026-12-01", address: "2026-12-01_09-00-00")]
        let suite = "ScarecrowLoadingSectionTests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let model = ScarecrowRecordingLinksModel(
            address: "current", service: service, isSupported: true, defaults: defaults)
        await assertLoadsFromEmpty(ScarecrowLoadingSection(context: "current|1") { await model.load() } content: {
            ScarecrowRecordingLinksView(model: model)
        })
        XCTAssertEqual(model.confirmed.count, 1)
    }
}
