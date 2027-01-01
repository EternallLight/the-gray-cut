import AppKit
import CoreFoundation
import QuickLook
import SwiftUI

struct ChatTool: Equatable {
    let name: String
    let summary: String
    var applied: Bool?
    let failed: Bool?

    init(name: String, summary: String, applied: Bool? = nil, failed: Bool? = nil) {
        self.name = name; self.summary = summary; self.applied = applied; self.failed = failed
    }

    init?(_ json: [String: Any]) {
        guard let name = json["name"] as? String else { return nil }
        self.init(name: name, summary: json["summary"] as? String ?? "", applied: json["applied"] as? Bool,
                  failed: json["failed"] as? Bool)
    }

    var symbol: String {
        switch name {
        case "frames", "picture": return "photo"
        case "look": return "eye"
        case "ask": return "questionmark.bubble"
        case "offer_job": return "play.rectangle"
        case "graphics_list": return "list.bullet"
        case "graphics_add": return "plus.rectangle"
        case "graphics_delete": return "minus.rectangle"
        case "edit", "fix_word", "history", "set_lexicon": return applied == true ? "pencil" : "pencil.slash"
        default: return "magnifyingglass"
        }
    }

    var line: String {
        let window = summary.range(of: #"^\d+\.\d to (the end|\d+\.\d)$"#, options: .regularExpression) != nil
        func withClocks(_ value: Substring) -> String {
            value.split(separator: " ").map { part in
                guard let seconds = Double(part), Int(exactly: max(0, seconds).rounded()) != nil else { return String(part) }
                return AppModel.clock(seconds)
            }.joined(separator: " ")
        }
        let clocks = withClocks(summary[...])
        switch name {
        case "timeline": return window ? "Read the timeline from \(clocks)" : "Read the timeline"
        case "transcript":
            if window { return "Read the transcript from \(clocks)" }
            return summary == "everything" ? "Read the transcript" : "Read the transcript of \(summary)"
        case "script": return summary == "one section" ? "Read one section of the script" : "Read the script"
        case "media": return "Read the list of files"
        case "footage_map": return "Read the footage map of \(summary)"
        case "frames":
            let source: String
            if let suffix = summary.range(of: #" (at \d+\.\d|from \d+\.\d to \d+\.\d)\z"#, options: .regularExpression) {
                source = "\(summary[..<suffix.lowerBound]) \(withClocks(summary[suffix]))"
            } else {
                source = summary
            }
            switch failed {
            case true?: return "Could not look at stills of \(source)"
            case false?: return "Looked at stills of \(source)"
            case nil: return "Tried to look at stills of \(source)"
            }
        case "look":
            let prefix = "the timeline at "
            guard summary.hasPrefix(prefix) else { return "Looked at the timeline" }
            let times = summary.dropFirst(prefix.count).components(separatedBy: ", ").map { part in
                guard let seconds = Double(part), Int(exactly: max(0, seconds).rounded()) != nil else { return part }
                return AppModel.clock(seconds)
            }
            return "Looked at the timeline at \(times.joined(separator: ", "))"
        case "picture":
            switch failed {
            case true?: return "Could not open a pasted picture"
            case false?: return "Opened a pasted picture"
            case nil: return "Tried to open a pasted picture"
            }
        case "ask": return "Asked you to choose"
        case "offer_job": return "Offered a job: \(summary)"
        case "go_to": return "Moved the playhead to \(clocks)"
        case "select_clips": return "Selected clips"
        case "play": return "Played \(clocks)"
        case "stop": return "Stopped playback"
        case "fit_view": return "Showed \(clocks) on the timeline"
        case "edit": return applied == true ? "Changed the timeline: \(summary)" : "Could not change the timeline."
        case "fix_word": return applied == true ? "Fixed the transcript: \(summary)" : "Could not fix the transcript."
        case "history": return applied == true ? "Went through the history: \(summary)" : "Could not undo or redo."
        case "lexicon": return "Read the Lexicon"
        case "graphics_list": return "Read the graphics list"
        case "graphics_add": return applied == false ? "Could not add a graphics scene." : "Added a graphics scene: \(summary)"
        case "graphics_delete": return applied == false ? "Could not delete graphics scene \(summary)." : "Deleted graphics scene \(summary)"
        case "set_lexicon": return applied == true ? "Changed the Lexicon: \(summary)" : "Could not change the Lexicon."
        default: return summary.isEmpty ? name : "\(name): \(summary)"
        }
    }
}

struct ChatSceneChange: Equatable {
    let summary: String
    let details: [String]

    init?(_ json: Any?) {
        guard let json = json as? [String: Any], let summary = json["summary"] as? String else { return nil }
        self.summary = summary
        details = json["details"] as? [String] ?? []
    }
}

struct ChatEdit: Equatable {
    struct Cut: Equatable {
        let atS: Double
        let lengthS: Double
        let places: Int
    }

    let opId: Int
    let summary: String
    var revisionAfter: Int?
    var counts: [String: Int] = [:]
    var tracks: [String] = []
    var notes: [String] = []
    var startS: Double?
    var endS: Double?
    var cut: Cut?
    var shown = true
    var sequence = MainSequence.id

    init?(_ json: Any?) {
        guard let json = json as? [String: Any], json["kind"] as? String == "timeline",
              let number = json["op_id"] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              let opId = number as? Int, let summary = json["summary"] as? String else { return nil }
        func seconds(_ value: Any?) -> Double? {
            guard let value = value as? Double, value >= 0, value < 360_000 else { return nil }
            return value
        }
        self.opId = opId; self.summary = summary
        revisionAfter = json["revision_after"] as? Int
        for word in ["removed", "shortened", "added", "moved", "changed"] {
            if let count = json[word] as? Int, count > 0 { counts[word] = count }
        }
        tracks = json["tracks"] as? [String] ?? []
        notes = (json["notes"] as? [String] ?? []).prefix(12).map { String($0.prefix(200)) }
        startS = seconds(json["start_s"]); endS = seconds(json["end_s"])
        if let cut = json["cut"] as? [String: Any], let at = seconds(cut["at_s"]), let length = seconds(cut["length_s"]) {
            self.cut = Cut(atS: at, lengthS: length, places: cut["places"] as? Int ?? 1)
        }
        shown = json["shown"] as? Bool ?? true
        sequence = json["sequence"] as? String ?? MainSequence.id
    }

    var detail: String? { details.isEmpty ? nil : details.joined(separator: " · ") }

    var details: [String] {
        if !shown { return ["Open the project again to see it."] }
        func clock(_ seconds: Double) -> String { AppModel.clock(seconds.rounded(.down)) }
        var list: [String] = []
        for word in cut == nil ? ["removed", "shortened", "added", "moved", "changed"] : ["removed", "shortened", "moved"] {
            guard let count = counts[word] else { continue }
            let verb = cut != nil && word == "moved" ? "moved up" : word
            list.append(list.isEmpty ? "\(count) clip\(count == 1 ? "" : "s") \(verb)" : "\(count) \(verb)")
        }
        var parts: [String] = []
        if let cut {
            let place = cut.places > 1 ? "in \(cut.places) places, the first at" : "at"
            parts.append("Cut \(String(format: "%.1f", cut.lengthS)) s from every track \(place) \(clock(cut.atS))")
        }
        if !list.isEmpty { parts.append(list.joined(separator: ", ")) }
        if cut == nil, !list.isEmpty {
            let short = tracks.compactMap { $0.split(separator: " ").first.map(String.init) }
            if !short.isEmpty { parts.append(short.joined(separator: ", ")) }
            if let startS, let endS {
                parts.append(clock(startS) == clock(endS) ? clock(startS) : "\(clock(startS))–\(clock(endS))")
            }
        }
        return parts + notes
    }
}

struct ChatMessage: Identifiable {
    let id: String
    let role: String
    var parts: [[String: Any]] = []
    var replyTo: String?
    var status: String?
    var tools: [ChatTool] = []
    var edits: [ChatEdit] = []
    var sceneChanges: [ChatSceneChange] = []
    var ask: ChatAsk?
    var job: ChatJob?
    var graphicsJobID: String?
    var error: [String: Any]?
    var run: [String: Any]?
    var messageCount = 0
    var summaryModel = ""

    init(id: String, role: String, parts: [[String: Any]] = []) {
        self.id = id; self.role = role; self.parts = parts
    }

