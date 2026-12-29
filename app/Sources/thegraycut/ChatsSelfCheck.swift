import AppKit
import ImageIO
import SwiftUI

@MainActor
private final class ChatsReplyGate {
    var holdNext = false
    var pending: CheckedContinuation<Data, Error>?
    var snapshot: Data?

    func reply(_ data: Data) async throws -> Data {
        guard holdNext else { return data }
        holdNext = false
        snapshot = data
        return try await withCheckedThrowingContinuation { pending = $0 }
    }

    func release() {
        if let snapshot { pending?.resume(returning: snapshot) }
        pending = nil; snapshot = nil
    }
}

@MainActor
func runChatsStateSelfCheck() async -> Bool {
    let suite = "graycut-chats-\(UUID())"
    guard let defaults = UserDefaults(suiteName: suite) else { return false }
    let shared = AppSettings.shared
    AppSettings.shared = AppSettings(defaults: defaults)
    AppSettings.shared.aiModel = "fixture-model"
    defer {
        AppSettings.shared = shared
        defaults.removePersistentDomain(forName: suite)
    }
    let model = AppModel()
    defer { model.teardown() }
    var calls: [(String, [String: Any])] = []
    var selected = "a"
    var refuseJob = false
    var transcriptionReads: [[String: Any]] = []
    var runningTurn: String?
    var pictureError: String?
    var sendError: String?
    let gate = ChatsReplyGate()
    var histories: [String: [[String: Any]]] = ["a": [], "b": []]
    func list() -> [String: Any] {
        ["chat_id": selected, "messages": histories[selected] ?? [], "running": runningTurn as Any? ?? NSNull(), "running_chat_id": "a",
         "chats": ["b", "a"].map { ["id": $0, "title": $0 == "a" ? "First chat" : "New chat", "created_at": "2026-11-17T00:00:00Z"] }]
    }
    let engine = EngineClient(requestHandler: { method, params in
        let data = try await MainActor.run {
        calls.append((method, params ?? [:]))
        switch method {
        case "chat.list": selected = params?["chat_id"] as? String ?? selected
        case "chat.clear": selected = "b"
        case "chat.picture":
            if let pictureError { throw AppError(pictureError) }
            let number = calls.filter { $0.0 == "chat.picture" }.count
            let part = ["picture": String(format: "%064x", number), "suffix": ".png"]
            return try JSONSerialization.data(withJSONObject: part)
        case "chat.send":
            if let sendError { throw AppError(sendError) }
            let id = params?["chat_id"] as? String ?? selected
            let question: [String: Any] = ["id": "q", "role": "user", "parts": params?["parts"] ?? []]
            histories[id, default: []].append(question)
            return try JSONSerialization.data(withJSONObject: ["turn_id": "t", "chat_id": id, "message": question])
        case "lexicon.get":
            transcriptionReads.append(params ?? [:])
            return try JSONSerialization.data(withJSONObject: [
                "lexicon": [:], "vocabulary": ["Orca"], "hash": "first",
                "transcription": ["engine": "local", "talking_head": transcriptionReads.count,
                                  "screencasts": 0, "saved_talking_head": 0]
            ])
        case "chat.job":
            if refuseJob { throw AppError("Job state refused") }
            guard let chatID = params?["chat_id"] as? String,
                  let index = histories[chatID]?.firstIndex(where: { $0["id"] as? String == params?["message_id"] as? String }),
                  var message = histories[chatID]?[index], var job = message["job"] as? [String: Any]
            else { throw AppError("Job missing") }
            job["state"] = params?["state"]
            job["text"] = params?["text"]
            message["job"] = job
            histories[chatID]?[index] = message
            return try JSONSerialization.data(withJSONObject: ["message": message])
        case "chat.compact":
            return try JSONSerialization.data(withJSONObject: ["turn_id": "compact", "chat_id": selected])
        case "chat.cancel": return Data("{}".utf8)
        default: throw AppError("Unexpected request: \(method)")
        }
        return try JSONSerialization.data(withJSONObject: list())
        }
        return ["chat.list", "chat.picture"].contains(method) ? try await gate.reply(data) : data
    })
    model.engine = engine
    model.adoptChatEngine()
    var ok = true
    func check(_ text: String, _ condition: Bool) {
        print("\(condition ? "PASS" : "FAIL") \(text)")
        ok = ok && condition
    }
    func until(_ condition: () -> Bool) async {
        let limit = Date().addingTimeInterval(5)
        while !condition(), Date() < limit { try? await Task.sleep(nanoseconds: 1_000_000) }
    }
    func event(_ id: String, _ chatID: String, _ type: String, _ fields: [String: Any] = [:]) {
        let data = try! JSONSerialization.data(withJSONObject: ["turn_id": id, "chat_id": chatID, "type": type].merging(fields) { _, new in new })
        model.receiveChatEvent(data)
    }
    func bitmap(_ width: Int, _ height: Int) -> NSBitmapImageRep? {
        let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: width, pixelsHigh: height, bitsPerSample: 8,
                                      samplesPerPixel: 3, hasAlpha: false, isPlanar: false, colorSpaceName: .deviceRGB,
                                      bytesPerRow: 0, bitsPerPixel: 0)
        if let bitmap { bitmap.bitmapData?.initialize(repeating: 80, count: bitmap.bytesPerRow * height) }
        return bitmap
    }
    func scaled(_ data: Data?, width: Int, height: Int, suffix: String) -> Bool {
        guard let data, let result = ChatPaste.scaled(data),
              let source = CGImageSourceCreateWithData(result.data as CFData, nil),
              let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any] else { return false }
        return result.suffix == suffix && properties[kCGImagePropertyPixelWidth] as? Int == width &&
            properties[kCGImagePropertyPixelHeight] as? Int == height
    }
    await model.refreshChat()
    check("the title list selects a chat", model.chat.currentID == "a" && model.chat.chats.count == 2 && model.chat.title == "First chat")
    model.chat.draft = "/unknown"
    model.sendChatDraft()
    check("unknown slash commands stay in the field and never call the model", model.chat.draft == "/unknown" && model.chat.note == AppModel.chatCommands && calls.allSatisfy { $0.0 != "chat.send" })
    model.chat.draft = "First question"
    model.sendChatDraft()
    await until { model.chat.turn?.id == "t" }
    model.newChat()
    await until { model.chat.currentID == "b" }
    model.chat.draft = "Draft in B"
    check("New chat works during an answer and Send explains why it waits", model.chat.visibleTurn == nil && model.chat.turn != nil && !model.canSendChat && model.chatBlocker == AppModel.anotherChatAnswering)
    event("t", "a", "delta", ["text": "Answer in A"])
    histories["a", default: []].append(["id": "answer", "role": "assistant", "status": "done", "parts": [["text": "Answer in A"]]])
    event("t", "a", "done", ["message": ["id": "answer", "role": "assistant", "status": "done", "parts": [["text": "Answer in A"]]]])
    check("an answer lands in its own chat while another draft stays untouched", model.chat.messages.isEmpty && model.chat.draft == "Draft in B" && model.canSendChat)
    model.switchChat("a")
    await until { model.chat.currentID == "a" }
    check("switching back shows the answer", model.chat.messages.last?.text == "Answer in A")
    model.switchChat("b")
    await until { model.chat.currentID == "b" }
    check("drafts survive switching", model.chat.draft == "Draft in B")
    model.chat.draft = "/compact"
    model.sendChatDraft()
    await until { model.chat.turn?.id == "compact" }
    check("compact uses its own request", calls.contains { $0.0 == "chat.compact" } && model.chat.turn?.compacting == true)
    event("compact", "b", "done", ["warning": "Not logged in"])
    check("a failed compact keeps history and reports why", model.chat.messages.isEmpty && model.chat.note == "Not logged in" && model.chat.turn == nil)
    model.chat.draft = "/clear"
    let before = calls.filter { $0.0 == "chat.clear" }.count
    model.sendChatDraft()
    await until { calls.filter { $0.0 == "chat.clear" }.count > before }
    check("clear starts a new chat without an AI send", calls.filter { $0.0 == "chat.send" }.count == 1)
    runningTurn = "race"
    model.chat.turnChatID = "a"
    model.chat.turn = ChatTurn(token: "race", id: "race")
    gate.holdNext = true
    model.switchChat("a")
    await until { gate.pending != nil }
    event("race", "a", "done", ["message": ["id": "late", "role": "assistant", "status": "done", "parts": [["text": "Finished during the switch"]]]])
    runningTurn = nil
    gate.release()
    await until { model.chat.currentID == "a" }
    check("a list reply from before completion cannot hide the answer or restart its spinner", model.chat.turn == nil && model.chat.messages.last?.text == "Finished during the switch")
    let summary = ChatMessage(["id": "s", "role": "summary", "parts": [["text": "Open: pick a shot."]], "model": "claude-haiku-5-5", "message_count": 42])
    check("summaries keep their text and count", summary?.text == "Open: pick a shot." && summary?.messageCount == 42)
    let first = ChatPictureTarget.source(assetId: "screen", seconds: 1)
    let second = ChatPictureTarget.source(assetId: "screen", seconds: 3)
    check("ordinary chat text stays in one piece", ChatPictures.pieces("Here.") == [.text("Here.")])
    check("a picture marker becomes a still between text pieces",
          ChatPictures.pieces("Here.\n[[picture screen 1.0]]\nMore.") == [.text("Here."), .pictures([first]), .text("More.")])
    check("adjacent picture markers form one strip",
          ChatPictures.pieces("[[picture screen 1.0]]\n[[picture screen 3.0]]") == [.pictures([first, second])])
    check("words between picture markers keep the strips separate",
          ChatPictures.pieces("[[picture screen 1.0]]\nthen\n[[picture screen 3.0]]") ==
              [.pictures([first]), .text("then"), .pictures([second])])
    check("file names with spaces and decimal seconds parse",
          ChatPictures.pieces("[[picture My Screen 2.mov 40.5]]") ==
              [.pictures([.source(assetId: "My Screen 2.mov", seconds: 40.5)])])
    let clockMarker = "[[picture screen 1:20]]"
    check("a clock time is not a picture marker", ChatPictures.pieces(clockMarker) == [.text(clockMarker)])
    check("a timeline marker makes a timeline picture",
          ChatPictures.pieces("[[picture @12.5]]") == [.pictures([.timeline(seconds: 12.5)])])
    for malformed in ["[[picture @1:20]]", "[[picture @]]"] {
        check("the invalid timeline picture marker \(malformed) stays text", ChatPictures.pieces(malformed) == [.text(malformed)])
    }
    check("timeline and source pictures share a strip",
          ChatPictures.pieces("[[picture screen 2.0]]\n[[picture @3.0]]") ==
              [.pictures([.source(assetId: "screen", seconds: 2), .timeline(seconds: 3)])])
    check("the look tool line formats all timeline clocks",
          ChatTool(name: "look", summary: "the timeline at 212.4").line == "Looked at the timeline at 3:32" &&
          ChatTool(name: "look", summary: "the timeline at 212.4, 3602.0").line == "Looked at the timeline at 3:32, 1:00:02")
    let rawParts: [[String: Any]] = [["text": "A [[picture screen 1.0]] B"],
                                     ["ref": ["kind": "point"], "label": "0:01"], ["text": "C"]]
    let answer = ChatMessage(id: "pictures", role: "assistant", parts: rawParts)
    let blocks = ChatPictures.blocks(answer)
    var keptReference = false
    if blocks.count == 3, case .text(let before) = blocks[0], case .pictures(let pictures) = blocks[1],
       case .text(let after) = blocks[2] {
        let rich = ChatPanel.rich(answer, items: after, gone: [:])
        keptReference = before.map(\.index) == [0] && before.first?.text == "A " && pictures == [first]
            && after.map(\.index) == [0, 1, 2] && after[0].text == " B" && after[1].text == nil && after[2].text == "C"
            && rich.runs.contains { $0.link?.absoluteString == "graycut-chip:1" }
    }
    check("pictures between parts preserve original reference indices and links", keptReference)
    let user = ChatMessage(id: "user-pictures", role: "user", parts: rawParts)
    let userBlocks = ChatPictures.blocks(user)
    var userKeptText = false
    if userBlocks.count == 1, case .text(let items) = userBlocks[0] {
        userKeptText = items.map(\.index) == [0, 1, 2] && items.allSatisfy { $0.text == nil }
    }
    check("markers in user messages stay text", userKeptText)
    check("the frames tool line uses a source clock",
          ChatTool(["name": "frames", "summary": "Screen 2 demo.mp4 at 40.0", "failed": false])?.line
              == "Looked at stills of Screen 2 demo.mp4 at 0:40")
    check("a refused frames call says no stills were read",
          ChatTool(["name": "frames", "summary": "screen.mp4 at 10.0", "failed": true])?.line
              == "Could not look at stills of screen.mp4 at 0:10")
    check("a legacy frames row does not claim the stills were read",
          ChatTool(["name": "frames", "summary": "screen.mp4 at 10.0"])?.line
              == "Tried to look at stills of screen.mp4 at 0:10")
    let file = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-chat-source-\(UUID()).mp4")
    defer { try? FileManager.default.removeItem(at: file) }
    let madeFile = FileManager.default.createFile(atPath: file.path, contents: Data())
    model.mediaEntries = [chatPictureFixture(file)]
    model.isPlaying = true
    model.previewSource(assetId: "screen", at: 40)
    check("a picture stops timeline playback and opens the bin file at its source time",
          madeFile && !model.isPlaying && model.sourcePreview?.url == file
              && model.sourcePreview?.at == 40 && model.sourcePreview?.text == "At 0:40")
    model.sourcePreview = nil
    model.previewSource(assetId: "unknown", at: 40)
    check("an unknown picture leaves the player sheet closed", model.sourcePreview == nil)
    try? FileManager.default.removeItem(at: file)
    model.previewSource(assetId: "screen", at: 40)
    check("a missing picture file leaves the player sheet closed", model.sourcePreview == nil)
    let question = "Which screencast?"
    let choices: [[String: Any]] = [["label": "The terminal", "asset_id": "screen", "seconds": 1],
                                    ["label": "The settings page", "at": 3], ["label": "Neither"]]
    let askJSON: [String: Any] = ["question": question, "choices": choices]
    let ask = ChatAsk(askJSON)
    check("a question reads file, timeline and text options",
          ask?.question == question && ask?.choices.map(\.label) == ["The terminal", "The settings page", "Neither"]
          && ask?.choices.map(\.picture) == [first, .timeline(seconds: 3), nil])
    check("malformed questions are ignored",
          ChatAsk(["question": question, "choices": [choices[0]]]) == nil
          && ChatAsk(["question": question, "choices": choices + choices.prefix(2)]) == nil
          && ChatAsk(["choices": choices]) == nil
          && ChatAsk(["question": question, "choices": [choices[0], [:]]]) == nil
          && ChatAsk(["question": question, "choices": [choices[0], [:], choices[1]]]) == nil
          && ChatAsk(["question": question, "choices": [["label": "A", "at": true], choices[1]]]) == nil)
    let plainAnswer: [String: Any] = ["id": "a1", "role": "assistant", "status": "done", "reply_to": "q1",
                                      "parts": [["text": "Both fit."]]]
    let asked = plainAnswer.merging(["ask": askJSON]) { _, new in new }
    check("only the answer carrying a question reads one",
          ChatMessage(asked)?.ask == ask && ChatMessage(plainAnswer)?.ask == nil)
    check("the ask tool tells the creator they can choose", ChatTool(name: "ask", summary: "a question").line == "Asked you to choose")

    let original: [[String: Any]] = [["id": "q1", "role": "user", "parts": [["text": "Both look close."]]], asked]
    histories["a"] = original
    await model.refreshChat()
    guard let questionAnswer = model.chat.messages.last, questionAnswer.ask != nil,
          let draftPicture = ChatPicture(["picture": String(repeating: "a", count: 64), "suffix": ".png"]) else {
        check("the choice test loaded the stored answer", false)
        return false
    }
    model.chat.draft = "half typed"
    let reference = ChatDraftReference(token: "@0:01", part: ["label": "0:01"])
    model.chat.references = [reference]
    model.chat.pictures = [draftPicture]
    let sends = calls.filter { $0.0 == "chat.send" }.count
    check("the newest question is live", model.chatChoicesLive(questionAnswer)
          && model.chatChoiceBlocker(questionAnswer) == nil)
    model.answerChatChoice(1, in: questionAnswer)
    await until { model.chat.turn?.id == "t" }
    let sent = calls.last { $0.0 == "chat.send" }?.1["parts"] as? [[String: String]]
    check("picking a choice sends its label and keeps the draft",
          sent == [["text": "Option 2: The settings page"]] && model.chat.draft == "half typed"
          && model.chat.references.map(\.token) == [reference.token] && model.chat.pictures == [draftPicture]
          && !model.chatChoicesLive(questionAnswer))
    model.answerChatChoice(0, in: questionAnswer)
    event("t", "a", "done", ["message": plainAnswer.merging(["id": "picked"]) { _, new in new }])

    let typed: [String: Any] = ["id": "q2", "role": "user", "parts": [["text": "Neither"]]]
    let next = plainAnswer.merging(["id": "a2", "reply_to": "q2"]) { _, new in new }
    histories["a"] = original + [typed, next]
    await model.refreshChat()
    check("a typed reply switches off the earlier cards", !model.chatChoicesLive(questionAnswer)
          && model.chatChoiceBlocker(questionAnswer) == "A newer message was sent.")
    model.answerChatChoice(0, in: questionAnswer)

    histories["a"] = original
    await model.refreshChat()
    model.chat.turn = ChatTurn(token: "busy")
    let inactiveWhileBusy = !model.chatChoicesLive(questionAnswer)
    model.answerChatChoice(0, in: questionAnswer)
    model.chat.turn = nil
    await Task.yield()
    check("repeat, answered and busy cards send nothing",
          inactiveWhileBusy && calls.filter { $0.0 == "chat.send" }.count == sends + 1)

    sendError = "Choice refused"
    model.chat.draft = ""
    model.answerChatChoice(0, in: questionAnswer)
    await until { model.chat.turn == nil }
    check("a refused choice leaves the draft empty and lets the creator try again",
          model.chat.draft.isEmpty && model.chat.references.map(\.token) == [reference.token]
          && model.chat.pictures == [draftPicture] && model.chatChoicesLive(questionAnswer)
          && model.chat.note?.contains("Choice refused") == true)
    sendError = nil
    model.chat.references = []
    model.chat.pictures = []

    func jobJSON(_ kind: String, _ fields: [String: Any] = [:]) -> [String: Any] {
        ["kind": kind, "revision": 0].merging(fields) { _, new in new }
    }
    let export = jobJSON("export_xml")
    let reprocess = jobJSON("reprocess")
    let redo = jobJSON("redo_section", ["section_id": "section:1", "note": "Use the second recording."])
    let zooms = jobJSON("add_zooms", ["clip_ids": ["overlay:overlay"]])
    let map = jobJSON("footage_map", ["asset_ids": ["screen"], "media_ids": ["fixture-screen"]])
    check("job cards decode all five kinds",
          [export, reprocess, redo, zooms, map].compactMap(ChatJob.init).count == 5
          && ChatJob(redo)?.sectionId == "section:1" && ChatJob(zooms)?.clipIds == ["overlay:overlay"]
          && ChatJob(map)?.mediaIds == ["fixture-screen"])
    check("malformed job cards are ignored",
          [jobJSON("render"), ["kind": "export_xml"], jobJSON("redo_section", ["section_id": "section:1"]),
           jobJSON("add_zooms"), jobJSON("export_xml", ["state": "running"]),
           jobJSON("export_xml", ["revision": true]), jobJSON("export_xml", ["text": 10]),
           jobJSON("add_zooms", ["section_ids": ["section:0", "section:0"]]),
           jobJSON("add_zooms", ["section_ids": ["section:0"], "clip_ids": []]),
           jobJSON("footage_map", ["asset_ids": ["screen"], "media_ids": [""]]),
           jobJSON("redo_section", ["section_id": "section:1", "note": String(repeating: "x", count: 2001)])
          ].allSatisfy { ChatJob($0) == nil })
    func phase(_ json: [String: Any], _ revision: Int = 0, running: Bool = false) -> ChatJobPhase? {
        ChatJob(json).map { ChatJob.phase($0, revision: revision, running: running) }
    }
    check("a ready card expires on a timeline change and a running card stays visible",
          phase(export) == .ready && phase(export, 1) == .dead && phase(export, 1, running: true) == .running)
    check("finished and interrupted cards show their stored outcome",
          phase(jobJSON("export_xml", ["state": "done", "text": "Saved Demo.xml."]), 1) == .done("Saved Demo.xml.")
          && phase(jobJSON("redo_section", redo.merging(["state": "failed", "text": "Section changed."]) { _, new in new }))
              == .failed("Section changed.")
          && phase(jobJSON("reprocess", ["state": "started"])) == .failed("Started. No result was recorded.")
          && phase(jobJSON("export_xml", ["state": "started"])) == .failed("Started. No result was recorded."))
    let xml = URL(fileURLWithPath: "/tmp/Demo.xml")
    check("export outcomes use the app's written file, refusal, failure or cancellation",
          ChatJobOutcome.export(.finished(written: [xml], notExported: [:]), file: "Demo.xml") ==
              ChatJobOutcome(ok: true, text: "Saved Demo.xml.")
          && ChatJobOutcome.export(.finished(written: [], notExported: [.xml: "No export."]), file: "Demo.xml") ==
              ChatJobOutcome(ok: false, text: "No export.")
          && ChatJobOutcome.export(.failed("Engine stopped."), file: "Demo.xml") ==
              ChatJobOutcome(ok: false, text: "Engine stopped.")
          && ChatJobOutcome.export(.canceled(written: []), file: "Demo.xml") ==
              ChatJobOutcome(ok: false, text: "Cancelled."))
    let failedCoverage = CoverageReply(results: [], failed: [.init(sectionId: "section:1", error: "The AI timed out.")])
    check("a zoom run with only failed sections records failure",
          ChatJobOutcome.coverage(failedCoverage, title: "0 zooms and highlights added") ==
              ChatJobOutcome(ok: false, text: "1 section failed: The AI timed out."))
    let estimate = FootageEstimate(provider: "claude", screencasts: 2, seconds: 80, stretches: 8, costUsd: 8, timeS: 80,
                                   files: [.init(mediaId: "first", stretches: 3), .init(mediaId: "second", stretches: 5)])
    let narrowed = estimate.narrowed(to: ["second"])
    check("mapping only the offered files narrows the stretch cap",
          narrowed.screencasts == 1 && narrowed.stretches == 5 && narrowed.files.map(\.mediaId) == ["second"])
    check("the job tool says what it offered",
          ChatTool(name: "offer_job", summary: "Export Premiere XML").line == "Offered a job: Export Premiere XML")

    let offered = plainAnswer.merging(["job": export]) { _, new in new }
    let reprocessAnswer = plainAnswer.merging(["id": "process", "job": reprocess]) { _, new in new }
    let mixedMap = map.merging(["asset_ids": ["screen", "other"], "media_ids": ["fixture-screen", "other"]]) { _, new in new }
    let mixedAnswer = plainAnswer.merging(["id": "mixed", "job": mixedMap]) { _, new in new }
    histories["a"] = [original[0], offered, reprocessAnswer]
    await model.refreshChat()
    guard let exportMessage = model.chat.messages.first(where: { $0.id == "a1" }),
          let processMessage = model.chat.messages.last else { return false }
    check("only the stored answer with a job reads one", exportMessage.job == ChatJob(export) && ChatMessage(plainAnswer)?.job == nil)
    check("a newer message disables an older job card", !model.chatJobLive(exportMessage) && model.chatJobLive(processMessage))
    let beforeOldClick = calls.count
    await model.runChatJob(exportMessage, chatID: "a")
    check("clicking an older job card does not send a request", calls.count == beforeOldClick && model.chat.jobNotes["a1"] == nil)
    await model.runChatJob(processMessage, chatID: "a")
    histories["a"] = [original[0], offered]
    await model.refreshChat()
    await model.runChatJob(exportMessage, chatID: "a")
    check("refused export and reprocess clicks leave ready cards and write no job state",
          model.chat.jobNotes["a1"] == "This project has no export folder."
          && model.chat.jobNotes["process"] == "Checking what will be transcribed…"
          && model.chat.jobsRunning.isEmpty && calls.allSatisfy { $0.0 != "chat.job" })
    model.chat.turn = ChatTurn(token: "busy")
    check("a job card cannot run while a turn is answering", !model.chatJobLive(exportMessage))
    await model.runChatJob(exportMessage, chatID: "a")
    model.chat.turn = nil
    check("clicking while an answer runs sends nothing", calls.allSatisfy { $0.0 != "chat.job" })
    model.chat.jobsRunning.insert("card-in-another-chat")
    check("chat waits for a running card's saved result", !model.canSendChat && model.chatBlocker == "Wait for the job card to finish.")
    let beforeConcurrentClick = calls.count
    await model.runChatJob(exportMessage, chatID: "a")
    check("a card waits for a different card's result before it can start",
          !model.chatJobLive(exportMessage) && calls.count == beforeConcurrentClick)
    model.chat.jobsRunning.remove("card-in-another-chat")
    histories["a"] = [original[0], offered, reprocessAnswer, mixedAnswer]
    model.mediaEntries = [mappedScreencast("fixture-screen", "none", enabled: false), mappedScreencast("other", "none")]
    await model.refreshChat()
    guard let mixedMessage = model.chat.messages.last else { return false }
    let beforeMixedClick = calls.count
    await model.runChatJob(mixedMessage, chatID: "a")
    check("a map card with one file switched off refuses the whole job",
          calls.count == beforeMixedClick && model.chat.messages.last?.job?.state == nil
          && model.chat.jobNotes["mixed"] == "One of the offered screencasts is switched off.")
    histories["a"] = [original[0], offered, reprocessAnswer]
    await model.refreshChat()
    gate.holdNext = true
    let oldList = Task { await model.refreshChat() }
    await until { gate.pending != nil }
    let savedJob = await model.recordChatJob("a", "a1", "started", nil, engine)
    gate.release()
    await oldList.value
    check("saving a job state updates its original message even when a stale list arrives",
          savedJob && model.chat.messages.first(where: { $0.id == "a1" })?.job?.state == "started"
          && !model.chatJobLive(exportMessage))
    refuseJob = true
    let refusedJob = await model.recordChatJob("a", "a1", "done", "Saved Demo.xml.", engine)
    check("a state write error is shown on the card", !refusedJob && model.chat.jobNotes["a1"] == "Job state refused")
    refuseJob = false
    await model.loadChatJobPreview(processMessage.id)
    await model.runChatJob(processMessage, chatID: "a")
    let savedProcess = model.chat.messages.last?.job
    let processStates = calls.filter { $0.0 == "chat.job" && $0.1["message_id"] as? String == processMessage.id }
        .compactMap { $0.1["state"] as? String }
    check("reprocess records a refusal when transcription work changes before the Lexicon is saved",
          processStates == ["started", "failed"] && savedProcess?.state == "failed" && savedProcess?.text?.contains("Transcription work changed.") == true
          && transcriptionReads.count == 2 && transcriptionReads.last?["vocabulary"] as? String == "Orca"
          && model.engine === engine && calls.allSatisfy { $0.0 != "lexicon.save" })

    let completedExport = ChatJobCompletion(.export, messageID: "a1", filename: "Demo.xml")
    model.chat.jobCompletion = completedExport
    model.isExporting = true
    model.exportResult = .finished(written: [xml], notExported: [:])
    model.isExporting = false
    model.dismissExportModal()
    model.isExporting = true
    model.exportResult = .failed("A later export failed.")
    model.isExporting = false
    check("closing the export sheet and running another export preserve the first card outcome",
          completedExport.outcome == ChatJobOutcome(ok: true, text: "Saved Demo.xml."))
    model.chat.jobCompletion = nil
    model.brollRunRedo = true
    model.brollBusy = true
    let redoNamed = model.brollJobName == "Redo section" && model.chatBlocker == "The chat waits until Redo section is done."
    model.brollRunRedo = false
    model.coverageRunChoice = .zooms
    let zoomsNamed = model.brollJobName == "Zooms and highlights"
    model.coverageRunChoice = nil
    model.brollBusy = false
    check("chat names redo and zoom runs separately from Plan Coverage",
          redoNamed && zoomsNamed && model.brollJobName == "Plan Coverage")


    let jpeg = bitmap(800, 600)?.representation(using: .jpeg, properties: [:])
    let tiff = bitmap(2000, 3000)?.tiffRepresentation
    let wide = bitmap(3000, 2000)?.representation(using: .png, properties: [:])
    check("a wide PNG scales to 1568 by 1045", scaled(wide, width: 1568, height: 1045, suffix: ".png"))
    check("a small JPEG keeps its format and size", scaled(jpeg, width: 800, height: 600, suffix: ".jpg"))
    check("a tall TIFF screenshot becomes a 1045 by 1568 PNG",
          scaled(tiff, width: 1045, height: 1568, suffix: ".png"))
    check("non-image bytes cannot be scaled", ChatPaste.scaled(Data("hello".utf8)) == nil)

    guard let png = bitmap(8, 6)?.representation(using: .png, properties: [:]), let tiff else {
        check("pasteboard picture fixtures encode", false)
        return ok
    }
    let board = NSPasteboard(name: .init("graycut-paste-\(UUID())"))
    defer { board.releaseGlobally() }
    board.clearContents()
    board.setData(png, forType: .png)
    check("a PNG pasteboard yields one picture", ChatPaste.items(from: board)?.pictures == [png])
    board.setString("word", forType: .string)
    check("a mixed string and image stays a text paste", ChatPaste.items(from: board) == nil)
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-paste-\(UUID())")
    defer { try? FileManager.default.removeItem(at: folder) }
    let pictureFile = folder.appendingPathComponent("picture.PNG")
    let textFile = folder.appendingPathComponent("note.txt")
    do {
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        try png.write(to: pictureFile)
        try Data("word".utf8).write(to: textFile)
    } catch {
        check("file paste fixtures can be written", false)
        return ok
    }
    board.clearContents()
    board.writeObjects([pictureFile as NSURL, textFile as NSURL])
    let mixed = ChatPaste.items(from: board)
    check("mixed file drops keep only pictures and report a skipped file", mixed?.pictures == [png] && mixed?.skipped == true)
    board.clearContents()
    board.writeObjects([textFile as NSURL])
    check("dropping a text file keeps native handling", ChatPaste.items(from: board) == nil)
    board.clearContents()
    board.setData(tiff, forType: .tiff)
    check("a TIFF pasteboard yields a screenshot", ChatPaste.items(from: board)?.pictures == [tiff])

    model.chat.draft = ""
    await model.addChatPictures(Array(repeating: png, count: 5), skipped: false)
    let four = model.chat.pictures
    check("five pastes make four requests and explain the limit", calls.filter { $0.0 == "chat.picture" }.count == 4 &&
          four.count == 4 && model.chat.note == ChatPaste.tooMany)
    for picture in four { model.removeChatPicture(picture.hash) }
    pictureError = "This picture is over 8 MB even at 1568 pixels. Paste a smaller one."
    await model.addChatPictures([png], skipped: false)
    check("the picture size refusal appears without adding a picture",
          model.chat.pictures.isEmpty && model.chat.note == pictureError)
    pictureError = nil

    func sentParts() -> NSArray? {
        calls.last { $0.0 == "chat.send" }?.1["parts"] as? NSArray
    }
    model.chat.messages = []
    model.chat.pictures = Array(four.prefix(1))
    model.sendChatDraft()
    await until { model.chat.turn?.id != nil }
    check("a picture-only draft sends one picture part and clears the box",
          !four.isEmpty && sentParts() == four.prefix(1).map(\.part) as NSArray && model.chat.pictures.isEmpty &&
          model.chat.messages.last?.text.isEmpty == true && model.chat.title != "")
    if let turnID = model.chat.turn?.id {
        event(turnID, "a", "done", ["message": ["id": "picture-answer", "role": "assistant"]])
    }
    model.chat.pictures = Array(four.prefix(2))
    model.chat.draft = "Hi"
    model.sendChatDraft()
    await until { model.chat.turn?.id != nil }
    let expectedParts = [["text": "Hi"]] + four.prefix(2).map(\.part)
    check("text is sent before two pictures and the box clears",
          four.count == 4 && sentParts() == expectedParts as NSArray && model.chat.pictures.isEmpty && model.chat.draft.isEmpty)
    if let turnID = model.chat.turn?.id {
        event(turnID, "a", "done", ["message": ["id": "mixed-answer", "role": "assistant"]])
    }
    sendError = "The chat refused the message."
    model.chat.pictures = Array(four.prefix(2))
    model.chat.draft = "Try this"
    model.sendChatDraft()
    await until { model.chat.turn == nil }
    check("a refused send restores both the text and the pictures", four.count == 4 && model.chat.note == sendError &&
          model.chat.pictures == Array(four.prefix(2)) && model.chat.draft == "Try this")

    model.chat.pictures = []
    gate.holdNext = true
    let paste = Task { await model.addChatPictures([png], skipped: true) }
    await until { gate.pending != nil }
    check("Send waits for the pending picture", gate.pending != nil && !model.canSendChat)
    model.switchChat("b")
    await until { model.chat.currentID == "b" }
    gate.release()
    await paste.value
    check("a paste finishes in the chat where it started",
          model.chat.currentID == "b" && model.chat.pictures.isEmpty &&
          model.chat.conversations["a"]?.pictures.count == 1 && model.chat.conversations["a"]?.note == ChatPaste.onlyPictures)

    let pictureMessage = ChatMessage(["id": "m", "role": "user",
                                      "parts": [["text": "Hi"]] + four.prefix(1).map(\.part)])
    check("a user message decodes its thumbnail and text", pictureMessage?.pictures.count == 1 && pictureMessage?.text == "Hi")
    let pictureRead = ChatTool(name: "picture", summary: "a pasted picture", failed: false)
    check("the picture tool has a photo label", pictureRead.line == "Opened a pasted picture" && pictureRead.symbol == "photo")
    check("a refused picture read reports its outcome",
          ChatTool(["name": "picture", "failed": true])?.line == "Could not open a pasted picture" &&
          ChatTool(["name": "picture"])?.line == "Tried to open a pasted picture")
    do { try await checkChatDrafts(check) } catch { check("unsent chat drafts: \(error)", false) }
    return ok
}

