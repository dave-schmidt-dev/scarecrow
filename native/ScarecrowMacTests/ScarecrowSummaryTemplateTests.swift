import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class FakeTemplateService: ScarecrowSummaryTemplateServing {
    var loadResult: Result<ScarecrowSummaryTemplateState, Error> =
        .success(.init(status: .unchanged, revision: 0, template: nil))
    var saveResults: [Result<ScarecrowSummaryTemplateState, Error>] = []
    var saves: [(String?, Int)] = []
    var hold = false
    var held: [() -> Void] = []

    func load(completion: @escaping Completion) {
        let result = loadResult
        hold ? held.append { completion(result) } : completion(result)
    }
    func save(template: String?, expectedRevision: Int, completion: @escaping Completion) {
        saves.append((template, expectedRevision))
        let result = saveResults.removeFirst()
        hold ? held.append { completion(result) } : completion(result)
    }
}

@MainActor
final class ScarecrowSummaryTemplateTests: XCTestCase {
    func testSaveSendsRevisionAndAdoptsNewRevision() {
        let service = FakeTemplateService()
        let model = ScarecrowSummaryTemplateViewModel(client: service)
        XCTAssertFalse(model.canSave)
        model.load()
        model.draft = "T {summary_guidance} {key_points_guidance}"
        XCTAssertTrue(model.canSave)
        service.saveResults = [.success(.init(status: .saved, revision: 1, template: model.draft))]
        model.save()
        XCTAssertEqual(service.saves.first?.0, "T {summary_guidance} {key_points_guidance}")
        XCTAssertEqual(service.saves.first?.1, 0)
        XCTAssertEqual(model.revision, 1)
        XCTAssertNil(model.validationMessage)
        XCTAssertFalse(model.canSave)
        XCTAssertTrue(model.canUseBuiltIn)
    }

    func testRecorderRejectionShowsInlineErrorAndKeepsDraftAndRevision() {
        let service = FakeTemplateService()
        let model = ScarecrowSummaryTemplateViewModel(client: service)
        model.load()
        model.draft = "{nope}"
        service.saveResults = [.success(.init(status: .rejected("template_unknown_variable"),
                                              revision: 0, template: nil))]
        model.save()
        XCTAssertEqual(model.validationMessage,
                       "Unknown variable. Use only {summary_guidance} and {key_points_guidance}.")
        XCTAssertEqual(model.draft, "{nope}")
        XCTAssertEqual(model.revision, 0)
        XCTAssertTrue(model.canSave)
    }

    func testStaleKeepsDraftAdoptsCurrentRevisionAndAllowsRetry() {
        let service = FakeTemplateService()
        let model = ScarecrowSummaryTemplateViewModel(client: service)
        model.load()
        model.draft = "mine {summary_guidance}"
        service.saveResults = [.success(.init(status: .stale, revision: 3, template: "theirs {summary_guidance}"))]
        model.save()
        XCTAssertEqual(model.draft, "mine {summary_guidance}")
        XCTAssertEqual(model.revision, 3)
        XCTAssertEqual(model.savedTemplate, "theirs {summary_guidance}")
        XCTAssertTrue(model.statusMessage.contains("changed elsewhere"))
        service.saveResults = [.success(.init(status: .saved, revision: 4, template: model.draft))]
        model.save()
        XCTAssertEqual(service.saves.last?.1, 3)
        XCTAssertEqual(model.revision, 4)
    }

    func testBuiltInResetAndTransportFailureAreReported() {
        let service = FakeTemplateService()
        service.loadResult = .success(.init(status: .unchanged, revision: 2, template: "x {summary_guidance}"))
        let model = ScarecrowSummaryTemplateViewModel(client: service)
        model.load()
        XCTAssertEqual(model.draft, "x {summary_guidance}")
        service.saveResults = [.success(.init(status: .saved, revision: 3, template: nil))]
        model.useBuiltIn()
        XCTAssertNil(service.saves.last?.0)
        XCTAssertEqual(model.draft, "")
        model.draft = "y {summary_guidance}"
        service.saveResults = [.failure(ScarecrowBridgeClientError.invalidFrame)]
        model.save()
        XCTAssertTrue(model.statusMessage.hasPrefix("Template could not be loaded or saved."))
        XCTAssertFalse(model.isBusy)
    }

    func testDraftEditedDuringLoadOrResetIsKeptAndConflictShown() {
        let service = FakeTemplateService()
        service.loadResult = .success(.init(status: .unchanged, revision: 2, template: "x {summary_guidance}"))
        let model = ScarecrowSummaryTemplateViewModel(client: service)
        service.hold = true
        model.load()
        model.draft = "typed {summary_guidance}"
        service.held.removeFirst()()
        XCTAssertEqual(model.draft, "typed {summary_guidance}")
        XCTAssertEqual(model.revision, 2)
        XCTAssertEqual(model.savedTemplate, "x {summary_guidance}")
        XCTAssertTrue(model.statusMessage.contains("Your edit was kept"))
        XCTAssertTrue(model.canSave)

        service.saveResults = [.success(.init(status: .saved, revision: 3, template: nil))]
        model.useBuiltIn()
        model.draft = "again {summary_guidance}"
        service.held.removeFirst()()
        XCTAssertEqual(model.draft, "again {summary_guidance}")
        XCTAssertEqual(model.revision, 3)
        XCTAssertNil(model.savedTemplate)
        XCTAssertTrue(model.statusMessage.contains("Your edit was kept"))

        service.hold = false
        model.draft = ""
        model.load()
        XCTAssertEqual(model.draft, "x {summary_guidance}")
    }

    func testWireDecodeRejectsMalformedTemplateState() throws {
        let ok: [String: Any] = ["summary_template": ["status": "rejected",
            "code": "template_blank", "revision": 1, "template": NSNull()]]
        XCTAssertEqual(try ScarecrowBridgeSummaryTemplateClient.decode(ok).status, .rejected("template_blank"))
        for bad: [String: Any] in [
            [:], ["summary_template": ["status": "bogus", "revision": 1]],
            ["summary_template": ["status": "rejected", "code": "other", "revision": 1]],
            ["summary_template": ["status": "saved", "revision": -1]],
        ] {
            XCTAssertThrowsError(try ScarecrowBridgeSummaryTemplateClient.decode(bad))
        }
    }
}
