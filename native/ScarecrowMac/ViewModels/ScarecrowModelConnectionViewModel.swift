import Combine
import Foundation

/// Optional local-service connection. The embedded model stays the default; a
/// connection exists only after an explicit save, and a probe never sends a
/// transcript. The recorder validates and revision-guards everything.
@MainActor
final class ScarecrowModelConnectionViewModel: ObservableObject {
    @Published var adapter: ScarecrowModelConnection.Adapter = .ollama
    @Published var endpoint = ""
    @Published var model = ""
    @Published private(set) var saved: ScarecrowModelConnection?
    @Published private(set) var revision: Int?
    @Published private(set) var probe: ScarecrowServiceProbe?
    @Published private(set) var statusMessage = "Connection not loaded"
    @Published private(set) var endpointMessage: String?
    @Published private(set) var isBusy = false
    private let client: any ScarecrowModelConnectionServing

    init(client: any ScarecrowModelConnectionServing) { self.client = client }

    var draft: ScarecrowModelConnection { .init(adapter: adapter, endpoint: endpoint, model: model) }
    var hasChanges: Bool { draft != saved }
    var canProbe: Bool { revision != nil && !isBusy && endpointMessage == nil }
    var canSave: Bool { canProbe && hasChanges && !model.isEmpty }
    var canUseEmbedded: Bool { revision != nil && !isBusy && saved != nil }

    /// Fast local feedback that mirrors the recorder's literal-loopback policy.
    /// The recorder remains the authority; this only avoids a pointless request.
    static func endpointProblem(_ text: String) -> String? {
        guard !text.isEmpty else { return nil }
        let pattern = #"^http://(127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?/?$"#
        guard text.range(of: pattern, options: .regularExpression) != nil else {
            return "Use a literal loopback address such as http://127.0.0.1:11434. Names, credentials, paths and https are not accepted."
        }
        return nil
    }

    func edited() { endpointMessage = Self.endpointProblem(endpoint) }

    func load() {
        guard !isBusy else { return }
        isBusy = true
        client.load { [weak self] result in self?.finish(result, adopt: true) }
    }

    func runProbe() {
        guard canProbe else { return }
        isBusy = true
        statusMessage = "Checking the service for its model list. No transcript is sent."
        client.probe(draft) { [weak self] result in self?.finish(result, adopt: false) }
    }

    func save() {
        guard canSave, let revision else { return }
        isBusy = true
        client.save(draft, expectedRevision: revision) { [weak self] result in
            self?.finish(result, adopt: false)
        }
    }

    func useEmbedded() {
        guard canUseEmbedded, let revision else { return }
        isBusy = true
        client.save(nil, expectedRevision: revision) { [weak self] result in
            self?.finish(result, adopt: true)
        }
    }

    private func finish(_ result: Result<ScarecrowModelConnectionState, Error>, adopt: Bool) {
        isBusy = false
        switch result {
        case .failure(let error):
            statusMessage = "Connection settings could not be loaded or saved. \(error.localizedDescription)"
        case .success(let state):
            revision = state.revision
            saved = state.saved
            if state.status == .probed { probe = state.probe } else if adopt { probe = nil }
            if adopt, let current = state.saved {
                adapter = current.adapter; endpoint = current.endpoint; model = current.model
            } else if adopt { endpoint = ""; model = "" }
            switch state.status {
            case .saved:
                statusMessage = state.saved == nil
                    ? "Using the embedded model for new summaries."
                    : "Connection saved. Applies to new summaries only; the embedded model stays the default until you choose this service."
            case .unchanged:
                statusMessage = state.saved == nil ? "Using the embedded model." : "Connection saved."
            case .stale:
                statusMessage = "The saved connection changed elsewhere. Your edit was kept; review and save again."
            case .probed:
                let count = state.probe?.models.count ?? 0
                statusMessage = "Service reachable: \(count) model\(count == 1 ? "" : "s") listed."
            case .failed(let code):
                probe = nil
                statusMessage = Self.message(for: code)
            }
        }
    }

    static func message(for code: String) -> String {
        switch code {
        case "service_unavailable": return "Nothing is listening at that address. Start the service, then check again."
        case "service_untrusted": return "The program at that address is not running as you, so nothing was sent to it."
        case "service_lost": return "The service closed the connection. Check it, then retry."
        case "timeout": return "The service did not answer in time."
        case "cancelled": return "The check was cancelled."
        case "authentication_required": return "This service requires a credential. Credentials are not supported."
        case "redirect_rejected": return "The service tried to redirect. Redirects are not followed."
        case "malformed_response", "response_too_large": return "The service answered in an unsupported format."
        case "endpoint_rejected", "invalid_connection": return "The connection is not valid. Use a literal loopback address."
        case "contract_unavailable": return "Local service support is unavailable: its compatibility record is missing or changed."
        case "no_connection": return "Enter a connection to check."
        default: return "The service check failed (\(code))."
        }
    }
}