    init?(_ json: [String: Any]) {
        guard let id = json["id"] as? String, let role = json["role"] as? String,
              ["user", "assistant", "break", "summary"].contains(role) else { return nil }
        self.init(id: id, role: role, parts: json["parts"] as? [[String: Any]] ?? [])
        replyTo = json["reply_to"] as? String
        status = json["status"] as? String
        tools = (json["tools"] as? [[String: Any]] ?? []).compactMap(ChatTool.init)
        error = json["error"] as? [String: Any]
        ask = ChatAsk(json["ask"])
        job = ChatJob(json["job"])
        sceneChanges = (json["graphics_scenes"] as? [Any] ?? []).compactMap(ChatSceneChange.init)
        graphicsJobID = (json["graphics_job"] as? [String: Any])?["job_id"] as? String
        run = json["run"] as? [String: Any]
        if let records = json["edits"] as? [Any] {
            edits = records.compactMap(ChatEdit.init)
        } else if let record = ChatEdit(json["edit"]) {
            edits = [record]
        }
        messageCount = json["message_count"] as? Int ?? 0
        summaryModel = json["model"] as? String ?? ""
    }

    var text: String { parts.map { $0["text"] as? String ?? $0["label"] as? String ?? "" }.joined() }
    var pictures: [ChatPicture] { parts.compactMap(ChatPicture.init) }

    var toolName: String { run?["provider"] as? String == "codex" ? "Codex" : "Claude Code" }

    var footer: String? {
        guard let run, let model = run["model"] as? String else { return nil }
        var words = status == "cancelled" ? ["Stopped", model] : [model]
        if let seconds = run["elapsed_s"] as? Double, seconds >= 0, let rounded = Int(exactly: seconds.rounded()) {
            words.append("\(rounded) s")
        }
        if let cost = run["cost_usd"] as? Double {
            words.append(cost < 0.001 ? "under $0.001" : String(format: "$%.3f", cost))
        } else if let input = run["input_tokens"] as? Int, input >= 0 {
            let output = run["output_tokens"] as? Int ?? 0
            let (total, overflow) = input.addingReportingOverflow(output)
            if output >= 0 && !overflow { words.append("\(total.formatted(.number.locale(Locale(identifier: "en_US")))) tokens") }
        }
        return words.joined(separator: " · ")
    }

    var failure: (title: String, detail: String?, settings: Bool)? {
        guard status == "failed" else { return nil }
        let message = error?["message"] as? String
        switch error?["kind"] as? String {
        case "not_installed": return ("\(toolName) is not installed.", nil, true)
        case "signed_out": return ("Sign in to \(toolName) in a terminal first.", nil, true)
        case "usage_limit":
            let name = toolName == "Codex" ? "Codex" : "Claude"
            guard let resets = error?["resets_at"] as? Double else { return ("\(name)'s usage limit is reached.", message, false) }
            let date = Date(timeIntervalSince1970: resets), format = DateFormatter()
            format.dateFormat = date.timeIntervalSinceNow < 86_400 ? "HH:mm" : "d MMM, HH:mm"
            return ("\(name)'s usage limit is reached. It resets at \(format.string(from: date)).", nil, false)
        default: return ("The AI stopped.", message, false)
        }
    }
}

struct ChatDraftReference: Identifiable {
    let token: String
    let part: [String: Any]

    var id: String { token }
    var label: String { part["label"] as? String ?? token }
}

struct ChatTurn {
    let token: String
    var id: String?
    var text = ""
    var tools: [ChatTool] = []
    var stopping = false
    var edits: [ChatEdit] = []
    var compacting = false
    var usage: ChatContext?
}

struct ChatConversation {
    var messages: [ChatMessage] = []
    var draft = ""
    var note: String?
    var unsupported = false
    var references: [ChatDraftReference] = []
    var pictures: [ChatPicture] = []
    var capturing = 0
    var gone: [String: String] = [:]
    var context: ChatContext?
}

struct ChatSummary: Identifiable {
    let id: String
    var title: String
    let createdAt: Date?

    init?(_ json: [String: Any]) {
        guard let id = json["id"] as? String, let title = json["title"] as? String else { return nil }
        self.id = id; self.title = title
        let format = ISO8601DateFormatter()
        format.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let text = json["created_at"] as? String ?? ""
        if let date = format.date(from: text) { createdAt = date } else {
            format.formatOptions = [.withInternetDateTime]
            createdAt = format.date(from: text)
        }
    }

    var age: String {
        guard let createdAt else { return "" }
        let hours = max(0, Int(Date().timeIntervalSince(createdAt) / 3600))
        if hours == 0 { return "Now" }
        if hours < 24 { return "\(hours) h ago" }
        if Calendar.current.isDateInYesterday(createdAt) { return "Yesterday" }
        return createdAt.formatted(date: .abbreviated, time: .omitted)
    }
}

@MainActor
final class ChatState: ObservableObject {
    @Published var conversations: [String: ChatConversation] = [:]
    @Published var currentID = ""
    @Published var chats: [ChatSummary] = []
    @Published var turn: ChatTurn?
    @Published var turnChatID = ""
    @Published var engineStopped = false
    @Published var clearing = false
    @Published var focusRequested = false
    @Published var models: [String: [AIModel]] = [:]
    @Published var modelNotes: [String: String] = [:]
    var loadingModels = false
    var undoingAnswer = false
    var selectionToken = UUID()
    var completedTurns: Set<String> = []
    @Published var jobNotes: [String: String] = [:]
    @Published var jobsRunning: Set<String> = []
    @Published var jobPreviews: [String: String] = [:]
    @Published var graphicsJobs: [GraphicsJob] = []
    @Published var graphicsNotes: [String: String] = [:]
    var graphicsJobStamp = 0
    var graphicsJobStamps: [String: Int] = [:]
    var graphicsJobsListed = 0
    var jobLexicons: [String: LexiconResult] = [:]
    var jobCompletion: ChatJobCompletion?

    var visibleTurn: ChatTurn? { turnChatID == currentID ? turn : nil }
    var lastTurnMessage: ChatMessage? { messages.last { $0.graphicsJobID == nil } }
    var title: String { chats.first { $0.id == currentID }?.title ?? "New chat" }

    var messages: [ChatMessage] {
        get { conversations[currentID]?.messages ?? [] }
        set { conversations[currentID, default: ChatConversation()].messages = newValue }
    }

    var context: ChatContext? {
        get { conversations[currentID]?.context }
        set { conversations[currentID, default: ChatConversation()].context = newValue }
    }

    var draft: String {
        get { conversations[currentID]?.draft ?? "" }
        set { conversations[currentID, default: ChatConversation()].draft = newValue }
    }

    var note: String? {
        get { conversations[currentID]?.note ?? nil }
        set { conversations[currentID, default: ChatConversation()].note = newValue }
    }

    var unsupported: Bool {
        get { conversations[currentID]?.unsupported ?? false }
        set { conversations[currentID, default: ChatConversation()].unsupported = newValue }
    }

    var references: [ChatDraftReference] {
        get { conversations[currentID]?.references ?? [] }
        set { conversations[currentID, default: ChatConversation()].references = newValue }
    }

    var pictures: [ChatPicture] {
        get { conversations[currentID]?.pictures ?? [] }
        set { conversations[currentID, default: ChatConversation()].pictures = newValue }
    }

    var capturing: Int {
        get { conversations[currentID]?.capturing ?? 0 }
        set { conversations[currentID, default: ChatConversation()].capturing = newValue }
    }

    var gone: [String: String] {
        get { conversations[currentID]?.gone ?? [:] }
        set { conversations[currentID, default: ChatConversation()].gone = newValue }
    }

    func reset() {
        conversations = [:]; currentID = ""; chats = []; turn = nil; turnChatID = ""
        engineStopped = false; clearing = false; selectionToken = UUID(); completedTurns = []
        jobNotes = [:]; jobsRunning = []; jobPreviews = [:]; jobLexicons = [:]; jobCompletion = nil
        graphicsJobs = []; graphicsNotes = [:]; graphicsJobStamps = [:]
    }

}

extension AppModel {
    static let chatCommands = "Commands: /clear starts a new chat · /compact sums up this chat so far"
    static let anotherChatAnswering = "Another chat is answering. Send works when it finishes."

    static let chatExamples = ["What is on the timeline at the playhead?",
                               "Where in the screencasts is there footage with nobody talking?",
                               "At the playhead, use the screencast instead of the graphic."]
    static let plainChatExamples = [chatExamples[0], "Close every gap on V1.", "Make the clip at the playhead twice as fast."]

    static let chatReferenceLimit = 20
    static let chatReferenceLimitNote = "A chat message holds at most 20 references"

    nonisolated static func chatTokens(in text: String, of tokens: [String]) -> [(range: NSRange, token: String)] {
        let names = tokens.sorted { $0.count > $1.count }.map(NSRegularExpression.escapedPattern).joined(separator: "|")
        guard !tokens.isEmpty,
              let pattern = try? NSRegularExpression(pattern: "(?<![\\w@])(?:\(names))(?![\\w:]|\\.\\d)") else { return [] }
        let whole = text as NSString
        return pattern.matches(in: text, range: NSRange(location: 0, length: whole.length))
            .map { ($0.range, whole.substring(with: $0.range)) }
    }

