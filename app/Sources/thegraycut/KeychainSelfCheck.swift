// Headless verification for APIKeyStore, unattended: nothing here can raise a
// macOS password dialog.
//
// An item's ACL names the creating binary and every unsigned SwiftPM rebuild is
// a new one, so this creates AND deletes its own throwaway item within a single
// build's lifetime; attribute-only queries never consult the ACL and never prompt.
// The unavailable/denied path is provoked by injected OSStatuses, because a
// locked scratch keychain raises a dialog nothing can suppress.
//
// The persistence proof runs across two processes so the writer is fully exited
// before the reader looks — quit-and-relaunch, not a warm cache.

import Foundation
import Security

/// A backend that fails every call with a fixed status — the safe way to
/// exercise "the Keychain would not answer".
struct StubKeychain: KeychainBackend {
    let status: OSStatus
    func add(_ attributes: CFDictionary) -> OSStatus { status }
    func copyMatching(_ query: CFDictionary, _ result: UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus { status }
    func update(_ query: CFDictionary, _ attributes: CFDictionary) -> OSStatus { status }
    func delete(_ query: CFDictionary) -> OSStatus { status }
}

/// Writes to a keychain this process genuinely cannot use: the data-protection
/// keychain, which needs an entitlement a bundle-less, ad-hoc signed SwiftPM
/// binary does not have. The framework refuses it outright — no securityd
/// negotiation that could decide to ask the user for a password, no wait, and
/// nothing stored. Returns the raw status, and whether an item was left behind
/// (it removes one if the call ever unexpectedly succeeds).
private func unreachableKeychainWriteStatus(service: String) -> (OSStatus, Bool) {
    var attributes: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
                                     kSecAttrService as String: service,
                                     kSecAttrAccount as String: "unreachable-probe",
                                     kSecUseDataProtectionKeychain as String: true,
                                     kSecValueData as String: Data("probe".utf8)]
    let status = SecItemAdd(attributes as CFDictionary, nil)
    var leftBehind = false
    if status == errSecSuccess {
        attributes[kSecValueData as String] = nil
        leftBehind = SecItemDelete(attributes as CFDictionary) != errSecSuccess
    }
    return (status, leftBehind)
}

/// Throwaway test values, derived from the per-run service name so that no
/// secret-shaped string is ever passed on a command line (argv is world
/// readable via `ps`) — the child and the parent each compute them.
enum KeychainSelfCheckFixture {
    static func first(_ service: String) -> String { "graycut-selfcheck-A-\(service)" }
    static func second(_ service: String) -> String { "graycut-selfcheck-B-\(service)" }
}

