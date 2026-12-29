import AppKit

func sampleScreencast(_ id: String, _ readiness: String, enabled: Bool? = nil, audio: Bool = true, usage: Int = 0) -> MediaEntry {
    MediaEntry(id: id, role: "screencast",
               asset: BrollAsset(id: id, path: "/nonexistent/\(id).mp4", filename: "\(id).mp4", sha256: "", size: 0, mtime: 0,
                                 durationS: 60, timebase: 30, width: 1920, height: 1080, rFrameRate: "30/1", avgFrameRate: "30/1",
                                 isVfr: false, hasAudio: audio, audioChannels: audio ? 1 : 0, audioSampleRate: audio ? 48000 : 0,
                                 rotation: 0, wavPath: "", isExternal: true),
               readiness: readiness, progress: 0, available: true, usageCount: usage, enabled: enabled)
}

@MainActor
func runScreencastSwitchSelfCheck() -> Bool {
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        func wait(_ what: String, _ done: () -> Bool) throws {
            let deadline = Date().addingTimeInterval(5)
            while !done(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(done(), "timed out waiting for \(what)")
        }
        func pause(_ seconds: Double) { RunLoop.main.run(until: Date().addingTimeInterval(seconds)) }

        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let older = try encoder.encode(["media": [sampleScreencast("a", "ready")]])
        try expect(!String(decoding: older, as: UTF8.self).contains("enabled"), "a row without a switch was written with one")
        let decoded = try EngineClient.decoder().decode(BrollMediaReply.self, from: older).media[0]
        try expect(decoded.enabled == nil, "a reply without the switch did not decode")

        let model = AppModel()
        try expect(!model.isScreencastOff(decoded), "a row from an older engine counts as off")
        let stub = ScreencastSwitchStub([sampleScreencast("a", "pending"), sampleScreencast("b", "pending"),
                                         sampleScreencast("c", "failed")])
        model.engine = EngineClient(writeLine: { line in
            let request = try JSONSerialization.jsonObject(with: line) as? [String: Any] ?? [:]
            Task { @MainActor in model.engine?.handleLine(try await stub.reply(to: request)) }
        })
        model.phase = .review
        model.mediaEntries = stub.rows
        try expect(model.canRetryProjectMedia("c"), "a failed, switched-on screencast offers no Retry")

        stub.hold = "media.prepare"
        model.scheduleBrollWork()
        try wait("the first transcription to start") { stub.calls == ["media.prepare a"] }
        model.setScreencastEnabled("b", false)
        try expect(model.isScreencastOff(model.mediaEntries[1]) && model.mediaSwitchPending == ["b": false],
                   "the row did not show the new position at once")
        model.setScreencastEnabled("b", true)
        try expect(model.mediaSwitchPending == ["b": false], "a second click was accepted before the reply")
        pause(0.4)
        try expect(stub.calls == ["media.prepare a"], "the switch did not wait for the transcription: \(stub.calls)")
        let switchEngine = model.engine
        model.errorMessage = nil
        model.run()
        model.resetToSetup()
        model.openProject(at: URL(fileURLWithPath: "/nonexistent/project.thegraycut"))
        try expect(model.engine === switchEngine && model.phase == .review && model.mediaSwitchPending == ["b": false]
                   && model.errorMessage == nil && stub.calls == ["media.prepare a"],
                   "a run or project change went ahead of a pending switch: \(model.errorMessage ?? "") \(stub.calls)")
        stub.hold = nil
        stub.release?.resume()
        stub.release = nil
        try wait("media.enable after the transcription") { stub.calls.last == "media.enable b false" && model.mediaSwitchPending.isEmpty }
        pause(0.6)
        try expect(stub.calls == ["media.prepare a", "media.enable b false"],
                   "a switched-off screencast was sent to media.prepare: \(stub.calls)")
        try expect(model.mediaEntries.map(\.enabled) == [nil, false, nil] && model.isScreencastOff(model.mediaEntries[1]),
                   "the reply's media list was not adopted")

        model.mediaEntries = [sampleScreencast("a", "ready"), sampleScreencast("b", "ready", enabled: false),
                              sampleScreencast("c", "failed", enabled: false), sampleScreencast("d", "pending", enabled: false)]
        try expect(model.readyScreencastCount == 1, "a switched-off screencast counts as ready: \(model.readyScreencastCount)")
        try expect(model.screencastWaitStatus == nil,
                   "the waiting text counts a switched-off screencast: \(model.screencastWaitStatus ?? "")")
        try expect(!model.canRetryProjectMedia("c"), "a switched-off screencast offers Retry")
        model.mediaEntries[3].enabled = true
        try expect(model.screencastWaitStatus == "Waiting for screencasts: 1 of 2 ready",
                   "unexpected waiting text: \(model.screencastWaitStatus ?? "none")")

        let withMap = try encoder.encode(["media": [mappedScreencast("s", "mapped", done: 60, readiness: "no_audio", audio: false)]])
        let sent = String(decoding: withMap, as: UTF8.self)
        try expect(sent.contains(#""footage_map":{"#) && sent.contains(#""done_s":60"#), "the map state has other names on the wire: \(sent)")
        let mapped = try EngineClient.decoder().decode(BrollMediaReply.self, from: withMap).media[0]
        try expect(mapped.footageMap == FootageMapState(state: "mapped", doneS: 60) && decoded.footageMap == nil,
                   "the map state did not decode")
        model.mediaEntries = [mapped, mappedScreencast("t", "partial", done: 30, readiness: "no_audio", audio: false),
                              sampleScreencast("u", "no_audio", audio: false),
                              mappedScreencast("v", "mapped", done: 60, readiness: "no_audio", enabled: false, audio: false),
                              mappedScreencast("w", "mapped", done: 60, readiness: "pending")]
        try expect(model.readyScreencastCount == 1,
                   "only a switched-on silent screencast with a whole map counts as ready: \(model.readyScreencastCount)")
        try expect(model.screencastWaitStatus == "Waiting for screencasts: 0 of 1 ready",
                   "the waiting text counts silent screencasts: \(model.screencastWaitStatus ?? "none")")

        let failed = sampleScreencast("a", "failed"), silent = sampleScreencast("s", "no_audio", audio: false)
        let missing = MediaEntry(id: "m", role: "screencast", asset: failed.asset, readiness: "failed", progress: 0, available: false, usageCount: 0)
        for (rows, text) in [
            ([sampleScreencast("a", "failed", audio: false), silent], "No switched-on screencast is ready. A screencast failed. Its row in the media bin says why. A screencast without sound needs a footage map."),
            ([failed, sampleScreencast("b", "pending")], "No switched-on screencast is ready. Wait for transcription to finish. A screencast without sound needs a footage map."),
            ([missing, silent, sampleScreencast("o", "failed", enabled: false)], "No switched-on screencast is ready. A screencast without sound needs a footage map."),
        ] {
            model.mediaEntries = rows
            var facts = model.coverageFacts
            facts.hasModel = true
            var short: ChatJobOutcome?
            Task { short = await model.fillShort("fixture") }
            try wait("the short's refusal") { short != nil }
            let said = [model.runBroll(method: "broll.keep"), model.errorMessage, short?.text, Coverage.blocker(.startOver, facts)]
            try expect(said.allSatisfy { $0 == text }, "no ready screencast among \(rows.map(\.readiness)) says: \(said)")
        }

        stub.rows = [sampleScreencast("a", "ready"), sampleScreencast("b", "pending", enabled: false)]
        stub.calls = []
        model.mediaEntries = stub.rows
        model.setScreencastEnabled("b", true)
        try wait("the switched-on screencast to be transcribed") {
            stub.calls == ["media.enable b true", "media.prepare b"] && model.mediaEntries.last?.readiness == "ready"
        }

        stub.refuse = "the settings file is locked"
        stub.calls = []
        model.errorMessage = nil
        model.setScreencastEnabled("a", false)
        try expect(model.isScreencastOff(model.mediaEntries[0]), "the row did not flip before the refusal")
        try wait("the refused switch to come back") { model.mediaSwitchPending.isEmpty && model.errorMessage != nil }
        try expect(!model.isScreencastOff(model.mediaEntries[0])
                   && model.errorMessage == "Could not switch the screencast off: the settings file is locked",
                   "a refused switch stayed off or hid the reason: \(model.errorMessage ?? "")")

        stub.calls = []
        model.brollBusy = true
        model.setScreencastEnabled("a", false)
        model.brollBusy = false
        pause(0.2)
        try expect(stub.calls.isEmpty && model.mediaSwitchPending.isEmpty, "the switch worked while the timeline was locked")

        stub.refuse = nil
        stub.hold = "media.enable"
        model.setScreencastEnabled("a", false)
        try wait("the switch to reach the engine") { stub.calls == ["media.enable a false"] }
        var waiterSaw: Bool??
        let engine = model.engine!
        Task { if await model.waitForBrollPreparation(engine) { waiterSaw = model.mediaEntries.first?.enabled } }
        pause(0.4)
        try expect(waiterSaw == nil, "a run went ahead of a pending switch")
        stub.hold = nil
        stub.release?.resume()
        stub.release = nil
        try wait("the waiting run to go ahead") { waiterSaw != nil }
        try expect(waiterSaw == .some(false), "a run went ahead before the switch's reply was adopted")

        stub.rows = [sampleScreencast("a", "pending"), sampleScreencast("b", "pending")]
        stub.calls = []
        model.mediaEntries = stub.rows
        stub.hold = "broll.sections"
        model.scheduleBrollWork()
        try wait("the refresh after the transcription") { stub.release != nil }
        stub.rows[0].clicksNote = "5 clicks found"
        model.setScreencastEnabled("b", false)
        try wait("the switch during the refresh") { model.mediaSwitchPending.isEmpty }
        stub.hold = nil
        stub.release?.resume()
        stub.release = nil
        try wait("the refresh to finish") { model.brollScheduler == nil }
        try expect(stub.calls == ["media.prepare a", "media.enable b false"] && model.mediaEntries == stub.rows,
                   "a refresh undid the switch: \(stub.calls) \(model.mediaEntries.map(\.enabled))")

        stub.rows = [sampleScreencast("a", "ready"), sampleScreencast("b", "ready")]
        model.mediaEntries = stub.rows
        var list: BrollMediaReply?
        var sections: BrollSectionsReply?
        var edit: EditResult?
        Task {
            list = try await engine.call("media.list", as: BrollMediaReply.self)
            sections = try await engine.call("broll.sections", as: BrollSectionsReply.self)
            edit = try await engine.call("edits.apply", as: EditResult.self)
        }
        try wait("the replies before the switch") { edit != nil }
        model.setScreencastEnabled("b", false)
        try wait("the switch after them") { model.mediaSwitchPending.isEmpty }
        model.adoptBin(list!, sections!)
        try expect(model.mediaEntries == stub.rows, "a late list undid the switch: \(model.mediaEntries.map(\.enabled))")
        model.adoptBroll(edit!)
        try expect(model.mediaEntries == stub.rows, "a late edit undid the switch: \(model.mediaEntries.map(\.enabled))")

        let notes = ["5 clicks found", "No clicks: the recording is 21.00 s long but the video is 20.00 s"]
        stub.rows = ["a", "b", "c"].map { sampleScreencast($0, "ready") }
        for (index, note) in notes.enumerated() { stub.rows[index].clicksNote = note }
        Task { await model.refreshBroll() }
        try wait("the click notes") { model.mediaEntries.map(\.clicksNote) == [notes[0], notes[1], nil] }
        try expect(stub.focuseeFolder == AppSettings.shared.focuseeFolder, "the FocuSee folder did not reach media.list")
        _ = NSApplication.shared
        let host = InspectorHost(MediaBinView().environmentObject(model), size: NSSize(width: 268, height: 760))
        defer { host.close() }
        try expect(notes.allSatisfy { host.has($0) }, "the media items do not show their click notes")
        model.teardown()

        print("PASS  screencast switch: waits for a transcription, holds runs until it lands, keeps an off file from preparation, and comes back when refused")
        return true
    } catch {
        print("FAIL  screencast switch: \(error)")
        return false
    }
}

@MainActor
private final class ScreencastSwitchStub {
    var rows: [MediaEntry]
    var calls: [String] = []
    var hold: String?
    var release: CheckedContinuation<Void, Never>?
    var refuse: String?
    var focuseeFolder: String?

    init(_ rows: [MediaEntry]) { self.rows = rows }

    func reply(to request: [String: Any]) async throws -> Data {
        var line: [String: Any] = ["id": request["id"] ?? 0]
        do {
            let result = try await call(request["method"] as? String ?? "", request["params"] as? [String: Any])
            line["result"] = try JSONSerialization.jsonObject(with: result)
        } catch { line["error"] = ["message": "\(error)"] }
        return try JSONSerialization.data(withJSONObject: line)
    }

    private func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        switch method {
        case "media.prepare":
            let id = (params?["media_ids"] as? [String])?.first ?? ""
            calls.append("media.prepare \(id)")
            if hold == method { await withCheckedContinuation { release = $0 } }
            if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].readiness = "ready" }
            return Data("{}".utf8)
        case "media.enable":
            let id = params?["media_id"] as? String ?? ""
            let enabled = params?["enabled"] as? Bool ?? true
            calls.append("media.enable \(id) \(enabled)")
            if hold == method { await withCheckedContinuation { release = $0 } }
            if let refuse { throw AppError(refuse) }
            if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].enabled = enabled }
            return try list()
        case "media.list":
            focuseeFolder = params?["focusee_folder"] as? String
            return try list()
        case "edits.apply":
            var edit: [String: Any] = ["revision": 1, "can_undo": false, "can_redo": false, "log": [Any](),
                                       "timeline": ["timebase": 30, "segments": [Any](), "assets": [String: Any](),
                                                    "sequence_format": ["width": 1920, "height": 1080, "fps": 30]] as [String: Any]]
            edit["media"] = (try JSONSerialization.jsonObject(with: list()) as? [String: Any])?["media"]
            return try JSONSerialization.data(withJSONObject: edit)
        case "broll.sections":
            if hold == method { await withCheckedContinuation { release = $0 } }
            return Data(#"{"sections": []}"#.utf8)
        default:
            throw AppError("unexpected request \(method)")
        }
    }

    private func list() throws -> Data {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        return try encoder.encode(["media": rows])
    }
}