    nonisolated static func chatParts(_ text: String, references: [ChatDraftReference]) -> [[String: Any]] {
        let whole = text as NSString
        var parts: [[String: Any]] = [], at = 0
        for (range, token) in chatTokens(in: text, of: references.map(\.token)) {
            guard let reference = references.first(where: { $0.token == token }) else { continue }
            if range.location > at { parts.append(["text": whole.substring(with: NSRange(location: at, length: range.location - at))]) }
            parts.append(reference.part)
            at = range.location + range.length
        }
        if at < whole.length { parts.append(["text": whole.substring(from: at)]) }
        return parts
    }

    nonisolated static func chatTypedTime(in text: String, cursor: Int) -> (token: String, seconds: Double)? {
        let whole = text as NSString
        guard cursor > 1, cursor <= whole.length, whole.substring(with: NSRange(location: cursor - 1, length: 1)) == " " else { return nil }
        let head = whole.substring(to: cursor - 1)
        guard let range = head.range(of: #"(?<![\w@])@\d{1,3}(:\d{2}){1,2}(\.\d{1,3})?$"#, options: .regularExpression) else { return nil }
        let token = String(head[range])
        return (token, token.dropFirst().split(separator: ":").reduce(0) { $0 * 60 + (Double($1) ?? 0) })
    }

    var chatDraftReferences: [ChatDraftReference] {
        let present = Set(Self.chatTokens(in: chat.draft, of: chat.references.map(\.token)).map(\.token))
        return chat.references.filter { present.contains($0.token) }
    }

    var chatSelectionTarget: ReferenceTarget {
        let clips = selectedClipIDs.sorted()
        return clips.isEmpty ? .point(at: max(0, playheadS), clipId: nil) : clips.count == 1 ? .clip(clips[0]) : .range(clips)
    }

    func chatTyped(_ text: String, cursor: Int) {
        guard let typed = Self.chatTypedTime(in: text, cursor: cursor),
              !chat.references.contains(where: { $0.token == typed.token }) else { return }
        addToChat(.point(at: typed.seconds, clipId: nil), typed: typed.token)
    }

    func addToChat(_ target: ReferenceTarget, typed: String? = nil) {
        let sequence = activeSequenceID
        if typed == nil { openChat() }
        guard let engine else { return }
        chat.references = chatDraftReferences
        let used = Self.chatTokens(in: chat.draft, of: chat.references.map(\.token)).count
        guard used + chat.capturing < Self.chatReferenceLimit else {
            chat.note = Self.chatReferenceLimitNote
            return
        }
        let revision = editRevision
        let chatID = chat.currentID
        chat.capturing += 1
        chat.note = nil
        Task {
            defer { if self.engine === engine { chat.conversations[chatID, default: ChatConversation()].capturing -= 1 } }
            do {
                let data = try await engine.call("reference.capture", ["target": target.wire, "expected_revision": revision, "sequence": sequence])
                guard self.engine === engine,
                      let reply = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let reference = reply["reference"] as? [String: Any], let label = reply["label"] as? String else { return }
                guard chat.currentID == chatID else { return }
                var token: String
                if let typed {
                    token = typed
                } else if case .point = target {
                    token = "@" + label
                } else {
                    let stem = target.kind == "clip" ? "@clip-" : "@clips-"
                    let number = (1...).first { number in !chat.references.contains { $0.token == stem + String(number) } } ?? 1
                    token = stem + String(number)
                }
                if typed != nil, chat.references.contains(where: { $0.token == token }) { return }
                if let existing = chat.references.first(where: { $0.token == token }),
                   (existing.part["ref"] as? NSDictionary) != reference as NSDictionary {
                    let number = (1...).first { number in !chat.references.contains { $0.token == "@point-\(number)" } } ?? 1
                    token = "@point-\(number)"
                }
                let gap = chat.draft.isEmpty || chat.draft.last?.isWhitespace == true ? "" : " "
                let text = typed == nil ? chat.draft + gap + token + " " : chat.draft
                guard Self.chatTokens(in: text, of: chat.references.map(\.token) + [token]).count <= Self.chatReferenceLimit else {
                    chat.note = Self.chatReferenceLimitNote
                    return
                }
                if typed == nil { chat.draft = text }
                chat.references.removeAll { $0.token == token }
                chat.references.append(ChatDraftReference(token: token, part: ["ref": reference, "label": label]))
            } catch {
                if self.engine === engine { chat.conversations[chatID, default: ChatConversation()].note = "\(error)" }
            }
        }
    }

    func removeChatReference(_ token: String, from event: NSEvent? = nil) {
        if let event, [.leftMouseDown, .leftMouseUp].contains(event.type), event.clickCount > 1 { return }
        let text = NSMutableString(string: chat.draft)
        for (range, _) in Self.chatTokens(in: chat.draft, of: [token]).reversed() {
            let end = range.location + range.length
            let spaced = end < text.length && text.substring(with: NSRange(location: end, length: 1)) == " "
            text.deleteCharacters(in: NSRange(location: range.location, length: range.length + (spaced ? 1 : 0)))
        }
        chat.references.removeAll { $0.token == token }
        chat.draft = text as String
        chat.focusRequested = true
    }

    func openChatReference(_ message: ChatMessage, _ index: Int) {
        guard let engine, message.parts.indices.contains(index),
              let reference = message.parts[index]["ref"] as? [String: Any] else { return }
        let marked = reference["sequence"] as? String ?? MainSequence.id
        guard marked == activeSequenceID else {
            chat.note = "This was marked in sequence “\(sequenceName(marked))”."
            return
        }
        let key = "\(message.id)/\(index)"
        let revision = editRevision
        Task {
            do {
                let data = try await engine.call("reference.resolve", ["reference": reference])
                guard self.engine === engine,
                      let found = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
                guard editRevision == revision else {
                    chat.note = "The timeline changed. Click the reference again."
                    return
                }
                chat.note = nil
                if let start = found["timeline_start"] as? Double {
                    let rate = Double(timeline?.timebase ?? 30)
                    chat.gone[key] = nil
                    seek(toSeconds: (start * rate).rounded() / rate)
                } else {
                    let was = Self.clock((reference["timeline_start"] as? Double ?? 0).rounded(.down))
                    chat.gone[key] = (found["unresolved"] as? String == "ambiguous"
                        ? "This footage is on the timeline more than once." : "This moment is no longer on the timeline.")
                        + " It was at \(was)."
                }
            } catch {
                if self.engine === engine { chat.note = "\(error)" }
            }
        }
    }

    var chatJob: String? {
        aiBusy ? "the AI edit" : brollBusy ? brollJobName : coveragePlanning ? "Plan Coverage" : nil
    }

    var chatBlocker: String? {
        if chat.unsupported { return "This chat was saved by a newer build of The Gray Cut." }
        if engine == nil || chat.engineStopped { return "The engine stopped. Open the project again." }
        if let blocker = shortsBuildBlocker { return blocker }
        if chatChoice.model.isEmpty { return "Choose an AI model in Settings first." }
        if switchingSequence { return "A sequence is opening." }
        if chat.turn != nil && chat.visibleTurn == nil { return Self.anotherChatAnswering }
        if let chatJob { return "The chat waits until \(chatJob) is done." }
        return chat.jobsRunning.isEmpty ? nil : "Wait for the job card to finish."
    }

    var canSendChat: Bool { chatBlocker == nil && chat.turn == nil && !chat.clearing && chat.capturing == 0 }

    func chatChoicesLive(_ message: ChatMessage) -> Bool {
        message.ask != nil && chatChoiceBlocker(message) == nil
    }

    func chatChoiceBlocker(_ message: ChatMessage) -> String? {
        if message.id != chat.lastTurnMessage?.id { return "A newer message was sent." }
        if let asked = message.ask?.sequence, asked != activeSequenceID {
            return "Asked in sequence “\(sequenceName(asked))”. Open it to answer."
        }
        return canSendChat ? nil : (chatBlocker ?? "The chat is answering.")
    }

    func answerChatChoice(_ index: Int, in message: ChatMessage) {
        guard chatChoicesLive(message), let choices = message.ask?.choices, choices.indices.contains(index) else { return }
        sendChat([["text": "Option \(index + 1): \(choices[index].label)"]], restoreDraftOnFailure: false)
    }

    var canStartNewChat: Bool {
        engine != nil && !chat.engineStopped && !chat.clearing
    }

    var unansweredChatMessage: ChatMessage? {
        guard chat.visibleTurn == nil, let last = chat.lastTurnMessage else { return nil }
        if last.role == "user" { return last }
        guard last.role == "assistant", last.status != "done" else { return nil }
        return chat.messages.last { $0.id == last.replyTo }
    }

    func adoptChatEngine() {
        let unsent = chat.conversations.mapValues { ChatConversation(draft: $0.draft, pictures: $0.pictures) }, open = chat.currentID
        chat.reset()
        chat.conversations = unsent; chat.currentID = open
        guard let engine else { return }
        engine.onChatEvent = { [weak self, weak engine] data in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine else { return }
                self.receiveChatEvent(data)
            }
        }
        engine.onStop = { [weak self, weak engine] in
            Task { @MainActor in
                guard let self, let engine, self.engine === engine else { return }
                self.chat.turn = nil
                self.chat.engineStopped = true
            }
        }
    }

