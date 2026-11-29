import Combine
import Foundation

/// Long-lived Voices and People state for Mac Settings.
///
/// Settings swaps one task pane at a time. Owning these models beside the shell
/// keeps unsent name drafts, the People search, merge selections and deleted
/// person previews alive while the owner visits another task and returns. A
/// transient host-owned model would discard them whenever the pane changed.
@MainActor
public final class ScarecrowSettingsVoiceModels: ObservableObject {
    public let client: ScarecrowVoiceClient
    public let voices: ScarecrowVoicesViewModel
    public let people: ScarecrowPeopleViewModel
    public let management: ScarecrowVoiceManagementViewModel

    public init(bridge: any ScarecrowBridgeServing, realWireReceipt: String? = nil) {
        let client = ScarecrowVoiceClient(transport: bridge)
        self.client = client
        self.voices = ScarecrowVoicesViewModel(client: client, realWireReceipt: realWireReceipt)
        self.people = ScarecrowPeopleViewModel(client: client)
        self.management = ScarecrowVoiceManagementViewModel(
            client: client, realWireReceipt: realWireReceipt)
    }
}