/// Hidden headless verification mode (not reachable from the UI): exercises the
/// Keychain store against a throwaway service name and exits, LEAVING the item
/// in place holding the second fixture value so the caller — a different process,
/// after this one has fully exited — can prove persistence. The caller deletes it.
func runKeychainSelfCheck(_ service: String) -> Int32 {
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }

    let store = APIKeyStore(service: service)
    let secretA = KeychainSelfCheckFixture.first(service)
    let secretB = KeychainSelfCheckFixture.second(service)

    // ---- absence is not failure -------------------------------------------
    do {
        check("keychain: a service with no item reports absent, not an error",
              try store.hasKey() == false && store.fetchKey() == nil && store.itemCount() == 0)
        check("keychain: deleting nothing is a benign false, not an error",
              try store.delete() == false)
    } catch {
        check("keychain: clean-slate queries threw (\(error))", false)
    }

    // ---- save / presence / fetch ------------------------------------------
    do {
        try store.save(secretA)
        check("keychain: saved key is present and round-trips exactly",
              try store.hasKey() && store.itemCount() == 1 && store.fetchKey() == secretA)
    } catch {
        check("keychain: save threw (\(error))", false)
    }

    // ---- an empty key is refused without destroying the stored one --------
    do {
        try store.save("   \n ")
        check("keychain: empty key refused", false)
    } catch APIKeyStoreError.emptyKey {
        check("keychain: an empty key is refused and the stored key survives",
              (try? store.fetchKey()) == secretA)
    } catch {
        check("keychain: empty key raised the wrong error (\(error))", false)
    }

    // ---- replace updates in place rather than accumulating items ----------
    do {
        try store.save(secretB)
        check("keychain: replacing the key updates the single item in place (no duplicate)",
              try store.itemCount() == 1 && store.fetchKey() == secretB)
    } catch {
        check("keychain: replace threw (\(error))", false)
    }

    // ---- the store never renders the key ----------------------------------
    let rendered = "\(store) \(store.debugDescription) \(String(reflecting: store))"
    check("keychain: the store's own description/dump is redacted",
          !rendered.contains(secretA) && !rendered.contains(secretB) && rendered.contains(service))

    // ---- the key cannot reach UserDefaults, next door to AppSettings ------
    // AppSettings writes to UserDefaults; exercise it in the same breath so the
    // scan covers a defaults domain that has just been written to.
    if let scratch = UserDefaults(suiteName: service) {
        AppSettings.store(.elevenlabs, in: scratch)
        let dumped = String(describing: UserDefaults.standard.dictionaryRepresentation())
            + String(describing: scratch.dictionaryRepresentation())
        check("keychain: the key is absent from UserDefaults (standard + a freshly written suite)",
              !dumped.contains(secretA) && !dumped.contains(secretB))
        // Removing the domain here does NOT stick: cfprefsd owns the plist and
        // writes it back when this process exits. The parent deletes it once
        // this process is dead — see driveKeychainChecks.
        scratch.removePersistentDomain(forName: service)
    } else {
        check("keychain: scratch defaults suite", false)
    }

    // ---- and no file the app writes contains it ----------------------------
    let fm = FileManager.default
    let home = fm.homeDirectoryForCurrentUser
    let searched = [home.appendingPathComponent("Library/Preferences"),
                    home.appendingPathComponent("Library/Application Support/thegraycut"),
                    URL(fileURLWithPath: NSTemporaryDirectory())]
    var leaked: [String] = []
    for dir in searched {
        guard let names = try? fm.contentsOfDirectory(atPath: dir.path) else { continue }
        for name in names where name.contains("graycut") || name.contains("eternalllight") {
            let url = dir.appendingPathComponent(name)
            guard let data = try? Data(contentsOf: url) else { continue }
            let text = String(decoding: data, as: UTF8.self)
            if text.contains(secretA) || text.contains(secretB) { leaked.append(url.path) }
        }
    }
    check("keychain: no app-written file under Preferences/Application Support/tmp contains the key"
          + (leaked.isEmpty ? "" : " — LEAKED IN \(leaked)"),
          leaked.isEmpty)

    // ---- injected failures are distinguishable, never "no key stored" ------
    let mappings: [(OSStatus, String, (APIKeyStoreError) -> Bool)] = [
        (errSecNotAvailable, "errSecNotAvailable", { if case .unavailable = $0 { return true }; return false }),
        (errSecMissingEntitlement, "errSecMissingEntitlement", { if case .unavailable = $0 { return true }; return false }),
        (errSecNoSuchKeychain, "errSecNoSuchKeychain", { if case .unavailable = $0 { return true }; return false }),
        (errSecInteractionNotAllowed, "errSecInteractionNotAllowed", { if case .denied = $0 { return true }; return false }),
        (errSecAuthFailed, "errSecAuthFailed", { if case .denied = $0 { return true }; return false }),
        (errSecUserCanceled, "errSecUserCanceled", { if case .denied = $0 { return true }; return false }),
        (OSStatus(-999999), "an unknown status", { if case .unexpected = $0 { return true }; return false }),
    ]
    for (status, name, matches) in mappings {
        let failing = APIKeyStore(service: service, keychain: StubKeychain(status: status))
        var presence = "returned"                       // must be "threw"
        var kind: APIKeyStoreError?
        do { _ = try failing.hasKey() } catch let e as APIKeyStoreError { presence = "threw"; kind = e }
        catch { presence = "threw" }

        var fetchThrew = false, saveThrew = false, deleteThrew = false
        do { _ = try failing.fetchKey() } catch { fetchThrew = true }
        do { try failing.save("whatever") } catch { saveThrew = true }
        do { _ = try failing.delete() } catch { deleteThrew = true }

        let message = kind.map { "\($0)" } ?? ""
        check("keychain: \(name) is a reportable failure on every operation, not \"no key stored\" "
              + "— hasKey \(presence), message names the status",
              presence == "threw" && fetchThrew && saveThrew && deleteThrew
              && kind.map(matches) == true
              && message.contains("\(status)")
              && message.contains("could not be read or saved"))
    }

    // ---- a REAL keychain this process cannot reach, not an injected one ----
    // Not a locked keychain: an unreachable one. The status comes from the real
    // Security framework and goes through the same mapping the store uses, so
    // the "Keychain unavailable" path is proved against a real OSStatus too.
    let (realStatus, realLeftBehind) = unreachableKeychainWriteStatus(service: service)
    let realMapped = APIKeyStoreError.from(realStatus)
    var realIsFailure = false
    if case .unavailable = realMapped { realIsFailure = true }
    if case .denied = realMapped { realIsFailure = true }
    if realStatus == errSecSuccess {
        print("NOTE  keychain: this build CAN write to the data-protection keychain; the "
              + "unavailable path is covered by the injected statuses above"
              + (realLeftBehind ? " — WARNING: probe item not removed" : ""))
        check("keychain: unreachable-keychain probe left nothing behind", !realLeftBehind)
    } else {
        check("keychain: a real Security call the process cannot satisfy reports a reportable "
              + "failure, not \"no key stored\" \(APIKeyStoreError.systemMessage(realStatus)) "
              + "→ \(realMapped)",
              realStatus != errSecItemNotFound && realIsFailure)
    }

    return ok ? 0 : 1
}

