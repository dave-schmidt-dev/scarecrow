import Foundation

extension ScarecrowRecordingDetailViewModel {
    func configureEnrichment(client: ScarecrowRecordingDocumentClient) {
        references.configure(bridge: client.bridge)
    }
}
