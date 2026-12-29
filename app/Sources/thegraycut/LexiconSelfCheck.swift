import Foundation

@MainActor
func runLexiconSelfCheck() async -> Bool {
    do {
        let data = Data(#"{"hash":"h1","lexicon":{"claudemd":["cloud em dee"],"RTK":["are tee kay"]},"vocabulary":["CLAUDE.md","Orca"],"transcription":{"engine":"elevenlabs","talking_head":1,"screencasts":13,"saved_talking_head":0}}"#.utf8)
        let loaded = try EngineClient.decoder().decode(LexiconResult.self, from: data)
        var draft = LexiconDraft(loaded)
        guard draft.words.count == 3, draft.vocabulary == ["CLAUDE.md", "Orca"],
              draft.words.first(where: { $0.term == "CLAUDE.md" })?.forms == ["cloud em dee"],
              draft.lexicon["Orca"] == [], draft.validation == nil,
              loaded.transcription!.total == 14,
              loaded.transcription!.primaryTitle(changed: true) == "Save and transcribe 14 files · Paid",
              loaded.transcription!.primaryTitle(changed: false) == "Transcribe 14 files · Paid",
              loaded.transcription!.cost(changed: true, dictionaryChanged: true).contains("ElevenLabs"),
              loaded.transcription!.cost(changed: false, dictionaryChanged: false).hasPrefix("ElevenLabs transcribes 14 files"),
              loaded.transcription!.paid else { throw AppError("The list or paid save path lost a word or its cost") }
        var pasted = draft
        let pasteList = "Orca Bots, Orca, Mac mini, Matt Pocock, Claude Code, Claude, Codex, Grok Bot, Cursor, OpenAI, ChatGPT, dots, Automations, Hand to bot, Needs you, Dependency updates, Git, worktree, GitHub, PR, CI, Orca Cloud, Look around, Agent SDK, SOUL.md, MEMORY.md, Slack, Linear, MCP; claude.md;cursor"
        let paste = pasted.add(pasteList)
        let wanted = AppModel.vocabularyTerms(pasteList).filter { !["orca", "claude.md"].contains($0.lowercased()) }
        guard paste.added.map(\.term) == wanted, wanted.count == 28, paste.skipped == 3,
              pasted.words.count == draft.words.count + 28, pasted.validation == nil,
              paste.added.allSatisfy({ $0.dictionary && $0.forms.isEmpty }),
              pasted.vocabulary == draft.vocabulary + wanted else {
            throw AppError("A pasted list did not become one dictionary row per new word: \(paste.added.map(\.term)), skipped \(paste.skipped)")
        }
        let before = draft.vocabulary
        let orca = draft.words.firstIndex(where: { $0.term == "Orca" })!
        draft.words[orca].forms = AppModel.vocabularyTerms("orka, orca terminal,")
        guard draft.vocabulary == before, draft.lexicon["Orca"] == ["orka", "orca terminal"] else {
            throw AppError("Spoken forms changed the dictionary")
        }
        draft.words[orca].dictionary = false
        guard draft.vocabulary == ["CLAUDE.md"] else { throw AppError("The checkbox did not change the dictionary") }
        draft.words[orca].term = "RTK"
        guard draft.validation != nil else { throw AppError("Duplicate words could overwrite one another") }
        let free = LexiconTranscription(engine: "local", talkingHead: 0, screencasts: 0, savedTalkingHead: 1)
        guard free.primaryTitle(changed: true) == "Save and reprocess", free.primaryTitle(changed: false) == "Reprocess", !free.paid,
              free.cost(changed: true, dictionaryChanged: false).contains("Free"),
              free.cost(changed: true, dictionaryChanged: true).contains("stay unchanged"),
              free.cost(changed: false, dictionaryChanged: false) == free.workText + " Saved talking-head transcripts stay unchanged; start a new project to transcribe those takes again." else {
            throw AppError("The free save or reprocess path is unclear")
        }
        let rpc = LexiconCheckRPC(data)
        let model = AppModel()
        let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.engine = engine
        model.phase = .review
        var pending: Task<LexiconResult, Error>?
        for index in 0..<10 {
            pending?.cancel()
            pending = Task { try await model.loadLexicon(vocabulary: ["Word\(index)"]) }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        let preview = try await pending!.value
        guard loaded.hash == "h1", preview.hash == "h2" else {
            throw AppError("The first Lexicon load and the preview must return distinct hashes in this check")
        }
        guard rpc.calls == ["lexicon.get"], rpc.previewVocabulary == "Word9" else {
            throw AppError("Typing sent \(rpc.calls.count) requests instead of one for the final word")
        }
        rpc.calls.removeAll()
        var finalDraft = LexiconDraft(loaded)
        finalDraft.words[orca].term = "Word9"
        pending = Task { try await model.loadLexicon(vocabulary: finalDraft.vocabulary) }
        try await Task.sleep(nanoseconds: 10_000_000)
        let result = await model.saveLexicon(finalDraft, reprocess: false, expectedTranscription: nil)
        pending?.cancel()
        _ = await pending!.result
        guard result, rpc.saved?["base_hash"] as? String == "h1",
              rpc.saved?["vocabulary"] as? String == "CLAUDE.md, Word9",
              model.vocabularyText == "CLAUDE.md, Word9", rpc.calls == ["lexicon.save"] else {
            throw AppError("Save only ran work or lost the dictionary")
        }
        let freeEstimate = LexiconTranscription(engine: "local", talkingHead: 0, screencasts: 0, savedTalkingHead: 0)
        pending = Task { try await model.loadLexicon(vocabulary: finalDraft.vocabulary) }
        try await Task.sleep(nanoseconds: 10_000_000)
        let changedCost = await model.saveLexicon(LexiconDraft(loaded), reprocess: true, expectedTranscription: freeEstimate)
        pending?.cancel()
        _ = await pending!.result
        guard rpc.calls.filter({ $0 == "lexicon.get" }).count == 1 else {
            throw AppError("Save waited for the typing preview instead of checking its cost immediately")
        }
        guard !changedCost, model.engine === engine, rpc.calls.filter({ $0 == "lexicon.save" }).count == 1 else {
            throw AppError("A free save button accepted a new paid transcription count")
        }
        rpc.fail = true
        let failed = await model.saveLexicon(LexiconDraft(loaded), reprocess: true, expectedTranscription: loaded.transcription)
        guard !failed, model.engine === engine, model.errorMessage?.contains("fixture save failed") == true else {
            throw AppError("A failed save started a run or hid its error")
        }
        rpc.fail = false
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-lexicon-\(UUID())")
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let script = root.appendingPathComponent("script.md")
        try "Orca makes an edit.".write(to: script, atomically: true, encoding: .utf8)
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Test.thegraycut"), scriptSource: script, inputs: [])
        model.adopt(bundle, meta)
        model.scriptURL = bundle.scriptPath
        model.phase = .review
        model.engine = engine
        let runRPC = LexiconCheckRPC(data)
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await runRPC.call(method, params) }) }
        guard await model.saveLexicon(LexiconDraft(loaded), reprocess: true, expectedTranscription: loaded.transcription) else { throw AppError("The primary save did not start a run") }
        for _ in 0..<100 where !runRPC.calls.contains("project.open") { try await Task.sleep(nanoseconds: 10_000_000) }
        guard runRPC.calls.contains("project.open"), runRPC.opened?["vocabulary"] as? String == "CLAUDE.md, Orca" else {
            throw AppError("The primary save did not reopen with the saved dictionary")
        }
        model.teardown()
        let settings = AppSettings.shared
        let suite = "graycut-lexicon-check-\(UUID())"
        let defaults = UserDefaults(suiteName: suite)!
        AppSettings.shared = AppSettings(defaults: defaults)
        defer { AppSettings.shared = settings; defaults.removePersistentDomain(forName: suite) }
        let rawRPC = LexiconCheckRPC(data)
        rawRPC.rawSource = true
        model.adopt(bundle, try bundle.read())
        model.scriptURL = bundle.scriptPath
        model.phase = .review
        model.engine = engine
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rawRPC.call(method, params) }) }
        guard await model.saveLexicon(LexiconDraft(loaded), reprocess: true, expectedTranscription: loaded.transcription) else { throw AppError("The raw-project save did not start") }
        for _ in 0..<100 where !rawRPC.calls.contains("model.download") { try await Task.sleep(nanoseconds: 10_000_000) }
        guard rawRPC.calls.contains("model.download") else {
            throw AppError("Saved talking-head transcripts skipped setup for the screencasts that need transcription")
        }
        model.teardown()
        var changedMeta = try bundle.read()
        changedMeta.vocabulary = nil
        try bundle.write(changedMeta)
        model.adopt(bundle, changedMeta)
        model.vocabularyText = "CLAUDE.md, Orca"
        changedMeta.vocabulary = "CLAUDE.md, Orca, RTK"
        changedMeta.videoFolder = "/keep-this"
        try bundle.write(changedMeta)
        try model.rememberVocabulary(model.vocabularyHints)
        guard try bundle.read().vocabulary == "CLAUDE.md, Orca" else {
            throw AppError("The fixture did not reproduce the stale dictionary write")
        }
        try bundle.write(changedMeta)
        let savedMeta = try Data(contentsOf: bundle.metaPath)
        model.adoptLexiconChange(vocabulary: "CLAUDE.md, Orca, RTK")
        try model.rememberVocabulary(model.vocabularyHints)
        guard model.vocabularyText == changedMeta.vocabulary, try Data(contentsOf: bundle.metaPath) == savedMeta else {
            throw AppError("Starting the next run overwrote the chat's dictionary or project facts")
        }
        print("PASS the first Lexicon hash survives typing previews and a chat change survives starting the next run")
        print("PASS lexicon list joins dictionary and spoken forms; typing sends one preview, empty words, rename validation, checkbox, pasted lists, free and paid costs, reprocess without changes, Save only, changed costs, failed saves, and transcription setup for raw-project screencasts")
        return true
    } catch { print("FAIL lexicon: \(error)"); return false }
}

