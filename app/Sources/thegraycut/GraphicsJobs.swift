import SwiftUI

struct GraphicsJob: Equatable, Identifiable {
    struct Option: Equatable {
        let label: String
        let picture: ChatPicture?
    }
    struct Choice: Equatable {
        let id: String
        let question: String
        let options: [Option]
    }
    struct Undo: Equatable {
        let state: String
        let message: String?
    }

    let jobId: String
    let chatId: String
    let questionId: String
    let sceneId: String?
    let state: String
    let reason: String?
    let status: [String]
    let changedScenes: [String]
    let choice: Choice?
    let undo: Undo?
    let createdAt: String

    var id: String { jobId }
    static let finalStates: Set = ["applied", "undone", "no_change", "not_applied", "stopped", "failed"]

    init?(_ json: Any?) {
        guard let json = json as? [String: Any], let jobId = json["job_id"] as? String, let chatId = json["chat_id"] as? String,
              let state = json["state"] as? String else { return nil }
        self.jobId = jobId
        self.chatId = chatId
        self.state = state
        questionId = json["question_id"] as? String ?? ""
        sceneId = json["scene_id"] as? String
        reason = json["reason"] as? String
        status = json["status"] as? [String] ?? []
        changedScenes = json["changed_scenes"] as? [String] ?? []
        createdAt = json["created_at"] as? String ?? ""
        if let choice = json["choice"] as? [String: Any], let id = choice["id"] as? String, let question = choice["question"] as? String,
           let options = choice["options"] as? [[String: Any]] {
            self.choice = Choice(id: id, question: question, options: options.map {
                Option(label: $0["label"] as? String ?? "", picture: ($0["picture"] as? [String: Any]).flatMap(ChatPicture.init))
            })
        } else {
            choice = nil
        }
        undo = (json["undo"] as? [String: Any]).flatMap { undo in
            (undo["state"] as? String).map { Undo(state: $0, message: undo["message"] as? String) }
        }
    }
}

func graphicsSceneName(_ id: String) -> String {
    id.range(of: "__").map { String(id[$0.upperBound...]) } ?? id
}

func graphicsJobAnchors(_ jobs: [GraphicsJob], messages: [ChatMessage]) -> (byMessage: [String: [GraphicsJob]], tail: [GraphicsJob]) {
    var byMessage: [String: [GraphicsJob]] = [:]
    var tail: [GraphicsJob] = []
    for job in jobs {
        let anchor = messages.first { $0.role == "assistant" && $0.replyTo == job.questionId && $0.graphicsJobID == nil }
            ?? messages.first { $0.id == job.questionId }
        if let anchor {
            byMessage[anchor.id, default: []].append(job)
        } else if !GraphicsJob.finalStates.contains(job.state) {
            tail.append(job)
        }
    }
    return (byMessage, tail)
}

func graphicsJobStateText(_ job: GraphicsJob) -> String {
    let base = ["queued": "Waiting", "running": "Running…", "waiting_choice": "Waiting for your choice", "waiting_render": "Waiting for the render to finish",
                "applying": "Applying…", "applied": "Applied", "undone": "Undone", "no_change": "No change",
                "not_applied": "Not applied", "stopped": "Stopped", "failed": "Failed"][job.state] ?? job.state
    guard ["not_applied", "stopped", "failed"].contains(job.state), let reason = job.reason else { return base }
    return "\(base): \(reason)"
}

func graphicsJobStoppable(_ state: String) -> Bool {
    ["queued", "running", "waiting_choice", "waiting_render"].contains(state)
}

struct GraphicsJobRow: View {
    private let record: GraphicsJob
    let model: AppModel
    @ObservedObject var chat: ChatState

    init(job: GraphicsJob, model: AppModel, chat: ChatState) {
        record = job
        self.model = model
        self.chat = chat
    }

