import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class SyntheticSelectionService: ScarecrowGGUFSelectionServing {
    let asset = ScarecrowGGUFAsset(path: "/synthetic/model.gguf",
        sha256: String(repeating: "a", count: 64), sizeBytes: 128,
        architecture: "gemma4", name: nil, quantization: nil, license: nil)
    var selection = ScarecrowGGUFSelection(revision: 0, asset: nil, receipt: nil, invalidated: false)
    var saves = 0
    var pending: (@MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void)?
    var delayed = false
    func snapshot(completion: @escaping Completion) -> Cancel {
        completion(.success(selection)); return {}
    }
    func inspect(path: String,
                 completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel {
        if delayed { pending = completion } else { completion(.success(asset)) }
        return {}
    }
    func save(asset: ScarecrowGGUFAsset, expectedRevision: Int,
              completion: @escaping Completion) -> Cancel {
        guard expectedRevision == selection.revision else {
            completion(.failure(NSError(domain: "synthetic-stale", code: 1))); return {}
        }
        saves += 1
        selection = ScarecrowGGUFSelection(revision: selection.revision + 1,
            asset: asset, receipt: nil, invalidated: false)
        completion(.success(selection)); return {}
    }
    func verify(selection: ScarecrowGGUFSelection,
                progress: @escaping @MainActor (String) -> Void,
                completion: @escaping Completion) -> Cancel {
        progress("Synthetic owner progress")
        self.selection = ScarecrowGGUFSelection(revision: selection.revision + 1,
            asset: asset, receipt: ScarecrowGGUFLoadReceipt(ownerID: "synthetic-owner",
                assetSHA256: asset.sha256, runtime: "fixture", synthetic: true), invalidated: false)
        completion(.success(self.selection)); return {}
    }
}

final class ScarecrowComponentSelectionTests: XCTestCase {
    @MainActor
    func testInspectionSaveAndSyntheticReceiptRemainDistinct() {
        let service = SyntheticSelectionService()
        let observation = ScarecrowComponentClient { role, completion in
            completion(.success(ScarecrowComponentObservation(role: role, state: .unknown,
                observedAt: Date(), source: "synthetic"))); return {}
        }
        let model = ScarecrowModelsViewModel(client: observation, selectionClient: service)
        model.reloadSelection()
        model.inspectGGUF(path: service.asset.path)
        XCTAssertNil(model.selectedGGUF?.asset)
        XCTAssertNil(model.inspectedGGUF?.license)
        model.saveGGUF()
        XCTAssertFalse(model.selectedGGUF?.loadVerified ?? true)
        XCTAssertEqual(service.saves, 1)
        let admitted = model.selectedGGUF
        model.verifyGGUF()
        XCTAssertTrue(model.selectedGGUF?.loadVerified ?? false)
        XCTAssertTrue(model.selectedGGUF?.receipt?.synthetic ?? false)
        XCTAssertEqual(model.selectionProgress, "Synthetic owner receipt")
        XCTAssertNil(admitted?.receipt)
        XCTAssertTrue(model.rows.allSatisfy { $0.loadedIdentity == nil })
    }

    @MainActor
    func testTimeoutFencesLateInspectionAndBoundsSlot() {
        let service = SyntheticSelectionService()
        service.delayed = true
        var deadline: (@MainActor () -> Void)?
        let observation = ScarecrowComponentClient { _, _ in {} }
        let model = ScarecrowModelsViewModel(client: observation, selectionClient: service,
            schedule: { _, action in deadline = action; return {} })
        model.inspectGGUF(path: service.asset.path)
        XCTAssertTrue(model.selectionBusy)
        deadline?()
        XCTAssertFalse(model.selectionBusy)
        XCTAssertFalse(model.canSelectGGUF)
        model.inspectGGUF(path: service.asset.path)
        service.pending?(.success(service.asset))
        XCTAssertNil(model.inspectedGGUF)
        XCTAssertTrue(model.canSelectGGUF)
    }

    func testMalformedReceiptAndChangedSelectionFailClosed() {
        let asset = ScarecrowGGUFAsset(path: "/synthetic.gguf",
            sha256: String(repeating: "a", count: 64), sizeBytes: 1,
            architecture: "gemma4", name: nil, quantization: nil, license: nil)
        let receipt = ScarecrowGGUFLoadReceipt(ownerID: "synthetic", assetSHA256: "wrong",
                                              runtime: "fixture", synthetic: true)
        XCTAssertFalse(ScarecrowGGUFSelection(revision: 1, asset: asset,
            receipt: receipt, invalidated: false).loadVerified)
        XCTAssertFalse(ScarecrowGGUFSelection(revision: 2, asset: asset,
            receipt: nil, invalidated: true).loadVerified)
    }
}
