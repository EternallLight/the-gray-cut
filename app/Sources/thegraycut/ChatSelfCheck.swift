import AppKit
import SwiftUI

private final class ChatStub: @unchecked Sendable {
    private let lock = NSLock()
    private var log: [(String, [String: Any])] = []
    private var stored: [[String: Any]]
    private var refusal: String?
    private var newer = false
    private var unreadable: String?
    private var sent = 0
    private var captureRefusal: String?
    private var found: [String: Any] = ["unresolved": "gone"]
    private var resolveRefusal: String?
    private var undone: [String: Any] = [:]
    private var undoRefusal: String?

    init(_ messages: [[String: Any]] = []) { stored = messages }

    func calls(_ method: String) -> [[String: Any]] {
        lock.lock(); defer { lock.unlock() }
        return log.filter { $0.0 == method }.map(\.1)
    }

    func refuse(_ message: String?) { lock.lock(); refusal = message; lock.unlock() }
    func saveAsNewer() { lock.lock(); newer = true; lock.unlock() }
    func breakHistory(_ message: String) { lock.lock(); unreadable = message; lock.unlock() }
    func store(_ message: [String: Any]) { lock.lock(); stored.append(message); lock.unlock() }
    func refuseCapture(_ message: String?) { lock.lock(); captureRefusal = message; lock.unlock() }
    func resolve(_ result: [String: Any], refusal: String? = nil) { lock.lock(); found = result; resolveRefusal = refusal; lock.unlock() }
    func undoes(_ result: [String: Any], refusal: String? = nil) { lock.lock(); undone = result; undoRefusal = refusal; lock.unlock() }

    func answer(_ method: String, _ params: [String: Any]?) throws -> Data {
        lock.lock(); defer { lock.unlock() }
        log.append((method, params ?? [:]))
        switch method {
        case "chat.list":
            if let unreadable { throw RpcError(code: -32603, message: unreadable) }
            return json(newer ? ["messages": [], "running": NSNull(), "unsupported": true]
                              : ["messages": stored, "running": NSNull()])
        case "chat.send":
            if let refusal { throw RpcError(code: -32003, message: refusal) }
            sent += 1
            let question: [String: Any] = ["id": "q\(sent)", "role": "user", "at": "2026-11-15T00:00:00Z",
                                           "parts": params?["parts"] ?? []]
            stored.append(question)
            return json(["turn_id": "t\(sent)", "message": question])
        case "chat.cancel": return json(["cancelled": true])
        case "chat.clear":
            stored = []
            return json(["messages": stored])
        case "reference.capture":
            if let captureRefusal { throw RpcError(code: -32005, message: captureRefusal) }
            let target = params?["target"] as? [String: Any] ?? [:]
            let clips = target["clip_ids"] as? [String] ?? [target["clip_id"] as? String ?? "video-s1"]
            let at = target["at"] as? Double ?? (clips.first == "video-s2" ? 20 : 0)
            let whole = at == at.rounded()
            let clock = AppModel.clock(at.rounded(.down)) + (whole ? "" : String(format: "%.1f", at - at.rounded(.down)).dropFirst())
            let label = target["kind"] as? String == "point" ? clock
                : clips.count > 1 ? "\(clips.count) clips from 0:00 to 0:45" : "clip on V1 at \(clock)"
            return json(["reference": chatReference(target["kind"] as? String ?? "point", at, clips), "label": label])
        case "reference.resolve":
            if let resolveRefusal { throw RpcError(code: -32003, message: resolveRefusal) }
            return json(found)
        case "edits.undo_steps":
            if let undoRefusal { throw RpcError(code: -32002, message: undoRefusal) }
            return json(undone)
        default: throw AppError("fixture engine refuses \(method)")
        }
    }

    var engine: EngineClient { EngineClient(requestHandler: { [self] method, params in try answer(method, params) }) }
}

private func json(_ value: [String: Any]) -> Data { (try? JSONSerialization.data(withJSONObject: value)) ?? Data() }

private func chatAnswer(_ id: String, to question: String, _ text: String, status: String = "done",
                        error: [String: Any]? = nil, provider: String = "claude", parts: [[String: Any]]? = nil,
                        tools: [[String: Any]]? = nil, edit: [String: Any]? = nil,
                        edits: [Any]? = nil) -> [String: Any] {
    var message: [String: Any] = [
        "id": id, "role": "assistant", "at": "2026-11-15T00:00:11Z", "reply_to": question, "status": status,
        "parts": parts ?? (text.isEmpty ? [] : [["text": text]]),
        "tools": tools ?? (status == "failed" ? [] : [["name": "timeline", "summary": "212.0 to 232.0"],
                                                     ["name": "footage_map", "summary": "Orca 2026-11-04 18-40-32.mp4"]]),
        "run": provider == "codex"
            ? ["provider": "codex", "model": "gpt-6.1-sol", "elapsed_s": 14.2, "input_tokens": 46_675, "output_tokens": 229]
            : status != "done" ? ["provider": "claude", "model": "fixture-model", "elapsed_s": 11.4]
            : ["provider": "claude", "model": "fixture-model", "elapsed_s": 11.4, "input_tokens": 41_810,
               "output_tokens": 1_370, "cost_usd": 0.0053]]
    if let error { message["error"] = error }
    if let edit { message["edit"] = edit }
    if let edits { message["edits"] = edits }
    return message
}

private let chatChange = "Replace the graphic with an Orca screencast."
private let chatCut: [String: Any] = [
    "summary": "Cut the sentence at 2:04.", "removed": 1, "shortened": 1, "added": 1, "moved": 118, "changed": 1,
    "tracks": ["V1 Talking head", "V2 Screencasts", "A1 Narration", "A3 Source audio"], "start_s": 122.233, "end_s": 617.767,
    "cut": ["at_s": 124.233, "length_s": 3.867, "places": 1] as [String: Any]]
private let chatCutTwice: [String: Any] = [
    "summary": "Cut both sentences.", "removed": 2, "shortened": 1, "added": 1, "moved": 109, "changed": 2,
    "tracks": ["V1 Talking head", "V2 Screencasts", "A1 Narration", "A3 Source audio"], "start_s": 157.3, "end_s": 617.767,
    "cut": ["at_s": 159.7, "length_s": 9.467, "places": 2] as [String: Any]]

private func chatRecord(_ fields: [String: Any] = [:], counts: Bool = true) -> [String: Any] {
    var record: [String: Any] = ["kind": "timeline", "op_id": 150, "revision_after": 3, "summary": chatChange]
    if counts {
        record.merge(["revision_before": 2, "removed": 1, "added": 1, "shortened": 0, "moved": 0, "changed": 0,
                      "tracks": ["V2 Screencasts", "V3 Graphics", "A2 Graphics sound"],
                      "start_s": 100.767, "end_s": 114.567]) { $1 }
    }
    return record.merging(fields) { $1 }
}

private func chatEditResult(_ revision: Int, undo: Bool = true) -> [String: Any] {
    ["revision": revision, "can_undo": undo, "can_redo": false, "log": [],
     "timeline": ["timebase": 30, "segments": [], "assets": [:],
                  "sequence_format": ["width": 1920, "height": 1080, "fps": 30]]]
}

private func shownCount(_ record: [String: Any]) -> String { ChatPanel.unbroken(ChatEdit(record)?.details ?? []) }

private func chatPush(_ engine: EngineClient?, _ revision: Int) {
    engine?.handleLine(json(["jsonrpc": "2.0", "method": "timeline.changed", "params": ["result": chatEditResult(revision)]]))
}

private func chatReference(_ kind: String, _ at: Double, _ clips: [String] = ["video-s1"]) -> [String: Any] {
    ["kind": kind, "timeline_start": at, "timeline_end": kind == "point" ? NSNull() : 45.0 as Any,
     "anchors": clips.map { ["clip_id": $0, "media": "video", "asset_id": "take", "start": at, "end": kind == "point" ? at : 45.0] }]
}

private func chatChip(_ label: String, _ at: Double, kind: String = "point") -> [String: Any] {
    ["ref": chatReference(kind, at), "label": label]
}

private func chatQuestion(_ id: String, _ text: String) -> [String: Any] {
    ["id": id, "role": "user", "at": "2026-11-15T00:00:00Z", "parts": [["text": text]]]
}

private final class ChatTestWindow: NSWindow {
    override var isKeyWindow: Bool { true }
    override var canBecomeKey: Bool { true }
}

@MainActor
private func chatTimeline() -> Timeline {
    let rate = 30
    let spans = [("s1", 0, 20), ("s2", 20, 45)]
    let segments = spans.map { id, start, end in
        Segment(segId: id, spanId: nil, kind: "speech", assetId: "take",
                sourceIn: Rational(num: start*rate, den: rate), sourceOut: Rational(num: end*rate, den: rate),
                timelineStart: Rational(num: start*rate, den: rate), duration: Rational(num: (end-start)*rate, den: rate),
                confidence: 1, markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    var timeline = Timeline(timebase: rate, segments: segments,
                            assets: ["take": AssetInfo(id: "take", path: "/tmp/1.mp4", filename: "1.mp4", width: 1920, height: 1080,
                                                       fps: Rational(num: rate, den: 1), isVfr: false, hasAudio: true)],
                            sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: rate))
    timeline.trackLayout = TrackLayout(version: 1,
                                       tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0)],
                                       clips: spans.map { id, start, end in
                                           TrackClip(id: "video-\(id)", originId: id, originKind: "segment", kind: "video", trackId: "v1",
                                                     assetId: "take", startFrame: start*rate, durationFrames: (end-start)*rate,
                                                     sourceIn: Rational(num: start*rate, den: rate), sourceOut: Rational(num: end*rate, den: rate),
                                                     speed: 1, visible: true, opacity: 1, policy: "speech", talkingHead: true, linkId: nil,
                                                     suppressed: false)
                                       })
    return timeline
}

@MainActor
func runChatEditSelfCheck() async -> Bool {
    let suite = "graycut-chat-selfcheck-\(UUID().uuidString)"
    guard let scratch = UserDefaults(suiteName: suite) else { return false }
    let shared = AppSettings.shared
    let settings = AppSettings(defaults: scratch)
    AppSettings.shared = settings
    defer {
        AppSettings.shared = shared
        scratch.removePersistentDomain(forName: suite)
    }
    settings.aiProvider = "claude"; settings.aiModel = "fixture-model"
    var ok = true
    func check(_ label: String, _ condition: Bool) {
        print("\(condition ? "PASS" : "FAIL")  \(label)")
        if !condition { ok = false }
    }
    await chatEditSelfCheck(check)
    print(ok ? "PASS chat edit self-check" : "FAIL chat edit self-check")
    return ok
}

