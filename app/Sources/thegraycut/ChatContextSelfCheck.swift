import Foundation

@MainActor
func runChatContextSelfCheck() async -> Bool {
    let suite = "graycut-chat-context-\(UUID())"
    guard let defaults = UserDefaults(suiteName: suite) else { return false }
    let shared = AppSettings.shared
    let settings = AppSettings(defaults: defaults)
    AppSettings.shared = settings
    defer {
        AppSettings.shared = shared
        defaults.removePersistentDomain(forName: suite)
    }

    let model = AppModel()
    defer { model.teardown() }
    let empty: [String: Any] = ["tokens": 0]
    let measured: [String: Any] = ["tokens": 84000, "window": 200000, "provider": "codex", "model": "gpt-6.1-sol"]
    var listed = empty
    var calls: [(method: String, params: [String: Any])] = []
    var history: [[String: Any]] = []
    let engine = EngineClient(requestHandler: { method, params in
        try await MainActor.run {
            calls.append((method, params ?? [:]))
            let result: [String: Any]
            switch method {
            case "chat.list":
                result = ["chat_id": "a", "messages": history, "context": listed]
            case "chat.send":
                let question: [String: Any] = ["id": "question", "role": "user", "parts": params?["parts"] ?? []]
                history.append(question)
                result = ["turn_id": "answer-turn", "chat_id": "a", "message": question]
            case "chat.compact":
                result = ["turn_id": "compact-turn", "chat_id": "a"]
            default: throw AppError("Unexpected request: \(method)")
            }
            return try JSONSerialization.data(withJSONObject: result)
        }
    })
    model.engine = engine
    var ok = true
    func check(_ label: String, _ condition: Bool) {
        print("\(condition ? "PASS" : "FAIL") \(label)")
        ok = ok && condition
    }
    func until(_ condition: () -> Bool) async {
        let limit = Date().addingTimeInterval(5)
        while !condition(), Date() < limit { try? await Task.sleep(nanoseconds: 1_000_000) }
    }
    func event(_ id: String, _ type: String, _ fields: [String: Any]) {
        let data = try! JSONSerialization.data(withJSONObject:
            ["turn_id": id, "chat_id": "a", "type": type].merging(fields) { _, new in new })
        model.receiveChatEvent(data)
    }
    func meter(_ tokens: Int, window: Int? = 200000, live: Bool = false, modelID: String = "haiku") ->
        (fraction: Double?, text: String, level: Int, soon: Bool)? {
        AppModel.chatMeter(ChatContext(tokens: tokens, window: window, provider: "claude", model: modelID),
                           live: live, provider: "claude", model: "haiku")
    }

    await model.refreshChat()
    check("chat.list sets the empty context", model.chat.context == ChatContext(empty))
    check("an empty chat choice and Settings model block Send",
          model.chatBlocker == "Choose an AI model in Settings first." && !model.canSendChat)
    settings.aiExecutable = "/fixture/claude"
    settings.aiModel = "haiku"
    check("chat starts with the Settings model and provider executable",
          model.chatChoice.model == "haiku" && model.chatProviderParams()["executable"] as? String == "/fixture/claude")
    settings.aiModel = ""
    model.chooseChatModel(provider: "codex", model: "gpt-6.1-sol")
    model.chat.models["codex"] = [AIModel(id: "gpt-6.1-sol", name: "GPT-6.1-Sol", efforts: ["low", "high"], defaultEffort: "low")]
    model.chooseChatEffort("high")
    check("chat choice enables Send and is saved without changing the Settings model or provider",
          model.canSendChat && settings.aiProvider == "claude" && settings.aiModel.isEmpty &&
          AppSettings(defaults: defaults).chatModel == "gpt-6.1-sol" && AppSettings(defaults: defaults).chatProvider == "codex")
    model.sendChat([["text": "Question"]])
    await until { model.chat.turn?.id == "answer-turn" }
    let send = calls.last(where: { $0.method == "chat.send" })?.params
    check("Send uses the chat model and limits the executable to its own provider",
          send?["provider"] as? String == "codex" && send?["model"] as? String == "gpt-6.1-sol" &&
          send?["effort"] as? String == "high" && send?["executable"] == nil)
    model.chooseChatEffort("")
    check("Default removes the stored effort", settings.aiEfforts["codex:gpt-6.1-sol"] == nil)

    let quiet = meter(138000)
    let warning = meter(140000)
    let danger = meter(170000)
    check("context meter thresholds are 70 and 85 percent",
          quiet?.level == 0 && quiet?.soon == false && warning?.level == 1 && warning?.soon == true &&
          danger?.level == 2 && danger?.soon == true && meter(170000, live: true)?.soon == false)
    let unknown = meter(84000, window: nil)
    let changed = meter(84000, modelID: "sonnet")
    check("unknown or mismatched windows show tokens only",
          unknown?.fraction == nil && unknown?.text == "~84K tokens" &&
          changed?.fraction == nil && changed?.text == "~84K tokens")
    check("context caption uses live counts and marks idle estimates",
          meter(84000, live: true)?.text == "42% · 84K of 200K" &&
          meter(84000)?.text == "~42% · ~84K of 200K" && meter(0)?.text == "" && meter(0)?.fraction == 0 &&
          meter(1000000, window: nil, live: true)?.text == "1M tokens")
    check("no meter before context is available", AppModel.chatMeter(nil, live: false, provider: "claude", model: "haiku") == nil)

    event("answer-turn", "compacting", ["done": false])
    check("compaction starts on the current turn", model.chat.turn?.compacting == true)
    event("answer-turn", "compacting", ["done": true])
    check("compaction ends on the current turn", model.chat.turn?.compacting == false)
    event("answer-turn", "usage", ["input_tokens": 84000, "window": 200000])
    check("usage updates the live count",
          model.chat.visibleTurn?.usage == ChatContext(tokens: 84000, window: 200000, provider: nil, model: nil))
    let summary: [String: Any] = ["id": "summary", "role": "summary", "parts": [["text": "Earlier discussion."]],
                                  "model": "gpt-6.1-sol", "message_count": 2]
    let answer: [String: Any] = ["id": "answer", "role": "assistant", "status": "done", "parts": [["text": "Answer"]]]
    history.insert(summary, at: 0)
    history.append(answer)
    listed = measured
    let listCount = calls.filter { $0.method == "chat.list" }.count
    event("answer-turn", "done", ["context": measured, "compacted": true, "message": answer])
    check("done clears usage and stores the context", model.chat.visibleTurn == nil && model.chat.context == ChatContext(measured))
    await until { model.chat.messages.first?.id == "summary" }
    check("automatic compaction reloads the summary before the question",
          calls.filter { $0.method == "chat.list" }.count == listCount + 1 &&
          model.chat.messages.map(\.id) == ["summary", "question", "answer"])

    model.compactChat()
    await until { model.chat.turn?.id == "compact-turn" }
    let compact = calls.last(where: { $0.method == "chat.compact" })?.params
    check("manual compaction uses the chat provider and model",
          compact?["provider"] as? String == "codex" && compact?["model"] as? String == "gpt-6.1-sol")
    event("compact-turn", "done", ["warning": "Not logged in", "context": measured])
    check("a failed compaction displays its warning and keeps context",
          model.chat.note == "Not logged in" && model.chat.context == ChatContext(measured))
    return ok
}
