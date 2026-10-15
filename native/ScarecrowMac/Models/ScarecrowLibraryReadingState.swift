import Foundation

/// Bounded reading state is library-local; restoration never changes recording data.
public struct ScarecrowLibraryReadingState: Codable, Equatable, Sendable {
    public var version = 1
    public var libraryIdentity: String
    public var revision = 0
    public var selection: String?
    public var query = ""
    public var filter = "All"
    public var libraryAnchor: String?
    public var detailAnchors: [String: String] = [:]
    public var detailTabs: [String: String] = [:]
    public init(libraryIdentity: String) { self.libraryIdentity = libraryIdentity }
    static func validAddress(_ value: String) -> Bool {
        !value.isEmpty && value.utf8.count <= 256 && !value.hasPrefix(".")
        && !value.contains("/") && !value.contains("\\") && !value.contains("\0")
    }
    public var isValid: Bool {
        version == 1 && revision >= 0 && libraryIdentity.count == 64 && query.utf8.count <= 4096
        && ["All", "Active", "Processing", "Ready", "Interrupted", "Needs recovery"].contains(filter)
        && [selection, libraryAnchor].compactMap { $0 }.allSatisfy(Self.validAddress)
        && detailAnchors.count <= 128 && detailTabs.count <= 128
        && detailAnchors.allSatisfy { Self.validAddress($0.key) && !$0.value.isEmpty && $0.value.utf8.count <= 256 }
        && detailTabs.allSatisfy { Self.validAddress($0.key) && ["Transcript", "Summary"].contains($0.value) }
    }
    public mutating func retainExisting(_ addresses: Set<String>) {
        if let selection, !addresses.contains(selection) { self.selection = nil }
        if let libraryAnchor, !addresses.contains(libraryAnchor) { self.libraryAnchor = nil }
        detailAnchors = detailAnchors.filter { addresses.contains($0.key) }
        detailTabs = detailTabs.filter { addresses.contains($0.key) }
    }
    public mutating func setDetailAnchor(_ anchor: String?, for address: String) {
        guard Self.validAddress(address) else { return }
        if let anchor, !anchor.isEmpty, anchor.utf8.count <= 256 { detailAnchors[address] = anchor }
        else { detailAnchors.removeValue(forKey: address) }
        while detailAnchors.count > 128, let key = detailAnchors.keys.filter({ $0 != address }).sorted().first { detailAnchors.removeValue(forKey: key) }
    }
}