@MainActor
func runChatSelfCheck(pictures: String?) async -> Bool {
    _ = NSApplication.shared
    let suite = "graycut-chat-selfcheck-\(UUID().uuidString)"
    guard let scratch = UserDefaults(suiteName: suite) else { return false }
    let shared = AppSettings.shared
    let settings = AppSettings(defaults: scratch)
    AppSettings.shared = settings
    defer {
        AppSettings.shared = shared
        scratch.removePersistentDomain(forName: suite)
    }
    settings.aiProvider = "claude"; settings.aiModel = "fixture-model"
    var ok = true
    func check(_ label: String, _ condition: Bool) {
        print("\(condition ? "PASS" : "FAIL")  \(label)")
        if !condition { ok = false }
    }
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    func pause() async { try? await Task.sleep(nanoseconds: 150_000_000) }
    func event(_ engine: EngineClient, _ turn: String, _ type: String, _ fields: [String: Any] = [:]) {
        engine.handleLine(json(["jsonrpc": "2.0", "method": "chat.event",
                                "params": fields.merging(["turn_id": turn, "type": type]) { $1 }]))
    }

    let stub = ChatStub([chatQuestion("old-q", "What is on the timeline at the playhead?"),
                         chatAnswer("old-a", to: "old-q", "The talking head is on V1.")])
    let engine = stub.engine
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = engine
    await model.refreshChat()
    let chat = model.chat
    check("reopening shows the history from chat.list",
          chat.messages.map(\.id) == ["old-q", "old-a"] && chat.messages[1].text == "The talking head is on V1."
          && chat.messages[1].footer == "fixture-model · 11 s · $0.005" && chat.turn == nil && model.canSendChat)

    model.seek(toSeconds: 3)
    model.setClipSelection(["video-s1"], primary: "video-s1")
    chat.draft = "  Which parts of the script have no screencast yet?\n"
    model.sendChatDraft()
    let echoed = chat.messages.last?.text == "Which parts of the script have no screencast yet?" && chat.turn != nil && chat.draft.isEmpty
    _ = await until { chat.turn?.id == "t1" }
    let sent = stub.calls("chat.send").first ?? [:]
    check("Send calls chat.send with the Settings fields, the playhead and the selection, and shows the message",
          echoed && sent["provider"] as? String == "claude" && sent["model"] as? String == "fixture-model"
          && (sent["parts"] as? [[String: String]]) == [["text": "Which parts of the script have no screencast yet?"]]
          && sent["playhead_s"] as? Double == 3 && sent["selected_clip_ids"] as? [String] == ["video-s1"]
          && chat.messages.last?.id == "q1" && chat.messages.count == 3)
    check("while a turn runs the engine has no open request", engine.isIdle && !engine.runsOperation && !model.canSendChat)

    event(engine, "t1", "ready", ["model": "fixture-model"])
    event(engine, "t1", "tool", ["name": "script", "summary": "the sections"])
    event(engine, "t1", "delta", ["text": "Two "])
    event(engine, "t1", "delta", ["text": "sections"])
    event(engine, "other", "delta", ["text": " from another turn"])
    _ = await until { chat.turn?.text == "Two sections" }
    await pause()
    check("delta and tool events of this turn grow the answer, events of another turn do not",
          chat.turn?.text == "Two sections" && chat.turn?.tools.map(\.line) == ["Read the script"])

    event(engine, "other", "action", ["seek_s": 40.0])
    event(engine, "other", "action", ["select_clip_ids": ["video-s2"]])
    await pause()
    let ignored = model.playheadS == 3 && model.selectedClipIDs == ["video-s1"]
    event(engine, "t1", "action", ["seek_s": 12.5])
    event(engine, "t1", "action", ["select_clip_ids": ["video-s2"]])
    _ = await until { model.playheadS == 12.5 && model.selectedClipIDs == ["video-s2"] }
    check("an action of this turn moves the playhead and sets the selection, one of another turn does not",
          ignored && model.playheadS == 12.5 && model.selectedClipIDs == ["video-s2"])

    let secondClick = NSEvent.mouseEvent(with: .leftMouseUp, location: .zero, modifierFlags: [], timestamp: 0,
                                        windowNumber: 0, context: nil, eventNumber: 0, clickCount: 2, pressure: 0)!
    model.stopChat(from: secondClick)
    check("the second click of Send does not stop the answer", chat.turn?.stopping == false && stub.calls("chat.cancel").isEmpty)
    model.stopChat()
    _ = await until { stub.calls("chat.cancel").count == 1 }
    event(engine, "t1", "delta", ["text": " have"])
    await pause()
    await pause()
    let stopping = chat.turn?.stopping == true && !model.canSendChat && model.canStartNewChat && chat.turn?.text == "Two sections have"
    model.stopChat()
    await pause()
    let stored = chatAnswer("a1", to: "q1", "Two sections have none.", status: "cancelled")
    stub.store(stored)
    event(engine, "t1", "done", ["message": stored])
    _ = await until { chat.turn == nil }
    check("Stop sends chat.cancel once and the turn stays Stopping until done arrives, however late",
          stopping && stub.calls("chat.cancel").count == 1 && chat.turn == nil && model.canSendChat)
    check("done replaces the text that was shown with the stored message",
          chat.messages.last?.id == "a1" && chat.messages.last?.text == "Two sections have none."
          && chat.messages.last?.footer == "Stopped · fixture-model · 11 s" && chat.messages.count == 4
          && model.unansweredChatMessage?.id == "q1")

    model.sendChat([["text": "Second question"]])
    _ = await until { chat.turn?.id == "t2" }
    let lists = stub.calls("chat.list").count
    stub.store(chatAnswer("a2", to: "q2", "Read again from the engine."))
    event(engine, "t2", "done", ["message": ["role": "assistant"]])
    _ = await until { chat.turn == nil && chat.messages.last?.id == "a2" }
    check("a done the app cannot read ends the turn and the list is asked for again",
          chat.turn == nil && stub.calls("chat.list").count == lists + 1 && chat.messages.last?.text == "Read again from the engine.")

    model.newChat()
    _ = await until { chat.messages.isEmpty && !chat.clearing }
    check("New chat sends chat.clear and leaves an empty chat ready for another message",
          stub.calls("chat.clear").count == 1 && chat.messages.isEmpty && model.canStartNewChat && model.canSendChat)

    stub.refuse("The chat waits until the graphics import is done")
    chat.draft = "Asked during a job"
    model.sendChatDraft()
    _ = await until { chat.note != nil }
    check("a refused message goes back into the box with the engine's sentence under it",
          chat.draft == "Asked during a job" && chat.note == "The chat waits until the graphics import is done"
          && chat.turn == nil && chat.messages.isEmpty)
    stub.refuse(nil)
    chat.draft = ""

    var blocked: [String?] = []
    model.brollBusy = true; blocked.append(model.chatBlocker); model.brollBusy = false
    model.coveragePlanning = true; blocked.append(model.chatBlocker); model.coveragePlanning = false
    model.aiBusy = true; blocked.append(model.chatBlocker)
    chat.draft = "Not now"
    model.sendChatDraft()
    let held = chat.draft == "Not now" && chat.turn == nil && !model.canSendChat
    model.newChat()
    _ = await until { !chat.clearing }
    let newDuringJob = stub.calls("chat.clear").count == 2 && model.canStartNewChat && !model.canSendChat
    model.aiBusy = false
    settings.aiModel = ""
    blocked.append(model.chatBlocker)
    let noModel = !model.canSendChat
    settings.aiModel = "fixture-model"
    chat.draft = ""
    check("Send waits for a model and timeline jobs while New chat stays available",
          blocked == ["The chat waits until Plan Coverage is done.", "The chat waits until Plan Coverage is done.",
                      "The chat waits until the AI edit is done.", "Choose an AI model in Settings first."]
          && held && newDuringJob && noModel && model.canSendChat && stub.calls("chat.send").count == 3 && stub.calls("chat.clear").count == 2)

    model.sendChat([["text": "Lost question"]])
    _ = await until { chat.turn?.id == "t3" }
    let idleBeforeExit = engine.isIdle
    engine.onExit(1)
    _ = await until { chat.turn == nil }
    check("an engine stop in the middle of a turn ends it and shows that no answer was saved",
          idleBeforeExit && chat.turn == nil && chat.engineStopped && model.unansweredChatMessage?.id == "q3"
          && !model.canSendChat && model.chatBlocker == "The engine stopped. Open the project again.")

    let parts: [[String: Any]] = [["text": "What is at "], ["ref": ["kind": "point", "timeline_start": 222.0], "label": "3:42"], ["text": "?"]]
    let second = ChatStub([["id": "open-q", "role": "user", "at": "2026-11-15T00:00:00Z", "parts": parts]])
    let replacement = second.engine
    model.engine = replacement
    let cleared = chat.messages.isEmpty && !chat.engineStopped && chat.turn == nil
    await model.refreshChat()
    check("a new engine starts from its own history, and a reference part is shown as its label",
          cleared && chat.messages.map(\.id) == ["open-q"] && chat.messages[0].text == "What is at 3:42?"
          && model.unansweredChatMessage?.id == "open-q" && model.canSendChat)
    model.retryChat()
    _ = await until { chat.turn?.id == "t1" }
    let again = second.calls("chat.send").first?["parts"] as? [[String: Any]] ?? []
    check("Try again sends the same parts once more",
          again.count == 3 && again[1]["label"] as? String == "3:42"
          && (again[1]["ref"] as? [String: Any])?["timeline_start"] as? Double == 222 && chat.messages.count == 2)
    engine.onExit(1)
    await pause()
    check("the stop of an engine that is no longer the model's own changes nothing",
          chat.turn?.id == "t1" && !chat.engineStopped)
    event(replacement, "t1", "done", ["message": chatAnswer("fail", to: "q1", "", status: "failed",
                                                             error: ["kind": NSNull(), "message": "Connection reset by peer"])])
    _ = await until { chat.turn == nil }
    check("a failed answer offers Try again for its question", model.unansweredChatMessage?.id == "q1" && model.canSendChat)

    let failures: [([String: Any], String, String, String?, Bool)] = [
        (["kind": NSNull(), "message": "Connection reset by peer"], "claude", "The AI stopped.", "Connection reset by peer", false),
        (["kind": "timeout", "message": "The AI took longer than 3 minutes."], "claude", "The AI stopped.", "The AI took longer than 3 minutes.", false),
        (["kind": "usage_limit", "message": "Limit reached"], "claude", "Claude's usage limit is reached.", "Limit reached", false),
        (["kind": "usage_limit", "message": "Limit reached"], "codex", "Codex's usage limit is reached.", "Limit reached", false),
        (["kind": "not_installed", "message": "claude is not installed"], "claude", "Claude Code is not installed.", nil, true),
        (["kind": "not_installed", "message": "codex is not installed"], "codex", "Codex is not installed.", nil, true),
        (["kind": "signed_out", "message": "Not logged in"], "claude", "Sign in to Claude Code in a terminal first.", nil, true),
        (["kind": "signed_out", "message": "Not logged in"], "codex", "Sign in to Codex in a terminal first.", nil, true),
    ]
    let resets = Date().addingTimeInterval(3 * 3600)
    let clock = DateFormatter()
    clock.dateFormat = "HH:mm"
    let timed = ChatMessage(chatAnswer("x", to: "q", "", status: "failed",
                                       error: ["kind": "usage_limit", "message": "Limit", "resets_at": resets.timeIntervalSince1970]))?.failure
    check("each error kind has its own sentence and its own button",
          failures.allSatisfy { error, provider, title, detail, settings in
              let failure = ChatMessage(chatAnswer("x", to: "q", "", status: "failed", error: error, provider: provider))?.failure
              return failure?.title == title && failure?.detail == detail && failure?.settings == settings
          }
          && timed?.title == "Claude's usage limit is reached. It resets at \(clock.string(from: resets))." && timed?.detail == nil
          && ChatMessage(chatAnswer("x", to: "q", "Fine."))?.failure == nil)

    let lines = [("timeline", "everything", "Read the timeline"), ("timeline", "212.0 to 232.0", "Read the timeline from 3:32 to 3:52"),
                 ("timeline", "212.0 to the end", "Read the timeline from 3:32 to the end"),
                 ("transcript", "everything", "Read the transcript"), ("transcript", "0.0 to 60.0", "Read the transcript from 0:00 to 1:00"),
                 ("transcript", "1.mp4", "Read the transcript of 1.mp4"), ("script", "the sections", "Read the script"),
                 ("script", "one section", "Read one section of the script"), ("media", "the files", "Read the list of files"),
                 ("footage_map", "Orca 2026-11-04 18-40-32.mp4", "Read the footage map of Orca 2026-11-04 18-40-32.mp4"),
                 ("look", "the timeline at 212.4", "Looked at the timeline at 3:32"),
                 ("frames", "Screen 2 demo.mp4 at 40.0", "Tried to look at stills of Screen 2 demo.mp4 at 0:40"),
                 ("go_to", "222.0", "Moved the playhead to 3:42"), ("select_clips", "clips", "Selected clips"),
                 ("replace_clip", "one clip", "replace_clip: one clip")]
    check("every tool has its activity line", lines.allSatisfy { ChatTool(name: $0.0, summary: $0.1).line == $0.2 })
    let codex = ChatMessage(chatAnswer("x", to: "q", "Fine.", provider: "codex"))
    check("the footer shows tokens when the tool reports no cost", codex?.footer == "gpt-6.1-sol · 14 s · 46,904 tokens")

    let damagedRuns: [[String: Any]] = [
        ["model": "fixture-model", "elapsed_s": 1e100],
        ["model": "fixture-model", "elapsed_s": -1],
        ["model": "fixture-model", "input_tokens": Int.max, "output_tokens": 1],
        ["model": "fixture-model", "input_tokens": 1, "output_tokens": -1]]
    let damaged = ChatStub(damagedRuns.enumerated().map { index, run in
        var message = chatAnswer("damaged-\(index)", to: "q", "Readable answer.")
        message["run"] = run
        message["tools"] = [["name": "go_to", "summary": "1e100"]]
        return message
    })
    model.engine = damaged.engine
    await model.refreshChat()
    check("damaged saved times and token counts leave answers readable without crashing",
          chat.messages.count == damagedRuns.count && chat.messages.allSatisfy {
              $0.text == "Readable answer." && $0.footer == "fixture-model"
              && $0.tools.first?.line == "Moved the playhead to 1e100"
          })

    let newer = ChatStub()
    newer.saveAsNewer()
    model.engine = newer.engine
    await model.refreshChat()
    chat.draft = "Hello"
    model.sendChatDraft()
    await pause()
    check("a chat file from a newer build switches the chat off",
          model.chatBlocker == "This chat was saved by a newer build of The Gray Cut." && !model.canSendChat
          && model.canStartNewChat && newer.calls("chat.send").isEmpty && chat.draft == "Hello")

    let broken = ChatStub()
    broken.breakHistory("OSError: Could not set history aside")
    model.engine = broken.engine
    await model.refreshChat()
    check("a history the engine cannot read says so under the message box",
          chat.note == "The chat history could not be read: Could not set history aside" && chat.messages.isEmpty)

    guard let clip = model.timeline?.trackLayout?.clips.first, let segment = model.timeline?.segments.last else { return false }
    model.sidePanel = .chat
    model.selectTrackClip(clip)
    model.selectOnly(segment)
    model.revealClipPanel()
    let kept = model.sidePanel == .chat && model.selectedClipIDs == ["video-s2"]
    model.openClipPanel(clip)
    let opened = model.sidePanel == .clip
    model.sidePanel = .ai
    model.selectTrackClip(clip)
    let swapped = model.sidePanel == .clip
    model.sidePanel = nil
    model.revealClipPanel()
    check("a selection keeps the chat open, a double-click opens the Clip panel, other panels still give way to it",
          kept && opened && swapped && model.sidePanel == .clip)

    let delegate = AppDelegate()
    delegate.model = AppModel()
    let menu = makeMainMenu(delegate: delegate)
    let item = menu.items.compactMap(\.submenu).first { $0.title == "View" }?.items.first { $0.title == "Chat" }
    let offInSetup = item.map(delegate.validateMenuItem) == false
    delegate.model.phase = .review
    delegate.showChat()
    check("the View menu has Chat with Command-J, and it opens the panel",
          item?.keyEquivalent == "j" && item?.keyEquivalentModifierMask == .command && offInSetup
          && item.map(delegate.validateMenuItem) == true && delegate.model.sidePanel == .chat
          && delegate.model.chat.focusRequested)

    let keys = ChatStub()
    model.engine = keys.engine
    chat.draft = ""
    model.sidePanel = nil
    model.mediaEntries = [sampleScreencast("ready", "ready")]
    model.brollSections = [ScriptSection(id: "0/1", title: "Opening", headingIndex: 0, spanIds: [0],
                                         spokenRanges: [SpokenRange(startFrame: 0, endFrame: 600)],
                                         slots: [SectionSlot(sectionId: "0/1", startFrame: 0, endFrame: 600, text: "Opening words")])]
    model.brollSelection = ["0/1"]
    let window = ChatTestWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 500),
                                styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.contentView = NSHostingView(rootView: ChatPanel(chat: chat).environmentObject(model))
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    model.openChat()
    _ = await until { window.firstResponder is ChatTextView }
    guard let box = window.firstResponder as? ChatTextView else {
        check("Command-J puts the cursor in the message box", false)
        return false
    }
    check("opening the chat puts the cursor in the message box", model.sidePanel == .chat && !chat.focusRequested)
    func key(_ code: UInt16, _ text: String, _ flags: NSEvent.ModifierFlags = []) -> NSEvent {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0, windowNumber: window.windowNumber,
                         context: nil, characters: text, charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
    }
    box.insertText("First line", replacementRange: box.selectedRange())
    box.keyDown(with: key(36, "\r", .shift))
    box.insertText("second line", replacementRange: box.selectedRange())
    await pause()
    let twoLines = chat.draft == "First line\nsecond line" && keys.calls("chat.send").isEmpty
        && box.frame.width > 300 && box.frame.width <= (box.enclosingScrollView?.frame.width ?? 0)
        && (box.enclosingScrollView?.frame.height ?? 0) > 24
    box.keyDown(with: key(36, "\r"))
    _ = await until { chat.turn?.id == "t1" }
    check("Shift-Return makes a new line and Return sends",
          twoLines && (keys.calls("chat.send").first?["parts"] as? [[String: String]]) == [["text": "First line\nsecond line"]]
          && chat.draft.isEmpty && box.string.isEmpty)
    event(model.engine!, "t1", "done", ["message": chatAnswer("k1", to: "q1", "Done.")])
    _ = await until { chat.turn == nil }

    let shortcuts = ShortcutKeys.Coordinator(model: model)
    box.insertText("Sent with Command-Return", replacementRange: box.selectedRange())
    await pause()
    let fillReady = model.phase == .review
    let swallowed = shortcuts.handle(key(36, "\r", .command), in: window) == nil
    _ = await until { chat.turn?.id == "t2" }
    check("Command-Return in the message box sends the message and starts no Fill",
          fillReady && swallowed && keys.calls("chat.send").count == 2 && !model.brollBusy && model.sidePanel == .chat)
    event(model.engine!, "t2", "done", ["message": chatAnswer("k2", to: "q2", "Done.")])
    _ = await until { chat.turn == nil }
    func mouse(_ point: NSPoint, _ type: NSEvent.EventType = .leftMouseDown) -> NSEvent {
        NSEvent.mouseEvent(with: type, location: point, modifierFlags: [], timestamp: 0,
                           windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: 1)!
    }
    let inside = mouse(box.convert(NSPoint(x: 4, y: 4), to: nil))
    let keptFocus = shortcuts.handle(inside, in: window) === inside && window.firstResponder === box
    let outside = mouse(NSPoint(x: 20, y: 450))
    let released = shortcuts.handle(outside, in: window) === outside && !(window.firstResponder is ChatTextView)
    window.makeFirstResponder(box)
    let right = mouse(NSPoint(x: 20, y: 450), .rightMouseDown)
    let rightReleased = shortcuts.handle(right, in: window) === right && !(window.firstResponder is ChatTextView)
    check("clicking outside Message releases chat focus for timeline shortcuts, while a click inside keeps it",
          keptFocus && released && rightReleased && model.sidePanel == .chat && !model.brollBusy)
    let elsewhere = window.makeFirstResponder(window) && shortcuts.handle(key(36, "\r", .command), in: window) == nil
    check("Command-Return outside the message box opens Plan Coverage",
          elsewhere && model.showCoverageSheet && !model.brollBusy && model.sidePanel == .chat && keys.calls("chat.send").count == 2)

    let fresh = ChatStub()
    let asker = AppModel()
    defer { asker.teardown() }
    asker.phase = .review
    asker.engine = fresh.engine
    let host = InspectorHost(ChatPanel(chat: asker.chat).environmentObject(asker), size: NSSize(width: 400, height: 500))
    let shown = host.has(AppModel.chatExamples[1])
    asker.sendChat([["text": AppModel.chatExamples[1]]])
    _ = await until { asker.chat.turn?.id == "t1" }
    host.close()
    check("an example question in the empty chat is sent as it is written",
          shown && (fresh.calls("chat.send").first?["parts"] as? [[String: String]]) == [["text": AppModel.chatExamples[1]]])

    await chatResolveRaceSelfCheck(check)
    await chatCaptureSelfCheck(check)
    await chatReferenceSelfCheck(check)
    await chatTypingSelfCheck(check)
    await chatEditSelfCheck(check)

    let drawn = await chatLookSelfCheck(pictures: pictures)
    check("the panel draws every state", drawn)
    return ok
}

