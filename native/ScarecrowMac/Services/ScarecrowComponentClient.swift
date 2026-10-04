import Foundation

/// Standalone injected seam. No bridge, daemon connection, cache scan, or inference.
/// Probe implementations must return immediately and deliver bounded metadata later.
@MainActor
protocol ScarecrowComponentServing {
    typealias Completion = @MainActor (Result<ScarecrowComponentObservation, Error>) -> Void
    typealias Cancel = @MainActor () -> Void
    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel
}

@MainActor
final class ScarecrowComponentClient: ScarecrowComponentServing {
    typealias Probe = @MainActor (ScarecrowComponentRole, @escaping Completion) -> Cancel
    private let probe: Probe

    init(probe: @escaping Probe) { self.probe = probe }

    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel {
        probe(role, completion)
    }
}

/// Selection transport references assets; only canonical owner receipts prove loading.
@MainActor
protocol ScarecrowGGUFSelectionServing {
    typealias Cancel = ScarecrowComponentServing.Cancel
    typealias Completion = @MainActor (Result<ScarecrowGGUFSelection, Error>) -> Void
    func observeReconnect(_ action: @escaping @MainActor () -> Void) -> Cancel
    func snapshot(completion: @escaping Completion) -> Cancel
    func inspect(path: String,
                 completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel
    func save(asset: ScarecrowGGUFAsset, expectedRevision: Int,
              completion: @escaping Completion) -> Cancel
    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel
    /// Must dispatch on the injected processing owner, report progress, and persist its receipt.
    func verify(selection: ScarecrowGGUFSelection,
                progress: @escaping @MainActor (String) -> Void,
                completion: @escaping Completion) -> Cancel
}


extension ScarecrowGGUFSelectionServing {
    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        completion(.failure(NSError(domain: "ScarecrowComponent", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "Clearing references is unavailable"])))
        return {}
    }
    func observeReconnect(_ action: @escaping @MainActor () -> Void) -> Cancel { {} }
}
