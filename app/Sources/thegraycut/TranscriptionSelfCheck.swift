// Value-level verification for the Transcription settings section — every string
// the user reads, the three key states, and the entry buffer. That the field
// renders securely still needs eyes.
//
// Two-process shape for the same reason as KeychainSelfCheck; see it.

import Foundation
import Security

/// Throwaway key values, minted inside this process so nothing secret-shaped is
/// ever passed on a command line (argv is world readable through `ps`). They
/// deliberately share NO text with the service name, the app name or any word
/// that legitimately appears in the UI: the leak scan below searches for 4+
/// character fragments, so a fixture that overlapped real wording would either
/// raise a false alarm or, worse, be trimmed until it stopped catching leaks.
private enum Fixture {
    private static func mint(_ tag: String) -> String {
        "sk" + tag + UUID().uuidString.replacingOccurrences(of: "-", with: "")
    }
    static let first = mint("77")
    static let second = mint("88")
}

/// Every user-facing string the Transcription section can render for a given
/// state — the exact set a leak scan has to cover. If a future edit renders
/// something not in this list, the leak check silently stops covering it, so
/// this is also the section's single source of wording.
private func renderedStrings(_ status: TranscriptionStatus, _ entry: APIKeyEntry) -> [String] {
    var out = [status.activeSummary, status.keyHeadline, status.keyDetail,
               status.keySymbol, status.keyTone.rawValue, status.debugSummary,
               entry.description, entry.debugDescription,
               String(describing: status), String(reflecting: status),
               String(describing: entry), String(reflecting: entry),
               String(describing: status.keyState)]
    if let banner = status.notReadyBanner { out += [banner.headline, banner.detail] }
    return out
}

