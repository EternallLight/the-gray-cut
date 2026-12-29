import Foundation

func mappedScreencast(_ id: String, _ state: String?, done: Double = 0, readiness: String = "ready", enabled: Bool? = nil,
                      audio: Bool = true, usage: Int = 0) -> MediaEntry {
    var entry = sampleScreencast(id, readiness, enabled: enabled, audio: audio, usage: usage)
    entry.footageMap = state.map { FootageMapState(state: $0, doneS: done) }
    return entry
}

@MainActor
func runFootageMapSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-footage-map-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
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

        let reply = Data(#"""
            {"media": [{"id": "a", "role": "screencast", "readiness": "ready", "progress": 0, "available": true, "usage_count": 0,
                        "enabled": true, "footage_map": {"state": "partial", "done_s": 120},
                        "asset": {"id": "a", "path": "/nonexistent/a.mp4", "filename": "a.mp4", "sha256": "", "size": 0, "mtime": 0,
                                  "duration_s": 300, "timebase": 30, "width": 1920, "height": 1080, "r_frame_rate": "30/1",
                                  "avg_frame_rate": "30/1", "is_vfr": false, "has_audio": true, "audio_channels": 1,
                                  "audio_sample_rate": 48000, "rotation": 0, "wav_path": "", "is_external": true}}]}
            """#.utf8)
        let decoded = try EngineClient.decoder().decode(BrollMediaReply.self, from: reply).media[0]
        try expect(decoded.footageMap == FootageMapState(state: "partial", doneS: 120), "the map state of a row did not decode")
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let older = try EngineClient.decoder().decode(BrollMediaReply.self, from: encoder.encode(["media": [sampleScreencast("a", "ready")]]))
        try expect(older.media[0].footageMap == nil, "a row without a map state did not decode")
        try expect(["mapped", "partial", "none"].map { FootageMapState(state: $0, doneS: 0).label } == ["Mapped", "Partly mapped", "Not mapped"],
                   "the map state labels are wrong")

        let whole = FootageEstimate(provider: "claude", screencasts: 4, seconds: 2829.1, stretches: 25, costUsd: 0.3819, timeS: 342.3, files: [])
        try expect(FootageText.question(whole) == "Map 4 screencasts with Claude Haiku 5.5?", "question: \(FootageText.question(whole))")
        try expect(FootageText.detail(whole) == "The AI watches 47 minutes of footage once: about $0.38 and 6 minutes. One frame every two seconds goes to Anthropic. Editing waits until it is done. You can cancel and continue later.",
                   "question text: \(FootageText.detail(whole))")
        let one = FootageEstimate(provider: "claude", screencasts: 1, seconds: 20, stretches: 1, costUsd: 0.0027, timeS: 90, files: [])
        try expect(FootageText.question(one) == "Map 1 screencast with Claude Haiku 5.5?"
                   && FootageText.detail(one).hasPrefix("The AI watches 1 minute of footage once: about $0.00 and 2 minutes."),
                   "one short file: \(FootageText.question(one)) \(FootageText.detail(one))")
        let codex = FootageEstimate(provider: "codex", screencasts: 4, seconds: 2829.1, stretches: 25, costUsd: nil, timeS: nil, files: [])
        try expect(FootageText.question(codex) == "Map 4 screencasts with GPT-6.1 Terra?"
                   && FootageText.detail(codex) == "The AI watches 47 minutes of footage once. It counts toward your Codex plan. One frame every two seconds goes to OpenAI. Editing waits until it is done. You can cancel and continue later.",
                   "Codex question: \(FootageText.question(codex)) \(FootageText.detail(codex))")
        try expect(FootageText.took(340.4) == "5 min 40 s" && FootageText.took(48.2) == "48 s", "elapsed time text is wrong")
        try expect(AppModel.footageMapParams(provider: "claude", executable: "/opt/claude")as? [String: String] == ["provider": "claude", "executable": "/opt/claude"]
                   && AppModel.footageMapParams(provider: "codex", executable: "/opt/codex") as? [String: String] == ["provider": "codex", "executable": "/opt/codex"]
                   && AppModel.footageMapParams(provider: "claude", executable: "") as? [String: String] == ["provider": "claude"],
                   "the provider or its tool path is not sent")
        try expect(EngineClient.asyncMethods.contains("footage.map"), "footage.map is not counted as a running operation")

        let mp4 = root.appendingPathComponent("render.mp4")
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        try Data("x".utf8).write(to: mp4)
        var (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("A.thegraycut"), scriptSource: nil, inputs: [])
        meta.lastExports = ["mp4": mp4.path]
        try bundle.write(meta)
        let model = AppModel()
        model.adopt(bundle, meta)
        let stub = FootageMapStub()
        let engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
        engine.onBrollNotification = { method, data in Task { @MainActor in model.receiveBrollNotification(method, data: data) } }
        stub.push = { engine.handleLine(Data($0.utf8)) }
        model.engine = engine
        model.phase = .review

        model.mediaEntries = [mappedScreencast("a", "mapped", done: 60), mappedScreencast("b", "none", enabled: false)]
        try expect(model.footageMapBlocker == "No switched-on screencast is left to map.", "blocker with nothing left: \(model.footageMapBlocker ?? "none")")
        model.askMapFootage()
        pause(0.2)
        try expect(stub.calls.isEmpty && model.footageQuestion == nil, "Map footage asked with nothing left to map: \(stub.calls)")

        stub.rows = [mappedScreencast("a", "none"), mappedScreencast("b", "none", enabled: false), mappedScreencast("c", "mapped", done: 60),
                     mappedScreencast("d", "none", readiness: "pending")]
        model.mediaEntries = stub.rows
        try expect(model.footageMapBlocker == nil, "blocker with a file to map: \(model.footageMapBlocker ?? "")")
        model.brollBusy = true
        try expect(model.footageMapBlocker == "Wait for the current task to finish.", "Map footage is offered during Fill")
        model.brollBusy = false
        model.mediaSwitchPending = ["a": false]
        try expect(model.footageMapBlocker == "Wait for the current task to finish.", "Map footage is offered while a switch is pending")
        model.mediaSwitchPending = [:]
        model.brollMutationCount = 1
        try expect(model.footageMapBlocker == "Wait for the current task to finish.", "Map footage is offered while a file change waits")
        model.brollMutationCount = 0

        stub.estimate = #"{"provider": "claude", "screencasts": 2, "seconds": 120, "stretches": 3, "cost_usd": 0.0162, "time_s": 90, "files": [{"media_id": "a", "seconds": 60, "stretches": 2, "cost_usd": 0.0081}, {"media_id": "d", "seconds": 60, "stretches": 1, "cost_usd": 0.0081}]}"#
        model.askMapFootage()
        try wait("the estimate") { model.footageQuestion != nil }
        try expect(stub.calls == ["footage.estimate"] && model.footageQuestion?.stretches == 3 && !model.footageMapping,
                   "the question did not come from footage.estimate alone: \(stub.calls)")
        model.footageQuestion = nil
        pause(0.2)
        try expect(stub.calls == ["footage.estimate"] && !model.footageMapping, "declining the question started a run: \(stub.calls)")

        stub.hold = "media.prepare"
        model.scheduleBrollWork()
        try wait("the transcription to start") { stub.calls.last == "media.prepare d" }
        model.askMapFootage()
        try wait("the second estimate") { model.footageQuestion != nil }
        let question = model.footageQuestion!
        model.startFootageMap(question)
        try expect(model.footageQuestion == nil && model.footageRun?.title == "Waiting for the editor to be free…" && !model.canEditTimeline
                   && model.footageMapBlocker == "Footage is being mapped.",
                   "the waiting state is wrong: \(model.footageRun?.title ?? "no run")")
        pause(0.4)
        try expect(!stub.calls.contains { $0.hasPrefix("footage.map") }, "mapping did not wait for the transcription: \(stub.calls)")
        model.cancelFootageMap()
        try wait("the cancelled wait to end") { !model.footageMapping }
        try expect(!stub.calls.contains("cancel") && !stub.calls.contains { $0.hasPrefix("footage.map") } && model.toast == nil,
                   "cancelling the wait reached the engine: \(stub.calls)")

        model.startFootageMap(question)
        stub.progress = [#"{"method": "footage.progress", "params": {"media_id": "a", "done_s": 30, "duration_s": 60, "stretches_done": 1, "stretches_total": 3, "cost_usd": 0.011}}"#,
                         #"{"method": "footage.progress", "params": {"media_id": "d", "done_s": 60, "duration_s": 60, "stretches_done": 2, "stretches_total": 3, "cost_usd": 0.0349}}"#]
        stub.hold = "footage.map"
        stub.release?.resume()
        stub.release = nil
        let settings = AppSettings.shared
        let sent = settings.aiProvider == "claude" && !settings.aiExecutable.isEmpty ? settings.aiExecutable : "-"
        try wait("footage.map after the transcription") { stub.calls.last == "footage.map \(sent)" }
        try wait("the progress events") { model.footageRun?.done == 2 }
        try expect(model.footageRun?.title == "Mapping footage: 2 of 3 parts" && model.footageRun?.costUsd == 0.0349
                   && model.footageRun?.saved == "2 of 3 parts are saved ($0.03)",
                   "the card texts are wrong: \(model.footageRun?.title ?? "") \(model.footageRun?.saved ?? "")")
        try expect(model.mediaEntries[0].footageMap == FootageMapState(state: "partial", doneS: 30)
                   && model.mediaEntries[3].footageMap == FootageMapState(state: "mapped", doneS: 60),
                   "the rows did not follow the progress events")

        let before = stub.calls
        try expect(model.fillOrMapBusy && !model.canEditTimeline && !model.canPlanCoverage && model.hasRenderedMP4, "mapping does not lock the editor")
        model.errorMessage = nil
        model.runOutputQA()
        model.runExports([(.srt, root.appendingPathComponent("words.srt"))])
        model.planCoverage()
        model.runBroll(sectionIDs: ["section:1"])
        model.aiEditMode = true
        model.runAI()
        model.setScreencastEnabled("a", false)
        model.hideProjectMedia("c")
        model.addProjectMedia([mp4], role: "screencast")
        model.askMapFootage()
        model.run()
        let (other, _) = try ProjectBundle.create(at: root.appendingPathComponent("Other.thegraycut"), scriptSource: nil, inputs: [])
        var asked: [[String]] = []
        model.confirmStopJobs = { jobs, _ in asked.append(jobs); return false }
        model.openProject(at: other.dir)
        pause(0.6)
        model.aiEditMode = false
        try expect(asked == [["Footage map"]], "opening a project during mapping asked \(asked)")
        try expect(model.engine === engine && stub.calls == before && !model.isExporting && !model.coveragePlanning && !model.brollBusy
                   && !model.aiBusy && model.mediaSwitchPending.isEmpty && model.errorMessage == nil
                   && model.footageQuestion == nil,
                   "something started during mapping: \(stub.calls.dropFirst(before.count)) \(model.errorMessage ?? "")")

        model.cancelFootageMap()
        try wait("the cancelled run to end") { !model.footageMapping }
        try expect(stub.calls.dropFirst(before.count).first == "cancel", "Cancel did not send cancel: \(stub.calls.dropFirst(before.count))")
        try expect(model.toast?.title == "Footage mapping cancelled" && model.toast?.sticky == false
                   && model.toast?.detail == "2 of 3 parts are saved ($0.03). Press Map footage to continue." && model.errorMessage == nil,
                   "the cancelled run's toast is wrong: \(model.toast?.title ?? "none") \(model.toast?.detail ?? "")")
        try expect(model.mediaEntries == stub.rows && model.canEditTimeline, "the media list was not read again after the cancel")
        pause(0.6)
        let late = stub.calls.dropFirst(before.count).filter { !["cancel", "media.list", "broll.sections"].contains($0) }
        try expect(late.isEmpty, "a start that was held back ran after mapping: \(late)")

        stub.hold = nil
        stub.progress = [#"{"method": "footage.progress", "params": {"media_id": "a", "done_s": 60, "duration_s": 60, "stretches_done": 1, "stretches_total": 1, "cost_usd": 0.012}}"#]
        stub.after = [mappedScreencast("a", "mapped", done: 60), mappedScreencast("b", nil, enabled: false),
                      mappedScreencast("c", "mapped", done: 60), mappedScreencast("d", "mapped", done: 60)]
        stub.result = #"{"files": [{"media_id": "a", "state": "mapped", "done_s": 60, "duration_s": 60, "error": null}, {"media_id": "b", "state": "off", "done_s": 0, "duration_s": 60, "error": null}, {"media_id": "c", "state": "mapped", "done_s": 60, "duration_s": 60, "error": null}, {"media_id": "d", "state": "mapped", "done_s": 60, "duration_s": 60, "error": null}], "error": null, "sessions": 1, "cost_usd": 0.012, "elapsed_s": 61.2}"#
        let rest = FootageEstimate(provider: "claude", screencasts: 1, seconds: 30, stretches: 1, costUsd: 0.004, timeS: 90, files: [.init(mediaId: "a", stretches: 1)])
        model.startFootageMap(rest)
        try wait("the finished run") { !model.footageMapping && model.toast?.title == "Footage mapped" }
        try expect(model.toast?.kind == .success && model.toast?.sticky == true && model.toast?.detail == "1 screencast, 1 min 1 s, $0.01",
                   "the finished run's toast is wrong: \(model.toast?.detail ?? "")")
        try expect(stub.mapParams["media_ids"] as? [String] == ["a"] && stub.mapParams["stretches"] as? Int == 1,
                   "footage.map did not get the approved files and parts: \(stub.mapParams)")
        try expect(model.mediaEntries == stub.rows && model.footageMapBlocker == "No switched-on screencast is left to map.",
                   "a mapped project still offers Map footage")
        let finished = stub.calls.count
        model.askMapFootage()
        pause(0.2)
        try expect(stub.calls.count == finished, "a second press on a mapped project reached the engine: \(stub.calls.dropFirst(finished))")

        stub.rows[0] = mappedScreencast("a", "none")
        model.mediaEntries = stub.rows
        stub.after = [mappedScreencast("a", "partial", done: 30)] + stub.rows.dropFirst()
        stub.progress = [#"{"method": "footage.progress", "params": {"media_id": "a", "done_s": 30, "duration_s": 60, "stretches_done": 1, "stretches_total": 2, "cost_usd": 0.021}}"#]
        stub.result = #"{"files": [{"media_id": "a", "state": "partial", "done_s": 30, "duration_s": 60, "error": "You've hit your usage limit."}], "error": "You've hit your usage limit.", "sessions": 2, "cost_usd": 0.021, "elapsed_s": 40}"#
        model.startFootageMap(FootageEstimate(provider: "claude", screencasts: 1, seconds: 60, stretches: 2, costUsd: 0.008, timeS: 90, files: [.init(mediaId: "a", stretches: 2)]))
        try wait("the stopped run") { !model.footageMapping && model.toast?.title == "Footage mapping stopped" }
        try expect(model.toast?.kind == .error && model.toast?.sticky == true
                   && model.toast?.detail == "You've hit your usage limit. 1 of 2 parts are saved ($0.02); press Map footage to continue."
                   && model.mediaEntries[0].footageMap?.label == "Partly mapped" && model.footageMapBlocker == nil,
                   "the stopped run's toast is wrong: \(model.toast?.detail ?? "")")

        stub.progress = [#"{"method": "footage.progress", "params": {"media_id": "a", "done_s": 60, "duration_s": 60, "stretches_done": 1, "stretches_total": 1, "cost_usd": null}}"#]
        stub.result = #"{"files": [{"media_id": "a", "state": "mapped"}], "error": null, "cost_usd": null, "elapsed_s": 61.2}"#
        model.startFootageMap(FootageEstimate(provider: "codex", screencasts: 1, seconds: 60, stretches: 1, costUsd: nil, timeS: nil, files: [.init(mediaId: "a", stretches: 1)]))
        try expect(model.footageRun?.saved == "0 of 1 parts are saved", "a Codex run shows a cost: \(model.footageRun?.saved ?? "")")
        try wait("the Codex run") { !model.footageMapping }
        try expect(stub.mapParams["provider"] as? String == "codex" && model.toast?.title == "Footage mapped"
                   && model.toast?.detail == "1 screencast, 1 min 1 s",
                   "the Codex run is wrong: \(stub.mapParams) \(model.toast?.detail ?? "")")

        stub.fail = "the engine lost the project"
        model.toast = nil
        model.startFootageMap(rest)
        try wait("the failed request") { !model.footageMapping && model.errorMessage != nil }
        try expect(model.errorMessage == "Could not map footage: the engine lost the project", "a failed request hid its reason: \(model.errorMessage ?? "")")
        try expect(model.toast?.kind == .error && model.toast?.sticky == true, "the failure of a map closes by itself")
        stub.fail = nil
        model.startFootageMap(rest)
        try expect(model.footageMapping && model.toast == nil && model.errorMessage == nil, "the next map keeps the old failure: \(model.errorMessage ?? "")")
        try wait("the next map") { !model.footageMapping }

        stub.estimate = #"{"provider": "claude", "screencasts": 0, "seconds": 0, "stretches": 0, "cost_usd": 0, "time_s": 0, "files": []}"#
        model.errorMessage = nil
        model.askMapFootage()
        try wait("the empty estimate") { model.errorMessage != nil }
        try expect(model.footageQuestion == nil && model.errorMessage?.hasPrefix("Nothing to map") == true, "an empty estimate asked a question")

        model.errorMessage = nil
        model.runOutputQA()
        try wait("Output QA to start once mapping is over") { stub.calls.contains("qa.run") }
        try wait("Output QA to end") { !model.isExporting }
        model.teardown()

        print("PASS  footage map: asks the estimate, waits for a transcription, shows progress and cost, locks every other start, and cancels, continues and stops with what is saved")
        return true
    } catch {
        print("FAIL  footage map: \(error)")
        return false
    }
}

@MainActor
private final class FootageMapStub {
    var rows: [MediaEntry] = []
    var after: [MediaEntry]?
    var calls: [String] = []
    var estimate = "{}"
    var result = "{}"
    var progress: [String] = []
    var push: ((String) -> Void)?
    var hold: String?
    var release: CheckedContinuation<Void, Never>?
    var cancelled = false
    var fail: String?
    var mapParams: [String: Any] = [:]

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        switch method {
        case "footage.estimate":
            calls.append(method)
            return Data(estimate.utf8)
        case "footage.map":
            calls.append("footage.map \(params?["executable"] as? String ?? "-")")
            mapParams = params ?? [:]
            for line in progress { push?(line) }
            if hold == method { await withCheckedContinuation { release = $0 } }
            if cancelled {
                cancelled = false
                throw RpcError(code: -32004, message: "cancelled")
            }
            if let fail { throw AppError(fail) }
            if let after { rows = after }
            return Data(result.utf8)
        case "cancel":
            calls.append(method)
            cancelled = true
            release?.resume()
            release = nil
            return Data("{}".utf8)
        case "media.prepare":
            let id = (params?["media_ids"] as? [String])?.first ?? ""
            calls.append("media.prepare \(id)")
            if hold == method { await withCheckedContinuation { release = $0 } }
            if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].readiness = "ready" }
            return Data("{}".utf8)
        case "media.list":
            calls.append(method)
            let encoder = JSONEncoder()
            encoder.keyEncodingStrategy = .convertToSnakeCase
            return try encoder.encode(["media": rows])
        case "broll.sections":
            calls.append(method)
            return Data(#"{"sections": []}"#.utf8)
        default:
            calls.append(method)
            return Data("{}".utf8)
        }
    }
}