@MainActor
private final class ChatHeldResolution {
    var pending: CheckedContinuation<Data, Never>?

    func call() async -> Data { await withCheckedContinuation { pending = $0 } }

    func finish(_ result: [String: Any]) {
        let reply = pending
        pending = nil
        reply?.resume(returning: json(result))
    }
}

@MainActor
private func chatResolveRaceSelfCheck(_ check: (String, Bool) -> Void) async {
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    let held = ChatHeldResolution()
    defer { held.finish(["unresolved": "gone"]) }
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = EngineClient(requestHandler: { method, _ in
        if method == "reference.resolve" { return await held.call() }
        throw AppError("fixture engine refuses \(method)")
    })
    let message = ChatMessage(id: "race", role: "user", parts: [chatChip("0:12", 12)])
    model.seek(toSeconds: 1)
    model.openChatReference(message, 0)
    _ = await until { held.pending != nil }
    let data = json(["revision": 1, "can_undo": true, "can_redo": false, "log": [],
                     "timeline": ["timebase": 30, "segments": [], "assets": [:],
                                  "sequence_format": ["width": 1920, "height": 1080, "fps": 30]]])
    guard let edit = try? EngineClient.decoder().decode(EditResult.self, from: data) else {
        check("a chip never seeks using a reply from before an edit", false)
        return
    }
    await model.applyEditResult(edit)
    held.finish(["timeline_start": 12.0, "timeline_end": 12.0, "clips": []])
    _ = await until { model.chat.note != nil || model.playheadS != 0 }
    check("a chip never seeks using a reply from before an edit",
          model.playheadS == 0 && model.chat.note == "The timeline changed. Click the reference again.")
    model.openChatReference(message, 0)
    _ = await until { held.pending != nil }
    held.finish(["unresolved": "gone"])
    _ = await until { model.chat.gone["race/0"] != nil }
    check("clicking again after an edit resolves afresh and replaces the stale-click note",
          model.playheadS == 0 && model.chat.note == nil && model.chat.gone["race/0"] != nil)
}

