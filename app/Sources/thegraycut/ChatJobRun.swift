import Foundation

struct ChatReprocessCard {
    let chatID: String
    let messageID: String
    let revision: Int
}

enum ChatJobRunner {
    case broll, footage, export, graphics
}

final class ChatJobCompletion {
    let runner: ChatJobRunner
    let messageID: String
    let filename: String
    var outcome: ChatJobOutcome?

    init(_ runner: ChatJobRunner, messageID: String, filename: String) {
        self.runner = runner
        self.messageID = messageID
        self.filename = filename
    }
}

extension AppModel {
    static func chatJobTitle(_ kind: String) -> String {
        switch kind {
        case "redo_section": return "Redo section"
        case "add_zooms": return "Add zooms and highlights"
        case "footage_map": return "Map footage"
        case "export_xml": return "Export Premiere XML"
        case "render_graphics": return "Render graphics"
        case "generate_graphics": return "Generate Motion Graphics"
        default: return "Process the project again"
        }
    }

    private static let checkingTranscription = "Checking what will be transcribed…"

    func chatJobTarget(_ job: ChatJob, messageID: String) -> String {
        func sectionTitle(_ id: String) -> String {
            brollSections.first { $0.id == id }?.title ?? "Section \(id)"
        }
        switch job.kind {
        case "redo_section": return sectionTitle(job.sectionId ?? "")
        case "add_zooms":
            if !job.sectionIds.isEmpty { return job.sectionIds.map(sectionTitle).joined(separator: ", ") }
            let count = job.clipIds.count
            return "\(count) \(count == 1 ? "clip" : "clips") on the timeline"
        case "footage_map":
            return zip(job.mediaIds, job.assetIds).map { mediaID, assetID in
                mediaEntries.first { $0.id == mediaID }?.asset.filename ?? assetID
            }.joined(separator: ", ")
        case "export_xml":
            if let completion = chat.jobCompletion, completion.messageID == messageID {
                return "\(completion.filename) in the export folder"
            }
            if job.state != nil { return "the export folder" }
            return chatXMLDestination.map { "\($0.lastPathComponent) in the export folder" } ?? "the export folder"
        case "render_graphics":
            guard let id = job.sceneId else { return "Every scene at full size" }
            return liveGraphics.state?.scenes.first { $0.id == id }.map { graphicsSceneTitle($0.name) } ?? id
        case "generate_graphics": return "Builds the missing scenes and puts drafts on the timeline"
        default: return chat.jobPreviews[messageID] ?? (job.state == nil ? Self.checkingTranscription : "Project transcription")
        }
    }

    var chatXMLDestination: URL? {
        defaultExportDir.map { ExportKind.xml.destination(in: $0, project: exportName) }
    }

    func chatCardRun(_ messageID: String) -> GraphicsRun? {
        guard let completion = chat.jobCompletion, completion.messageID == messageID, completion.runner == .graphics,
              completion.outcome == nil, let run = graphicsRun, run.isActive else { return nil }
        return run
    }

    func chatJobLive(_ message: ChatMessage) -> Bool {
        chat.jobsRunning.isEmpty && chatJobAvailable(message)
    }

    private func chatJobAvailable(_ message: ChatMessage) -> Bool {
        guard let latest = chat.lastTurnMessage, latest.id == message.id, let job = latest.job, job == message.job,
              ChatJob.phase(job, revision: editRevision, running: false, sequence: activeSequenceID) == .ready else { return false }
        return engine != nil && chat.turn == nil && !chat.engineStopped && !chat.unsupported && !chat.clearing
    }

    private func chatFootageMapBlocker(_ job: ChatJob) -> String? {
        if let blocker = footageMapBlocker { return blocker }
        if mediaEntries.contains(where: { job.mediaIds.contains($0.id) && isScreencastOff($0) }) {
            return "One of the offered screencasts is switched off."
        }
        return nil
    }

    func captureChatJobOutcome(_ runner: ChatJobRunner, _ outcome: ChatJobOutcome?) {
        guard let completion = chat.jobCompletion, completion.runner == runner, completion.outcome == nil else { return }
        completion.outcome = outcome ?? ChatJobOutcome(ok: false, text: "Cancelled before it started.")
    }