    private var job: GraphicsJob { chat.graphicsJobs.first { $0.jobId == record.jobId } ?? record }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            card
            if job.state == "waiting_choice", let choice = job.choice {
                VStack(alignment: .leading, spacing: 8) {
                    Text(verbatim: choice.question).font(.system(size: 13, weight: .medium)).foregroundColor(GC.text)
                        .fixedSize(horizontal: false, vertical: true)
                    ChatFlow(spacing: 6) {
                        ForEach(choice.options.indices, id: \.self) { index in
                            let option = choice.options[index]
                            ChatChoiceCard(choice: ChatAsk.Choice(label: option.label, picture: option.picture.map { .stored($0) }),
                                           number: index + 1, model: model, live: true, help: "Answer: Option \(index + 1)") {
                                model.chooseGraphicsJob(record.jobId, choiceID: choice.id, option: index + 1)
                            }
                        }
                    }
                }
            }
        }
    }

    private var card: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Image(systemName: "paintbrush").font(.system(size: 13)).foregroundStyle(GC.muted).accessibilityHidden(true)
                Text(job.sceneId.map { "Graphics fix · \(graphicsSceneName($0))" } ?? "Graphics fix")
                    .font(.system(size: 13, weight: .semibold)).foregroundStyle(GC.text)
                Spacer()
                if ["running", "applying", "waiting_render"].contains(job.state) {
                    ProgressView().controlSize(.small).accessibilityHidden(true)
                }
                if !GraphicsJob.finalStates.contains(job.state) {
                    Text(graphicsJobStateText(job)).font(.system(size: 12)).foregroundStyle(GC.muted)
                }
                if graphicsJobStoppable(job.state) {
                    Button("Stop") { model.stopGraphicsJob(job.jobId) }.buttonStyle(.bordered).controlSize(.small)
                }
                if job.state == "applied" {
                    Button("Undo") { model.undoGraphicsJob(job.jobId) }.buttonStyle(.bordered).controlSize(.small)
                }
            }
            if let line = job.status.last {
                Text(verbatim: line).foregroundStyle(GC.muted).lineLimit(1).help(job.status.joined(separator: "\n"))
            }
            if ["applied", "undone", "no_change"].contains(job.state) {
                Label { Text(graphicsJobStateText(job)).foregroundStyle(GC.text) } icon: {
                    Image(systemName: "checkmark.circle.fill").foregroundStyle(GC.coverage)
                }
            } else if GraphicsJob.finalStates.contains(job.state) {
                Label(graphicsJobStateText(job), systemImage: "exclamationmark.triangle.fill").foregroundStyle(GC.warn)
            }
            let others = job.changedScenes.filter { $0 != job.sceneId }
            if !others.isEmpty {
                Text("Also changed: \(others.map(graphicsSceneName).joined(separator: ", "))").foregroundStyle(GC.text2)
            }
            if job.undo?.state == "applied", let message = job.undo?.message {
                Label(message, systemImage: "exclamationmark.circle").foregroundStyle(GC.warn)
            }
            if let note = chat.graphicsNotes[job.jobId] {
                Label(note, systemImage: "exclamationmark.circle").foregroundStyle(GC.warn).lineLimit(1).help(note)
            }
        }
        .chatCardStyle(dimmed: false)
    }
}

extension AppModel {
    func stopGraphicsJob(_ id: String) {
        graphicsJobCall("graphics.job.stop", ["job_id": id], id)
    }

    func undoGraphicsJob(_ id: String) {
        graphicsJobCall("graphics.job.undo", ["job_id": id], id)
    }

    func chooseGraphicsJob(_ id: String, choiceID: String, option: Int) {
        graphicsJobCall("graphics.job.choose", ["job_id": id, "choice_id": choiceID, "option": option], id)
    }

    private func graphicsJobCall(_ method: String, _ params: [String: Any], _ id: String) {
        guard let engine else { return }
        chat.graphicsNotes[id] = nil
        Task {
            do {
                let data = try await engine.call(method, params)
                guard self.engine === engine else { return }
                if let job = GraphicsJob(((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])?["job"]) { adoptGraphicsJob(job) }
            } catch {
                guard self.engine === engine else { return }
                chat.graphicsNotes[id] = (error as? RpcError)?.description ?? error.localizedDescription
            }
        }
    }

    func loadGraphicsJobs() {
        guard let engine else { return }
        chat.graphicsJobStamp += 1
        let chatID = chat.currentID, asked = chat.graphicsJobStamp
        Task {
            guard let data = try? await engine.call("graphics.jobs", ["chat_id": chatID]), self.engine === engine, chat.currentID == chatID,
                  asked > chat.graphicsJobsListed,
                  let jobs = ((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])?["jobs"] as? [Any] else { return }
            chat.graphicsJobsListed = asked
            let adopted = Set(chat.graphicsJobStamps.filter { $0.value > asked }.keys)
            chat.graphicsJobs = (jobs.compactMap(GraphicsJob.init).filter { !adopted.contains($0.jobId) }
                + chat.graphicsJobs.filter { adopted.contains($0.jobId) }).sorted { $0.createdAt < $1.createdAt }
        }
    }

    func adoptGraphicsJob(_ job: GraphicsJob) {
        guard job.chatId == chat.currentID else { return }
        chat.graphicsJobStamp += 1
        chat.graphicsJobStamps[job.jobId] = chat.graphicsJobStamp
        if let index = chat.graphicsJobs.firstIndex(where: { $0.jobId == job.jobId }) {
            chat.graphicsJobs[index] = job
        } else {
            chat.graphicsJobs = (chat.graphicsJobs + [job]).sorted { $0.createdAt < $1.createdAt }
        }
    }

    @discardableResult
    func graphicsFixesDrained(_ params: [String: Any]) -> String? {
        func same(_ path: Any?, _ own: URL?) -> Bool {
            guard let path = path as? String, let own else { return false }
            return URL(fileURLWithPath: path).resolvingSymlinksInPath().path == own.resolvingSymlinksInPath().path
        }
        guard same(params["project"], projectDirectory), same(params["folder"], videoFolder),
              params["applied"] as? Int ?? 0 > 0 else { return "other" }
        if graphicsRun?.isActive == true { return "busy" }
        if canRedo { return "redo" }
        return startGraphicsRun(draft: true)
    }

    func receiveGraphicsChat(_ method: String, _ params: [String: Any]) {
        guard params["chat_id"] as? String == chat.currentID else { return }
        if method == "graphics.job", let job = GraphicsJob(params["job"]) {
            adoptGraphicsJob(job)
        } else if method == "chat.graphics", let message = ChatMessage(params["message"] as? [String: Any] ?? [:]),
                  !chat.messages.contains(where: { $0.id == message.id }) {
            chat.messages.append(message)
        }
    }
}