@MainActor
private func chatCaptureSelfCheck(_ check: (String, Bool) -> Void) async {
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    let stub = ChatStub()
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = stub.engine
    let chat = model.chat
    chat.draft = "What is at "
    model.addToChat(.point(at: 1, clipId: nil))
    let waiting = !model.canSendChat
    model.sendChatDraft()
    let retained = chat.messages.isEmpty && chat.draft == "What is at "
    _ = await until { !chat.references.isEmpty && model.canSendChat }
    model.sendChatDraft()
    _ = await until { chat.turn?.id != nil }
    let sent = stub.calls("chat.send").last?["parts"] as? [[String: Any]] ?? []
    check("Send waits for capture and sends its reference with the original draft",
          waiting && retained && sent.count == 2 && sent.last?["label"] as? String == "0:01"
          && chat.references.isEmpty && chat.draft.isEmpty && stub.calls("chat.send").count == 1)

    chat.reset()
    chat.references = (0..<19).map {
        ChatDraftReference(token: "@0:\(String(format: "%02d", $0))", part: chatChip("\($0)", Double($0)))
    }
    chat.draft = chat.references.map(\.token).joined(separator: " ") + " "
    let captures = stub.calls("reference.capture").count
    model.addToChat(.clip("video-s1"))
    model.addToChat(.clip("video-s2"))
    let refused = chat.note == AppModel.chatReferenceLimitNote
    _ = await until { model.canSendChat && chat.references.count >= 20 }
    check("pending captures reserve a slot and the 21st addition stays refused",
          refused && chat.references.count == 20 && chat.note == AppModel.chatReferenceLimitNote
          && stub.calls("reference.capture").count == captures + 1)

    chat.draft = String(repeating: "@0:00 ", count: 19)
    model.addToChat(.clip("video-s2"))
    chat.draft += "@0:00 "
    _ = await until { model.canSendChat }
    check("pasted tokens during capture cannot make its reply add a 21st reference",
          chat.references.count == 1 && chat.draft == String(repeating: "@0:00 ", count: 20)
          && chat.note == AppModel.chatReferenceLimitNote)

    chat.reset()
    model.addToChat(.point(at: 12.51, clipId: nil))
    _ = await until { model.canSendChat && chat.references.count == 1 }
    let first = chat.references.first
    model.addToChat(.point(at: 12.51, clipId: nil))
    _ = await until { model.canSendChat }
    let repeated = chat.references.count == 1 && AppModel.chatParts(chat.draft, references: chat.references).filter { $0["ref"] != nil }.count == 2
    model.addToChat(.point(at: 12.54, clipId: nil))
    _ = await until { model.canSendChat }
    check("equal time labels never replace an earlier pointer to different footage",
          repeated && chat.references.count == 2 && Set(chat.references.map(\.token)).count == 2
          && (chat.references.first?.part as NSDictionary?) == (first?.part as NSDictionary?)
          && (chat.references.last?.part["ref"] as? NSDictionary) == chatReference("point", 12.54) as NSDictionary)

    chat.reset()
    stub.refuseCapture("The timeline changed. Add it again.")
    model.addToChat(.point(at: 1, clipId: nil))
    _ = await until { chat.note != nil && model.canSendChat }
    check("a failed capture releases its pending slot without adding a pointer",
          model.canSendChat && chat.references.isEmpty && chat.draft.isEmpty
          && chat.note == "The timeline changed. Add it again.")
    model.engine = nil
    model.sidePanel = .clip
    model.addToChat(.point(at: 1, clipId: nil))
    check("Add to Chat opens the panel when the engine stopped so its reason is visible",
          model.sidePanel == .chat && model.chatBlocker == "The engine stopped. Open the project again.")
}

@MainActor
private func chatReferenceSelfCheck(_ check: (String, Bool) -> Void) async {
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    func pause() async { try? await Task.sleep(nanoseconds: 150_000_000) }
    func same(_ value: Any?, _ expected: [String: Any]) -> Bool {
        (value as? NSDictionary) == expected as NSDictionary
    }

    let times: [(String, Int, String?, Double)] = [
        ("@3:42 ", 6, "@3:42", 222), ("at @1:02:03 ", 12, "@1:02:03", 3723), ("@3:42.5 ", 8, "@3:42.5", 222.5),
        ("@0:20 and more", 6, "@0:20", 20), ("16:30 ", 6, nil, 0), ("mail@3:42 ", 10, nil, 0), ("@3:42", 5, nil, 0),
        ("@3:42x ", 7, nil, 0), ("@3:4 ", 5, nil, 0), ("@@3:42 ", 7, nil, 0), ("@3:42 ", 3, nil, 0), ("@90 ", 4, nil, 0),
    ]
    check("a typed @ time is read when a space follows it, and a plain time is not",
          times.allSatisfy { text, cursor, token, seconds in
              let typed = AppModel.chatTypedTime(in: text, cursor: cursor)
              return typed?.token == token && (token == nil || typed?.seconds == seconds)
          })
    let found = AppModel.chatTokens(in: "@3:42 @3:42.5 @3:421 x@3:42 @3:42. @clip-1 @clip-12 @3:42:07 (@clip-1)",
                                    of: ["@3:42", "@3:42.5", "@clip-1"]).map(\.token)
    check("a token counts only as a whole word", found == ["@3:42", "@3:42.5", "@3:42", "@clip-1", "@clip-1"])

    let stub = ChatStub()
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = stub.engine
    let chat = model.chat
    func captures() -> [[String: Any]] { stub.calls("reference.capture") }

    model.sidePanel = .clip
    model.setClipSelection([], primary: nil)
    model.seek(toSeconds: 12.5)
    chat.draft = "What is at"
    model.addToChat(model.chatSelectionTarget)
    _ = await until { chat.references.count == 1 }
    check("Add to Chat with nothing selected captures the playhead with the timeline's revision and opens the chat",
          same(captures().last?["target"], ["kind": "point", "at": 12.5])
          && captures().last?["expected_revision"] as? Int == model.editRevision
          && chat.draft == "What is at @0:12.5 " && chat.references.map(\.token) == ["@0:12.5"]
          && chat.references[0].label == "0:12.5" && model.sidePanel == .chat && chat.focusRequested)

    model.setClipSelection(["video-s2"], primary: "video-s2")
    model.addToChat(model.chatSelectionTarget)
    _ = await until { chat.references.count == 2 }
    let one = same(captures().last?["target"], ["kind": "clip", "clip_id": "video-s2"]) && chat.references.last?.token == "@clip-1"
    model.setClipSelection(["video-s2", "video-s1"], primary: "video-s2")
    model.addToChat(model.chatSelectionTarget)
    _ = await until { chat.references.count == 3 }
    check("Add to Chat with one selected clip captures that clip, and with several the range of them",
          one && same(captures().last?["target"], ["kind": "range", "clip_ids": ["video-s1", "video-s2"]])
          && chat.references.last?.token == "@clips-1" && chat.references.last?.label == "2 clips from 0:00 to 0:45"
          && chat.draft == "What is at @0:12.5 @clip-1 @clips-1 ")

    model.addToChat(.clip("video-s1"))
    _ = await until { chat.references.count == 4 }
    check("Add to Chat in a clip's menu captures that clip and numbers its token",
          same(captures().last?["target"], ["kind": "clip", "clip_id": "video-s1"])
          && chat.references.last?.token == "@clip-2" && chat.references.last?.label == "clip on V1 at 0:00"
          && model.chatDraftReferences.map(\.token) == ["@0:12.5", "@clip-1", "@clips-1", "@clip-2"])

    chat.draft = "Compare @0:20 "
    chat.references = []
    model.chatTyped(chat.draft, cursor: 14)
    _ = await until { chat.references.count == 1 }
    let typed = same(captures().last?["target"], ["kind": "point", "at": 20.0]) && chat.draft == "Compare @0:20 "
        && chat.references[0].token == "@0:20" && captures().count == 5
    model.chatTyped("Compare @0:20 ", cursor: 14)
    model.chatTyped("It is 16:30 ", cursor: 12)
    await pause()
    check("a typed @ time is captured once and keeps the words as typed, and a plain 16:30 is left alone",
          typed && captures().count == 5 && chat.references.count == 1)

    stub.refuseCapture("Nothing is on the timeline at this time")
    chat.draft = "Compare @0:20 and @0:44 "
    model.chatTyped(chat.draft, cursor: 24)
    _ = await until { chat.note != nil }
    let refusedTyped = chat.note == "Nothing is on the timeline at this time" && chat.references.count == 1
        && chat.draft == "Compare @0:20 and @0:44 "
    chat.note = nil
    model.addToChat(.clip("video-s1"))
    _ = await until { chat.note != nil }
    stub.refuseCapture(nil)
    check("a refused capture leaves the text as typed and shows the engine's sentence under the box",
          refusedTyped && chat.note == "Nothing is on the timeline at this time" && chat.references.count == 1
          && chat.draft == "Compare @0:20 and @0:44 ")
    chat.note = nil

    model.addToChat(.clip("video-s1"))
    _ = await until { chat.references.count == 2 }
    chat.draft = "What is at @0:20 and in @clip-1 ? It is 16:30 now, mail a@0:20."
    let cut = AppModel.chatParts(chat.draft, references: chat.references)
    let cutRight = cut.count == 5 && cut[0]["text"] as? String == "What is at " && cut[1]["label"] as? String == "0:20"
        && same(cut[1]["ref"], chatReference("point", 20)) && cut[2]["text"] as? String == " and in "
        && cut[3]["label"] as? String == "clip on V1 at 0:00" && cut[4]["text"] as? String == " ? It is 16:30 now, mail a@0:20."
    chat.draft = "What is at @0:21 and in @clip ?"
    let dropped = AppModel.chatParts(chat.draft, references: chat.references)
    check("on Send the text is cut at the tokens, and a deleted or changed token drops its reference",
          cutRight && dropped.count == 1 && dropped[0]["text"] as? String == "What is at @0:21 and in @clip ?"
          && model.chatDraftReferences.isEmpty)

    chat.draft = "What is at @0:20 and in @clip-1 ?"
    let second = NSEvent.mouseEvent(with: .leftMouseUp, location: .zero, modifierFlags: [], timestamp: 0,
                                    windowNumber: 0, context: nil, eventNumber: 0, clickCount: 2, pressure: 0)!
    model.removeChatReference("@clip-1", from: second)
    chat.focusRequested = false
    let kept = chat.references.count == 2 && chat.draft == "What is at @0:20 and in @clip-1 ?" && !chat.focusRequested
    model.removeChatReference("@0:20")
    check("the cross of a pill removes the reference and its token and gives the cursor back, and the second click of a double-click removes nothing",
          kept && chat.references.map(\.token) == ["@clip-1"] && chat.draft == "What is at and in @clip-1 ?" && chat.focusRequested)

    chat.draft = "What is at @0:20 and in @clip-1 ?"
    model.chatTyped("What is at @0:20 ", cursor: 17)
    _ = await until { chat.references.count == 2 }
    model.sendChatDraft()
    _ = await until { chat.turn?.id == "t1" }
    let sent = stub.calls("chat.send").last?["parts"] as? [[String: Any]] ?? []
    check("Send sends the text parts and the reference parts in order and empties the pill row",
          sent.count == 5 && sent[1]["label"] as? String == "0:20" && same(sent[3]["ref"], chatReference("clip", 0))
          && sent[4]["text"] as? String == " ?" && chat.draft.isEmpty && chat.references.isEmpty
          && chat.messages.last?.text == "What is at 0:20 and in clip on V1 at 0:00 ?")
    model.engine?.handleLine(json(["jsonrpc": "2.0", "method": "chat.event",
                                   "params": ["turn_id": "t1", "type": "done", "message": chatAnswer("r1", to: "q1", "Done.")]]))
    _ = await until { chat.turn == nil }

    stub.refuse("The chat waits until the graphics import is done")
    chat.draft = "And @0:20 again"
    model.chatTyped("And @0:20 ", cursor: 10)
    _ = await until { chat.references.count == 1 }
    model.sendChatDraft()
    _ = await until { chat.note != nil }
    stub.refuse(nil)
    check("a refused message goes back into the box with its tokens and its references",
          chat.draft == "And @0:20 again" && chat.references.map(\.token) == ["@0:20"]
          && chat.note == "The chat waits until the graphics import is done" && chat.turn == nil)

    chat.draft = ""
    chat.references = []
    chat.note = nil
    let before = captures().count
    for second in 0..<20 {
        model.addToChat(.point(at: Double(second), clipId: nil))
        _ = await until { chat.references.count == second + 1 }
    }
    let twenty = chat.references.count == 20 && chat.note == nil && captures().count == before + 20
    model.addToChat(.clip("video-s1"))
    await pause()
    let refusedMenu = chat.note == AppModel.chatReferenceLimitNote && chat.references.count == 20
    chat.note = nil
    chat.draft += "@0:30 "
    model.chatTyped(chat.draft, cursor: (chat.draft as NSString).length)
    await pause()
    let refusedTime = chat.note == AppModel.chatReferenceLimitNote && captures().count == before + 20
    chat.note = nil
    chat.draft += "@0:05 "
    let sends = stub.calls("chat.send").count
    model.sendChatDraft()
    await pause()
    let pasted = chat.note == AppModel.chatReferenceLimitNote && stub.calls("chat.send").count == sends && !chat.draft.isEmpty
    chat.draft = String(chat.draft.dropLast(6))
    model.sendChatDraft()
    _ = await until { stub.calls("chat.send").count == sends + 1 && chat.turn?.id != nil }
    let full = (stub.calls("chat.send").last?["parts"] as? [[String: Any]] ?? []).filter { $0["ref"] != nil }.count
    check("a message takes 20 references, and the 21st is refused with the engine's own sentence",
          twenty && refusedMenu && refusedTime && pasted && full == 20)
    model.engine?.handleLine(json(["jsonrpc": "2.0", "method": "chat.event",
                                   "params": ["turn_id": chat.turn?.id ?? "", "type": "done", "message": chatAnswer("r2", to: "q2", "Done.")]]))
    _ = await until { chat.turn == nil }

    let answer = ChatMessage(chatAnswer("refs", to: "q", "", parts: [["text": "**At "], chatChip("3:42", 222.4),
                                                                      ["text": " the** list shows in [the docs](https://example.com) and "],
                                                                      chatChip("clip on V1 at 0:20", 20, kind: "clip"), ["text": "."]]))!
    chat.messages.append(answer)
    let rich = ChatPanel.rich(answer, gone: [:])
    let links = rich.runs.compactMap { run in run.link.map { ($0.absoluteString, String(rich[run.range].characters)) } }
    check("an answer shows its references as chips inside the sentence, and only the chips can be clicked",
          String(rich.characters) == "At \(ChatPanel.chipLabel("3:42")) the list shows in the docs and \(ChatPanel.chipLabel("clip on V1 at 0:20"))."
          && links.map(\.0) == ["graycut-chip:1", "graycut-chip:3"] && links.map(\.1) == [ChatPanel.chipLabel("3:42"), ChatPanel.chipLabel("clip on V1 at 0:20")]
          && rich.runs.contains { $0.inlinePresentationIntent == .stronglyEmphasized })

    model.seek(toSeconds: 1)
    stub.resolve(["timeline_start": 30.02, "timeline_end": 30.02, "clips": []])
    model.openChatReference(answer, 1)
    _ = await until { model.playheadS > 1 }
    check("a click on a chip asks the engine where the footage is now and seeks to that frame",
          same(stub.calls("reference.resolve").last?["reference"], chatReference("point", 222.4))
          && abs(model.playheadS - 901.0 / 30) < 1e-9 && chat.gone.isEmpty)

    stub.resolve(["unresolved": "gone"])
    model.openChatReference(answer, 1)
    _ = await until { !chat.gone.isEmpty }
    let goneLine = chat.gone["refs/1"] == "This moment is no longer on the timeline. It was at 3:42."
        && abs(model.playheadS - 901.0 / 30) < 1e-9
    let grey = ChatPanel.rich(answer, gone: chat.gone).runs.filter { $0.link != nil }.map { $0.foregroundColor == GC.muted }
    stub.resolve(["unresolved": "ambiguous"])
    model.openChatReference(answer, 3)
    _ = await until { chat.gone.count == 2 }
    let twice = chat.gone["refs/3"] == "This footage is on the timeline more than once. It was at 0:20."
    stub.resolve(["timeline_start": 5.0, "timeline_end": 5.0, "clips": []])
    model.openChatReference(answer, 1)
    _ = await until { chat.gone.count == 1 }
    check("a chip that no longer resolves turns grey with its sentence and does not seek, and resolves again later",
          goneLine && grey == [true, false] && twice && chat.gone["refs/1"] == nil && model.playheadS == 5)

    stub.resolve([:], refusal: "The chat waits until Fill is done")
    model.openChatReference(answer, 3)
    _ = await until { chat.note != nil }
    let calls = stub.calls("reference.resolve").count
    model.openChatReference(answer, 0)
    model.openChatReference(answer, 9)
    await pause()
    check("a click on a chip during a timeline job says why, and a text part is not a chip",
          chat.note == "The chat waits until Fill is done" && model.playheadS == 5 && stub.calls("reference.resolve").count == calls)

    let menuStub = ChatStub()
    let delegate = AppDelegate()
    delegate.model = AppModel()
    defer { delegate.model.teardown() }
    let menu = makeMainMenu(delegate: delegate)
    let item = menu.items.compactMap(\.submenu).first { $0.title == "Edit" }?.items.first { $0.title == "Add to Chat" }
    let offInSetup = item.map(delegate.validateMenuItem) == false
    delegate.model.phase = .review
    delegate.model.timeline = chatTimeline()
    delegate.model.engine = menuStub.engine
    delegate.model.setClipSelection(["video-s1"], primary: "video-s1")
    delegate.addToChat()
    _ = await until { delegate.model.chat.references.count == 1 }
    check("the Edit menu has Add to Chat with Shift-Command-J, and it adds the selected clip",
          item?.keyEquivalent == "j" && item?.keyEquivalentModifierMask == [.command, .shift] && offInSetup
          && item.map(delegate.validateMenuItem) == true
          && same(menuStub.calls("reference.capture").last?["target"], ["kind": "clip", "clip_id": "video-s1"])
          && delegate.model.sidePanel == .chat && delegate.model.chat.draft == "@clip-1 ")
}