/// Parent-side Keychain checks, run from `--drive`. Spawns the self-check above
/// as a short-lived child, then — as a different process, with the writer fully
/// exited — proves the key persisted, proves from OUTSIDE the app that the item
/// is really in the login keychain on disk, deletes it, and proves nothing is
/// left behind.
func driveKeychainChecks(_ check: (String, Bool) -> Void) {
    let service = "com.eternalllight.thegraycut.selfcheck-\(getpid())-\(UUID().uuidString.prefix(8))"
    let store = APIKeyStore(service: service)
    let secretB = KeychainSelfCheckFixture.second(service)

    func run(_ tool: String, _ args: [String]) -> (Int32, String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: tool)
        p.arguments = args
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        guard (try? p.run()) != nil else { return (-1, "") }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return (p.terminationStatus,
                String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines))
    }

    // The real key belongs to the user: prove the harness neither reads nor
    // disturbs it. Attribute-only, so this cannot prompt.
    let realStore = APIKeyStore()
    let realBefore = try? realStore.hasKey()

    // The child's UserDefaults-leak scan writes a scratch defaults suite named
    // after the service; cfprefsd flushes that plist to ~/Library/Preferences
    // when the child exits, so only the parent — after the writer is dead — can
    // actually get rid of it.
    let scratchPlist = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Preferences/\(service).plist")

    defer {
        // Always remove the throwaway item, even if a check above failed, so a
        // second consecutive drive starts from a genuinely clean slate.
        _ = try? store.delete()
        _ = run("/usr/bin/defaults", ["delete", service])
        try? FileManager.default.removeItem(at: scratchPlist)
        check("keychain: drive left nothing in ~/Library/Preferences",
              !FileManager.default.fileExists(atPath: scratchPlist.path))
        let leftInApp = (try? store.itemCount()) ?? -1
        let (secRC, _) = run("/usr/bin/security", ["find-generic-password", "-s", service])
        check("keychain: drive left no item behind (0 items under the test service, "
              + "`security find-generic-password` rc \(secRC))",
              leftInApp == 0 && secRC != 0)
        let realAfter = try? realStore.hasKey()
        check("keychain: the real ElevenLabs item was neither created, read nor disturbed "
              + "(present before: \(realBefore.map(String.init) ?? "unknown"), after: "
              + "\(realAfter.map(String.init) ?? "unknown"))",
              realBefore == realAfter)
    }

    let selfPath = Bundle.main.executablePath ?? CommandLine.arguments[0]
    let (rc, out) = run(selfPath, ["--keychain-selfcheck", service])
    if !out.isEmpty { print(out) }
    check("keychain: store self-check subprocess passed", rc == 0)

    // Quit-and-relaunch: the writing process has exited; this one still finds
    // the key, and gets back exactly what was stored.
    do {
        check("keychain: the key survives the writing process exiting (present, single item)",
              try store.hasKey() && store.itemCount() == 1)
        check("keychain: a later process reads back exactly what the earlier one stored",
              try store.fetchKey() == secretB)
    } catch {
        check("keychain: post-exit read threw (\(error))", false)
    }

    // From outside the app entirely: /usr/bin/security confirms the item lives
    // in a keychain FILE on disk (login.keychain-db), which is what makes it
    // survive a machine restart. Attribute-only — no -w — so no ACL, no prompt,
    // and the secret is not printed.
    let (secRC, secOut) = run("/usr/bin/security", ["find-generic-password", "-s", service, "-a", APIKeyStore.account])
    check("keychain: an unrelated process sees the item in a keychain file on disk "
          + "(\(secOut.split(separator: "\n").first.map(String.init) ?? "no output"))",
          secRC == 0 && secOut.contains(".keychain") && !secOut.contains(secretB))

    // Delete leaves nothing recoverable under the service, by any account.
    do {
        check("keychain: delete reports it removed the item", try store.delete())
        check("keychain: after delete the key is gone and no item remains under the service",
              try store.hasKey() == false && store.fetchKey() == nil && store.itemCount() == 0)
        check("keychain: deleting again is a benign false, not a failure", try store.delete() == false)
    } catch {
        check("keychain: delete threw (\(error))", false)
    }
    let (goneRC, _) = run("/usr/bin/security", ["find-generic-password", "-s", service])
    check("keychain: an unrelated process can no longer find the item either (rc \(goneRC))", goneRC != 0)
}