@MainActor
private func checkChatDrafts(_ check: (String, Bool) -> Void) async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-chat-drafts-\(UUID())")
    let recent = ["recentProjects", "recentProjectDates"].map { ($0, UserDefaults.standard.object(forKey: $0)) }
    defer {
        try? FileManager.default.removeItem(at: root)
        for (key, value) in recent { UserDefaults.standard.set(value, forKey: key) }
    }
    let (a, b) = try (ProjectBundle.create(at: root.appendingPathComponent("A.thegraycut"), scriptSource: nil,
                                           inputs: [root.appendingPathComponent("take.mp4")]).0,
                      ProjectBundle.create(at: root.appendingPathComponent("B.thegraycut"), scriptSource: nil,
                                           inputs: [root.appendingPathComponent("take.mp4")]).0)
    guard let picture = ChatPicture(["picture": String(repeating: "a", count: 64), "suffix": ".png"]) else { throw AppError("No picture") }
    let rpc = RunOwnershipRPC(heldMethod: "")
    var listed: [String?] = []
    var refuse = false
    let model = AppModel()
    defer { model.teardown() }
    model.confirmStopJobs = { _, _ in true }
    model.engineFactory = { EngineClient(requestHandler: { method, params in
        let reply = try await MainActor.run { () -> Data? in
            if method == "align", refuse { throw AppError("Fixture align failed.") }
            guard method == "chat.list" else { return nil }
            listed.append(params?["chat_id"] as? String)
            return try JSONSerialization.data(withJSONObject: ["chat_id": params?["chat_id"] ?? "b", "messages": []])
        }
        if let reply { return reply }
        return try await rpc.call(method, params)
    }) }
    func write() {
        model.chat.currentID = "a"
        model.chat.conversations = [
            "a": ChatConversation(draft: "Draft in A", references: [ChatDraftReference(token: "@0:01", part: ["label": "0:01"])], pictures: [picture]),
            "b": ChatConversation(draft: "Draft in B")]
    }
    func kept() -> Bool {
        model.chat.currentID == "a" && model.chat.draft == "Draft in A" && model.chat.pictures == [picture]
            && model.chat.references.isEmpty && model.chat.conversations["b"]?.draft == "Draft in B"
    }
    func empty() -> Bool { model.chat.conversations.values.allSatisfy { $0.draft.isEmpty && $0.pictures.isEmpty } }

    model.openProject(at: a.dir)
    await model.runTask?.value
    write()
    let original = model.engine
    model.run()
    await model.runTask?.value
    check("processing again keeps every chat's unsent text and pictures, and the open chat",
          model.phase == .review && model.engine !== original && kept() && listed.last == "a")
    write()
    refuse = true
    model.run()
    await model.runTask?.value
    check("a failed run keeps every chat's unsent text and pictures, and the open chat", model.engine == nil && kept())
    model.resetToSetup()
    check("a new project starts with an empty chat", model.phase == .setup && model.chat.currentID.isEmpty && empty())
    refuse = false
    model.openProject(at: a.dir)
    await model.runTask?.value
    write()
    model.openProject(at: b.dir)
    await model.runTask?.value
    check("another project never shows unsent text or pictures of the last one",
          model.phase == .review && model.projectName == "B" && listed.last == .some(nil) && model.chat.currentID == "b" && empty())
}

