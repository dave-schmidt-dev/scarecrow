import SwiftUI

/// Owns the saved-recording link model for one address and capability state.
struct ScarecrowRecordingLinksContainer: View {
    let address: String
    let isSupported: Bool
    @ObservedObject private var bridge: ScarecrowBridgeClient
    @StateObject private var model: ScarecrowRecordingLinksModel

    init(address: String, bridge: ScarecrowBridgeClient, isSupported: Bool) {
        self.address = address
        self.isSupported = isSupported
        _bridge = ObservedObject(wrappedValue: bridge)
        let service = ScarecrowBridgePriorContextService(bridge: bridge, isSupported: isSupported)
        _model = StateObject(wrappedValue: ScarecrowRecordingLinksModel(
            address: address, service: service, isSupported: isSupported))
    }

    private var supported: Bool {
        isSupported && bridge.connectionState == .connected
            && bridge.negotiatedCapabilities.contains(ScarecrowBridgeFrameParser.priorContextCapability)
    }

    private var requestContext: String {
        "\(address)|\(bridge.connectionRevision)|\(isSupported)|\(bridge.negotiatedCapabilities.sorted().joined(separator: ","))"
    }

    var body: some View {
        ScarecrowLoadingSection(context: requestContext) {
            model.contextChanged(isSupported: supported)
            if supported { await model.load() }
        } content: {
            ScarecrowRecordingLinksView(model: model)
        }
    }
}