@MainActor
private func chatTypingSelfCheck(_ check: (String, Bool) -> Void) async {
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    let stub = ChatStub()
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = stub.engine
    let chat = model.chat
    let window = ChatTestWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 500),
                                styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.contentView = NSHostingView(rootView: ChatPanel(chat: chat).environmentObject(model))
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    model.openChat()
    _ = await until { window.firstResponder is ChatTextView }
    guard let box = window.firstResponder as? ChatTextView else {
        check("a time typed into the message box becomes a reference", false)
        return
    }
    box.insertText("It is 16:30 at @0:20", replacementRange: box.selectedRange())
    box.insertText(" ", replacementRange: box.selectedRange())
    _ = await until { chat.references.count == 1 }
    try? await Task.sleep(nanoseconds: 300_000_000)
    func tinted(_ index: Int) -> Bool {
        box.layoutManager?.temporaryAttribute(.foregroundColor, atCharacterIndex: index, effectiveRange: nil) != nil
    }
    check("a time typed into the message box becomes a reference, is tinted there, and a plain time is not",
          chat.draft == "It is 16:30 at @0:20 " && chat.references.map(\.token) == ["@0:20"]
          && stub.calls("reference.capture").count == 1 && tinted(15) && tinted(19) && !tinted(6) && !tinted(20))
    model.addToChat(.clip("video-s2"))
    _ = await until { chat.references.count == 2 }
    try? await Task.sleep(nanoseconds: 300_000_000)
    check("a reference added from a menu lands at the end of the box, with the cursor after it",
          box.string == "It is 16:30 at @0:20 @clip-1 " && box.selectedRange().location == (box.string as NSString).length
          && window.firstResponder === box && tinted(21))
    let original = chat.draft
    let captured = chat.references.last?.part as NSDictionary?
    box.breakUndoCoalescing()
    box.deleteBackward(nil)
    box.deleteBackward(nil)
    _ = await until { model.chatDraftReferences.count == 1 }
    let hidden = model.chatDraftReferences.count == 1 && chat.draft.hasSuffix("@clip-")
    box.undoManager?.undo()
    _ = await until { chat.draft == original }
    check("Undo in Message restores a partly deleted token and its original pointer after a menu addition",
          hidden && chat.draft == original && model.chatDraftReferences.count == 2
          && (chat.references.last?.part as NSDictionary?) == captured && stub.calls("reference.capture").count == 2)
    chat.draft = "B"
    _ = await until { box.string == "B" }
    check("text the app puts in the message box leaves no stale typing to undo",
          box.string == "B" && box.undoManager?.canUndo == false)
}