func chatPictureFixture(_ file: URL) -> MediaEntry {
    let asset = BrollAsset(id: "screen", path: file.path, filename: file.lastPathComponent, sha256: "", size: 0,
                           mtime: 0, durationS: 4, timebase: 30, width: 320, height: 180, rFrameRate: "30/1",
                           avgFrameRate: "30/1", isVfr: false, hasAudio: false, audioChannels: 0, audioSampleRate: 0,
                           rotation: 0, wavPath: "", isExternal: true)
    return MediaEntry(id: "fixture-screen", role: "screencast", asset: asset, readiness: "ready", progress: 1,
                      available: true, usageCount: 0)
}

@MainActor
func runChatsWindowSelfCheck(evidence: String) async -> Bool {
    _ = NSApplication.shared
    let root = URL(fileURLWithPath: evidence)
    let suite = "graycut-chats-window-\(UUID())"
    guard let defaults = UserDefaults(suiteName: suite) else { return false }
    let shared = AppSettings.shared
    AppSettings.shared = AppSettings(defaults: defaults)
    AppSettings.shared.aiModel = "fixture-model"
    defer {
        AppSettings.shared = shared
        defaults.removePersistentDomain(forName: suite)
    }
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        for dark in [true, false] {
            let model = AppModel()
            defer { model.teardown() }
            model.engine = EngineClient(requestHandler: { _, _ in Data("{}".utf8) })
            let chat = model.chat
            chat.chats = [["id": "a", "title": "Choose the intro shot", "created_at": "2026-11-16T10:00:00Z"],
                          ["id": "b", "title": "New chat", "created_at": "2026-11-17T10:00:00Z"]].compactMap(ChatSummary.init)
            chat.currentID = "b"
            chat.turnChatID = "a"
            chat.turn = ChatTurn(token: "t", id: "t")
            let host = InspectorHost(ChatPanel(chat: chat).environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                     size: NSSize(width: 400, height: 760), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
            defer { host.close() }
            func save(_ state: String) throws {
                host.settle()
                try host.snapshot(root.appendingPathComponent("chats-\(state)-\(dark ? "dark" : "light").png"))
            }
            guard host.has("New chat"), host.has("Choose chat: New chat"), host.has(AppModel.anotherChatAnswering),
                  host.has("Open it"), !host.has("Stop"), !model.canSendChat else {
                throw AppError("The other chat's answer does not leave New chat, Open it and the Send rule visible.")
            }
            try save("other-answering")
            chat.currentID = "a"
            host.settle()
            guard host.has("Stop"), host.has("Answering…"), !host.has("Open it") else {
                throw AppError("The answering chat lost Stop or its progress line.")
            }
            try save("answering")
            chat.turn = nil
            chat.messages = [ChatMessage(id: "q", role: "user", parts: [["text": "Keep the opening title."]]),
                             ChatMessage(["id": "s", "role": "summary", "parts": [["text": "Asked: keep the opening title. Open: choose the demo shot."]],
                                          "model": "claude-haiku-5-5", "message_count": 42])!]
            host.settle()
            guard host.has("Compacted · 42 messages"), !host.has("Summary sent to the AI") else {
                throw AppError("The summary is not collapsed by default.")
            }
            try save("compacted-closed")
            guard host.press("Compacted · 42 messages"), host.has("Summary sent to the AI"),
                  host.has("Asked: keep the opening title. Open: choose the demo shot.") else {
                throw AppError("The compaction summary does not open.")
            }
            try save("compacted-open")
            chat.draft = "/unknown"
            model.sendChatDraft()
            host.settle()
            guard host.has(AppModel.chatCommands), chat.draft == "/unknown" else {
                throw AppError("Slash help did not keep the draft.")
            }
            try save("slash-help")

            let outcomes = [("started", nil, "Started. No result was recorded."),
                            ("failed", "Cancelled.", "Cancelled."),
                            ("failed", "Fixture transcription failed.", "Fixture transcription failed."),
                            ("done", "The project was processed again.", "The project was processed again.")]
            let cards = outcomes.enumerated().compactMap { index, outcome -> ChatMessage? in
                let (state, text, _) = outcome
                var job: [String: Any] = ["kind": "reprocess", "revision": 0, "state": state]
                job["text"] = text
                return ChatMessage(["id": "reprocess-\(index)", "role": "assistant", "status": "done",
                                    "parts": [["text": "Ready to process again."]], "job": job])
            }
            let jobs = InspectorHost(VStack {
                ForEach(cards) { message in
                    if let job = message.job {
                        ChatJobCard(job: job, message: message, chatID: "b", model: model, chat: chat)
                    }
                }
            }, size: NSSize(width: 400, height: 480), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
            defer { jobs.close() }
            jobs.settle()
            guard outcomes.allSatisfy({ jobs.has($0.2) }), !jobs.has("Run Process the project again") else {
                throw AppError("Reprocess cards did not show their recorded results.")
            }
            try jobs.snapshot(root.appendingPathComponent("chats-reprocess-\(dark ? "dark" : "light").png"))
        }
        print("PASS chat windows show titles, background answers, Stop, slash help and expandable summaries in both themes")
        return true
    } catch {
        print("FAIL chats window self-check: \(error)")
        return false
    }
}
