import CoreFoundation
import SwiftUI

struct ChatJob: Equatable {
    let kind: String
    let revision: Int
    let sectionId: String?
    let note: String?
    let sectionIds: [String]
    let clipIds: [String]
    let assetIds: [String]
    let mediaIds: [String]
    let state: String?
    let text: String?
    let sceneId: String?
    let folder: String?
    let sequence: String
    let start: Bool
    static let graphicsRuns: Set = ["render_graphics", "generate_graphics"]

    init?(_ json: Any?) {
        guard let fields = json as? [String: Any], let kind = fields["kind"] as? String,
              let number = fields["revision"] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              !["d", "f"].contains(String(cString: number.objCType)), let revision = fields["revision"] as? Int else { return nil }
        self.kind = kind
        self.revision = revision
        sectionId = fields["section_id"] as? String
        note = fields["note"] as? String
        sectionIds = fields["section_ids"] as? [String] ?? []
        clipIds = fields["clip_ids"] as? [String] ?? []
        assetIds = fields["asset_ids"] as? [String] ?? []
        mediaIds = fields["media_ids"] as? [String] ?? []
        state = fields["state"] as? String
        text = fields["text"] as? String
        sceneId = fields["scene_id"] as? String
        folder = fields["folder"] as? String
        sequence = fields["sequence"] as? String ?? MainSequence.id
        start = fields["start"] as? Bool ?? false
        if fields["state"] != nil, !["started", "done", "failed"].contains(state ?? "") { return nil }
        if fields["text"] != nil, !Self.hasText(text, limit: 300) { return nil }
        switch kind {
        case "redo_section":
            guard let sectionId, !sectionId.isEmpty, Self.hasText(note, limit: 2000) else { return nil }
        case "add_zooms":
            guard (fields["section_ids"] == nil) != (fields["clip_ids"] == nil),
                  Self.validIDs(sectionIds.isEmpty ? clipIds : sectionIds, limit: 50) else { return nil }
        case "footage_map":
            guard Self.validIDs(assetIds, limit: 20), Self.validIDs(mediaIds, limit: 20),
                  mediaIds.count == assetIds.count else { return nil }
        case "render_graphics":
            if fields["scene_id"] != nil {
                guard let sceneId, !sceneId.isEmpty else { return nil }
            }
        case "export_xml", "reprocess", "generate_graphics": break
        default: return nil
        }
    }

    private static func hasText(_ value: String?, limit: Int) -> Bool {
        guard let value else { return false }
        return !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && value.unicodeScalars.count <= limit
    }

    private static func validIDs(_ ids: [String], limit: Int) -> Bool {
        !ids.isEmpty && ids.count <= limit && ids.allSatisfy { !$0.isEmpty } && Set(ids).count == ids.count
    }

    static func phase(_ job: ChatJob, revision: Int, running: Bool, sequence: String = MainSequence.id) -> ChatJobPhase {
        if running { return .running }
        switch job.state {
        case "done": return .done(job.text ?? "Finished.")
        case "failed": return .failed(job.text ?? "Failed.")
        case "started": return .failed("Started. No result was recorded.")
        default: return job.sequence != sequence ? .elsewhere : revision == job.revision ? .ready : .dead
        }
    }
}

enum ChatJobPhase: Equatable {
    case ready, running, done(String), failed(String), dead, elsewhere
}

struct ChatJobOutcome: Equatable {
    let ok: Bool
    let text: String

    static func coverage(_ reply: CoverageReply?, title: String) -> ChatJobOutcome {
        guard let failed = reply?.failed, let first = failed.first else {
            return ChatJobOutcome(ok: true, text: title)
        }
        let completed = reply?.results?.contains { $0.error == nil } == true
        let failure = "\(failed.count) \(failed.count == 1 ? "section failed" : "sections failed"): \(first.error)"
        return ChatJobOutcome(ok: completed, text: completed ? "\(title). \(failure)" : failure)
    }

    static func export(_ result: AppModel.ExportResult?, file: String) -> ChatJobOutcome {
        switch result {
        case .finished(let written, let notExported):
            if let refusal = notExported[.xml] { return ChatJobOutcome(ok: false, text: refusal) }
            if !written.isEmpty { return ChatJobOutcome(ok: true, text: "Saved \(file).") }
        case .canceled: return ChatJobOutcome(ok: false, text: "Cancelled.")
        case .failed(let text): return ChatJobOutcome(ok: false, text: text)
        default: break
        }
        return ChatJobOutcome(ok: false, text: "The export did not finish.")
    }
}

func chatGraphicsProgress(_ run: GraphicsRun, now: Date) -> (line: String, fraction: Double?) {
    ("\(run.stageLine ?? run.title) · \(AppModel.clock(now.timeIntervalSince(run.startedAt))) elapsed", run.fraction)
}