@MainActor
private func chatEditSelfCheck(_ check: (String, Bool) -> Void) async {
    func until(_ condition: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while !condition(), Date() < deadline { try? await Task.sleep(nanoseconds: 10_000_000) }
        return condition()
    }
    func pause() async { try? await Task.sleep(nanoseconds: 150_000_000) }
    func event(_ engine: EngineClient, _ turn: String, _ type: String, _ fields: [String: Any] = [:]) {
        engine.handleLine(json(["jsonrpc": "2.0", "method": "chat.event",
                                "params": fields.merging(["turn_id": turn, "type": type]) { $1 }]))
    }

    let applied = ChatTool(["name": "edit", "summary": chatChange, "applied": true])
    let refused = ChatTool(["name": "edit", "summary": chatChange, "applied": false])
    check("the edit tool's activity line says whether the timeline was changed",
          applied?.line == "Changed the timeline: \(chatChange)" && applied?.symbol == "pencil"
          && refused?.line == "Could not change the timeline." && refused?.symbol == "pencil.slash"
          && ChatTool(["name": "edit", "summary": chatChange])?.line == "Could not change the timeline."
          && ChatTool(name: "timeline", summary: "everything").symbol == "magnifyingglass")

    check("the change row prints the engine's count with the tracks' short names and the time range",
          ChatEdit(chatRecord())?.detail == "1 clip removed, 1 added · V2, V3, A2 · 1:40–1:54"
          && ChatEdit(chatRecord(["removed": 3, "added": 0, "shortened": 2, "moved": 1, "changed": 4,
                                  "tracks": ["V2 Screencasts"], "start_s": 61.0, "end_s": 61.9]))?.detail
              == "3 clips removed, 2 shortened, 1 moved, 4 changed · V2 · 1:01")
    let trackNote = "muted A3 Source audio"
    let mixedNote = "deleted track V2 Screencasts and its 1 clip"
    check("track and transcript notes follow any clip details and disappear when the change cannot be shown",
          ChatEdit(chatRecord(["notes": [trackNote]], counts: false))?.details == [trackNote]
          && ChatEdit(chatRecord(["removed": 1, "tracks": ["V2 Screencasts"], "start_s": 60.0, "end_s": 62.0,
                                  "notes": [mixedNote]], counts: false))?.details == ["1 clip removed", "V2", "1:00–1:02", mixedNote]
          && ChatEdit(chatRecord(["notes": [trackNote], "shown": false]))?.details == ["Open the project again to see it."])
    let history = ChatTool(name: "history", summary: "undo 2", applied: true)
    let historyRefused = ChatTool(name: "history", summary: "undo 2", applied: false)
    check("only an applied history call hides the answer's Undo button",
          AppModel.usedHistory([history]) && !AppModel.usedHistory([historyRefused]) && !AppModel.usedHistory([]))
    let changingTools = [
        ("fix_word", "Sentence to Phrase", "Fixed the transcript: Sentence to Phrase", "Could not fix the transcript."),
        ("history", "undo 2", "Went through the history: undo 2", "Could not undo or redo."),
        ("set_lexicon", "Codex", "Changed the Lexicon: Codex", "Could not change the Lexicon.")
    ]
    check("the new chat tool lines and icons show what was read or changed",
          changingTools.allSatisfy { name, summary, expected, refusal in
              let applied = ChatTool(name: name, summary: summary, applied: true)
              let refused = ChatTool(name: name, summary: summary, applied: false)
              return applied.line == expected && applied.symbol == "pencil"
                  && refused.line == refusal && refused.symbol == "pencil.slash"
          }
          && ChatTool(name: "lexicon", summary: "the Lexicon").line == "Read the Lexicon"
          && ChatTool(name: "lexicon", summary: "the Lexicon").symbol == "magnifyingglass")

    let twice = "Cut 9.5 s from every track in 2 places, the first at 2:39 · 2 clips removed, 1 shortened, 109 moved up"
    check("a record with a cut names the cut and prints removed, shortened and moved up only",
          ChatEdit(chatRecord(chatCut))?.detail == "Cut 3.9 s from every track at 2:04 · 1 clip removed, 1 shortened, 118 moved up"
          && ChatEdit(chatRecord(chatCutTwice))?.detail == twice
          && shownCount(chatRecord(chatCutTwice)) == "Cut 9.5 s from every track in 2 places, the first at 2:39\u{00A0}· "
              + "2\u{00A0}clips\u{00A0}removed, 1\u{00A0}shortened, 109\u{00A0}moved\u{00A0}up"
          && shownCount(chatRecord()) == "1\u{00A0}clip\u{00A0}removed, 1\u{00A0}added\u{00A0}· V2, V3, A2\u{00A0}· 1:40–1:54")
    check("a record without counts shows its summary alone, and one the editor could not show says so",
          ChatEdit(chatRecord(counts: false))?.detail == nil && ChatEdit(chatRecord(counts: false))?.summary == chatChange
          && ChatEdit(chatRecord(["shown": false]))?.detail == "Open the project again to see it.")
    let damaged: [Any?] = ["a string", nil, 7, ["kind": "timeline"], chatRecord(["op_id": NSNull()]),
                           chatRecord(["summary": 7]), chatRecord(["kind": "graphics"])]
    check("a damaged record is ignored, and absurd numbers in one do not crash",
          damaged.allSatisfy { ChatEdit($0) == nil }
          && ChatEdit(chatRecord(["start_s": 1e100, "end_s": -5, "removed": "many",
                                  "cut": ["at_s": 1e100, "length_s": 3.0]]))?.detail == "1 clip added · V2, V3, A2"
          && ChatMessage(chatAnswer("x", to: "q", "Fine.", edit: ["kind": "timeline"]))?.edits.isEmpty == true
          && ChatMessage(chatAnswer("x", to: "q", "Fine."))?.edits.isEmpty == true)

    let records = [
        chatRecord(["op_id": 148, "revision_after": 1, "summary": "Move the screencast."]),
        chatRecord(["op_id": 149, "revision_after": 2, "summary": "Switch its sound on."]),
        chatRecord()
    ]
    let three = records.compactMap(ChatEdit.init)
    guard three.count == 3 else {
        check("the three change fixtures decode", false)
        return
    }
    let mixed: [Any] = [records[0], "damaged", records[1], chatRecord(["op_id": true]), records[2]]
    check("old answers read one change and newer answers read valid changes in order",
          ChatMessage(chatAnswer("x", to: "q", "", edit: chatRecord()))?.edits == [three[2]]
          && ChatMessage(chatAnswer("x", to: "q", "", edits: mixed))?.edits == three
          && ChatMessage(chatAnswer("x", to: "q", ""))?.edits.isEmpty == true)

    let stub = ChatStub([chatQuestion("q0", "At 1:42 use a screencast instead of the graphic."),
                         chatAnswer("a0", to: "q0", "Done.", tools: [["name": "edit", "summary": chatChange, "applied": true]],
                                    edit: chatRecord())])
    let held = ChatHeldResolution()
    defer { held.finish([:]) }
    let engine = EngineClient(requestHandler: { method, params in
        if method == "export" { return await held.call() }
        return try stub.answer(method, params)
    })
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.timeline = chatTimeline()
    model.engine = engine
    await model.refreshChat()
    let chat = model.chat
    guard let record = ChatEdit(chatRecord()), let reopened = chat.messages.last?.edits else {
        check("a stored answer with a record shows its row after reopening", false)
        return
    }
    check("a stored answer with a record shows its row after reopening, as a record without Undo",
          reopened == [record] && chat.messages.last?.tools.last?.line == "Changed the timeline: \(chatChange)"
          && !model.canUndoChatAnswer(reopened))

    chatPush(engine, 3)
    _ = await until { model.editRevision == 3 }
    let unshown = ChatEdit(chatRecord(["shown": false])), older = ChatEdit(chatRecord(["revision_after": 2]))
    let unknown = ChatEdit(chatRecord(["revision_after": NSNull()], counts: false))
    check("a pushed timeline is applied when no turn is showing, and only the row of that change has Undo",
          chat.turn == nil && model.editRevision == 3 && model.canUndo && model.canUndoChatAnswer([record])
          && older.map { model.canUndoChatAnswer([$0]) } == false && unshown.map { model.canUndoChatAnswer([$0]) } == false
          && unknown.map { model.canUndoChatAnswer([$0]) } == false)

    var firstMatches = three
    firstMatches[0].revisionAfter = model.editRevision
    firstMatches[2].revisionAfter = 2
    var oneUnshown = three
    oneUnshown[1].shown = false
    check("Undo needs displayed changes and the last change at the current revision",
          model.canUndoChatAnswer(three) && !model.canUndoChatAnswer(firstMatches)
          && !model.canUndoChatAnswer(oneUnshown) && !model.canUndoChatAnswer([]))

    let export = Task { _ = try? await engine.call("export") }
    _ = await until { engine.runsOperation }
    stub.undoes(chatEditResult(4))
    let secondClick = NSEvent.mouseEvent(with: .leftMouseUp, location: .zero, modifierFlags: [], timestamp: 0,
                                        windowNumber: 0, context: nil, eventNumber: 0, clickCount: 2, pressure: 0)!
    model.undoChatAnswer(three, from: secondClick)
    model.undoChatAnswer(three)
    model.undoChatAnswer(three)
    await pause()
    await pause()
    let waited = stub.calls("edits.undo_steps").isEmpty && model.editRevision == 3
    held.finish([:])
    _ = await until { model.editRevision == 4 }
    await export.value
    check("Undo waits for a long request and sends all three history ids and the last revision once",
          waited && stub.calls("edits.undo_steps").count == 1
          && stub.calls("edits.undo_steps").first?["expected_revision"] as? Int == 3
          && stub.calls("edits.undo_steps").first?["op_ids"] as? [Int] == [148, 149, 150]
          && model.editRevision == 4 && !model.canUndoChatAnswer(three))

    chatPush(engine, 5)
    _ = await until { model.editRevision == 5 }
    let refusal = "The timeline was also changed by hand. Use Undo in the Edit menu."
    stub.undoes([:], refusal: refusal)
    var latest = three
    latest[2].revisionAfter = 5
    model.undoChatAnswer(latest)
    _ = await until { chat.note != nil }
    check("an Undo the engine refuses changes nothing and shows the engine's sentence under the message box",
          chat.note == refusal && model.editRevision == 5
          && stub.calls("edits.undo_steps").count == 2)
    chat.note = nil

    model.sendChat([["text": "At 3:42 use the screencast instead of the graphic."]])
    _ = await until { chat.turn?.id == "t1" }
    event(engine, "t1", "tool", ["name": "edit", "summary": chatChange, "applied": false])
    event(engine, "other", "tool", ["name": "edit", "summary": chatChange, "applied": true, "edit": chatRecord()])
    _ = await until { chat.turn?.tools.count == 1 }
    await pause()
    let refusedOnly = chat.turn?.edits.isEmpty == true
        && chat.turn?.tools.map(\.line) == ["Could not change the timeline."]
    for record in records {
        event(engine, "t1", "tool", ["name": "edit", "summary": record["summary"] ?? "", "applied": true, "edit": record])
    }
    _ = await until { chat.turn?.edits.count == 3 }
    check("three applied tool events add three change rows in order and a refused call adds none",
          refusedOnly && chat.turn?.edits == three && chat.turn?.tools.last?.line == "Changed the timeline: \(chatChange)")
    event(engine, "t1", "lexicon", ["vocabulary": "CLAUDE.md, RTK"])
    _ = await until { model.vocabularyText == "CLAUDE.md, RTK" }
    check("a Lexicon event from the current answer updates the project's dictionary",
          model.vocabularyText == "CLAUDE.md, RTK")
    let done = chatAnswer("a1", to: "q1", "Done.", edits: records)
    stub.store(done)
    event(engine, "t1", "done", ["message": done])
    _ = await until { chat.turn == nil }

    model.sendChat([["text": "Move the screencast and switch its sound on."]])
    _ = await until { chat.turn?.id == "t2" }
    let stoppedRecords = [
        chatRecord(["op_id": 151, "revision_after": 6, "summary": "Move the screencast."]),
        chatRecord(["op_id": 152, "revision_after": 7, "summary": "Switch its sound on."])
    ]
    for record in stoppedRecords {
        event(engine, "t2", "tool", ["name": "edit", "summary": record["summary"] ?? "", "applied": true, "edit": record])
    }
    chatPush(engine, 7)
    _ = await until { chat.turn?.edits.count == 2 && model.editRevision == 7 }
    model.mediaEntries = [sampleScreencast("waiting", "pending")]
    model.scheduleBrollWork()
    for _ in 0..<4 { await pause() }
    let heldBack = stub.calls("media.prepare").isEmpty && chat.turn?.edits.count == 2
    let stopped = chatAnswer("a2", to: "q2", "", status: "cancelled", edits: stoppedRecords)
    stub.store(stopped)
    event(engine, "t2", "done", ["message": stopped])
    _ = await until { chat.turn == nil && stub.calls("media.prepare").count == 1 }
    check("no background transcription starts while an answer is being written, and it starts when the answer is done",
          heldBack && chat.turn == nil && stub.calls("media.prepare").first?["media_ids"] as? [String] == ["waiting"])
    let stoppedEdits = chat.messages.last?.edits ?? []
    check("a stopped answer keeps both changes, offers Undo, and can be asked again",
          chat.messages.last?.status == "cancelled" && stoppedEdits == stoppedRecords.compactMap(ChatEdit.init)
          && model.canUndoChatAnswer(stoppedEdits) && chat.messages.last?.text.isEmpty == true
          && model.unansweredChatMessage?.id == "q2")
}

