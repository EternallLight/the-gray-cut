// Keychain-backed storage for the ElevenLabs key. Never UserDefaults, never a
// project bundle, so copying or deleting a project cannot carry or destroy it.
// hasKey() is attribute-only so it cannot raise a password dialog.

import Foundation
import Security

/// Absence of a key is not an error — that is `hasKey() == false`. A failure
/// here always means "could not tell / could not store", so the UI must never
/// report it as "no key stored" and send the user to re-enter one.
enum APIKeyStoreError: Error, CustomStringConvertible, Equatable {
    case unavailable(OSStatus)
    case denied(OSStatus)
    case malformedItem
    case emptyKey
    case unexpected(OSStatus)

    var description: String {
        switch self {
        case .emptyKey:
            return "The API key is empty."
        case .malformedItem:
            return "The stored ElevenLabs API key is unreadable and should be replaced."
        case .unavailable(let s):
            return "The macOS Keychain is unavailable, so the ElevenLabs API key could not be "
                + "read or saved. \(APIKeyStoreError.systemMessage(s))"
        case .denied(let s):
            return "macOS denied access to the Keychain, so the ElevenLabs API key could not be "
                + "read or saved. \(APIKeyStoreError.systemMessage(s))"
        case .unexpected(let s):
            return "The macOS Keychain reported an unexpected error, so the ElevenLabs API key "
                + "could not be read or saved. \(APIKeyStoreError.systemMessage(s))"
        }
    }

    static func systemMessage(_ status: OSStatus) -> String {
        let text = (SecCopyErrorMessageString(status, nil) as String?) ?? "Unknown error"
        return "(\(text), OSStatus \(status))"
    }

    /// Maps a raw OSStatus onto the cases above. `errSecItemNotFound` is never
    /// mapped here — callers treat it as absence, not failure.
    static func from(_ status: OSStatus) -> APIKeyStoreError {
        switch status {
        case errSecNotAvailable, errSecMissingEntitlement, errSecNoSuchKeychain,
             errSecInvalidKeychain, errSecReadOnly, errSecNoSuchAttr:
            return .unavailable(status)
        case errSecInteractionNotAllowed, errSecInteractionRequired, errSecAuthFailed,
             errSecUserCanceled, errSecDecode:
            return .denied(status)
        default:
            return .unexpected(status)
        }
    }
}

/// Seam so the harness can inject failing OSStatuses — see KeychainSelfCheck.
protocol KeychainBackend {
    func add(_ attributes: CFDictionary) -> OSStatus
    func copyMatching(_ query: CFDictionary, _ result: UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus
    func update(_ query: CFDictionary, _ attributes: CFDictionary) -> OSStatus
    func delete(_ query: CFDictionary) -> OSStatus
}

/// The real thing.
struct SystemKeychain: KeychainBackend {
    func add(_ attributes: CFDictionary) -> OSStatus { SecItemAdd(attributes, nil) }
    func copyMatching(_ query: CFDictionary, _ result: UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus {
        SecItemCopyMatching(query, result)
    }
    func update(_ query: CFDictionary, _ attributes: CFDictionary) -> OSStatus {
        SecItemUpdate(query, attributes)
    }
    func delete(_ query: CFDictionary) -> OSStatus { SecItemDelete(query) }
}

/// No stored secret and no cache: every call goes to the Keychain, so there is
/// no in-memory copy to leak and no stale answer after another process writes.
struct APIKeyStore: CustomStringConvertible, CustomDebugStringConvertible {
    static let elevenLabsService = "com.eternalllight.thegraycut.elevenlabs"
    static let account = "api-key"

    /// Stripped from the engine's environment in EngineClient.start().
    static let engineEnvironmentVariables = ["ELEVENLABS_API_KEY"]

    static let elevenLabs = APIKeyStore()

    let service: String
    private let keychain: KeychainBackend

    init(service: String = APIKeyStore.elevenLabsService, keychain: KeychainBackend = SystemKeychain()) {
        self.service = service
        self.keychain = keychain
    }

    /// Redacted: `print(store)` and the debugger quick look must not show a key.
    var description: String { "APIKeyStore(service: \(service), account: \(APIKeyStore.account))" }
    var debugDescription: String { description }

    private var baseQuery: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: APIKeyStore.account]
    }

    /// Add-then-update, not delete-then-add: a partial failure must never leave
    /// the user with no key at all.
    func save(_ key: String) throws {
        let trimmed = key.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { throw APIKeyStoreError.emptyKey }
        let data = Data(trimmed.utf8)

        // A run can start with the screen locked, but never before first login,
        // and the key must not migrate to another machine via a backup.
        let changes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            kSecAttrDescription as String: "ElevenLabs API key",
            kSecAttrLabel as String: "The Gray Cut — ElevenLabs API key",
        ]

        let status = keychain.add(baseQuery.merging(changes) { _, new in new } as CFDictionary)
        if status == errSecSuccess { return }
        guard status == errSecDuplicateItem else { throw APIKeyStoreError.from(status) }

        // A data-only update would keep an earlier build's weaker accessibility.
        let update = keychain.update(baseQuery as CFDictionary, changes as CFDictionary)
        guard update == errSecSuccess else { throw APIKeyStoreError.from(update) }
    }

    /// Attributes only, so the secret is never fetched and no ACL is consulted.
    /// Throws rather than collapsing a Keychain failure into `false`.
    func hasKey() throws -> Bool {
        var query = baseQuery
        query[kSecReturnAttributes as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = keychain.copyMatching(query as CFDictionary, &out)
        switch status {
        case errSecSuccess: return true
        case errSecItemNotFound: return false
        default: throw APIKeyStoreError.from(status)
        }
    }

    /// The one accessor that returns the secret, for the initialize handshake.
    /// nil means no key is stored; a Keychain that cannot answer throws.
    func fetchKey() throws -> String? {
        var query = baseQuery
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var out: CFTypeRef?
        let status = keychain.copyMatching(query as CFDictionary, &out)
        switch status {
        case errSecSuccess:
            guard let data = out as? Data, let key = String(data: data, encoding: .utf8) else {
                throw APIKeyStoreError.malformedItem
            }
            return key
        case errSecItemNotFound:
            return nil
        default:
            throw APIKeyStoreError.from(status)
        }
    }

    /// Returns whether an item was removed, so "deleted" and "nothing to delete"
    /// stay distinguishable. No match limit, so earlier builds' duplicates go too.
    @discardableResult
    func delete() throws -> Bool {
        let status = keychain.delete(baseQuery as CFDictionary)
        switch status {
        case errSecSuccess: return true
        case errSecItemNotFound: return false
        default: throw APIKeyStoreError.from(status)
        }
    }

    /// Harness-only: item count under this service, across all accounts.
    func itemCount() throws -> Int {
        var query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                    kSecAttrService as String: service]
        query[kSecReturnAttributes as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitAll
        var out: CFTypeRef?
        let status = keychain.copyMatching(query as CFDictionary, &out)
        switch status {
        case errSecSuccess: return (out as? [Any])?.count ?? 0
        case errSecItemNotFound: return 0
        default: throw APIKeyStoreError.from(status)
        }
    }
}
