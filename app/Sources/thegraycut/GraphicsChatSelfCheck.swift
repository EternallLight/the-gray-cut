import Foundation

@MainActor
func runGraphicsChatSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-graphics-chat-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    func expect(_ condition: Bool, _ message: String) throws {
        guard condition else { throw AppError(message) }
    }
    func wait(_ what: String, _ condition: () -> Bool) throws {
        let deadline = Date().addingTimeInterval(20)
        while !condition(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
        try expect(condition(), "timed out waiting for \(what)")
    }
    func settle() { RunLoop.main.run(until: Date().addingTimeInterval(0.3)) }

    let rpc = GraphicsRunRPC()
    let model: AppModel
    do {
        model = try graphicsSelfCheckModel(root, rpc)
    } catch {
        print("FAIL  graphics chat: set-up: \(error)")
        return false
    }
    defer { model.cancelGraphicsRun(); model.teardown() }
    let folder = root.appendingPathComponent("videos/demo-video").path
    let blockedByFix = "A graphics fix is running or waiting for your answer in the chat. Generate when it ends."

    func file(_ name: String) -> URL { root.appendingPathComponent(name) }
    func args() -> [String] {
        ((try? String(contentsOf: file("args"), encoding: .utf8)) ?? "").split(separator: "\n").map(String.init)
    }
    func answer() -> String? {
        (try? String(contentsOf: file("answer"), encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    func begin(_ mode: String) throws {
        try mode.write(to: file("mode"), atomically: true, encoding: .utf8)
        for name in ["args", "answer"] { try? fm.removeItem(at: file(name)) }
        model.toast = nil
    }
    func toEnd() throws {
        try wait("the end of the round trip") { model.graphicsRun == nil && model.toast?.title == "Graphics aligned" }
        try wait("the helper to hear done") { answer() == "done" }
    }
    func notify(_ method: String, _ params: [String: Any]) throws {
        model.engine?.onGraphicsNotification?(method, try JSONSerialization.data(withJSONObject: params))
    }
    func drained(_ applied: Int, project: String? = nil, folder chosen: String? = nil) -> [String: Any] {
        ["project": project ?? model.projectDirectory?.path ?? "", "applied": applied, "folder": chosen ?? folder]
    }

    var ok = true
    func check(_ name: String, _ body: () throws -> Void) {
        do {
            try body()
            print("PASS  graphics chat: \(name)")
        } catch {
            ok = false
            print("FAIL  graphics chat: \(name): \(error)")
            model.cancelGraphicsRun()
        }
    }

    check("A1 a queued fix reads Waiting, can be stopped and blocks Generate") {
        let queued = ["job_id": "q1", "chat_id": "c1", "question_id": "a1", "scene_id": "Hook__SceneA", "state": "queued",
                      "status": [String](), "created_at": "2026-12-12T00:00:00Z"] as [String: Any]
        try expect(GraphicsJob(queued).map(graphicsJobStateText) == "Waiting", "a queued job reads \(GraphicsJob(queued).map(graphicsJobStateText) ?? "nil")")
        try expect(graphicsJobStoppable("queued") && !graphicsJobStoppable("applied"), "Stop shows for the wrong states")
        try notify("graphics.job", ["chat_id": "c1", "job": queued])
        try wait("the queued job to count as live") { model.liveGraphicsJobIDs == ["q1"] }
        try expect(model.generateBlocker == blockedByFix, "a queued fix leaves Generate at \(model.generateBlocker ?? "nil")")
        try notify("graphics.job", ["chat_id": "c1", "job": queued.merging(["state": "stopped"]) { $1 }])
        try wait("the stopped job to leave the live set") { model.liveGraphicsJobIDs.isEmpty }
    }

    check("A2 drafts render by themselves after applied fixes") {
        try begin("ok")
        try notify("graphics.drained", drained(2))
        try wait("the draft run") { model.graphicsRun != nil }
        try toEnd()
        let run = args().last ?? ""
        try expect(args().count == 2 && run.contains("--draft") && !args().contains { $0.contains("--only") || $0.contains("--all")
            || $0.contains("--build") }, "the draft run's arguments are \(args())")
    }

    check("A3 drafts do not start without applied fixes, for another project, during a run, with Redo or when refused") {
        try begin("waiting")
        try expect(model.graphicsFixesDrained(drained(0)) != nil && model.graphicsRun == nil, "no applied fix started a run")
        try expect(model.graphicsFixesDrained(drained(2, project: root.appendingPathComponent("B.thegraycut").path)) != nil
                   && model.graphicsRun == nil, "another project's notice started a run")
        try expect(model.graphicsFixesDrained(drained(2, folder: root.appendingPathComponent("videos/other-video").path)) == "other"
                   && model.graphicsRun == nil, "another video's notice started a run")
        model.canRedo = true
        try expect(model.graphicsFixesDrained(drained(2)) == "redo" && model.graphicsRun == nil, "Redo pending started a run")
        model.canRedo = false
        let timeline = model.timeline
        model.timeline = try EngineClient.decoder().decode(Timeline.self, from: Data(#"""
            {"timebase": 30, "segments": [], "assets": {}, "sequence_format": {"width": 160, "height": 90, "fps": 30},
             "track_layout": {"version": 1, "tracks": [{"id": "v3", "kind": "video", "name": "Graphics", "muted": false, "gain_db": 0,
              "visible": true, "required": false, "locked": true}], "clips": []}}
            """#.utf8))
        let locked = model.graphicsFixesDrained(drained(2))
        model.timeline = timeline
        try expect(locked?.contains("“Graphics” is locked") == true && model.graphicsRun == nil, "a locked track reads \(locked ?? "nil")")
        try expect(!fm.fileExists(atPath: file("args").path), "a refused notice started the helper: \(args())")
        try expect(model.startGraphicsRun() == nil, "the waiting run did not start")
        try wait("the waiting helper") { args().count == 2 }
        try expect(model.graphicsFixesDrained(drained(2)) == "busy" && args().count == 2, "a notice during a run started another")
        model.cancelGraphicsRun()
        try wait("the helper to get the terminate signal") { answer() == "terminated" }
    }

    func turnEnds(_ id: String, start: Bool = true, status: String = "done", kind: String = "render_graphics",
                  folder chosen: String? = nil, listedFirst: Bool = false) throws {
        var job: [String: Any] = ["kind": kind, "revision": model.editRevision, "folder": chosen ?? folder]
        if start { job["start"] = true }
        let message: [String: Any] = ["id": id, "role": "assistant", "status": status, "parts": [["text": "On it."]], "job": job]
        rpc.chatMessages[id] = message
        model.chat.currentID = "chat-1"
        model.chat.turnChatID = "chat-1"
        model.chat.turn = ChatTurn(token: UUID().uuidString)
        if listedFirst, let listed = ChatMessage(message) {
            model.chat.conversations["chat-1", default: ChatConversation()].messages.append(listed)
        }
        model.receiveChatEvent(try JSONSerialization.data(withJSONObject: [
            "turn_id": "turn-\(id)", "chat_id": "chat-1", "type": "done", "message": message]))
    }
    func recorded(_ id: String) -> String? { (rpc.chatMessages[id]?["job"] as? [String: Any])?["state"] as? String }

    check("A4 an answer that offered a run it was asked to start presses Run") {
        try begin("ok")
        try turnEnds("m1")
        try wait("the started run") { model.graphicsRun != nil }
        try expect(model.chat.jobsRunning.contains("m1"), "the card is not running")
        try expect(model.chatCardRun("m1") != nil && model.chatCardRun("m0") == nil, "the card does not show its own run")
        try toEnd()
        try wait("the card's recorded result") { recorded("m1") == "done" && model.chat.jobsRunning.isEmpty }
        try begin("waiting")
        try expect(model.startGraphicsRun() == nil, "the toolbar run did not start")
        try wait("the waiting helper") { args().count == 2 }
        try expect(model.chatCardRun("m1") == nil, "a toolbar run shows on the finished card")
        settle()
        model.cancelGraphicsRun()
        try wait("the helper to get the terminate signal") { answer() == "terminated" }
        try begin("ok")
        try turnEnds("m1b", listedFirst: true)
        try wait("the run of an answer the chat list loaded first") { model.graphicsRun != nil }
        try toEnd()
        try wait("its recorded result") { recorded("m1b") == "done" && model.chat.jobsRunning.isEmpty }
        try expect(args().count == 2 && !args().contains { $0.contains("--all") || $0.contains("--only") || $0.contains("--draft") },
                   "the render's arguments are \(args())")
        for (id, start, status) in [("m2", false, "done"), ("m3", true, "cancelled")] {
            try begin("ok")
            try turnEnds(id, start: start, status: status)
            settle()
            try expect(model.graphicsRun == nil && !fm.fileExists(atPath: file("args").path) && recorded(id) == nil,
                       "\(id) started a run")
        }
        try begin("ok")
        try turnEnds("m4", folder: root.appendingPathComponent("videos/other-video").path)
        try wait("the folder note") { model.chat.jobNotes["m4"] != nil }
        try expect(model.chat.jobNotes["m4"] == "The linked video folder changed since this was offered. Ask again to get a new button."
                   && model.graphicsRun == nil && !fm.fileExists(atPath: file("args").path), "another folder reads \(model.chat.jobNotes["m4"] ?? "nil")")
    }

    check("A5 a Generate card it was asked to start runs Generate, or shows why not") {
        try begin("ok")
        try turnEnds("m5", kind: "generate_graphics")
        try wait("the Generate run") { model.graphicsRun?.generate != nil }
        try toEnd()
        try wait("the card's recorded result") { recorded("m5") == "done" && model.chat.jobsRunning.isEmpty }
        try expect(args().contains { $0.contains("--build") }, "Generate's arguments are \(args())")
        try begin("ok")
        model.liveGraphicsJobIDs = ["j1"]
        defer { model.liveGraphicsJobIDs = [] }
        try turnEnds("m6", kind: "generate_graphics")
        try wait("the Generate note") { model.chat.jobNotes["m6"] != nil }
        try expect(model.chat.jobNotes["m6"] == blockedByFix && model.graphicsRun == nil && !fm.fileExists(atPath: file("args").path),
                   "a live fix reads \(model.chat.jobNotes["m6"] ?? "nil")")
    }

    check("A6 the card's progress line and bar come from the run") {
        let now = Date()
        let building = GraphicsRun(state: .preparing("Building scenes…"), startedAt: now.addingTimeInterval(-2472), log: root,
                                   generate: GenerateProgress(stage: .building, built: Set((0..<7).map { "Hook__Scene\($0)" }), total: 23))
        let generate = chatGraphicsProgress(building, now: now)
        try expect(generate.line == "Building scenes · 7 of 23 · 41:12 elapsed" && generate.fraction == building.generateFraction
                   && (0...1).contains(generate.fraction ?? -1), "Generate reads \(generate)")
        let rendering = GraphicsRun(state: .rendering(finished: 8, toRender: 23, reused: 0, segments: 30, lastFile: nil),
                                    startedAt: now.addingTimeInterval(-192), log: root)
        let render = chatGraphicsProgress(rendering, now: now)
        try expect(render.line == "Rendering 9 of 23 · 3:12 elapsed" && render.fraction == 8.0 / 23, "a render reads \(render)")
        let waiting = chatGraphicsProgress(GraphicsRun(state: .waiting, startedAt: now, log: root), now: now)
        try expect(waiting.line == "Waiting for the editor to be free… · 0:00 elapsed" && waiting.fraction == nil, "waiting reads \(waiting)")
    }

    check("A7 the start flag, the Generate kind and the list tool") {
        try expect(ChatJob(["kind": "generate_graphics", "revision": 1, "start": true])?.start == true
                   && ChatJob(["kind": "render_graphics", "revision": 1])?.start == false, "start does not parse")
        let tool = ChatTool(["name": "graphics_list", "summary": "the graphics list"])
        try expect(tool?.line == "Read the graphics list" && tool?.symbol == "list.bullet", "the list tool reads \(tool?.line ?? "nil")")
        try expect(AppModel.chatJobTitle("generate_graphics") == "Generate Motion Graphics", "Generate's title is wrong")
    }

    func buttons(_ id: String) -> [String]? {
        model.chatCardRun(id).map { run in run.isWorking ? [] : model.graphicsButtons(run).map(\.0) }
    }
    check("A8 a render that waits at Place hands its buttons to the card and ends it") {
        defer { model.canRedo = false; rpc.importError = nil }
        try begin("ok")
        model.canRedo = true
        try turnEnds("m8")
        try wait("Ready") { model.graphicsRun?.state == .ready }
        model.canRedo = false
        try expect(buttons("m8") == ["Discard", "Place on Timeline"], "the waiting card offers \(buttons("m8") ?? ["no run"])")
        try expect(model.chat.jobsRunning.contains("m8") && recorded("m8") == "started", "the chat is free before Place")
        Task { await model.placeGraphics(byHand: true) }
        try wait("the placed card's recorded result") { recorded("m8") == "done" && model.chat.jobsRunning.isEmpty }
        try begin("ok")
        rpc.importError = "V3 Graphics is locked. Unlock it before importing graphics."
        try turnEnds("m9")
        try wait("Could not place") { if case .couldNotPlace = model.graphicsRun?.state { true } else { false } }
        try expect(buttons("m9") == ["Discard", "Try Again"], "the refused card offers \(buttons("m9") ?? ["no run"])")
        try expect(model.chat.jobsRunning.contains("m9"), "the chat is free before Discard")
        model.cancelGraphicsRun()
        try wait("the discarded card's recorded result") { recorded("m9") == "failed" && model.chat.jobsRunning.isEmpty }
        try wait("the helper to hear discard") { answer() == "discard" }
    }

    return ok
}