    func revealClipPanel() {
        if sidePanel != .chat { sidePanel = .clip }
    }

    func openChat() {
        sidePanel = .chat
        chat.focusRequested = true
    }

    func refreshChat() async {
        guard let engine else { return }
        let selection = chat.selectionToken
        let params: [String: Any] = chat.currentID.isEmpty ? [:] : ["chat_id": chat.currentID]
        do {
            let data = try await engine.call("chat.list", params)
            if self.engine === engine, chat.selectionToken == selection { adoptChatList(data) }
        } catch {
            if self.engine === engine { chat.note = "The chat history could not be read: \(error)" }
        }
    }

    private func adoptChatList(_ data: Data) {
        guard let reply = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        let id = reply["chat_id"] as? String ?? chat.currentID
        if id != chat.currentID { chat.graphicsJobs = []; chat.graphicsNotes = [:] }
        chat.currentID = id
        chat.chats = (reply["chats"] as? [[String: Any]] ?? []).compactMap(ChatSummary.init)
        let running = reply["running"] as? String
        let finished = running.map { chat.completedTurns.contains($0) } == true
        var messages = (reply["messages"] as? [[String: Any]] ?? []).compactMap(ChatMessage.init)
        if finished, reply["running_chat_id"] as? String == id {
            let stored = Set(messages.map(\.id))
            messages += chat.messages.filter { !stored.contains($0.id) }
        } else {
            chat.context = ChatContext(reply["context"])
        }
        let recorded = Dictionary(chat.messages.compactMap { message in
            message.job.flatMap { job in job.state.map { _ in (message.id, job) } }
        }, uniquingKeysWith: { first, _ in first })
        for index in messages.indices {
            if let job = recorded[messages[index].id], let listed = messages[index].job,
               listed.state == nil || listed.state == "started" && job.state != "started" {
                messages[index].job = job
            }
        }
        chat.messages = messages
        chat.unsupported = reply["unsupported"] as? Bool ?? false
        if let warning = reply["warning"] as? String { chat.note = warning }
        if chat.turn == nil, let running, !finished {
            chat.turnChatID = reply["running_chat_id"] as? String ?? id
            chat.turn = ChatTurn(token: running, id: running)
        }
        loadGraphicsJobs()
    }

    func switchChat(_ id: String) {
        guard let engine, id != chat.currentID else { return }
        let selection = UUID()
        chat.selectionToken = selection
        Task {
            do {
                let data = try await engine.call("chat.list", ["chat_id": id])
                guard self.engine === engine, chat.selectionToken == selection else { return }
                adoptChatList(data)
                chat.focusRequested = true
            } catch { if self.engine === engine { chat.note = "\(error)" } }
        }
    }

    func chatPictureURL(_ picture: ChatPicture) -> URL? {
        chatPicturesDir?.appendingPathComponent(picture.hash + picture.suffix)
    }

    func pasteChatPictures(from pasteboard: NSPasteboard) -> Bool {
        guard let engine, !chat.unsupported, let items = ChatPaste.items(from: pasteboard) else { return false }
        let chatID = chat.currentID
        Task {
            guard self.engine === engine else { return }
            await addChatPictures(items.pictures, skipped: items.skipped, chatID: chatID)
        }
        return true
    }

    func addChatPictures(_ items: [Data], skipped: Bool, chatID: String? = nil) async {
        guard let engine else { return }
        let chatID = chatID ?? chat.currentID
        guard chat.conversations[chatID]?.unsupported != true else { return }
        chat.conversations[chatID, default: ChatConversation()].capturing += 1
        defer { if self.engine === engine { chat.conversations[chatID]?.capturing -= 1 } }
        var note: String?
        for item in items {
            if (chat.conversations[chatID]?.pictures.count ?? 0) >= ChatPaste.limit {
                note = ChatPaste.tooMany
                break
            }
            guard let scaled = ChatPaste.scaled(item) else {
                note = ChatPaste.notPicture
                continue
            }
            do {
                let reply = try await engine.call("chat.picture", ["data": scaled.data.base64EncodedString()])
                guard self.engine === engine, let current = chat.conversations[chatID] else { return }
                guard let part = (try JSONSerialization.jsonObject(with: reply)) as? [String: Any],
                      let picture = ChatPicture(part) else { throw AppError(ChatPaste.notPicture) }
                if current.pictures.contains(picture) { continue }
                if current.pictures.count >= ChatPaste.limit {
                    note = ChatPaste.tooMany
                    break
                }
                chat.conversations[chatID]?.pictures.append(picture)
            } catch {
                guard self.engine === engine else { return }
                note = "\(error)"
            }
        }
        chat.conversations[chatID]?.note = note ?? (skipped ? ChatPaste.onlyPictures : nil)
    }

    func removeChatPicture(_ hash: String) {
        chat.pictures.removeAll { $0.hash == hash }
        if chat.note == ChatPaste.tooMany { chat.note = nil }
    }

    func sendChatDraft() {
        let text = chat.draft.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.hasPrefix("/") {
            switch text {
            case "/clear": newChat()
            case "/compact": compactChat()
            default: chat.note = Self.chatCommands
            }
            return
        }
        guard canSendChat, !text.isEmpty || !chat.pictures.isEmpty else { return }
        let references = chat.references
        let parts = Self.chatParts(text, references: references) + chat.pictures.map(\.part)
        guard parts.filter({ $0["ref"] != nil }).count <= Self.chatReferenceLimit else {
            chat.note = Self.chatReferenceLimitNote
            return
        }
        chat.draft = ""
        chat.references = []
        chat.pictures = []
        sendChat(parts, draft: (text, references))
    }

    func sendChat(_ parts: [[String: Any]], draft: (text: String, references: [ChatDraftReference])? = nil,
                  restoreDraftOnFailure: Bool = true) {
        guard let engine, canSendChat else { return }
        let chatID = chat.currentID
        let token = "local-" + UUID().uuidString
        chat.note = nil
        chat.messages.append(ChatMessage(id: token, role: "user", parts: parts))
        if chat.messages.count == 1, let index = chat.chats.firstIndex(where: { $0.id == chatID }) {
            let title = String(chat.messages[0].text.split(whereSeparator: \.isWhitespace).prefix(8).joined(separator: " ").prefix(72))
            if !title.isEmpty { chat.chats[index].title = title }
        }
        chat.turnChatID = chatID
        chat.turn = ChatTurn(token: token)
        var params = chatProviderParams()
        if !chatID.isEmpty { params["chat_id"] = chatID }
        params["parts"] = parts
        params["playhead_s"] = max(0, playheadS)
        params["selected_clip_ids"] = selectedClipIDs.sorted()
        Task {
            do {
                let data = try await engine.call("chat.send", params)
                guard self.engine === engine else { return }
                let reply = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                if let stored = (reply?["message"] as? [String: Any]).flatMap(ChatMessage.init),
                   let index = chat.conversations[chatID]?.messages.firstIndex(where: { $0.id == token }) {
                    chat.conversations[chatID]?.messages[index] = stored
                }
                if chat.turn?.token == token, let id = reply?["turn_id"] as? String { chat.turn?.id = id }
            } catch {
                guard self.engine === engine else { return }
                let refused = chat.conversations[chatID]?.messages.first { $0.id == token }
                chat.conversations[chatID]?.messages.removeAll { $0.id == token }
                if chat.turn?.token == token { chat.turn = nil }
                if restoreDraftOnFailure, chat.conversations[chatID]?.draft.isEmpty == true, let refused {
                    chat.conversations[chatID]?.draft = draft?.text ?? (refused.parts.contains { $0["ref"] != nil } ? "" : refused.text)
                    chat.conversations[chatID]?.references = draft?.references ?? []
                }
                if restoreDraftOnFailure, chat.conversations[chatID]?.pictures.isEmpty == true, let refused {
                    chat.conversations[chatID]?.pictures = refused.pictures
                }
                chat.conversations[chatID]?.note = "\(error)"
            }
        }
    }