/// Hidden headless verification mode (not reachable from the UI), spawned by
/// `--drive`: exercises the section's logic against a throwaway Keychain service
/// and defaults suite, cleans the Keychain item up itself, and exits. The parent
/// removes the defaults plist once this process is dead.
func runTranscriptionSelfCheck(_ service: String) -> Int32 {
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }

    let store = APIKeyStore(service: service)
    let keyA = Fixture.first
    let keyB = Fixture.second

    // ---- the three key states are distinct, and a failure is never "absent" --

    check("transcription: with no item stored the section reads \"not stored\", not an error",
          StoredKeyState.probe(store) == .absent)

    let failing = APIKeyStore(service: service, keychain: StubKeychain(status: errSecNotAvailable))
    let unknown = StoredKeyState.probe(failing)
    let expectedMessage = APIKeyStoreError.unavailable(errSecNotAvailable).description
    check("transcription: a Keychain that cannot answer becomes UNKNOWN carrying its own message, "
          + "never \"no key stored\"",
          unknown == .unknown(expectedMessage) && unknown != .absent && unknown != .stored
          && unknown.isKnown == false)

    let deniedState = StoredKeyState.probe(
        APIKeyStore(service: service, keychain: StubKeychain(status: errSecInteractionNotAllowed)))
    check("transcription: a denied Keychain is unknown too, and its message names the OSStatus",
          deniedState.isKnown == false
          && { if case .unknown(let m) = deniedState {
                   return m.contains("\(errSecInteractionNotAllowed)") && m.contains("Keychain") }
               return false }())

    // The three states must not read alike — an unknown state that looked like
    // "no key stored" is the exact bug this task exists to prevent.
    let statuses = [StoredKeyState.stored, .absent, unknown].map {
        TranscriptionStatus(engine: .elevenlabs, keyState: $0)
    }
    check("transcription: stored / not stored / unknown produce three different headlines, "
          + "details and tones",
          Set(statuses.map { $0.keyHeadline }).count == 3
          && Set(statuses.map { $0.keyDetail }).count == 3
          && Set(statuses.map { $0.keyTone }).count == 3
          && statuses[2].keyTone == .problem)
    check("transcription: the unknown state repeats the Keychain's own message and tells the user "
          + "the key may still be stored",
          statuses[2].keyDetail.contains(expectedMessage)
          && statuses[2].keyDetail.lowercased().contains("may still be stored"))

    // ---- ElevenLabs with no key says it is not ready and why ---

    check("transcription: ElevenLabs with no key is NOT ready and says what to do about it",
          statuses[1].isReady == false
          && statuses[1].notReadyBanner != nil
          && (statuses[1].notReadyBanner?.detail.contains("Add an ElevenLabs API key") ?? false)
          && (statuses[1].notReadyBanner?.detail.contains(TranscriptionEngine.local.displayName) ?? false)
          && (statuses[1].notReadyBanner?.headline.contains("not ready") ?? false))
    check("transcription: ElevenLabs with an unknown key state is not silently \"ready\" either",
          statuses[2].isReady == false && statuses[2].notReadyBanner != nil)
    check("transcription: ElevenLabs with a stored key is ready and shows no warning",
          statuses[0].isReady && statuses[0].notReadyBanner == nil)
    let localNoKey = TranscriptionStatus(engine: .local, keyState: .absent)
    check("transcription: the local engine is ready with no key and is not nagged about one",
          localNoKey.isReady && localNoKey.notReadyBanner == nil
          && localNoKey.activeSummary.contains("no API key is needed"))

    // ---- which engine is active is stated for both choices -----
    check("transcription: both engines are offered and each states that it is active",
          TranscriptionEngine.allCases.count == 2
          && TranscriptionEngine.allCases.map { $0.identifier } == ["local", "elevenlabs"]
          && TranscriptionEngine.allCases.allSatisfy {
                TranscriptionStatus(engine: $0, keyState: .absent)
                    .activeSummary.hasPrefix("Active: \($0.displayName)")
             })

    // ---- the entry buffer: committed, then gone ------------------------------

    let entry = APIKeyEntry()
    entry.draft = keyA
    let firstCommit = entry.commit(to: store)
    check("transcription: Save key writes to the Keychain and EMPTIES the entry buffer",
          firstCommit == .saved && entry.draft.isEmpty && entry.hasDraft == false
          && StoredKeyState.probe(store) == .stored
          && (try? store.itemCount()) == 1)

    entry.draft = "   \n  "
    let blank = entry.commit(to: store)
    check("transcription: a blank entry is refused, clears itself, and leaves the stored key alone",
          { if case .rejectedEmpty = blank { return true }; return false }()
          && entry.draft.isEmpty && StoredKeyState.probe(store) == .stored)

    // Replace, without the old key ever being read for display.
    entry.draft = keyB
    let replace = entry.commit(to: store)
    check("transcription: a stored key is replaced in place (one item, buffer emptied) with no read-back",
          replace == .saved && entry.draft.isEmpty
          && (try? store.itemCount()) == 1 && StoredKeyState.probe(store) == .stored)

    // Typed, then the sheet dismissed without saving.
    entry.draft = keyA
    entry.discard()
    check("transcription: typing a key and dismissing without saving leaves nothing in the buffer",
          entry.draft.isEmpty && entry.hasDraft == false)

    // A failed commit keeps the draft so the user need not retype — and the
    // buffer still dies at discard().
    let entryOnBrokenKeychain = APIKeyEntry()
    entryOnBrokenKeychain.draft = keyA
    let failedCommit = entryOnBrokenKeychain.commit(to: failing)
    let keptDraft = entryOnBrokenKeychain.draft == keyA
    entryOnBrokenKeychain.discard()
    check("transcription: a Keychain failure is reported with its message, keeps the draft for a "
          + "retry, and that draft still dies on dismiss",
          failedCommit == .failed(expectedMessage) && keptDraft
          && entryOnBrokenKeychain.draft.isEmpty)

    // ---- no user-facing string can be the key ------------------

    var everyString: [String] = []
    for keyState in [StoredKeyState.stored, .absent, unknown] {
        for engine in TranscriptionEngine.allCases {
            everyString += renderedStrings(TranscriptionStatus(engine: engine, keyState: keyState),
                                           entry)
        }
    }
    everyString += [firstCommit.message, replace.message, blank.message, failedCommit.message,
                    KeyRemovalOutcome.removed.message, KeyRemovalOutcome.nothingStored.message,
                    KeyRemovalOutcome.failed(expectedMessage).message,
                    "\(store)", store.debugDescription, String(reflecting: store)]
    let joined = everyString.joined(separator: "\u{1}")
    // Not just the whole key: any run of it, down to the first four characters
    // ("masked or partial" is exactly what write-only forbids).
    let fragments = [keyA, keyB].flatMap { key -> [String] in
        (4...min(key.count, 24)).map { String(key.prefix($0)) } + [String(key.suffix(6))]
    }
    let leaks = fragments.filter { joined.contains($0) }
    check("transcription: no string the section can render contains the key or any 4+ character "
          + "fragment of it (\(everyString.count) strings, \(fragments.count) fragments)"
          + (leaks.isEmpty ? "" : " — LEAKED \(leaks.count)"),
          leaks.isEmpty)

    // Negative control: a scan that cannot catch a leak proves nothing. Plant a
    // masked-looking fragment, the exact thing write-only forbids, and
    // confirm the same scan flags it.
    let planted = "Key stored: \(keyA.prefix(4))…\(keyA.suffix(4))"
    check("transcription: the leak scan actually catches a partially masked key",
          fragments.contains { planted.contains($0) })

    // The type system, not just the strings: the section's own state carries no
    // secret, so a stored key and an equal-state status are indistinguishable.
    check("transcription: the section's state is presence-only (two probes of a stored key are ==, "
          + "and equality cannot depend on a value nothing holds)",
          StoredKeyState.probe(store) == StoredKeyState.probe(store)
          && TranscriptionStatus(engine: .elevenlabs, keyState: .stored)
             == TranscriptionStatus(engine: .elevenlabs, keyState: .stored))

    // ---- nothing plaintext outside the Keychain ---------------

    guard let defaults = UserDefaults(suiteName: service) else {
        check("transcription: scratch defaults suite", false)
        _ = try? store.delete()
        return 1
    }
    let settings = AppSettings(defaults: defaults)

    // Engine choice round-trips, persisted as the contract string.
    check("transcription: the engine choice commits and reads back as the contract identifier",
          settings.commit(transcriptionEngine: .elevenlabs) == .saved
          && defaults.object(forKey: AppSettings.engineKey) as? String == "elevenlabs"
          && AppSettings(defaults: defaults).transcriptionEngine == .elevenlabs
          && settings.commit(transcriptionEngine: .local) == .saved
          && AppSettings(defaults: defaults).transcriptionEngine == .local)
    _ = settings.commit(transcriptionEngine: .elevenlabs)

    let dumped = String(describing: defaults.dictionaryRepresentation())
        + String(describing: UserDefaults.standard.dictionaryRepresentation())
    check("transcription: the key never reaches UserDefaults, next door to the engine choice",
          !dumped.contains(keyA) && !dumped.contains(keyB))

    // ---- the section does not depend on a project -------------
    // This process has no AppModel and no bundle — the state of the app sitting
    // on the home screen. Everything above was computed in it.
    check("transcription: the section is app scoped — nothing it renders takes a project, and the "
          + "Transcription and API key panes are available with no project open",
          [SettingsPane.transcription, .apiKey].allSatisfy {
              $0.group == .application && $0.isAvailable(hasProject: false)
              && $0.isAvailable(hasProject: true) && $0.unavailableReason(hasProject: false) == nil })

    // ---- Reset to Defaults cannot touch either ------------------------------
    let projectDir = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("\(service)-project")
    try? FileManager.default.createDirectory(at: projectDir, withIntermediateDirectories: true)
    let settingsJSON = projectDir.appendingPathComponent("settings.json")
    var values: [String: Double] = [:]
    for k in EngineTuning.knobs { values[k.key] = k.def + 1 }
    for k in EngineTuning.knobs { values[k.key] = k.def }        // the Reset button's whole action
    let resetOverrides = values.filter { key, v in EngineTuning.byKey(key).map { $0.def != v } ?? false }
    _ = EngineTuning.commit(resetOverrides, to: settingsJSON, reprocess: false)
    let knobsMentionCredentials = EngineTuning.knobs.contains {
        let k = ($0.key + $0.label).lowercased()
        return k.contains("engine") || k.contains("api") || k.contains("key")
            || k.contains("eleven") || k.contains("whisper")
    }
    check("transcription: Reset to Defaults touches engine tuning only — no knob is the engine "
          + "choice or the key, and after a reset+save both survive untouched",
          !knobsMentionCredentials && resetOverrides.isEmpty
          && !FileManager.default.fileExists(atPath: settingsJSON.path)
          && StoredKeyState.probe(store) == .stored
          && AppSettings.storedEngine(in: defaults) == .elevenlabs)

    // A project bundle is scanned for the key too: it must not be in there.
    var projectLeak = false
    if let names = try? FileManager.default.contentsOfDirectory(atPath: projectDir.path) {
        for name in names {
            let text = (try? String(contentsOf: projectDir.appendingPathComponent(name),
                                    encoding: .utf8)) ?? ""
            if text.contains(keyA) || text.contains(keyB) { projectLeak = true }
        }
    }
    check("transcription: nothing written to a project bundle contains the key", !projectLeak)
    try? FileManager.default.removeItem(at: projectDir)

    // ---- removal, without a display ---------------------------
    let removal = removeStoredKey(from: store)
    check("transcription: Remove key removes it and the section falls back to \"not stored\"",
          removal == .removed && StoredKeyState.probe(store) == .absent
          && (try? store.itemCount()) == 0)
    check("transcription: removing again is a benign \"there was none\", not an error",
          removeStoredKey(from: store) == .nothingStored)
    let brokenRemoval = removeStoredKey(from: failing)
    check("transcription: a Keychain failure during removal is reported, not silently \"removed\"",
          brokenRemoval == .failed(expectedMessage))

    defaults.synchronize()
    _ = try? store.delete()             // belt and braces: leave no item under the scratch service
    return ok ? 0 : 1
}

