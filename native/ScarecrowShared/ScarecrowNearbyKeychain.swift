import Foundation
import Security

/// Small, non-secret contact receipt used to explain when the paired peer was
/// last reachable. The pair credentials remain in Keychain; this timestamp is
/// only a user-facing freshness hint and is safe to discard.
public enum ScarecrowNearbyContactStore {
    private static let keyPrefix = "ScarecrowNearby.lastDirectContact."

    public static func lastSeen(pairID: String, defaults: UserDefaults = .standard) -> Date? {
        defaults.object(forKey: keyPrefix + pairID) as? Date
    }

    public static func markSeen(pairID: String, at date: Date = Date(), defaults: UserDefaults = .standard) {
        defaults.set(date, forKey: keyPrefix + pairID)
    }

    public static func remove(pairID: String, defaults: UserDefaults = .standard) {
        defaults.removeObject(forKey: keyPrefix + pairID)
    }
}

public enum ScarecrowSecureRandom {
    public static func data(count: Int) throws -> Data {
        guard count > 0 else { return Data() }
        var bytes = [UInt8](repeating: 0, count: count)
        guard SecRandomCopyBytes(kSecRandomDefault, count, &bytes) == errSecSuccess else {
            throw ScarecrowNearbyError.randomGeneration
        }
        return Data(bytes)
    }
}

public final class ScarecrowNearbyKeychain: @unchecked Sendable {
    private let service: String
    private let defaults: UserDefaults
    private let generationKey: String
    private let lifecycleLock = NSRecursiveLock()
    private var volatileItems: [String: Data]?

    private init(service: String, defaults: UserDefaults, volatileItems: [String: Data]?) {
        self.service = service
        self.defaults = defaults
        self.generationKey = "\(service).install-generation"
        self.volatileItems = volatileItems
    }

    public convenience init(service: String, defaults: UserDefaults = .standard) {
        self.init(service: service, defaults: defaults, volatileItems: nil)
    }

    @_spi(Testing) public convenience init(
        service: String,
        defaults: UserDefaults,
        useVolatileStore: Bool
    ) {
        self.init(
            service: service,
            defaults: defaults,
            volatileItems: useVolatileStore ? [:] : nil)
    }

    public func loadOrCreateIdentity() throws -> ScarecrowInstallIdentity {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        let generation = currentGeneration()
        if let data = try read(account: "identity.\(generation)"),
           let stored = try? JSONDecoder().decode(StoredIdentity.self, from: data) {
            return try .init(installID: stored.installID, privateKeyRaw: stored.privateKeyRaw)
        }
        try deleteAccounts(prefix: "identity.")
        try deleteAccounts(prefix: "pair.")
        let identity = ScarecrowInstallIdentity.make()
        try write(
            try JSONEncoder().encode(StoredIdentity(
                installID: identity.installID,
                privateKeyRaw: identity.privateKeyRaw)),
            account: "identity.\(generation)")
        return identity
    }

    public func savePair(_ pair: ScarecrowNearbyPairRecord) throws {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        try deleteAccounts(prefix: "pair.\(currentGeneration()).")
        try write(try JSONEncoder().encode(pair), account: "pair.\(currentGeneration()).\(pair.pairID)")
    }

    public func loadPairs() throws -> [ScarecrowNearbyPairRecord] {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        let pairs: [ScarecrowNearbyPairRecord] = try accounts(
            prefix: "pair.\(currentGeneration()).").compactMap { account -> ScarecrowNearbyPairRecord? in
            guard let data = try read(account: account) else { return nil }
            return try JSONDecoder().decode(ScarecrowNearbyPairRecord.self, from: data)
        }
        return pairs
    }

    public func selectedPair() throws -> ScarecrowNearbyPairRecord? {
        try ScarecrowNearbyPairSelection.select(loadPairs())
    }

    public func removePair(_ pairID: String) throws {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        try delete(account: "pair.\(currentGeneration()).\(pairID)")
    }

    private struct StoredIdentity: Codable {
        let installID: String
        let privateKeyRaw: Data
    }

    private func currentGeneration() -> String {
        if let value = defaults.string(forKey: generationKey) { return value }
        let value = UUID().uuidString.lowercased()
        defaults.set(value, forKey: generationKey)
        return value
    }

    private func baseQuery(account: String? = nil) -> [CFString: Any] {
        var query: [CFString: Any] = [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrSynchronizable: kCFBooleanFalse as Any,
        ]
        if let account { query[kSecAttrAccount] = account }
        return query
    }

    private func write(_ data: Data, account: String) throws {
        if volatileItems != nil {
            volatileItems?[account] = data
            return
        }
        try delete(account: account, allowMissing: true)
        var query = baseQuery(account: account)
        query[kSecValueData] = data
        query[kSecAttrAccessible] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let status = SecItemAdd(query as CFDictionary, nil)
        guard status == errSecSuccess else { throw ScarecrowNearbyError.keychain(status) }
    }

    private func read(account: String) throws -> Data? {
        if let volatileItems { return volatileItems[account] }
        var query = baseQuery(account: account)
        query[kSecReturnData] = kCFBooleanTrue
        query[kSecMatchLimit] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else {
            throw ScarecrowNearbyError.keychain(status)
        }
        return data
    }

    private func accounts(prefix: String) throws -> [String] {
        if let volatileItems { return volatileItems.keys.filter { $0.hasPrefix(prefix) } }
        var query = baseQuery()
        query[kSecReturnAttributes] = kCFBooleanTrue
        query[kSecMatchLimit] = kSecMatchLimitAll
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return [] }
        guard status == errSecSuccess else { throw ScarecrowNearbyError.keychain(status) }
        return (result as? [[CFString: Any]] ?? []).compactMap { $0[kSecAttrAccount] as? String }
            .filter { $0.hasPrefix(prefix) }
    }

    private func deleteAccounts(prefix: String) throws {
        for account in try accounts(prefix: prefix) { try delete(account: account) }
    }

    private func delete(account: String, allowMissing: Bool = false) throws {
        if volatileItems != nil {
            let removed = volatileItems?.removeValue(forKey: account)
            guard removed != nil || allowMissing else { throw ScarecrowNearbyError.keychain(errSecItemNotFound) }
            return
        }
        let status = SecItemDelete(baseQuery(account: account) as CFDictionary)
        guard status == errSecSuccess || (allowMissing && status == errSecItemNotFound) else {
            throw ScarecrowNearbyError.keychain(status)
        }
    }
}

enum ScarecrowNearbyPairSelection {
    static func select(_ pairs: [ScarecrowNearbyPairRecord]) throws -> ScarecrowNearbyPairRecord? {
        guard pairs.count <= 1 else {
            throw ScarecrowNearbyError.invalidFrame("multiple active pairs")
        }
        return pairs.first
    }
}