    func runChatJob(_ message: ChatMessage, chatID: String) async {
        guard chat.currentID == chatID, chatJobLive(message), let job = message.job, let engine else { return }
        let id = message.id
        chat.jobsRunning.insert(id)
        chat.jobNotes[id] = nil
        defer { if self.engine === engine { chat.jobsRunning.remove(id) } }

        if job.kind == "reprocess" {
            await reprocessFromChat(chatID: chatID, messageID: id, revision: job.revision, engine: engine)
            return
        }

        let exportFile = chatXMLDestination?.lastPathComponent ?? ""
        let refusal: String?
        let runner: ChatJobRunner
        switch job.kind {
        case "redo_section":
            runner = .broll
            guard let section = brollSections.first(where: { $0.id == job.sectionId }) else {
                chat.jobNotes[id] = "This section is no longer in the script."
                return
            }
            refusal = runBroll(sectionIDs: [section.id],
                               redo: BrollRedoRequest(section: section, revision: job.revision, feedback: job.note ?? ""))
        case "add_zooms":
            runner = .broll
            await loadCoverageStale()
            guard self.engine === engine, chat.currentID == chatID, chatJobAvailable(message) else { return }
            refusal = startCoverage(choice: .zooms, sectionIDs: job.sectionIds, clipIDs: job.clipIds)
        case "footage_map":
            runner = .footage
            if let blocker = chatFootageMapBlocker(job) {
                chat.jobNotes[id] = blocker
                return
            }
            do {
                let estimate = try await engine.call("footage.estimate", ["provider": AppSettings.shared.aiProvider], as: FootageEstimate.self).narrowed(to: job.mediaIds)
                guard self.engine === engine, chat.currentID == chatID, chatJobAvailable(message) else { return }
                refusal = chatFootageMapBlocker(job)
                    ?? (estimate.stretches == 0 ? FootageText.nothingToMap : startFootageMap(estimate))
            } catch {
                if self.engine === engine { chat.jobNotes[id] = "Could not estimate the footage map: \(error)" }
                return
            }
        case "render_graphics", "generate_graphics":
            runner = .graphics
            refusal = job.folder != videoFolder?.path ? "The linked video folder changed since this was offered. Ask again to get a new button."
                : job.kind == "generate_graphics" ? startGenerate() : startGraphicsRun(only: job.sceneId)
        default:
            runner = .export
            refusal = exportXMLFromChat()
        }
        if let refusal {
            chat.jobNotes[id] = refusal
            return
        }
        let completion = ChatJobCompletion(runner, messageID: id, filename: exportFile)
        chat.jobCompletion = completion
        defer { if chat.jobCompletion === completion { chat.jobCompletion = nil } }
        let recorded = await recordChatJob(chatID, id, "started", nil, engine)
        while self.engine === engine, completion.outcome == nil {
            do { try await Task.sleep(nanoseconds: 200_000_000) } catch { return }
        }
        guard self.engine === engine, recorded, let outcome = completion.outcome else { return }
        _ = await recordChatJob(chatID, id, outcome.ok ? "done" : "failed", outcome.text, engine)
    }

    private func reprocessFromChat(chatID: String, messageID: String, revision: Int, engine: EngineClient) async {
        guard canSaveLexicon else { chat.jobNotes[messageID] = Self.lexiconBusy; return }
        let project = projectDirectory
        guard let result = chat.jobLexicons[messageID], let preview = result.transcription else {
            chat.jobNotes[messageID] = chat.jobPreviews[messageID] ?? Self.checkingTranscription
            return
        }
        guard await recordChatJob(chatID, messageID, "started", nil, engine) else { return }
        if self.engine === engine, editRevision == revision {
            errorMessage = nil
            if await saveLexicon(LexiconDraft(result), reprocess: true, expectedTranscription: preview,
                                 reprocessCard: ChatReprocessCard(chatID: chatID, messageID: messageID, revision: revision)) { return }
        }
        let reason: String
        if self.engine !== engine { reason = "Cancelled." }
        else if editRevision != revision { reason = "The timeline changed since this was offered." }
        else { reason = errorMessage ?? "The project could not be processed again." }
        await recordChatJob(chatID, messageID, "failed", reason, engine, reprocessProject: project)
    }

    @discardableResult
    func recordChatJob(_ chatID: String, _ messageID: String, _ state: String, _ text: String?, _ engine: EngineClient,
                       reprocessProject: URL? = nil) async -> Bool {
        guard self.engine === engine || reprocessProject != nil else { return false }
        var params: [String: Any] = ["chat_id": chatID, "message_id": messageID, "state": state]
        if let reprocessProject { params["project"] = reprocessProject.path }
        if let line = text?.split(whereSeparator: \.isWhitespace).joined(separator: " "), !line.isEmpty {
            params["text"] = String(String.UnicodeScalarView(line.unicodeScalars.prefix(300)))
        }
        func needsTemporaryWriter() -> Bool {
            reprocessProject != nil && (self.engine !== engine || !engine.isRunning)
        }
        func writeWithTemporaryEngine() async throws -> Data {
            let writer = engineFactory()
            defer { writer.terminate() }
            try writer.start()
            return try await writer.call("chat.job", params)
        }
        do {
            let data: Data
            if needsTemporaryWriter() {
                data = try await writeWithTemporaryEngine()
            } else {
                do { data = try await engine.call("chat.job", params) }
                catch where needsTemporaryWriter() { data = try await writeWithTemporaryEngine() }
            }
            guard let result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let json = result["message"] as? [String: Any], let message = ChatMessage(json),
                  message.id == messageID, message.job?.state == state else {
                throw AppError("The job card state could not be read.")
            }
            if self.engine === engine, let index = chat.conversations[chatID]?.messages.firstIndex(where: { $0.id == messageID }) {
                chat.conversations[chatID]?.messages[index] = message
            }
            return true
        } catch {
            if self.engine === engine { chat.jobNotes[messageID] = "\(error)" }
            return false
        }
    }

    func loadChatJobPreview(_ messageID: String) async {
        guard let engine, chat.jobPreviews[messageID] == nil else { return }
        do {
            let result = try await loadLexicon(debounce: false)
            guard self.engine === engine, !Task.isCancelled else { return }
            guard let preview = result.transcription else {
                throw AppError(result.transcriptionError ?? "Transcription details are unavailable.")
            }
            chat.jobLexicons[messageID] = result
            chat.jobPreviews[messageID] = preview.workText
        } catch {
            if self.engine === engine, !Task.isCancelled {
                chat.jobPreviews[messageID] = "Could not check what will be transcribed: \(error)"
            }
        }
    }
}