@MainActor
private func chatLookSelfCheck(pictures: String?) async -> Bool {
    let output = pictures.map { URL(fileURLWithPath: $0) }
    let scratch = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-chat-pictures-\(UUID())")
    let screen = scratch.appendingPathComponent("screen.mp4")
    defer { try? FileManager.default.removeItem(at: scratch) }
    let question = "Where in the screencasts is there footage with nobody talking?"
    let answer = "**Orca 2026-11-04 18-40-32.mp4** has two long stretches with no speech. In the first, from 4:12 to 5:04, the terminal runs `rg` and `sed` searches. See [the docs](https://example.com) for more."
    let history = [chatQuestion("q0", "What is on the timeline at the playhead?"),
                   chatAnswer("a0", to: "q0", "The talking head is on V1 and there is no screencast above it.")]
    let referenceTalk: [[String: Any]] = [
        ["id": "q1", "role": "user", "at": "2026-11-15T00:00:00Z",
         "parts": [["text": "What is on screen at "], chatChip("3:42", 222), ["text": " ?"]]],
        chatAnswer("a1", to: "q1", "", parts: [["text": "At "], chatChip("3:42", 222),
                                               ["text": " the screencast shows the worktree list in Orca 2026-11-04 18-40-32.mp4. The same list comes back from "],
                                               chatChip("4:12–5:04", 252), ["text": ", while you explain the branch names."]])]
    func failed(_ error: [String: Any]) -> [[String: Any]] {
        history + [chatQuestion("q1", question), chatAnswer("a1", to: "q1", "", status: "failed", error: error)]
    }
    typealias Setup = (AppModel) -> Void
    let changeAsk = chatQuestion("q1", "At 1:42 use a screencast instead of the graphic.")
    let changeTools: [[String: Any]] = [["name": "timeline", "summary": "92.0 to 112.0"],
                                        ["name": "edit", "summary": chatChange, "applied": true]]
    let changeText = "I replaced the graphic at 1:40 with the Orca screencast where the plan is on screen. The narration is untouched."
    let changeCount = shownCount(chatRecord())
    let changeFooter = "gpt-6.1-sol · 14 s · 46,904 tokens"
    let changeStopped = "The timeline was changed: \(chatChange)"
    let askAgain = "Ask again (changes the timeline again)"
    let move = "Move the screencast."
    let sound = "Switch its sound on."
    let several = [
        chatRecord(["op_id": 148, "revision_after": 1, "summary": move]),
        chatRecord(["op_id": 149, "revision_after": 2, "summary": sound]),
        chatRecord()
    ]
    func changed(_ text: String = changeText, status: String = "done", error: [String: Any]? = nil,
                 record: [String: Any] = chatRecord(), tools: [[String: Any]]? = nil) -> [[String: Any]] {
        [changeAsk, chatAnswer("a1", to: "q1", text, status: status, error: error, provider: "codex",
                               tools: tools ?? changeTools, edit: record)]
    }
    func cutTalk(_ record: [String: Any]) -> [[String: Any]] {
        let summary = record["summary"] as? String ?? ""
        return [["id": "q1", "role": "user", "at": "2026-11-15T00:00:00Z",
                 "parts": [["text": "Cut this sentence "], chatChip("2:04", 124)]],
                chatAnswer("a1", to: "q1", "", provider: "codex",
                           parts: [["text": "I cut the sentence at "], chatChip("2:04", 124),
                                   ["text": ". The screencast above it lost the same 3.9 s, and everything after it moved up."]],
                           tools: [["name": "timeline", "summary": "114.0 to 134.0"], ["name": "edit", "summary": summary, "applied": true]],
                           edit: chatRecord(record))]
    }
    let codex: Setup = { _ in AppSettings.shared.aiProvider = "codex"; AppSettings.shared.aiModel = "gpt-6.1-sol" }
    let pushed: Setup = { codex($0); chatPush($0.engine, 3) }
    let timelinePictureSetup: Setup = { model in
        model.mediaEntries = [chatPictureFixture(screen)]
        let source = AssetInfo(id: "screen", path: screen.path, filename: "screen.mp4", width: 320, height: 180,
                               fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)
        let clip = TrackClip(id: "screen", originId: "screen", originKind: "placed", kind: "video", trackId: "v2",
                             assetId: "screen", startFrame: 330, durationFrames: 120, sourceIn: Rational(num: 0, den: 30),
                             sourceOut: Rational(num: 120, den: 30), speed: 1, visible: true, opacity: 1,
                             policy: "screencast", talkingHead: false, suppressed: false)
        var timeline = Timeline(timebase: 30, segments: [], assets: ["screen": source],
                                sequenceFormat: SequenceFormat(width: 320, height: 180, fps: 30))
        timeline.trackLayout = TrackLayout(version: 1, tracks: [
            TimelineTrack(id: "v2", kind: "video", name: "Screencasts", muted: false, gainDb: 0)], clips: [clip])
        model.timeline = timeline
    }
    let choose = "Which screencast should go at 1:20?"
    let picked = "Option 2: The settings page"
    let ask: [String: Any] = ["question": choose, "choices": [
        ["label": "The terminal with the error", "asset_id": "screen", "seconds": 1],
        ["label": "The settings page", "at": 12], ["label": "Neither"]
    ] as [[String: Any]]]
    var asked = chatAnswer("a1", to: "q1", "Two screencasts fit this spot equally well.",
                           tools: [["name": "ask", "summary": "a question"]])
    asked["ask"] = ask
    let choiceHistory = [chatQuestion("q1", "Let me choose a screencast."), asked]
    let choiceLabels = [choose, "Option 1: The terminal with the error", picked, "Option 3: Neither", "Asked you to choose"]
    func jobHistory(_ fields: [String: Any] = [:]) -> [[String: Any]] {
        let job = ["kind": "export_xml", "revision": 3].merging(fields) { _, new in new }
        let title = AppModel.chatJobTitle(job["kind"] as? String ?? "")
        var offered = chatAnswer("a1", to: "q1", "Here is the button.", tools: [["name": "offer_job", "summary": title]])
        offered["job"] = job
        return [chatQuestion("q1", "Offer me a job."), offered]
    }
    let redoRefusal = "This section changed. Cancel and open Redo again."
    let redo: [String: Any] = ["kind": "redo_section", "section_id": "section:1", "note": "Use the second Orca recording."]
    func graphicsCard(_ state: GraphicsRunState) -> Setup {
        { model in
            pushed(model)
            model.chat.jobsRunning.insert("a1")
            model.chat.jobCompletion = ChatJobCompletion(.graphics, messageID: "a1", filename: "")
            model.graphicsRun = GraphicsRun(state: state, startedAt: Date(), log: scratch)
        }
    }
    let states: [(String, [[String: Any]], Setup, [String], [String])] = [
        ("empty", [], { _ in }, ["Ask about this project", AppModel.chatExamples[0], AppModel.chatExamples[1], AppModel.chatExamples[2],
                                 "At the playhead, use the screencast instead of the graphic.",
                                 "Ask about the timeline, the transcripts, the script and the footage, or ask for a change to the timeline. Every change is one Undo.",
                                 "Your messages, pasted pictures and the parts of the project the AI looks up go to your AI provider.", "Send"],
         ["Try again", "Answering…"]),
        ("no-model", [], { _ in AppSettings.shared.aiModel = "" }, ["Choose an AI model in Settings first.", "Open Settings"], []),
        ("typing", history, { $0.chat.draft = "Which parts of the script\nhave no screencast yet?" },
         ["Send", "New chat"], ["Ask about this project"]),
        ("answering", history + [chatQuestion("q1", question)], {
            $0.chat.turn = ChatTurn(token: "t", id: "t", text: "Orca 2026-11-04 18-40-32.mp4 has two long stretches with no speech. In the first, the terminal runs",
                                    tools: [ChatTool(name: "footage_map", summary: "Orca 2026-11-04 18-40-32.mp4"),
                                            ChatTool(name: "timeline", summary: "212.0 to 232.0")])
        }, ["Answering…", "Stop", "Read the timeline from 3:32 to 3:52", "Read the footage map of Orca 2026-11-04 18-40-32.mp4"],
         ["Send", "Try again", "No answer was saved for this message."]),
        ("stopping", history + [chatQuestion("q1", question)], {
            $0.chat.turn = ChatTurn(token: "t", id: "t", text: "Orca 2026-11-04 18-40-32.mp4 has two long stretches", stopping: true)
        }, ["Stopping…"], ["Send", "Stop", "Answering…"]),
        ("answer", history + [chatQuestion("q1", question), chatAnswer("a1", to: "q1", answer)], { _ in },
         ["fixture-model · 11 s · $0.005", "Read the timeline from 3:32 to 3:52", "Send"], ["Try again", "Open Settings"]),
        ("answer-pictures", [chatQuestion("q1", "Show me two moments from screen.mp4."),
                             chatAnswer("a1", to: "q1", "Here are two moments.\n[[picture screen 1.0]]\n[[picture screen 3.0]]",
                                        tools: [["name": "frames", "summary": "screen.mp4 from 1.0 to 3.0", "failed": false]])],
         { $0.mediaEntries = [chatPictureFixture(screen)] },
         ["Here are two moments.", "Looked at stills of screen.mp4 from 0:01 to 0:03", "screen.mp4 · 0:01", "screen.mp4 · 0:03"],
         ["[[picture screen 1.0]]"]),
        ("answer-timeline-picture", [chatQuestion("q1", "Show me the video at 0:12."),
                                     chatAnswer("a1", to: "q1", "Here is the finished picture and its source.\n[[picture @12.0]]\n[[picture screen 1.0]]",
                                                tools: [["name": "look", "summary": "the timeline at 12.0"]])],
         timelinePictureSetup, ["Looked at the timeline at 0:12", "Timeline · 0:12", "screen.mp4 · 0:01"], ["[[picture @12.0]]"]),
        ("answer-codex", [chatQuestion("q1", question), chatAnswer("a1", to: "q1", "Two stretches of the screencasts have nobody talking.", provider: "codex")],
         { _ in AppSettings.shared.aiProvider = "codex"; AppSettings.shared.aiModel = "gpt-6.1-sol" },
         ["gpt-6.1-sol · 14 s · 46,904 tokens", "New chat"], []),
        ("error", failed(["kind": NSNull(), "message": "Connection reset by peer"]), { _ in },
         ["The AI stopped.", "Connection reset by peer", "Try again"], ["Open Settings", "No answer was saved for this message."]),
        ("usage-limit", failed(["kind": "usage_limit", "message": "Limit reached"]), { _ in },
         ["Claude's usage limit is reached.", "Limit reached", "Try again"], ["Open Settings"]),
        ("not-installed", failed(["kind": "not_installed", "message": "claude is not installed"]), { _ in },
         ["Claude Code is not installed.", "Open Settings", "Try again"], ["claude is not installed"]),
        ("signed-out", failed(["kind": "signed_out", "message": "Not logged in"]), { _ in },
         ["Sign in to Claude Code in a terminal first.", "Open Settings", "Try again"], []),
        ("stopped", history + [chatQuestion("q1", question),
                               chatAnswer("a1", to: "q1", "Orca 2026-11-04 18-40-32.mp4 has two long stretches", status: "cancelled")], { _ in },
         ["Stopped · fixture-model · 11 s", "Try again"], ["No answer was saved for this message.", "Answering…"]),
        ("stopped-empty", history + [chatQuestion("q1", question), chatAnswer("a1", to: "q1", "", status: "cancelled")], { _ in },
         ["No answer was saved for this message.", "Try again"], []),
        ("waiting-job", history, { $0.brollBusy = true }, ["The chat waits until Plan Coverage is done.", "Send"], ["Open Settings"]),
        ("no-answer", history + [chatQuestion("q1", question)], { _ in }, ["No answer was saved for this message.", "Try again"], ["Answering…"]),
        ("new-chat-line", history + [["id": "b", "role": "break", "at": "2026-11-15T00:01:00Z"], chatQuestion("q1", "Which parts of the script have no screencast yet?"),
                                     chatAnswer("a1", to: "q1", "Two sections have no screencast yet.")], { _ in }, ["Two sections have no screencast yet."], []),
        ("newer-build", [], { $0.chat.unsupported = true }, ["This chat was saved by a newer build of The Gray Cut."], ["Open Settings"]),
        ("typing-refs", history, {
            $0.chat.draft = "What is on screen at @3:42 and in @clip-1 ?"
            $0.chat.references = [ChatDraftReference(token: "@3:42", part: chatChip("3:42", 222)),
                                  ChatDraftReference(token: "@clip-1", part: chatChip("clip on V2 Screencasts at 1:02", 62, kind: "clip")),
                                  ChatDraftReference(token: "@clip-9", part: chatChip("not in the text", 0, kind: "clip"))]
        }, ["3:42", "clip on V2 Screencasts at 1:02", "Remove 3:42", "Remove clip on V2 Screencasts at 1:02", "Add to Chat", "Send"],
         ["not in the text", "Ask about this project"]),
        ("answer-refs", history + referenceTalk, { _ in },
         [ChatPanel.chipLabel("3:42"), ChatPanel.chipLabel("4:12–5:04"), "fixture-model · 11 s · $0.005", "Add to Chat"],
         ["Try again", "This moment is no longer on the timeline. It was at 3:42."]),
        ("chip-gone", history + referenceTalk, {
            $0.chat.gone = ["a1/1": "This moment is no longer on the timeline. It was at 3:42."]
        }, [ChatPanel.chipLabel("3:42"), ChatPanel.chipLabel("4:12–5:04"), "This moment is no longer on the timeline. It was at 3:42."], []),
        ("pills-many", history, {
            $0.chat.draft = (0..<20).map { "@0:\(String(format: "%02d", $0))" }.joined(separator: " ")
            $0.chat.references = (0..<20).map { ChatDraftReference(token: "@0:\(String(format: "%02d", $0))",
                                                                   part: chatChip("0:\(String(format: "%02d", $0))", Double($0))) }
        }, ["0:00", "0:19", "Remove 0:19", "Send"], []),
        ("edit-applied", changed(), pushed,
         ["Read the timeline from 1:32 to 1:52", "Changed the timeline: \(chatChange)", chatChange, changeCount, "Undo", changeFooter],
         ["Try again", askAgain, changeStopped]),
        ("edit-several", [changeAsk, chatAnswer("a1", to: "q1", changeText, provider: "codex",
                                                tools: changeTools, edits: several)], pushed,
         [move, sound, chatChange, "Undo"], [askAgain]),
        ("edit-several-stopped", [changeAsk, chatAnswer("a1", to: "q1", "", status: "cancelled", provider: "codex",
                                                        tools: changeTools, edits: several)], pushed,
         ["The timeline was changed: \(move)", sound, chatChange, "Undo", askAgain], ["Try again"]),
        ("edit-record", changed(), codex, [chatChange, changeCount, changeFooter], ["Undo", "Try again", askAgain]),
        ("edit-refused", [chatQuestion("q1", "At 3:42 use the screencast instead of the graphic."),
                          chatAnswer("a1", to: "q1", "V3 Graphics is locked, so nothing was changed. Unlock it and ask again.", provider: "codex",
                                     tools: [["name": "timeline", "summary": "212.0 to 232.0"],
                                             ["name": "edit", "summary": chatChange, "applied": false]])], pushed,
         ["Read the timeline from 3:32 to 3:52", "Could not change the timeline.", changeFooter], ["Undo", chatChange, "Try again"]),
        ("edit-answering", [changeAsk], {
            pushed($0)
            $0.chat.turn = ChatTurn(token: "t", id: "t", text: "I replaced the graphic at 1:40 with",
                                    tools: changeTools.compactMap(ChatTool.init), edits: [chatRecord()].compactMap(ChatEdit.init))
        }, ["Changed the timeline: \(chatChange)", chatChange, changeCount, "Undo", "Answering…", "Stop"], ["Send", "Try again", askAgain]),
        ("edit-stopped", changed("I replaced the graphic at 1:40 with", status: "cancelled"), pushed,
         [changeStopped, changeCount, "Undo", "Stopped · \(changeFooter)", askAgain],
         ["Try again", "No answer was saved for this message."]),
        ("edit-lost", [changeAsk, ["id": "a1", "role": "assistant", "at": "2026-11-15T00:00:11Z", "reply_to": "q1", "status": "cancelled",
                                   "parts": [] as [Any], "tools": [] as [Any], "edits": [chatRecord(counts: false)]]], pushed,
         [changeStopped, "Undo", askAgain], ["Try again", "No answer was saved for this message.", changeCount]),
        ("edit-failed", changed("", status: "failed", error: ["kind": NSNull(), "message": "Connection reset by peer"], tools: []), pushed,
         [changeStopped, changeCount, "Undo", "The AI stopped.", "Connection reset by peer", askAgain], ["Try again"]),
        ("edit-with-history", changed(record: chatRecord(["notes": ["muted A3 Source audio"]], counts: false),
                                      tools: [["name": "history", "summary": "undo 2", "applied": true]]), pushed,
         ["Went through the history: undo 2", "muted A3 Source audio"], ["Undo"]),
        ("edit-not-shown", changed(record: chatRecord(["shown": false])), pushed,
         [chatChange, "Open the project again to see it.", changeFooter], ["Undo", changeCount]),
        ("edit-cut", cutTalk(chatCut), pushed,
         ["Cut the sentence at 2:04.", shownCount(chatRecord(chatCut)), "Undo"],
         ["Try again"]),
        ("edit-cut-two", cutTalk(chatCutTwice), pushed,
         ["Cut both sentences.", shownCount(chatRecord(chatCutTwice)), "Undo"],
         ["Try again"]),
        ("ask-open", choiceHistory, timelinePictureSetup, choiceLabels, ["Try again"]),
        ("ask-answered", choiceHistory + [chatQuestion("q2", picked), chatAnswer("a2", to: "q2", "Placed the settings page.")],
         timelinePictureSetup, [choose, picked, "Placed the settings page."], ["Try again"]),
        ("job-ready", jobHistory(), pushed, ["Export Premiere XML", "Run Export Premiere XML"], []),
        ("job-running", jobHistory(), { pushed($0); $0.chat.jobsRunning.insert("a1") },
         ["Export Premiere XML", "Running…"], ["Run Export Premiere XML"]),
        ("job-graphics-rendering", jobHistory(["kind": "render_graphics"]),
         graphicsCard(.rendering(finished: 0, toRender: 2, reused: 0, segments: 2, lastFile: nil)),
         ["Render All", "Running…", "Stop"], ["Discard", "Place on Timeline"]),
        ("job-graphics-ready", jobHistory(["kind": "render_graphics"]), graphicsCard(.ready),
         ["Render All", "Graphics are ready", "Placing them clears your redo steps.", "Discard", "Place on Timeline"], ["Running…", "Stop"]),
        ("job-graphics-refused", jobHistory(["kind": "render_graphics"]), graphicsCard(.couldNotPlace("V3 Graphics is locked.")),
         ["Could not place the graphics", "V3 Graphics is locked.", "Discard", "Try Again"], ["Running…", "Stop"]),
        ("job-done", jobHistory(["state": "done", "text": "Saved Demo.xml."]), pushed,
         ["Export Premiere XML", "Saved Demo.xml."], ["Run Export Premiere XML"]),
        ("job-failed", jobHistory(redo.merging(["state": "failed", "text": redoRefusal]) { _, new in new }), pushed,
         ["Redo section", redoRefusal], ["Run Redo section"]),
        ("job-dead", jobHistory(redo.merging(["revision": 2]) { _, new in new }), pushed,
         ["Redo section", "The timeline changed since this was offered. Ask again to get a new button."], ["Run Redo section"]),
        ("job-map-ready", jobHistory(["kind": "footage_map", "asset_ids": ["screen"], "media_ids": ["fixture-screen"]]), {
            pushed($0)
            var recording = chatPictureFixture(screen)
            recording.enabled = false
            $0.mediaEntries = [recording]
        }, ["Map footage", "Run Map footage"], ["No switched-on screencast is left to map."]),
    ]
    do {
        try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
        try generate(["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                      screen.path], screen)
        guard await SourceThumbnails.image(path: screen.path, midS: 1) != nil,
              await SourceThumbnails.image(path: screen.path, midS: 3) != nil else {
            throw AppError("The chat picture fixture did not decode both source times.")
        }
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for dark in [true, false] {
            let theme = dark ? "dark" : "light"
            let appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            for (name, messages, setup, shown, hidden) in states {
                AppSettings.shared.aiProvider = "claude"; AppSettings.shared.aiModel = "fixture-model"
                let model = AppModel()
                defer { model.teardown() }
                model.phase = .review
                model.engine = EngineClient(requestHandler: { method, _ in throw AppError("fixture engine refuses \(method)") })
                model.chat.messages = messages.compactMap(ChatMessage.init)
                setup(model)
                if name == "answer-timeline-picture" || name.hasPrefix("ask-") {
                    let width = TimelinePictureTile.width(for: model.timeline)
                    guard await TimelineStills.shared.image(model: model, seconds: 12, width: Int((2 * width).rounded())) != nil
                    else { throw AppError("The timeline picture fixture did not render.") }
                }
                let host = InspectorHost(ChatPanel(chat: model.chat).environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: name == "answer-pictures" || name == "answer-timeline-picture" ? 500 : 400, height: 760), appearance: appearance)
                defer { host.close() }
                try? await Task.sleep(nanoseconds: 200_000_000)
                host.settle()
                try output.map { try host.snapshot($0.appendingPathComponent("chat-\(name)-\(theme).png")) }
                if let missing = shown.first(where: { !host.has($0) }) {
                    print("Chat state \(name) (\(theme)) does not show: \(missing)")
                    return false
                }
                if let extra = hidden.first(where: { host.has($0) }) {
                    print("Chat state \(name) (\(theme)) shows what it must not: \(extra)")
                    return false
                }
                if name == "ask-open" {
                    let firstChoice = "Option 1: The terminal with the error"
                    guard host.has(firstChoice, enabled: true),
                          let reply = ChatMessage(chatQuestion("q2", picked)) else {
                        print("FAIL  the displayed question does not start with an enabled choice")
                        return false
                    }
                    model.chat.messages.append(reply)
                    host.settle()
                    guard host.has(firstChoice, enabled: false) else {
                        print("FAIL  a displayed choice stays enabled after a newer message")
                        return false
                    }
                }
                if name == "job-map-ready" {
                    let pressed = host.press("Run Map footage")
                    try? await Task.sleep(nanoseconds: 200_000_000)
                    host.settle()
                    guard pressed, host.has("No switched-on screencast is left to map."), host.has("Run Map footage") else {
                        print("Chat state \(name) (\(theme)) does not show the refusal after clicking Run.")
                        return false
                    }
                    try output.map { try host.snapshot($0.appendingPathComponent("chat-job-map-refused-\(theme).png")) }
                }
            }
            for width in [1440, 900] {
                AppSettings.shared.aiProvider = "claude"; AppSettings.shared.aiModel = "fixture-model"
                let model = AppModel()
                defer { model.teardown() }
                model.phase = .review
                model.projectName = "Caveman Ponytail RTK"
                model.timeline = chatTimeline()
                model.inputURLs = [URL(fileURLWithPath: "/tmp/1.mp4")]
                model.mediaEntries = [sampleScreencast("orca-first", "ready", usage: 7), sampleScreencast("graycut", "ready", usage: 12)]
                model.engine = EngineClient(requestHandler: { method, _ in throw AppError("fixture engine refuses \(method)") })
                model.chat.messages = (history + [chatQuestion("q1", question), chatAnswer("a1", to: "q1", answer)]).compactMap(ChatMessage.init)
                model.sidePanel = .chat
                let host = InspectorHost(ReviewView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: width, height: width == 900 ? 640 : 900), appearance: appearance)
                defer { host.close() }
                try await Task.sleep(nanoseconds: 200_000_000)
                host.settle()
                try output.map { try host.snapshot($0.appendingPathComponent("editor-chat-\(width)-\(theme).png")) }
                let missing = ["Chat", "Clip", "Export", "Ask about this project"].filter { !host.has($0) }
                guard missing.isEmpty else {
                    print("The editor at \(width) points (\(theme)) does not show: \(missing.joined(separator: ", "))")
                    return false
                }
            }
        }
        return true
    } catch {
        print("Chat look check failed: \(error)")
        return false
    }
}
