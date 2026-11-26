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
    var qualifications = 0
    var qualificationFailure = false
    var assetToInspect: ScarecrowGGUFAsset?
    var pending: (@MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void)?
    var delayed = false
    func snapshot(completion: @escaping Completion) -> Cancel {
        completion(.success(selection)); return {}
    }
    func inspect(path: String,
                 completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel {
        if delayed { pending = completion } else { completion(.success(assetToInspect ?? asset)) }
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
    func qualifyAndSave(asset: ScarecrowGGUFAsset, expectedRevision: Int,
                        progress: @escaping @MainActor (String) -> Void,
                        completion: @escaping Completion) -> Cancel {
        qualifications += 1
        progress("Synthetic candidate verification")
        guard !qualificationFailure, expectedRevision == selection.revision else {
            completion(.failure(NSError(domain: "synthetic-qualification", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Candidate verification failed"])))
            return {}
        }
        let receipt = ScarecrowGGUFLoadReceipt(ownerID: "synthetic-owner",
            assetSHA256: asset.sha256, runtime: "fixture", synthetic: true)
        selection = ScarecrowGGUFSelection(revision: selection.revision + 1,
            asset: asset, receipt: receipt, invalidated: false)
        completion(.success(selection))
        return {}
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

    @MainActor
    func testFilePickerCancelPreservesPathAndChoice() {
        let service = SyntheticSelectionService()
        service.selection = ScarecrowGGUFSelection(revision: 2, asset: service.asset,
            receipt: nil, invalidated: false)
        let observation = ScarecrowComponentClient { _, completion in
            completion(.success(ScarecrowComponentObservation(role: .summarization, state: .unknown,
                observedAt: Date(), source: "synthetic"))); return {}
        }
        var pickerHandler: (@MainActor (URL?) -> Void)?
        let model = ScarecrowModelsViewModel(
            client: observation,
            selectionClient: service
        )
        model.ggufPath = service.asset.path
        model.reloadSelection()
        XCTAssertTrue(model.canChooseGGUF)

        model.chooseGGUF { handler in pickerHandler = handler }
        XCTAssertNotNil(pickerHandler)

        // Cancel simulated (nil URL)
        pickerHandler?(nil)
        XCTAssertEqual(model.ggufPath, service.asset.path)
        XCTAssertEqual(model.selectedGGUF?.asset, service.asset)
        XCTAssertNil(model.inspectedGGUF)

        // Choose valid file URL
        let candidate = ScarecrowGGUFAsset(path: "/synthetic/candidate.gguf",
            sha256: String(repeating: "b", count: 64), sizeBytes: 256,
            architecture: "llama", name: "candidate", quantization: nil, license: nil)
        service.assetToInspect = candidate
        let chosenURL = URL(fileURLWithPath: candidate.path)
        pickerHandler?(chosenURL)
        XCTAssertEqual(model.ggufPath, candidate.path)
        XCTAssertEqual(model.inspectedGGUF?.path, candidate.path)
        XCTAssertEqual(model.inspectedGGUF?.sha256, candidate.sha256)

        // Verify digest matches chosen file and saving requires CAS
        model.qualifyAndSaveGGUF()
        XCTAssertEqual(service.qualifications, 1)
        XCTAssertTrue(model.selectedGGUF?.loadVerified ?? false)
        XCTAssertEqual(model.selectedGGUF?.asset?.sha256, candidate.sha256)
        XCTAssertEqual(model.selectedGGUF?.asset?.path, chosenURL.path)
    }

    @MainActor
    func testFailedCandidateQualificationPreservesSavedSelection() {
        let service = SyntheticSelectionService()
        service.selection = ScarecrowGGUFSelection(revision: 4, asset: service.asset,
            receipt: nil, invalidated: false)
        service.qualificationFailure = true
        let observation = ScarecrowComponentClient { _, completion in
            completion(.success(ScarecrowComponentObservation(role: .summarization, state: .unknown,
                observedAt: Date(), source: "synthetic"))); return {}
        }
        let model = ScarecrowModelsViewModel(client: observation, selectionClient: service)
        model.reloadSelection()
        let original = model.selectedGGUF
        let candidate = ScarecrowGGUFAsset(path: "/synthetic/candidate.gguf",
            sha256: String(repeating: "b", count: 64), sizeBytes: 256,
            architecture: "gemma4", name: "candidate", quantization: nil, license: nil)
        service.assetToInspect = candidate
        model.ggufPath = candidate.path
        model.inspectGGUF(path: candidate.path)
        XCTAssertEqual(model.inspectedGGUF, candidate)
        XCTAssertTrue(model.canQualifyGGUF)

        model.qualifyAndSaveGGUF()

        XCTAssertEqual(service.qualifications, 1)
        XCTAssertEqual(model.selectedGGUF, original)
        XCTAssertEqual(model.ggufPath, candidate.path)
        XCTAssertEqual(model.selectionProgress, "Candidate verification failed")
    }
}