@MainActor
private final class LexiconCheckRPC {
    let data: Data
    var calls: [String] = []
    var saved: [String: Any]?
    var opened: [String: Any]?
    var previewVocabulary: String?
    var fail = false
    var rawSource = false
    init(_ data: Data) { self.data = data }
    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        calls.append(method)
        if method == "lexicon.get" { previewVocabulary = params?["vocabulary"] as? String }
        if fail { throw AppError("fixture save failed") }
        if method == "lexicon.get", previewVocabulary != nil {
            return Data(String(decoding: data, as: UTF8.self).replacingOccurrences(of: #""hash":"h1""#, with: #""hash":"h2""#).utf8)
        }
        if method == "lexicon.save" { saved = params; return Data("{}".utf8) }
        if method == "initialize", rawSource {
            return Data(#"{"engine":{"selected":"local","available":["local"],"ready":false,"missing":["model"],"message":"fixture","requires_model":true,"requires_api_key":false},"tools":{"ffmpeg":"fixture","ffprobe":"fixture"}}"#.utf8)
        }
        if method == "project.open", rawSource { opened = params; return Data(#"{"warnings":[],"source_generation":"saved"}"#.utf8) }
        if method == "context.list" { return Data(#"{"files":[]}"#.utf8) }
        if method == "model.download" { throw AppError("fixture stopped before model download") }
        if method == "initialize" {
            return Data(#"{"engine":{"selected":"local","available":["local"],"ready":true,"missing":[],"message":"","requires_model":false,"requires_api_key":false},"tools":{"ffmpeg":"fixture","ffprobe":"fixture"}}"#.utf8)
        }
        if method == "project.open" { opened = params; throw AppError("fixture run reached the saved project") }
        return data
    }
}