    func retryChat() {
        guard let question = unansweredChatMessage else { return }
        sendChat(question.parts)
    }

    func stopChat(from event: NSEvent? = nil) {
        if let event, [.leftMouseDown, .leftMouseUp].contains(event.type), event.clickCount > 1 { return }
        guard let engine, chat.visibleTurn?.stopping == false else { return }
        chat.turn?.stopping = true
        Task { _ = try? await engine.call("chat.cancel") }
    }

    static func usedHistory(_ tools: [ChatTool]) -> Bool {
        tools.contains { $0.name == "history" && $0.applied == true }
    }

    func canUndoChatAnswer(_ edits: [ChatEdit]) -> Bool {
        !edits.isEmpty && edits.allSatisfy { $0.shown && $0.sequence == activeSequenceID }
            && edits.last?.revisionAfter == editRevision && canUndo
    }

    func chatAnswerElsewhere(_ edits: [ChatEdit]) -> String? {
        edits.first { $0.sequence != activeSequenceID }.map { sequenceName($0.sequence) }
    }

    func undoChatAnswer(_ edits: [ChatEdit], from event: NSEvent? = nil) {
        let sequence = activeSequenceID
        if let event, [.leftMouseDown, .leftMouseUp].contains(event.type), event.clickCount > 1 { return }
        guard let engine, !chat.undoingAnswer, canUndoChatAnswer(edits), canEditTimeline,
              let revision = edits.last?.revisionAfter else { return }
        chat.undoingAnswer = true
        Task {
            defer { chat.undoingAnswer = false }
            guard await beginBrollMutation(engine, duringPreparation: true) else { return }
            defer { endBrollMutation(engine) }
            do {
                let result = try await engine.call("edits.undo_steps",
                                                   ["op_ids": edits.map(\.opId), "expected_revision": revision, "sequence": sequence],
                                                   as: EditResult.self)
                guard self.engine === engine else { return }
                await applyEditResult(result)
            } catch { if self.engine === engine { chat.note = "\(error)" } }
        }
    }

    func newChat() {
        guard let engine, canStartNewChat else { return }
        let selection = UUID()
        chat.selectionToken = selection
        chat.clearing = true
        chat.note = nil
        Task {
            defer { if self.engine === engine { chat.clearing = false } }
            do {
                let data = try await engine.call("chat.clear")
                guard self.engine === engine, chat.selectionToken == selection else { return }
                if chat.draft.trimmingCharacters(in: .whitespacesAndNewlines) == "/clear" { chat.draft = "" }
                adoptChatList(data)
            } catch { if self.engine === engine { chat.note = "\(error)" } }
        }
    }

    func compactChat() {
        guard let engine, !chat.unsupported, !chat.engineStopped else { return }
        if let blocker = shortsBuildBlocker { chat.note = blocker; return }
        guard chat.turn == nil else { chat.note = "The chat is still answering"; return }
        guard chat.jobsRunning.isEmpty else { chat.note = "Wait for the job card to finish."; return }
        let chatID = chat.currentID
        let token = "local-" + UUID().uuidString
        chat.note = nil
        chat.turnChatID = chatID
        chat.turn = ChatTurn(token: token, compacting: true)
        var params = chatChoice.model.isEmpty ? [:] : chatProviderParams()
        if !chatID.isEmpty { params["chat_id"] = chatID }
        Task {
            do {
                let data = try await engine.call("chat.compact", params)
                guard self.engine === engine else { return }
                let reply = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                if chat.turn?.token == token { chat.turn?.id = reply?["turn_id"] as? String }
                chat.conversations[chatID, default: ChatConversation()].draft = ""
            } catch {
                guard self.engine === engine else { return }
                if chat.turn?.token == token { chat.turn = nil }
                chat.conversations[chatID, default: ChatConversation()].note = "\(error)"
            }
        }
    }

    func receiveChatEvent(_ data: Data) {
        guard let event = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = event["turn_id"] as? String,
              chat.turn.map({ $0.id == nil || $0.id == id }) == true else { return }
        let chatID = chat.turnChatID
        guard chatID.isEmpty || (event["chat_id"] as? String ?? chatID) == chatID else { return }
        chat.turn?.id = id
        switch event["type"] as? String {
        case "tool":
            if let tool = ChatTool(event) { chat.turn?.tools.append(tool) }
            if let edit = ChatEdit(event["edit"]) { chat.turn?.edits.append(edit) }
        case "request": answerChatRequest(event)
        case "lexicon": adoptLexiconChange(vocabulary: event["vocabulary"] as? String ?? "")
        case "delta": chat.turn?.text += event["text"] as? String ?? ""
        case "usage":
            if let tokens = event["input_tokens"] as? Int, tokens >= 0 {
                chat.turn?.usage = ChatContext(tokens: tokens, window: event["window"] as? Int, provider: nil, model: nil)
            }
        case "compacting": chat.turn?.compacting = event["done"] as? Bool == false
        case "action":
            if let seconds = event["seek_s"] as? Double { seek(toSeconds: seconds) }
            if let ids = event["select_clip_ids"] as? [String] { setClipSelection(Set(ids), primary: ids.first) }
            if let start = event["play_s"] as? Double { playStretch(from: start, to: event["play_to_s"] as? Double) }
            if event["stop"] as? Bool == true { pausePlayback() }
            if let start = event["fit_start_s"] as? Double, let end = event["fit_end_s"] as? Double, let timeline {
                timelineZoom.show(startS: start, endS: end, totalSeconds: timeline.totalSeconds)
            }
        case "done":
            chat.completedTurns.insert(id)
            chat.turn = nil
            if let context = ChatContext(event["context"]) {
                chat.conversations[chatID, default: ChatConversation()].context = context
            }
            let message = (event["message"] as? [String: Any]).flatMap(ChatMessage.init)
            if let message, !chat.conversations[chatID, default: ChatConversation()].messages.contains(where: { $0.id == message.id }) {
                chat.conversations[chatID, default: ChatConversation()].messages.append(message)
            }
            if let message, message.status == "done", let job = message.job, job.start, ChatJob.graphicsRuns.contains(job.kind),
               chat.currentID == chatID {
                Task { await runChatJob(message, chatID: chatID) }
            }
            let warning = event["warning"] as? String
            if let warning {
                chat.conversations[chatID, default: ChatConversation()].note = warning
            }
            if event["compacted"] as? Bool == true || (message == nil && warning == nil) {
                Task { await refreshChat() }
            }
        default: break
        }
    }
}

final class ChatTextView: NSTextView {
    var onSend: () -> Void = {}
    var onResize: () -> Void = {}
    var onPictures: (NSPasteboard) -> Bool = { _ in false }
    var wantsFocus = false

    override func paste(_ sender: Any?) {
        if !onPictures(.general) { super.paste(sender) }
    }

    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        ChatPaste.accepts(sender.draggingPasteboard) ? .copy : super.draggingEntered(sender)
    }

    override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation {
        ChatPaste.accepts(sender.draggingPasteboard) ? .copy : super.draggingUpdated(sender)
    }

    override func prepareForDragOperation(_ sender: NSDraggingInfo) -> Bool {
        ChatPaste.accepts(sender.draggingPasteboard) || super.prepareForDragOperation(sender)
    }

    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        onPictures(sender.draggingPasteboard) || super.performDragOperation(sender)
    }

    override func keyDown(with event: NSEvent) {
        let flags = event.modifierFlags.intersection([.command, .control, .option, .shift])
        if event.keyCode == 36, !hasMarkedText(), flags.isEmpty || flags == .command {
            onSend()
            return
        }
        super.keyDown(with: event)
    }

    override func setFrameSize(_ newSize: NSSize) {
        let widthChanged = newSize.width != frame.width
        super.setFrameSize(newSize)
        if widthChanged { onResize() }
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        takeFocus()
    }

    func takeFocus() {
        guard wantsFocus, let window else { return }
        wantsFocus = false
        window.makeFirstResponder(self)
    }
}

