// Run-start engine selection and key transport, against the REAL engine over the
// real wire — what the engine says back, not what the app believes it said.
//
// Unattended by construction: the key is a fake minted in-process, no Keychain
// item is touched, no UserDefaults suite is opened, and the handshake makes no
// network call.

import Foundation

/// A key-shaped string that is not a key. Minted per run so it cannot collide
/// with anything on disk, and deliberately sharing no text with the wording the
/// engine or the app can legitimately emit, so the leak scan below cannot raise
/// a false alarm — or be quietly weakened until it stops catching a real leak.
private func mintFakeKey(_ tag: String) -> String {
    "sk_" + tag + UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
}

/// Every 4+ character run of `key` a leak could show up as — the whole thing,
/// every prefix, and the tail a "masked" render would keep.
private func fragments(of key: String) -> [String] {
    (4...min(key.count, 24)).map { String(key.prefix($0)) } + [String(key.suffix(6))]
}

/// Run-start engine selection + key transport, against the real engine.
func driveEngineSelectionChecks(_ check: (String, Bool) -> Void) async {
    let handshakeKey = mintFakeKey("77")
    let environmentKey = mintFakeKey("88")

    // ---- the params builder itself, before anything is sent ------------------
    let withKey = initializeParams(engine: .elevenlabs, apiKey: handshakeKey)
    let withoutKey = initializeParams(engine: .local, apiKey: nil)
    check("engine selection: initialize params carry the contract identifier, and apiKeys is "
          + "OMITTED entirely when no key is stored rather than sent empty",
          withKey["engine"] as? String == "elevenlabs"
          && (withKey["apiKeys"] as? [String: String])?["elevenlabs"] == handshakeKey
          && withoutKey["engine"] as? String == "local"
          && withoutKey["apiKeys"] == nil
          && withoutKey.count == 2 && withoutKey["features"] as? [String] == ["graphics_jobs", "render_graphics", "generate_graphics"])

    let engine = EngineClient()
    var wire: [String] = []          // every raw response, for the leak scan

    func initialize(_ params: [String: Any]) async throws -> InitInfo {
        let raw = try await engine.call("initialize", params)
        wire.append(String(decoding: raw, as: UTF8.self))
        return try EngineClient.decoder().decode(InitInfo.self, from: raw)
    }

    do {
        // Poison the environment the child would inherit. The engine has an
        // ELEVENLABS_API_KEY fallback for headless CLI use, and EngineClient
        // copies the parent environment wholesale — so if start() did not strip
        // it, a stale shell variable would silently stand in for the Keychain
        // and a key the user deleted in Settings would keep working. Set only
        // across start(), which is where the child's environment is fixed.
        setenv("ELEVENLABS_API_KEY", environmentKey, 1)
        try engine.start()
        unsetenv("ELEVENLABS_API_KEY")

        // ---- hosted engine, no key supplied ---------------------------------
        // Also the regression guard for the breaking decode: a hosted handshake
        // returns "model": null, which a non-optional field cannot decode. Every
        // assertion below only exists because this decode succeeded.
        let none = try await initialize(initializeParams(engine: .elevenlabs, apiKey: nil))
        check("engine selection: a hosted handshake DECODES (model is null for ElevenLabs) — "
              + "selected \(none.engine.selected), available \(none.engine.available.joined(separator: "+"))",
              none.engine.selected == "elevenlabs" && none.model == nil && none.engine.model == nil
              && none.engine.available.sorted() == ["elevenlabs", "local"])
        check("engine selection: ElevenLabs with no key is not ready and reports exactly [apiKey] "
              + "(missing \(none.engine.missing)) — an omitted apiKeys param is not an error",
              none.engine.ready == false && none.engine.missing == ["apiKey"]
              && none.engine.needsApiKey && none.engine.requiresApiKey)
        check("engine selection: the app never lets the engine read ELEVENLABS_API_KEY — the "
              + "parent process had one set across start() and the child did not get it "
              + "(apiKeys.elevenlabs = \(none.apiKeys?["elevenlabs"].map(String.init) ?? "nil"))",
              none.apiKeys?["elevenlabs"] == false)
        check("engine selection: a hosted engine never triggers a Whisper download and never "
              + "shows any Whisper UI (requiresModel \(none.engine.requiresModel))",
              none.engine.requiresModel == false && none.engine.needsModelDownload == false)

        // ---- hosted engine, key supplied in the handshake --------------------
        let keyed = try await initialize(initializeParams(engine: .elevenlabs, apiKey: handshakeKey))
        check("engine selection: ElevenLabs WITH a key is ready — requiresModel false, missing [] "
              + "(ready \(keyed.engine.ready), missing \(keyed.engine.missing))",
              keyed.engine.ready && keyed.engine.requiresModel == false
              && keyed.engine.missing.isEmpty && keyed.engine.message.isEmpty
              && keyed.engine.needsModelDownload == false && keyed.engine.needsApiKey == false)
        check("engine selection: the result's apiKeys presence map confirms the engine received "
              + "the key and contains booleans only",
              keyed.apiKeys?["elevenlabs"] == true && (keyed.apiKeys?.count ?? 0) >= 1)

        // The typed decode above cannot see a string that decoding would reject,
        // so assert the shape on the RAW response too.
        let rawKeyed = wire.last ?? ""
        let rawObject = (try? JSONSerialization.jsonObject(with: Data(rawKeyed.utf8))) as? [String: Any]
        let presence = rawObject?["apiKeys"] as? [String: Any] ?? [:]
        check("engine selection: every apiKeys value on the wire is a Bool, never a string "
              + "(\(presence.count) engine(s))",
              !presence.isEmpty && presence.values.allSatisfy { $0 is Bool }
              && presence.values.allSatisfy { !($0 is String) })

        // ---- the key is deleted in Settings: "" clears it, same process ------
        let cleared = try await initialize(initializeParams(engine: .elevenlabs, apiKey: ""))
        check("engine selection: clearing the key (the user removed it in Settings) makes the same "
              + "engine not ready again — ready \(cleared.engine.ready), missing \(cleared.engine.missing)",
              cleared.engine.ready == false && cleared.engine.missing == ["apiKey"]
              && cleared.apiKeys?["elevenlabs"] == false)

        // ---- local engine is untouched by all of the above -------------------
        let local = try await initialize(initializeParams(engine: .local, apiKey: nil))
        check("engine selection: the local engine still requires the Whisper model and no key "
              + "(requiresModel \(local.engine.requiresModel), requiresApiKey \(local.engine.requiresApiKey), "
              + "model present \(local.model?.present.description ?? "nil"))",
              local.engine.selected == "local" && local.engine.requiresModel
              && local.engine.requiresApiKey == false && local.model != nil
              && local.engine.model?.present == local.model?.present)
        check("engine selection: the Whisper download gate is engine.missing, not the top-level "
              + "model field (offer \(local.engine.needsModelDownload) == missing-contains-model "
              + "\(local.engine.missing.contains("model")))",
              local.engine.needsModelDownload == local.engine.missing.contains("model")
              && local.engine.needsModelDownload == (local.engine.requiresModel
                                                     && local.engine.model?.present != true))

        // ---- an unknown identifier changes nothing on the server -------------
        var refused = false
        do { _ = try await initialize(["engine": "warp-drive-whisper"]) } catch { refused = true }
        let after = try await initialize([:])
        check("engine selection: an unknown engine id is refused and leaves the selection alone "
              + "(still \(after.engine.selected))",
              refused && after.engine.selected == "local")

        await engine.shutdown()
    } catch {
        unsetenv("ELEVENLABS_API_KEY")
        check("engine selection: drive threw: \(error)", false)
        engine.terminate()
    }

    // ---- nothing the engine said back, and nothing the app says, is the key --
    let appStrings = [AppModel.missingKeyMessage(.elevenlabs), AppModel.missingKeyMessage(.local),
                      "\(initializeParams(engine: .elevenlabs, apiKey: nil))"]
    let joined = (wire + appStrings).joined(separator: "\u{1}")
    let leakFragments = fragments(of: handshakeKey) + fragments(of: environmentKey)
    let leaks = leakFragments.filter { joined.contains($0) }
    check("engine selection: no engine response and no app-facing message contains the key or any "
          + "4+ character fragment of it (\(wire.count) wire responses, \(leakFragments.count) "
          + "fragments)" + (leaks.isEmpty ? "" : " — LEAKED \(leaks.count)"),
          leaks.isEmpty)
    // A scan that cannot catch a leak proves nothing.
    check("engine selection: that same scan does catch a planted, partially masked key",
          leakFragments.contains { "key=\(handshakeKey.prefix(6))…".contains($0) })

    check("engine selection: the no-key failure names the engine and points at Settings, and "
          + "carries nothing from the Keychain",
          AppModel.missingKeyMessage(.elevenlabs).contains("ElevenLabs")
          && AppModel.missingKeyMessage(.elevenlabs).contains("Settings")
          && AppModel.missingKeyMessage(.elevenlabs) != AppModel.missingKeyMessage(.local))
}