/// Parent-side transcription checks, run from `--drive`. Spawns the self-check
/// above as a short-lived child, then — with the writer fully exited — cleans up
/// the scratch defaults domain it left and proves nothing remains: no Keychain
/// item under the scratch service, nothing in ~/Library/Preferences, and the
/// user's real ElevenLabs item neither created nor disturbed.
func driveTranscriptionChecks(_ check: (String, Bool) -> Void) {
    let service = "com.eternalllight.thegraycut.uicheck-\(getpid())-\(UUID().uuidString.prefix(8))"
    let store = APIKeyStore(service: service)
    let scratchPlist = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Preferences/\(service).plist")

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

    // The user's own key is none of this harness's business: attribute-only, so
    // it cannot prompt, and it must read the same before and after.
    let realStore = APIKeyStore()
    let realBefore = try? realStore.hasKey()

    defer {
        _ = try? store.delete()
        _ = run("/usr/bin/defaults", ["delete", service])
        try? FileManager.default.removeItem(at: scratchPlist)
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("\(service)-project"))
        let (secRC, _) = run("/usr/bin/security", ["find-generic-password", "-s", service])
        check("transcription: drive left nothing behind (no scratch plist, 0 items under the test "
              + "service, `security find-generic-password` rc \(secRC))",
              !FileManager.default.fileExists(atPath: scratchPlist.path)
              && ((try? store.itemCount()) ?? -1) == 0 && secRC != 0)
        let realAfter = try? realStore.hasKey()
        check("transcription: the user's real ElevenLabs item was neither created, read nor "
              + "disturbed (before: \(realBefore.map(String.init) ?? "unknown"), "
              + "after: \(realAfter.map(String.init) ?? "unknown"))",
              realBefore == realAfter)
    }

    let selfPath = Bundle.main.executablePath ?? CommandLine.arguments[0]
    let (rc, out) = run(selfPath, ["--transcription-selfcheck", service])
    if !out.isEmpty { print(out) }
    check("transcription: settings-section self-check subprocess passed", rc == 0)
}