struct ChatInput: NSViewRepresentable {
    @Binding var text: String
    @Binding var height: CGFloat
    @Binding var focus: Bool
    let tokens: [String]
    let onTyped: (String, Int) -> Void
    let onSend: () -> Void
    var onPictures: (NSPasteboard) -> Bool = { _ in false }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        let unbounded = CGFloat.greatestFiniteMagnitude
        let view = ChatTextView(frame: .zero)
        view.delegate = context.coordinator
        view.font = .systemFont(ofSize: 13)
        view.textColor = .textColor
        view.drawsBackground = false
        view.isRichText = false
        view.registerForDraggedTypes(view.registeredDraggedTypes + ChatPaste.imageTypes + [.fileURL])
        view.allowsUndo = true
        view.minSize = .zero
        view.maxSize = NSSize(width: unbounded, height: unbounded)
        view.isVerticallyResizable = true
        view.isHorizontallyResizable = false
        view.autoresizingMask = [.width]
        view.textContainerInset = .zero
        view.textContainer?.lineFragmentPadding = 0
        view.textContainer?.containerSize = NSSize(width: 0, height: unbounded)
        view.textContainer?.widthTracksTextView = true
        view.setAccessibilityLabel("Message")
        view.onResize = { [weak view, weak coordinator = context.coordinator] in
            if let view { coordinator?.measure(view) }
        }
        scroll.documentView = view
        return scroll
    }

    func updateNSView(_ scroll: NSScrollView, context: Context) {
        guard let view = scroll.documentView as? ChatTextView else { return }
        context.coordinator.parent = self
        view.onSend = onSend
        view.onPictures = onPictures
        if view.string != text {
            view.string = text
            context.coordinator.undo.removeAllActions()
            context.coordinator.measure(view)
        }
        context.coordinator.tint(view)
        if focus {
            view.wantsFocus = true
            DispatchQueue.main.async {
                focus = false
                view.takeFocus()
            }
        }
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: ChatInput
        let undo = UndoManager()

        init(_ parent: ChatInput) { self.parent = parent }

        func undoManager(for view: NSTextView) -> UndoManager? { undo }

        func textDidChange(_ notification: Notification) {
            guard let view = notification.object as? NSTextView else { return }
            parent.text = view.string
            measure(view)
            parent.onTyped(view.string, view.selectedRange().location)
        }

        func tint(_ view: NSTextView) {
            guard let layout = view.layoutManager else { return }
            layout.removeTemporaryAttribute(.foregroundColor,
                                            forCharacterRange: NSRange(location: 0, length: (view.string as NSString).length))
            for (range, _) in AppModel.chatTokens(in: view.string, of: parent.tokens) {
                layout.addTemporaryAttribute(.foregroundColor, value: NSColor(GC.warn), forCharacterRange: range)
            }
        }

        func measure(_ view: NSTextView) {
            guard let container = view.textContainer, let layout = view.layoutManager, let font = view.font else { return }
            layout.ensureLayout(for: container)
            let line = layout.defaultLineHeight(for: font)
            let height = min(max(layout.usedRect(for: container).height, line), line * 6)
            if abs(parent.height - height) > 0.5 {
                DispatchQueue.main.async { self.parent.height = height }
            }
        }
    }
}

struct ChatFlow: Layout {
    var spacing: CGFloat = 4

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        rows(subviews, width: proposal.width ?? .infinity).size
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        for (subview, point) in zip(subviews, rows(subviews, width: bounds.width).points) {
            subview.place(at: CGPoint(x: bounds.minX + point.x, y: bounds.minY + point.y),
                          proposal: ProposedViewSize(width: bounds.width, height: nil))
        }
    }

    private func rows(_ subviews: Subviews, width: CGFloat) -> (points: [CGPoint], size: CGSize) {
        var points: [CGPoint] = [], x: CGFloat = 0, y: CGFloat = 0, row: CGFloat = 0, widest: CGFloat = 0
        for subview in subviews {
            let size = subview.sizeThatFits(ProposedViewSize(width: width, height: nil))
            if x > 0, x + size.width > width { x = 0; y += row + spacing; row = 0 }
            points.append(CGPoint(x: x, y: y))
            x += size.width + spacing
            row = max(row, size.height)
            widest = max(widest, x - spacing)
        }
        return (points, CGSize(width: widest, height: y + row))
    }
}

