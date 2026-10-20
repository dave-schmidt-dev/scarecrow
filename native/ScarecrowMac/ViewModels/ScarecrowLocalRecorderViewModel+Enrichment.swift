import Foundation

extension ScarecrowLocalRecorderViewModel {
    func configureEnrichment() {
        references.configure(bridge: bridge)
        enrichmentConfiguration.configure(bridge: bridge)
    }
    func enrichmentCaptureChanged() { references.select(address: annotationSessionID) }
}
