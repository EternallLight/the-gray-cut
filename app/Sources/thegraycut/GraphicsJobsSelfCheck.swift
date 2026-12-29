import Foundation

@MainActor
func runGraphicsJobsSelfCheck() async -> Bool {
    let check = SelfCheckLog()
    let plain = initializeParams(engine: .local, apiKey: nil), keyed = initializeParams(engine: .elevenlabs, apiKey: "key")
    check("initialize offers graphics jobs with and without a key",
          plain["features"] as? [String] == ["graphics_jobs", "render_graphics", "generate_graphics"] && keyed["features"] as? [String] == ["graphics_jobs", "render_graphics", "generate_graphics"])
    func record(_ id: String, _ state: String, question: String, chat: String = "a", at: String, reason: String? = nil,
                extra: [String: Any] = [:]) -> [String: Any] {
        ["job_id": id, "chat_id": chat, "question_id": question, "scene_id": "Hook__SceneA", "state": state, "reason": reason as Any? ?? NSNull(),
         "status": ["hang"], "changed_scenes": ["Hook__SceneA"], "choice": NSNull(), "undo": NSNull(), "created_at": at].merging(extra) { $1 }
    }
    let picture = String(repeating: "ab", count: 32)
    let choice: [String: Any] = ["id": "c1", "question": "Which cat?", "options": [
        ["label": "Left cat", "picture": ["picture": picture, "suffix": ".png"]],
        ["label": "Right cat", "picture": ["picture": "nothex", "suffix": ".png"]]]]
    var jobs: [[String: Any]] = [
        record("j1", "running", question: "q1", at: "2026-11-19T00:00:01Z"),
        record("j2", "waiting_choice", question: "q2", at: "2026-11-19T00:00:02Z", extra: ["choice": choice]),
        record("j3", "running", question: "q9", at: "2026-11-19T00:00:03Z"),
        record("j4", "applied", question: "q8", at: "2026-11-19T00:00:04Z")]
    let result: [String: Any] = ["id": "m1", "role": "assistant", "reply_to": "q1", "status": "done", "parts": [["text": "Applied."]],
                                 "graphics_job": ["job_id": "j1", "state": "applied", "scene_id": "Hook__SceneA"]]
    let messages: [[String: Any]] = [
        ["id": "q1", "role": "user", "parts": [["text": "Make it amber."]]], result,
        ["id": "r1", "role": "assistant", "reply_to": "q1", "status": "done", "parts": [["text": "Started a fix."]]],
        ["id": "q2", "role": "user", "parts": [["text": "Pick a cat."]]]]
    var calls: [(String, [String: Any])] = []
    var refuseUndo = false
    var listedChat = "a"
    var heldJobs: Set<Int> = []
    var jobsAsked = 0
    let model = AppModel()
    defer { model.teardown() }
    let engine = EngineClient(requestHandler: { method, params in
        let (ticket, listed) = await MainActor.run { () -> (Int, [[String: Any]]) in
            if method == "graphics.jobs" { jobsAsked += 1 }
            return (jobsAsked, jobs)
        }
        while await MainActor.run(body: { method == "graphics.jobs" && heldJobs.contains(ticket) }) { try await Task.sleep(nanoseconds: 10_000_000) }
        return try await MainActor.run {
            calls.append((method, params ?? [:]))
            let reply: [String: Any]
            switch method {
            case "chat.list":
                reply = ["chat_id": listedChat, "messages": messages, "chats": [["id": "a", "title": "A", "created_at": "2026-11-19T00:00:00Z"]]]
            case "graphics.jobs":
                guard params?["chat_id"] as? String == "a" else { throw AppError("no jobs for this chat") }
                reply = ["jobs": listed]
            case "graphics.job.stop": reply = ["job": record("j1", "stopped", question: "q1", at: "2026-11-19T00:00:01Z", reason: "Stopped by the creator.")]
            case "graphics.job.choose": reply = ["job": record("j2", "running", question: "q2", at: "2026-11-19T00:00:02Z")]
            case "graphics.job.undo":
                if refuseUndo { throw RpcError(code: -32602, message: "Another graphics job or Undo is running. Try again when it ends.") }
                reply = ["job": record("j4", "undone", question: "q8", at: "2026-11-19T00:00:04Z")]
            default: throw AppError("unexpected \(method)")
            }
            return try JSONSerialization.data(withJSONObject: reply)
        }
    })
    model.engine = engine
    func until(_ condition: () -> Bool) async -> Bool {
        for _ in 0..<100 {
            if condition() { return true }
            try? await Task.sleep(nanoseconds: 20_000_000)
        }
        return condition()
    }
    func notify(_ method: String, _ params: [String: Any]) {
        engine.handleLine(try! JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": method, "params": params]))
    }
    await model.refreshChat()
    let loaded = await until { model.chat.graphicsJobs.count == 4 }
    check("adopting a chat list loads that chat's graphics jobs",
          loaded && calls.contains { $0.0 == "graphics.jobs" && $0.1["chat_id"] as? String == "a" }
          && model.chat.graphicsJobs.map(\.jobId) == ["j1", "j2", "j3", "j4"], "\(calls.map(\.0))")
    let anchors = graphicsJobAnchors(model.chat.graphicsJobs, messages: model.chat.messages)
    check("a job anchors after the reply to its question, not after its result",
          anchors.byMessage["r1"]?.map(\.jobId) == ["j1"] && anchors.byMessage["m1"] == nil, "\(anchors.byMessage.mapValues { $0.map(\.jobId) })")
    check("a job with no reply anchors after its question", anchors.byMessage["q2"]?.map(\.jobId) == ["j2"])
    check("a running job with no message goes last and a finished one is hidden",
          anchors.tail.map(\.jobId) == ["j3"] && !anchors.byMessage.values.joined().contains { $0.jobId == "j4" })
    notify("graphics.job", ["chat_id": "a", "job": record("j1", "applied", question: "q1", at: "2026-11-19T00:00:01Z")])
    notify("graphics.job", ["chat_id": "b", "job": record("j3", "failed", question: "q9", chat: "b", at: "2026-11-19T00:00:03Z")])
    let replaced = await until { model.chat.graphicsJobs.first?.state == "applied" }
    check("a job notification replaces the record for this chat only",
          replaced && model.chat.graphicsJobs.count == 4 && model.chat.graphicsJobs[2].state == "running")
    let count = model.chat.messages.count
    var other = result
    other["id"] = "m2"
    notify("chat.graphics", ["chat_id": "a", "message": result])
    notify("chat.graphics", ["chat_id": "b", "message": other])
    var fresh = result
    fresh["id"] = "m3"
    notify("chat.graphics", ["chat_id": "a", "message": fresh])
    notify("chat.graphics", ["chat_id": "a", "message": fresh])
    let appended = await until { model.chat.messages.count == count + 1 }
    try? await Task.sleep(nanoseconds: 100_000_000)
    check("a result message is appended once and another chat's is ignored",
          appended && model.chat.messages.count == count + 1 && model.chat.messages.last?.id == "m3"
          && model.chat.messages.last?.graphicsJobID == "j1", "\(model.chat.messages.map(\.id))")
    check("a running job never holds back the chat or Place", model.canSendChat && !engine.runsOperation)
    model.stopGraphicsJob("j1")
    model.chooseGraphicsJob("j2", choiceID: "c1", option: 2)
    model.undoGraphicsJob("j4")
    let answered = await until { model.chat.graphicsJobs.map(\.state) == ["stopped", "running", "running", "undone"] }
    let stop = calls.last { $0.0 == "graphics.job.stop" }?.1, choose = calls.last { $0.0 == "graphics.job.choose" }?.1
    let undo = calls.last { $0.0 == "graphics.job.undo" }?.1
    check("Stop, a pick and Undo send their job and adopt the answer",
          answered && stop?["job_id"] as? String == "j1" && undo?["job_id"] as? String == "j4"
          && choose?["job_id"] as? String == "j2" && choose?["choice_id"] as? String == "c1" && choose?["option"] as? Int == 2,
          "\(model.chat.graphicsJobs.map(\.state))")
    refuseUndo = true
    model.undoGraphicsJob("j4")
    let noted = await until { model.chat.graphicsNotes["j4"] != nil }
    check("a refused Undo shows its message on the row",
          noted && model.chat.graphicsNotes["j4"] == "Another graphics job or Undo is running. Try again when it ends.")
    jobs = [record("j2", "running", question: "q2", at: "2026-11-19T00:00:02Z"), record("j6", "running", question: "q6", at: "2026-11-19T00:00:06Z")]
    heldJobs = [jobsAsked + 1]
    model.loadGraphicsJobs()
    try? await Task.sleep(nanoseconds: 50_000_000)
    model.receiveGraphicsChat("graphics.job", ["chat_id": "a", "job": record("j2", "waiting_choice", question: "q2", at: "2026-11-19T00:00:02Z",
                                                                             extra: ["choice": choice])])
    heldJobs = []
    let reloaded = await until { model.chat.graphicsJobs.contains { $0.jobId == "j6" } }
    check("a job list older than a job notification keeps the notified job",
          reloaded && model.chat.graphicsJobs.map(\.jobId) == ["j2", "j6"] && model.chat.graphicsJobs.first?.state == "waiting_choice",
          "\(model.chat.graphicsJobs.map { "\($0.jobId) \($0.state)" })")
    jobs = [record("j2", "running", question: "q2", at: "2026-11-19T00:00:02Z"), record("j6", "running", question: "q6", at: "2026-11-19T00:00:06Z")]
    heldJobs = [jobsAsked + 1, jobsAsked + 2]
    model.loadGraphicsJobs()
    try? await Task.sleep(nanoseconds: 50_000_000)
    let waiting = record("j2", "waiting_choice", question: "q2", at: "2026-11-19T00:00:02Z", extra: ["choice": choice])
    model.receiveGraphicsChat("graphics.job", ["chat_id": "a", "job": waiting])
    jobs = [waiting, record("j6", "applied", question: "q6", at: "2026-11-19T00:00:06Z")]
    model.loadGraphicsJobs()
    try? await Task.sleep(nanoseconds: 50_000_000)
    heldJobs.remove(jobsAsked)
    let newer = await until { model.chat.graphicsJobs.last?.state == "applied" }
    let lists = calls.filter { $0.0 == "graphics.jobs" }.count
    heldJobs = []
    let older = await until { calls.filter { $0.0 == "graphics.jobs" }.count == lists + 1 }
    try? await Task.sleep(nanoseconds: 100_000_000)
    check("an older job list landing after a newer one changes nothing",
          newer && older && model.chat.graphicsJobs.map(\.state) == ["waiting_choice", "applied"],
          "\(model.chat.graphicsJobs.map { "\($0.jobId) \($0.state)" })")
    listedChat = "b"
    await model.refreshChat()
    try? await Task.sleep(nanoseconds: 100_000_000)
    check("a switched chat drops the old chat's jobs even when its own jobs fail to load",
          model.chat.currentID == "b" && model.chat.graphicsJobs.isEmpty && model.chat.graphicsNotes.isEmpty,
          "\(model.chat.graphicsJobs.map(\.jobId)) \(model.chat.graphicsNotes)")
    let listsBefore = calls.filter { $0.0 == "graphics.jobs" }.count
    jobs = [record("j2", "running", question: "q2", at: "2026-11-19T00:00:02Z"), record("j6", "running", question: "q6", at: "2026-11-19T00:00:06Z")]
    heldJobs = [jobsAsked + 1]
    listedChat = "a"
    await model.refreshChat()
    try? await Task.sleep(nanoseconds: 50_000_000)
    model.receiveGraphicsChat("graphics.job", ["chat_id": "a", "job": waiting])
    jobs = [waiting, record("j6", "running", question: "q6", at: "2026-11-19T00:00:06Z")]
    listedChat = "b"
    await model.refreshChat()
    listedChat = "a"
    await model.refreshChat()
    let reopened = await until { model.chat.graphicsJobs.map(\.jobId) == ["j2", "j6"] && model.chat.graphicsJobs.first?.state == "waiting_choice" }
    heldJobs = []
    let landed = await until { calls.filter { $0.0 == "graphics.jobs" }.count == listsBefore + 3 }
    try? await Task.sleep(nanoseconds: 100_000_000)
    check("a job list asked before switching away and back keeps the notified job",
          reopened && landed && model.chat.currentID == "a" && model.chat.graphicsJobs.first?.state == "waiting_choice",
          "\(reopened) \(landed) \(model.chat.graphicsJobs.map { "\($0.jobId) \($0.state)" })")
    let options = GraphicsJob(record("j5", "waiting_choice", question: "q2", at: "x", extra: ["choice": choice]))?.choice?.options
    check("a valid picture part becomes a stored picture and a bad one is dropped",
          options?.map(\.label) == ["Left cat", "Right cat"] && options?[0].picture?.hash == picture && options?[1].picture == nil)
    let texts = ["running", "waiting_choice", "waiting_render", "applying", "applied", "undone", "no_change", "not_applied", "stopped", "failed"]
        .map { state in [nil, "why"].map { reason in graphicsJobStateText(GraphicsJob(record("j", state, question: "q", at: "x", reason: reason))!) } }
    check("every job state has its text", texts == [
        ["Running…", "Running…"], ["Waiting for your choice", "Waiting for your choice"],
        ["Waiting for the render to finish", "Waiting for the render to finish"], ["Applying…", "Applying…"],
        ["Applied", "Applied"], ["Undone", "Undone"], ["No change", "No change"], ["Not applied", "Not applied: why"],
        ["Stopped", "Stopped: why"], ["Failed", "Failed: why"]], "\(texts)")
    let asked = ChatMessage(["id": "a1", "role": "assistant", "reply_to": "u1", "status": "done", "parts": [["text": "Which one?"]],
                             "ask": ["question": "Which one?", "choices": [["label": "Left"], ["label": "Right"]]]])!
    model.chat.messages = [ChatMessage(id: "u1", role: "user"), asked, ChatMessage(result)!]
    check("a graphics result after a question keeps its choices open",
          model.chatChoiceBlocker(asked) != "A newer message was sent.", model.chatChoiceBlocker(asked) ?? "nil")
    model.chat.messages = [ChatMessage(id: "u2", role: "user"), ChatMessage(result)!]
    check("a graphics result after an unanswered message keeps it unanswered", model.unansweredChatMessage?.id == "u2",
          model.unansweredChatMessage?.id ?? "nil")
    var dropAsked: [String] = []
    var dropAnswer = false
    model.confirmStopJobs = { dropAsked.append($1); return dropAnswer }
    notify("graphics.job", ["chat_id": "b", "job": record("k1", "running", question: "q", chat: "b", at: "x")])
    let kept = await until { !model.mayDropGraphicsRun("close this project") }
    check("a fix running in another chat asks before it is dropped, and Keep keeps it",
          kept && dropAsked.last == "close this project", "\(dropAsked)")
    dropAsked = []
    check("Build cut asks before it ends a running fix", !model.run() && dropAsked == ["process the project again"], "\(dropAsked)")
    dropAsked = []
    dropAnswer = true
    check("Stop lets the action go on, and the same action does not ask again",
          model.mayDropGraphicsRun("close this project") && model.mayDropGraphicsRun("close this project")
              && dropAsked == ["close this project"], "\(dropAsked)")
    dropAnswer = false
    notify("graphics.job", ["chat_id": "b", "job": record("k1", "stopped", question: "q", chat: "b", at: "x")])
    check("a fix that ended asks nothing", await until { model.mayDropGraphicsRun("quit") })
    notify("graphics.job", ["chat_id": "a", "job": record("k2", "waiting_choice", question: "q", at: "x")])
    let waits = await until { !model.mayDropGraphicsRun("quit") }
    model.engine = EngineClient(requestHandler: { method, _ in throw AppError("unexpected \(method)") })
    check("a new engine forgets the old engine's fixes", waits && model.mayDropGraphicsRun("quit"))
    return !check.failed
}
