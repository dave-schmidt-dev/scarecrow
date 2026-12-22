import Combine
import Foundation

/// Read-only agenda results for one saved recording.
///
/// A reply is accepted only when the recording, support state and request generation
/// that started it are still current, so a late reply for a previous recording never shows.
@MainActor
public final class ScarecrowSavedAgendaModel: ObservableObject {
    /// Where the first or latest load stands.
    public enum Phase: Equatable {
        case idle
        case loading
        case loaded(ScarecrowSavedAgenda)
        case failed
    }

    @Published public private(set) var phase: Phase = .idle
    public private(set) var address: String
    public private(set) var isSupported: Bool

    private let service: ScarecrowSavedAgendaService
    private var generation = 0

    public init(address: String, service: ScarecrowSavedAgendaService, isSupported: Bool) {
        self.address = address
        self.service = service
        self.isSupported = isSupported
        service.isSupported = isSupported
    }

    /// The agenda to render, or nil while loading, absent, unsupported or failed.
    public var visibleAgenda: ScarecrowSavedAgenda? {
        guard isSupported, case .loaded(let agenda) = phase, agenda.present else { return nil }
        return agenda
    }

    public var hasFailed: Bool { isSupported && phase == .failed }

    /// Points the model at a recording and support state, dropping anything in flight or shown.
    public func configure(address: String, isSupported: Bool) {
        generation += 1
        self.address = address
        self.isSupported = isSupported
        service.isSupported = isSupported
        phase = .idle
    }

    /// Loads the agenda once. Does nothing, and sends nothing, without support.
    public func load() async {
        guard isSupported else { return }
        generation += 1
        let token = generation
        let target = address
        phase = .loading
        do {
            let agenda = try await service.load(address: target)
            guard token == generation, target == address, isSupported else { return }
            phase = .loaded(agenda)
        } catch {
            guard token == generation, target == address, isSupported else { return }
            phase = .failed
        }
    }

    /// Retries after a failure.
    public func retry() async {
        guard phase == .failed else { return }
        await load()
    }
}