extension View {
    func chatCardStyle(dimmed: Bool) -> some View {
        font(.system(size: 12))
            .padding(10).frame(maxWidth: 420, alignment: .leading)
            .background(GC.surface, in: RoundedRectangle(cornerRadius: 6))
            .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(GC.border2, lineWidth: 0.5))
            .opacity(dimmed ? 0.45 : 1)
    }
}

struct ChatJobCard: View {
    let job: ChatJob
    let message: ChatMessage
    let chatID: String
    @ObservedObject var model: AppModel
    @ObservedObject var chat: ChatState

    private var title: String { job.kind == "render_graphics" && job.sceneId == nil ? "Render All" : AppModel.chatJobTitle(job.kind) }
    private var phase: ChatJobPhase {
        ChatJob.phase(job, revision: model.editRevision, running: chat.jobsRunning.contains(message.id), sequence: model.activeSequenceID)
    }
    private var symbol: String {
        switch job.kind {
        case "redo_section": return "arrow.clockwise"
        case "add_zooms": return "plus.magnifyingglass"
        case "footage_map": return "map"
        case "export_xml": return "square.and.arrow.up"
        case "render_graphics", "generate_graphics": return "play.rectangle"
        default: return "waveform"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Image(systemName: symbol).font(.system(size: 13)).foregroundStyle(GC.muted)
                    .accessibilityHidden(true)
                Text(title).font(.system(size: 13, weight: .semibold)).foregroundStyle(GC.text)
                Spacer()
                switch phase {
                case .ready:
                    let live = model.chatJobLive(message)
                    Button("Run") { Task { await model.runChatJob(message, chatID: chatID) } }
                        .buttonStyle(.borderedProminent).controlSize(.small).tint(GC.accent)
                        .disabled(!live)
                        .help(live ? "Start this job now" : unavailable)
                        .accessibilityLabel("Run \(title)")
                case .running:
                    if let run = graphicsRun, !run.isWorking {
                        ForEach(model.graphicsButtons(run), id: \.0) { title, press in
                            Button(title, action: press).buttonStyle(.bordered).controlSize(.small)
                        }
                    } else {
                        ProgressView().controlSize(.small).accessibilityHidden(true)
                        Text("Running…").font(.system(size: 12)).foregroundStyle(GC.muted)
                        if let run = graphicsRun, run.state != .placing {
                            Button("Stop") { model.cancelGraphicsRun() }.buttonStyle(.bordered).controlSize(.small)
                        }
                    }
                default: EmptyView()
                }
            }
            Text(model.chatJobTarget(job, messageID: message.id)).font(.system(size: 12)).foregroundStyle(GC.text2)
                .lineLimit(3).fixedSize(horizontal: false, vertical: true)
            if phase == .running, let run = graphicsRun {
                if run.isWorking {
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        let progress = chatGraphicsProgress(run, now: context.date)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(progress.line).font(.system(size: 12)).foregroundStyle(GC.text2)
                            if let fraction = progress.fraction { GraphicsBar(fraction: fraction) }
                        }
                    }
                } else {
                    Text(run.title).font(.system(size: 12, weight: .semibold)).foregroundStyle(GC.text)
                    if let subtitle = run.subtitle {
                        Text(subtitle).font(.system(size: 12)).foregroundStyle(GC.text2).fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            if let note = job.note, job.kind == "redo_section" {
                Text("Note: \"\(note)\"").font(.system(size: 12)).foregroundStyle(GC.muted)
                    .lineLimit(4).fixedSize(horizontal: false, vertical: true)
            }
            switch phase {
            case .done(let text):
                Label { Text(text).foregroundStyle(GC.text) } icon: {
                    Image(systemName: "checkmark.circle.fill").foregroundStyle(GC.coverage)
                }
            case .failed(let text):
                Label(text, systemImage: "exclamationmark.triangle.fill").foregroundStyle(GC.warn)
            case .dead:
                Text("The timeline changed since this was offered. Ask again to get a new button.").foregroundStyle(GC.muted)
            case .elsewhere:
                Text("Offered in sequence “\(model.sequenceName(job.sequence))”. Open it to run this.").foregroundStyle(GC.muted)
            default: EmptyView()
            }
            if let note = chat.jobNotes[message.id], phase != .dead, phase != .elsewhere {
                Label(note, systemImage: "exclamationmark.circle").foregroundStyle(GC.warn)
                    .lineLimit(1).help(note)
            }
        }
        .chatCardStyle(dimmed: phase == .dead || phase == .elsewhere)
        .task(id: message.id) {
            if job.kind == "reprocess", phase == .ready {
                await model.loadChatJobPreview(message.id)
            }
        }
    }

    private var graphicsRun: GraphicsRun? { model.chatCardRun(message.id) }

    private var unavailable: String {
        if message.id != chat.lastTurnMessage?.id { return "A newer message was sent." }
        return model.chatBlocker ?? "Wait until the answer is finished."
    }
}