struct ChatPanel: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject var chat: ChatState
    @ObservedObject private var settings = AppSettings.shared
    @State private var inputHeight: CGFloat = 16
    @State private var openedSummaries: Set<String> = []
    @State private var quickLook: URL?

    var body: some View {
        VStack(spacing: 0) {
            header
            ZStack {
                if chat.messages.isEmpty && chat.visibleTurn == nil { empty } else { list }
            }
            .safeAreaInset(edge: .bottom, spacing: 0) { composer.background(GC.sideBg) }
        }
        .frame(width: 400)
        .frame(maxHeight: .infinity)
        .background(GC.sideBg)
        .overlay(alignment: .leading) { Rectangle().fill(GC.border).frame(width: 0.5) }
        .quickLookPreview($quickLook)
    }

    private var header: some View {
        let choice = model.chatChoice
        let modelLine = "\(choice.provider) · \(choice.model.isEmpty ? "no model" : choice.model)"
        return HStack(spacing: 10) {
            Image(systemName: "text.bubble").font(.system(size: 14)).foregroundColor(GC.accent)
                .frame(width: 26, height: 26)
                .background(RoundedRectangle(cornerRadius: 7).fill(GC.accent.opacity(0.18)))
            Menu {
                Text(modelLine)
                ForEach(chat.chats) { item in
                    let detail = chat.turn != nil && chat.turnChatID == item.id ? "Answering" : item.age
                    Button { model.switchChat(item.id) } label: {
                        HStack {
                            if item.id == chat.currentID { Image(systemName: "checkmark") }
                            Text("\(item.title) · \(detail)")
                        }
                    }
                }
            } label: {
                HStack(spacing: 5) {
                    Text(chat.title).font(.system(size: 14, weight: .semibold)).foregroundColor(GC.text)
                        .lineLimit(1).truncationMode(.tail)
                    Image(systemName: "chevron.down").font(.system(size: 9)).foregroundColor(GC.muted)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden)
            .accessibilityLabel("Choose chat: \(chat.title)")
            .help(modelLine)
            Button("New chat") { model.newChat() }
                .buttonStyle(.plain).font(.system(size: 12, weight: .medium)).foregroundColor(GC.text)
                .fixedSize()
                .help("Start a new conversation. Earlier messages stay readable and are not sent to the AI again.")
            Button { model.sidePanel = nil } label: {
                Image(systemName: "xmark").font(.system(size: 10, weight: .bold)).foregroundColor(GC.dim)
            }
            .buttonStyle(.plain).help("Hide the chat").accessibilityLabel("Hide chat")
        }
        .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 12)
        .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    private var empty: some View {
        VStack(alignment: .leading, spacing: 12) {
            let footage = model.has("talking_head") ? "the timeline, the transcripts, the script and the footage" : "the timeline and the media"
            Text("Ask about \(footage), or ask for a change to the timeline. Every change is one Undo.")
                .font(.system(size: 13)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            VStack(alignment: .leading, spacing: 6) {
                ForEach(model.has("talking_head") ? AppModel.chatExamples : AppModel.plainChatExamples, id: \.self) { question in
                    Button { model.sendChat([["text": question]]) } label: {
                        Text(question).multilineTextAlignment(.leading).fixedSize(horizontal: false, vertical: true)
                    }
                    .buttonStyle(GCButtonStyle(variant: .sm))
                    .disabled(!model.canSendChat)
                }
            }
            Spacer(minLength: 0)
            note("lock", "Your messages, pasted pictures and the parts of the project the AI looks up go to your AI provider.")
        }
        .padding(.horizontal, 14).padding(.vertical, 16)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var list: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 16) {
                    let anchors = graphicsJobAnchors(chat.graphicsJobs, messages: chat.messages)
                    ForEach(chat.messages) { message in
                        row(message)
                        ForEach(anchors.byMessage[message.id] ?? []) { GraphicsJobRow(job: $0, model: model, chat: chat) }
                    }
                    ForEach(anchors.tail) { GraphicsJobRow(job: $0, model: model, chat: chat) }
                    if let turn = chat.visibleTurn { answering(turn) }
                    if chat.visibleTurn == nil, chat.lastTurnMessage?.role == "user" {
                        VStack(alignment: .leading, spacing: 6) {
                            note("info.circle", "No answer was saved for this message.")
                            tryAgain()
                        }
                    }
                    Color.clear.frame(height: 1).id("end")
                }
                .padding(.horizontal, 14).padding(.vertical, 16)
            }
            .onChange(of: chat.messages.count) { _ in proxy.scrollTo("end", anchor: .bottom) }
            .onChange(of: chat.visibleTurn?.text) { _ in proxy.scrollTo("end", anchor: .bottom) }
            .onChange(of: chat.currentID) { _ in proxy.scrollTo("end", anchor: .bottom) }
            .onAppear { proxy.scrollTo("end", anchor: .bottom) }
        }
    }

    @ViewBuilder private func row(_ message: ChatMessage) -> some View {
        switch message.role {
        case "summary":
            compacted(message)
        case "break":
            HStack(spacing: 8) {
                Rectangle().fill(GC.border).frame(height: 0.5)
                Text("New chat").font(.system(size: 11)).foregroundColor(GC.muted).fixedSize()
                Rectangle().fill(GC.border).frame(height: 0.5)
            }
        case "user":
            HStack(spacing: 0) {
                Spacer(minLength: 76)
                VStack(alignment: .trailing, spacing: 6) {
                    let pictures = message.pictures
                    if !pictures.isEmpty {
                        pastedRow(pictures, height: 72)
                            .frame(maxWidth: .infinity, alignment: .trailing)
                    }
                    if !message.text.isEmpty {
                        words(message)
                            .padding(.horizontal, 10).padding(.vertical, 6)
                            .background(RoundedRectangle(cornerRadius: 8).fill(GC.surface))
                            .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(GC.border2, lineWidth: 0.5))
                    }
                    gone(message)
                }
            }
        default:
            let history = AppModel.usedHistory(message.tools)
            let timelineChanged = !message.edits.isEmpty || history
            let lexiconChanged = message.tools.contains { $0.name == "set_lexicon" && $0.applied == true }
            VStack(alignment: .leading, spacing: 6) {
                activity(message.tools)
                if !message.edits.isEmpty {
                    change(message.edits, stopped: message.status != "done", history: history)
                }
                if !message.sceneChanges.isEmpty { sceneChanges(message.sceneChanges) }
                if !message.text.isEmpty { blocks(message) }
                if let ask = message.ask {
                    ChatQuestionView(ask: ask, message: message, model: model, blocker: model.chatChoiceBlocker(message))
                }
                if let job = message.job { ChatJobCard(job: job, message: message, chatID: chat.currentID, model: model, chat: chat) }
                if let failure = message.failure {
                    Label(failure.title, systemImage: "exclamationmark.triangle")
                        .font(.system(size: 13, weight: .medium)).foregroundColor(GC.text)
                        .fixedSize(horizontal: false, vertical: true)
                    if let detail = failure.detail {
                        Text(verbatim: detail).font(.system(size: 12)).foregroundColor(GC.muted)
                            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                            .padding(.leading, 22)
                    }
                    if failure.settings {
                        Button("Open Settings") { model.openSettings(.aiEditing) }
                            .buttonStyle(GCButtonStyle(variant: .sm)).padding(.leading, 22)
                    }
                }
                if let footer = message.footer {
                    Text(footer).font(.system(size: 11)).foregroundColor(GC.muted)
                }
                gone(message)
                if message.id == chat.lastTurnMessage?.id, model.unansweredChatMessage != nil {
                    if !timelineChanged, !lexiconChanged, message.ask == nil, message.job == nil, message.status == "cancelled", message.text.isEmpty {
                        note("info.circle", "No answer was saved for this message.")
                    }
                    tryAgain(timelineChanged ? "Ask again (changes the timeline again)" :
                             lexiconChanged ? "Ask again (may change the Lexicon again)" : "Try again")
                }
            }
        }
    }

    private func activity(_ tools: [ChatTool]) -> some View {
        ForEach(Array(tools.enumerated()), id: \.offset) { _, tool in
            HStack(spacing: 6) {
                Image(systemName: tool.symbol).font(.system(size: 10))
                Text(tool.line).lineLimit(1).truncationMode(.middle)
            }
            .font(.system(size: 12)).foregroundColor(GC.muted)
        }
    }

    static func unbroken(_ details: [String]) -> String {
        details.map { part in
            part.first?.isNumber != true ? part : part.components(separatedBy: ", ")
                .map { $0.replacingOccurrences(of: " ", with: "\u{00A0}") }.joined(separator: ", ")
        }.joined(separator: "\u{00A0}· ")
    }

    private func sceneChanges(_ changes: [ChatSceneChange]) -> some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: "timeline.selection").font(.system(size: 12)).foregroundColor(GC.muted)
                .frame(width: 16, height: 26)
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(changes.enumerated()), id: \.offset) { _, change in
                    VStack(alignment: .leading, spacing: 1) {
                        Text(verbatim: change.summary).font(.system(size: 13)).foregroundColor(GC.text).lineSpacing(2)
                            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true).padding(.top, 4)
                        ForEach(Array(change.details.enumerated()), id: \.offset) { index, line in
                            Text(verbatim: line).font(.system(size: 12))
                                .foregroundColor(index == change.details.count - 1 ? GC.dim : GC.muted)
                                .monospacedDigit().fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
        .padding(EdgeInsets(top: 6, leading: 9, bottom: 7, trailing: 7))
        .background(RoundedRectangle(cornerRadius: 8).fill(GC.surface))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(GC.border2, lineWidth: 0.5))
    }

    private func change(_ edits: [ChatEdit], stopped: Bool, history: Bool) -> some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: stopped ? "exclamationmark.triangle" : "timeline.selection")
                .font(.system(size: 12)).foregroundColor(stopped ? GC.text : GC.muted)
                .frame(width: 16, height: 26)
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(edits.enumerated()), id: \.offset) { index, edit in
                    VStack(alignment: .leading, spacing: 1) {
                        HStack(alignment: .top, spacing: 6) {
                            (stopped && index == 0
                             ? Text("The timeline was changed: ").fontWeight(.semibold) + Text(verbatim: edit.summary)
                             : Text(verbatim: edit.summary))
                                .font(.system(size: 13)).foregroundColor(GC.text).lineSpacing(2)
                                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                                .padding(.top, 4)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            if index == 0 && !history && model.canUndoChatAnswer(edits) {
                                Button("Undo") { model.undoChatAnswer(edits, from: NSApp.currentEvent) }
                                    .buttonStyle(GCButtonStyle(variant: .sm))
                                    .disabled(!model.canEditTimeline)
                                    .help("Take back every change of this answer. Each change is also one step for Command-Z.")
                            } else if index == 0 && !history, let elsewhere = model.chatAnswerElsewhere(edits) {
                                Text("Made in “\(elsewhere)”").font(.system(size: 12)).foregroundColor(GC.dim)
                                    .padding(.top, 4)
                                    .help("Open that sequence to undo this answer.")
                            }
                        }
                        if !edit.details.isEmpty {
                            Text(verbatim: Self.unbroken(edit.details)).font(.system(size: 12)).foregroundColor(GC.muted)
                                .monospacedDigit().fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
            }
        }
        .padding(EdgeInsets(top: 6, leading: 9, bottom: 7, trailing: 7))
        .background(RoundedRectangle(cornerRadius: 8).fill(GC.surface))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(GC.border2, lineWidth: 0.5))
    }

    private func answer(_ text: String) -> some View {
        Text(Self.styled(text, markdown: true)).font(.system(size: 13)).foregroundColor(GC.text).lineSpacing(3)
            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
    }

    static func styled(_ text: String, markdown: Bool) -> AttributedString {
        var shown = markdown
            ? (try? AttributedString(markdown: text, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)))
                ?? AttributedString(text)
            : AttributedString(text)
        shown.link = nil
        return shown
    }

    static func chipLabel(_ label: String) -> String { "\u{2009}\(label)\u{2009}" }

    static func rich(_ message: ChatMessage, gone: [String: String]) -> AttributedString {
        rich(message, items: message.parts.indices.map { ($0, nil) }, gone: gone)
    }

    static func rich(_ message: ChatMessage, items: [(index: Int, text: String?)], gone: [String: String]) -> AttributedString {
        func mark(_ index: Int) -> String { String(UnicodeScalar(0xE000 + index).map(Character.init) ?? " ") }
        let marked = items.map { index, text in
            let part = message.parts[index]
            return text ?? (part["text"] as? String) ?? (part["label"] is String ? mark(index) : "")
        }.joined()
        var shown = styled(marked, markdown: message.role != "user")
        for (index, text) in items {
            guard text == nil, let label = message.parts[index]["label"] as? String,
                  let range = shown.range(of: mark(index)) else { continue }
            let lost = gone["\(message.id)/\(index)"] != nil
            var chip = AttributedString(chipLabel(label))
            chip.font = .system(size: 11, weight: .medium, design: .monospaced)
            chip.foregroundColor = lost ? GC.muted : GC.warn
            chip.backgroundColor = lost ? GC.track : GC.warn.opacity(0.16)
            chip.link = URL(string: "graycut-chip:\(index)")
            shown.replaceSubrange(range, with: chip)
        }
        return shown
    }

    @ViewBuilder private func blocks(_ message: ChatMessage) -> some View {
        let blocks = ChatPictures.blocks(message)
        ForEach(blocks.indices, id: \.self) { index in
            switch blocks[index] {
            case .text(let items):
                words(message, text: Self.rich(message, items: items, gone: chat.gone))
            case .pictures(let targets):
                ChatPictureStrip(targets: targets, model: model)
            }
        }
    }

    private func words(_ message: ChatMessage, text: AttributedString? = nil) -> some View {
        Text(text ?? Self.rich(message, gone: chat.gone)).font(.system(size: 13)).foregroundColor(GC.text)
            .lineSpacing(message.role == "user" ? 0 : 3)
            .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            .environment(\.openURL, OpenURLAction { url in
                if url.scheme == "graycut-chip", let index = Int(url.absoluteString.dropFirst("graycut-chip:".count)) {
                    model.openChatReference(message, index)
                }
                return .handled
            })
    }

    @ViewBuilder private func gone(_ message: ChatMessage) -> some View {
        let lines = message.parts.indices.compactMap { chat.gone["\(message.id)/\($0)"] }
        ForEach(Array(lines.enumerated()).filter { lines.firstIndex(of: $0.element) == $0.offset }.map(\.element), id: \.self) {
            note("info.circle", $0)
        }
    }

    private func compacted(_ message: ChatMessage) -> some View {
        let opened = openedSummaries.contains(message.id)
        return VStack(alignment: .leading, spacing: 10) {
            Button {
                if opened { openedSummaries.remove(message.id) } else { openedSummaries.insert(message.id) }
            } label: {
                HStack(spacing: 8) {
                    Rectangle().fill(GC.border).frame(height: 0.5)
                    Text("Compacted · \(message.messageCount) messages").fixedSize()
                    Image(systemName: opened ? "chevron.down" : "chevron.right")
                    Rectangle().fill(GC.border).frame(height: 0.5)
                }
                .font(.system(size: 11)).foregroundColor(GC.muted)
            }
            .buttonStyle(.plain)
            if opened {
                VStack(alignment: .leading, spacing: 8) {
                    Text("Summary sent to the AI").font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text)
                    Text(verbatim: message.text).font(.system(size: 12)).foregroundColor(GC.text2).textSelection(.enabled)
                    Text("\(message.summaryModel) · \(message.text.split(whereSeparator: \.isWhitespace).count) words")
                        .font(.system(size: 11)).foregroundColor(GC.muted)
                }
                .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 8).fill(GC.surface))
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(GC.border2, lineWidth: 0.5))
            }
        }
    }

    private var pills: some View {
        ChatFlow {
            ForEach(model.chatDraftReferences) { reference in
                HStack(spacing: 4) {
                    Text(reference.label).lineLimit(1).truncationMode(.middle)
                    Button { model.removeChatReference(reference.token, from: NSApp.currentEvent) } label: {
                        Image(systemName: "xmark").font(.system(size: 7, weight: .bold))
                    }
                    .buttonStyle(.plain).accessibilityLabel("Remove \(reference.label)")
                }
                .font(.system(size: 11, weight: .medium, design: .monospaced)).foregroundColor(GC.warn)
                .padding(EdgeInsets(top: 1, leading: 5, bottom: 1, trailing: 3))
                .background(RoundedRectangle(cornerRadius: 4).fill(GC.warn.opacity(0.16)))
                .help(reference.token)
            }
        }
    }

    private var plus: some View {
        Menu {
            Button("Playhead") { model.addToChat(.point(at: max(0, model.playheadS), clipId: nil)) }
            Button("Selected clips") { model.addToChat(model.chatSelectionTarget) }
                .disabled(model.selectedClipIDs.isEmpty)
        } label: {
            Image(systemName: "plus")
        }
        .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
        .frame(width: 22, height: 22)
        .background(RoundedRectangle(cornerRadius: 5).fill(GC.btnBg))
        .overlay(RoundedRectangle(cornerRadius: 5).strokeBorder(GC.btnBorder, lineWidth: 1))
        .disabled(model.chatBlocker != nil)
        .help("Add the playhead or the selected clips to the message")
        .accessibilityLabel("Add to Chat")
    }

    private func answering(_ turn: ChatTurn) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            activity(turn.tools)
            if !turn.edits.isEmpty { change(turn.edits, stopped: false, history: AppModel.usedHistory(turn.tools)) }
            if !turn.text.isEmpty {
                let pieces = ChatPictures.pieces(turn.text)
                ForEach(pieces.indices, id: \.self) { index in
                    switch pieces[index] {
                    case .text(let text): answer(text)
                    case .pictures(let targets): ChatPictureStrip(targets: targets, model: model)
                    }
                }
            }
            HStack(spacing: 6) {
                ProgressView().controlSize(.mini)
                Text(turn.stopping ? "Stopping…" : turn.compacting ? "Compacting…" : "Answering…").font(.system(size: 12)).foregroundColor(GC.muted)
            }
        }
    }

    private func tryAgain(_ title: LocalizedStringKey = "Try again") -> some View {
        Button(title) { model.retryChat() }
            .buttonStyle(GCButtonStyle(variant: .sm))
            .disabled(!model.canSendChat)
            .padding(.leading, 22)
    }

    private func note(_ symbol: String, _ text: String) -> some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: symbol).font(.system(size: 11)).padding(.top, 1)
            if text == AppModel.chatCommands {
                (Text("Commands: ") + Text("/clear").font(.system(size: 11, design: .monospaced))
                 + Text(" starts a new chat · ") + Text("/compact").font(.system(size: 11, design: .monospaced))
                 + Text(" sums up this chat so far")).fixedSize(horizontal: false, vertical: true)
            } else {
                Text(text).fixedSize(horizontal: false, vertical: true)
            }
        }
        .font(.system(size: 12)).foregroundColor(GC.muted)
    }

    private func pastedRow(_ pictures: [ChatPicture], height: CGFloat, removable: Bool = false) -> some View {
        ChatFlow(spacing: 6) {
            ForEach(pictures.indices, id: \.self) { index in
                let picture = pictures[index]
                let url = model.chatPictureURL(picture)
                ChatPictureThumb(url: url, height: height, onOpen: { quickLook = url },
                                 onRemove: removable ? { model.removeChatPicture(picture.hash) } : nil)
            }
        }
    }

    private var composer: some View {
        VStack(alignment: .leading, spacing: 6) {
            ChatContextBar(chat: chat, choice: model.chatChoice)
            VStack(alignment: .leading, spacing: 7) {
                if !model.chatDraftReferences.isEmpty { pills }
                if !chat.pictures.isEmpty { pastedRow(chat.pictures, height: 44, removable: true) }
                ChatInput(text: $chat.draft, height: $inputHeight, focus: $chat.focusRequested,
                          tokens: chat.references.map(\.token), onTyped: { model.chatTyped($0, cursor: $1) },
                          onSend: { model.sendChatDraft() }, onPictures: { model.pasteChatPictures(from: $0) })
                    .frame(height: inputHeight)
                    .overlay(alignment: .topLeading) {
                        if chat.draft.isEmpty {
                            Text("Ask about this project").font(.system(size: 13)).foregroundColor(GC.muted)
                                .allowsHitTesting(false)
                        }
                    }
                HStack(spacing: 6) {
                    plus
                    ChatModelPicker(chat: chat)
                    Spacer()
                    sendButton
                }
            }
            .padding(EdgeInsets(top: 8, leading: 10, bottom: 7, trailing: 8))
            .gcInset(radius: 8)
            HStack(spacing: 6) {
                if let reason = model.chatBlocker ?? chat.note {
                    note("info.circle", reason)
                    Spacer(minLength: 0)
                    if reason == AppModel.anotherChatAnswering {
                        Button("Open it") { model.switchChat(chat.turnChatID) }
                            .buttonStyle(.plain).foregroundColor(GC.accent)
                    } else if model.chatChoice.model.isEmpty, model.chatBlocker == reason {
                        Button("Open Settings") { model.openSettings(.aiEditing) }
                            .buttonStyle(GCButtonStyle(variant: .sm))
                    }
                }
            }
            .frame(minHeight: 22)
        }
        .padding(EdgeInsets(top: 10, leading: 12, bottom: 8, trailing: 12))
        .overlay(alignment: .top) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    @ViewBuilder private var sendButton: some View {
        if let turn = chat.visibleTurn {
            Button(turn.stopping ? "Stopping…" : "Stop") { model.stopChat(from: NSApp.currentEvent) }
                .buttonStyle(GCButtonStyle(variant: .sm))
                .disabled(turn.stopping)
        } else {
            let ready = model.canSendChat && (!chat.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !chat.pictures.isEmpty)
            Button { model.sendChatDraft() } label: {
                Text("Send").font(.system(size: 13, weight: .medium)).foregroundColor(GC.onAccent)
                    .padding(.vertical, 5).padding(.horizontal, 12)
                    .background(RoundedRectangle(cornerRadius: 6).fill(GC.accent))
                    .opacity(ready ? 1 : 0.45)
            }
            .buttonStyle(.plain)
            .disabled(!ready)
        }
    }
}
