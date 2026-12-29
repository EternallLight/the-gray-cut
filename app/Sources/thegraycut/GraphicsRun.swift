import AppKit
import Foundation

enum GraphicsRunState: Equatable {
    case preparing(String)
    case rendering(finished: Int, toRender: Int, reused: Int, segments: Int, lastFile: String?)
    case waiting
    case ready
    case placing
    case couldNotPlace(String)
    case failed(message: String, detail: [String], showLog: Bool)
}

struct GenerateProgress: Equatable {
    enum Stage: Int, CaseIterable {
        case brief, preparing, building, previews, placing

        var title: String {
            ["Writing the brief", "Preparing", "Building scenes", "Making previews", "Placing on the timeline"][rawValue]
        }
    }

    var stage: Stage
    var built: Set<String> = []
    var total = 0
    var line: String?
    var refit: [String] = []
}

func graphicsRefitNote(_ scenes: [String]) -> String {
    "The voiceover of these scenes changed. Refit their beats and sound cues; keep the design: " + scenes.joined(separator: ", ") + "."
}

struct GraphicsRun: Equatable {
    var state: GraphicsRunState
    let startedAt: Date
    let log: URL
    var notes: [String] = []
    var only: String? = nil
    var draft = false
    var generate: GenerateProgress? = nil
    var isActive: Bool { if case .failed = state { return false } else { return true } }
    var building: Bool { isActive && generate?.stage == .building }
    static let narrationNote = "The narration changed during the render. Run again to re-align."

    var title: String {
        switch state {
        case .preparing(let text): return text
        case .rendering(let finished, let toRender, _, let segments, _):
            return "Rendering \(draft ? "drafts " : "")\(min(finished + 1, toRender)) of \(toRender)\(toRender == segments ? " (everything)" : "")"
        case .waiting: return "Waiting for the editor to be free…"
        case .ready: return "Graphics are ready"
        case .placing: return "Placing graphics…"
        case .couldNotPlace: return "Could not place the graphics"
        case .failed(let message, _, _): return message
        }
    }

    var subtitle: String? {
        switch state {
        case .rendering(_, _, let reused, _, let lastFile):
            let parts = [lastFile.map { "Finished \(Self.sceneTitle($0))" }, reused > 0 ? "\(reused) reused" : nil].compactMap { $0 }
            return parts.isEmpty ? nil : parts.joined(separator: " · ")
        case .ready:
            return notes.contains(Self.narrationNote)
                ? "The narration changed during the render, so the graphics may sit off their words. Place them anyway, or discard and render again."
                : "Placing them clears your redo steps."
        case .couldNotPlace(let reason): return reason
        case .failed(_, let detail, _): return detail.isEmpty ? nil : detail.joined(separator: "\n")
        default: return nil
        }
    }

    var stageLine: String? {
        guard let generate else { return nil }
        switch (generate.stage, state) {
        case (.building, _) where generate.total > 0:
            return "Building scenes · \(generate.built.count) of \(generate.total)"
        case (.previews, .rendering(let finished, let toRender, _, _, _)):
            return "Making previews · \(min(finished + 1, toRender)) of \(toRender)"
        default:
            return generate.stage.title
        }
    }

    static func sceneTitle(_ file: String) -> String {
        MediaBinView.scene(file)?.title ?? (file as NSString).deletingPathExtension.components(separatedBy: "__").last ?? file
    }
}

struct GraphicsStaged: Equatable {
    let staged: String
    let published: String
    let rendered: Int
    let reused: Int
}

struct GraphicsHelperEvent: Decodable {
    let event: String
    var step: String?
    var kind: String?
    var message: String?
    var detail: [String]?
    var toRender: Int?
    var reused: Int?
    var segments: Int?
    var rendered: Int?
    var file: String?
    var staged: String?
    var published: String?
    var note: String?
    var line: String?
    var built: [String]?
    var total: Int?
    var result: String?
    var report: String?
    var active: String?
}

struct GraphicsImportReply: Decodable {
    struct Counts: Decodable {
        let placed: Int
        let kept: Int
        let removed: Int
        let status: String
        var overwritten: Int?
        var reason: String?
        var note: String?
    }
    let motionGraphics: Counts
}

final class GraphicsHelper {
    private let process = Process()
    private let input = Pipe()

    init(command: [String], arguments: [String], onEvent: @escaping (GraphicsHelperEvent) -> Void,
         onExit: @escaping (Int32) -> Void) throws {
        let output = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = command + arguments
        process.currentDirectoryURL = URL(fileURLWithPath: EngineClient.defaultCwd())
        process.environment = EngineClient.processEnvironment()
        process.standardInput = input
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }
        try process.run()
        let process = self.process
        DispatchQueue.global().async {
            var buffer = Data()
            while true {
                let chunk = output.fileHandleForReading.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                while let newline = buffer.firstIndex(of: 0x0A) {
                    let line = buffer.subdata(in: buffer.startIndex..<newline)
                    buffer.removeSubrange(buffer.startIndex...newline)
                    if let event = try? EngineClient.decoder().decode(GraphicsHelperEvent.self, from: line) {
                        DispatchQueue.main.async { onEvent(event) }
                    }
                }
            }
            exited.wait()
            let code = process.terminationStatus
            DispatchQueue.main.async { onExit(code) }
        }
    }

    func send(_ line: String) { try? input.fileHandleForWriting.write(contentsOf: Data("\(line)\n".utf8)) }
    func terminate() { if process.isRunning { process.terminate() } }

    static func preflight(command: [String], folder: URL, plan: [String], extra: [String] = []) async -> GraphicsHelperEvent? {
        await withCheckedContinuation { continuation in
            var last: GraphicsHelperEvent?
            do {
                _ = try GraphicsHelper(command: command, arguments: ["--video-folder", folder.path, "--preflight"] + plan + extra,
                                       onEvent: { last = $0 }, onExit: { _ in continuation.resume(returning: last) })
            } catch { continuation.resume(returning: nil) }
        }
    }
}

extension AppModel {
    var graphicsRunBlocker: String? {
        if let reason = importMotionGraphicsBlocker { return reason }
        guard videoFolder != nil else { return "Link a video folder first." }
        if let layout = timeline?.trackLayout, let locked = layout.tracks.first(where: { track in
            track.locked && (["v3", "a2"].contains(track.id)
                || layout.clips.contains { $0.trackId == track.id && $0.policy == "motion_graphics" })
        }) {
            return "The track “\(locked.name)” is locked. Unlock it before aligning graphics."
        }
        return canEditTimeline && !writingBrief ? nil : "Wait for the current task to finish."
    }

    private var graphicsWorkFolder: URL? {
        defaultExportDir?.deletingLastPathComponent().appendingPathComponent("cache/graphics")
    }

    var generateBlocker: String? {
        if let blocker = graphicsRunBlocker { return blocker }
        if graphicsOperation != nil { return "The graphics records are being updated." }
        if videoFolderOnOldFlow {
            return "This video still uses visual-plan.md. Generate needs the motion-graphics brief: plan coverage again."
        }
        if !liveGraphicsJobIDs.isEmpty {
            return "A graphics fix is running or waiting for your answer in the chat. Generate when it ends."
        }
        return liveGraphics.state?.problems.first {
            $0.blocking && !["old-plan-format", "listing", "no-video", "other-video", "not-in-plan"].contains($0.kind)
        }?.message
    }

    var graphicsBuilding: Bool { graphicsRun?.building == true }

    @discardableResult
    func startGraphicsRun(all: Bool = false, only: String? = nil, draft: Bool = false) -> String? {
        assert(!all || only == nil)
        assert(!draft || (!all && only == nil))
        guard phase == .review else { return "Open the review first." }
        if let blocker = graphicsRenderBlocker(only: only, forced: all) { return blocker }
        if only != nil, videoFolderOnOldFlow { return "Render one needs a video that uses the motion-graphics brief." }
        if draft, videoFolderOnOldFlow { return "Drafts need a video that uses the motion-graphics brief." }
        return beginGraphicsRun(.render(all: all, only: only, draft: draft))
    }

    @discardableResult
    func startGenerate(notes: [String] = []) -> String? {
        guard phase == .review else { return "Open the review first." }
        if let blocker = generateBlocker { return blocker }
        return beginGraphicsRun(.generate(notes: notes))
    }

    private enum GraphicsRunMode {
        case render(all: Bool, only: String?, draft: Bool)
        case generate(notes: [String])
    }

    private func beginGraphicsRun(_ mode: GraphicsRunMode) -> String? {
        guard let engine, let folder = videoFolder else { return "The engine is not available." }
        guard let work = graphicsWorkFolder else { return "This project has no export folder." }
        errorMessage = nil
        let (all, only, draft, notes): (Bool, String?, Bool, [String]?) = switch mode {
        case .render(let all, let only, let draft): (all, only, draft, nil)
        case .generate(let notes): (false, nil, true, notes)
        }
        let words = work.appendingPathComponent("words.srt")
        let log = work.appendingPathComponent("render.log")
        let token = UUID()
        graphicsRunToken = token
        graphicsStaged = nil; graphicsFinal = nil; graphicsWords = nil; graphicsOutcome = nil
        graphicsRun = GraphicsRun(state: .preparing(notes == nil ? "Checking…" : "Writing the brief…"), startedAt: Date(), log: log,
                                  only: only, draft: draft, generate: notes.map { _ in GenerateProgress(stage: .brief) })
        Task {
            let mine = { self.graphicsRunToken == token && self.engine === engine }
            do {
                try await graphicsCall(engine, "motion_graphics.recover", [:])
                guard mine() else { return }
                var brief: BriefReply?
                if !videoFolderOnOldFlow {
                    let reply = try EngineClient.decoder().decode(
                        BriefReply.self, from: await graphicsCall(engine, "motion_graphics.brief", [:]))
                    guard mine() else { return }
                    if let stop = Self.briefStop(reply) {
                        briefInfo = copyBrief(reply, toFolder: false)
                        failGraphicsRun(stop)
                        return
                    }
                    brief = reply
                }
                var target: [String] = []
                if let only {
                    let reply = try JSONSerialization.jsonObject(with: await engine.call("graphics.placed")) as? [String: Any]
                    guard mine() else { return }
                    target = ["--only", only, "--placed", (reply?["placed"] as? [String] ?? []).joined(separator: ",")]
                }
                let plan = brief?.jsonPath.map { ["--plan", $0] } ?? []
                let build = notes == nil ? [] : ["--build", work.path]
                let verdict = await GraphicsHelper.preflight(command: graphicsHelperCommand, folder: folder, plan: plan,
                                                             extra: build + (draft ? ["--draft"] : []))
                guard mine() else { return }
                guard verdict?.event == "ok" else {
                    let unchanged = brief == nil ? "Nothing was changed." : "The video folder and the timeline were not changed."
                    failGraphicsRun(verdict?.message.map { "\($0) \(unchanged)" } ?? "The graphics check could not start.")
                    return
                }
                var archive: [String] = []
                if notes != nil, let active = verdict?.active, active != folder.lastPathComponent {
                    guard confirmGraphicsArchive(active, folder.lastPathComponent) else {
                        cancelGraphicsRun()
                        return
                    }
                    archive = ["--archive", active]
                }
                try await graphicsCall(engine, "export", ["out_srt": words.path, "graphics": true])
                guard mine() else { return }
                let data = try Data(contentsOf: words)
                if let brief, FolderExport.digest(data) != brief.wordsSha256 {
                    failGraphicsRun("The narration changed while the round trip was starting. Run again.")
                    return
                }
                graphicsWords = data
                do {
                    if case .kept = try exportToVideoFolder(data, as: "words.srt") {
                        graphicsRun?.notes.append("words.srt in the video folder was kept as it is.")
                    }
                } catch {
                    graphicsRun?.notes.append("words.srt could not be saved in the video folder: \(error.localizedDescription)")
                }
                if let brief {
                    let info = copyBrief(brief)
                    briefInfo = info
                    if notes != nil, info.place == .keptOlder {
                        failGraphicsRun("You kept the older brief in the video folder. Generate stopped, because the build and the render would read different briefs.")
                        return
                    }
                    if notes != nil, info.place != .videoFolder {
                        failGraphicsRun("The brief could not be copied into the video folder, so Generate stopped.")
                        return
                    }
                    graphicsRun?.generate?.stage = .preparing
                    if let warning = brief.warning { graphicsRun?.notes.append(warning) }
                    if info.place == .keptOlder {
                        graphicsRun?.notes.append("The motion-graphics brief in the video folder was kept as it is.")
                    }
                    if let split = brief.split, !split.isEmpty {
                        graphicsRun?.notes.append("In the cut in more than one piece, so the graphic covers the first piece only: \(split.joined(separator: ", ")).")
                    }
                }
                guard mine() else { return }
                let refit = notes == nil ? [] : brief?.refit ?? []
                if !refit.isEmpty { graphicsRun?.generate?.refit = refit }
                let generate = build + archive + ((notes ?? []) + (refit.isEmpty ? [] : [graphicsRefitNote(refit)]))
                    .flatMap { ["--build-note", $0] }
                graphicsHelper = try GraphicsHelper(
                    command: graphicsHelperCommand,
                    arguments: ["--video-folder", folder.path, "--srt", words.path, "--log", log.path] + plan + (all ? ["--all"] : [])
                        + target + generate + (draft ? ["--draft"] : []),
                    onEvent: { event in
                        MainActor.assumeIsolated { if self.graphicsRunToken == token { self.graphicsHelperEvent(event) } }
                    },
                    onExit: { code in
                        MainActor.assumeIsolated {
                            if notes != nil { self.refreshGraphicsState() }
                            if self.graphicsRunToken == token { self.graphicsHelperExited(code) }
                        }
                    })
                graphicsAwake = ProcessInfo.processInfo.beginActivity(options: .idleSystemSleepDisabled, reason: "Rendering motion graphics")
            } catch {
                if mine() { failGraphicsRun("\(error)") }
            }
        }
        return nil
    }

    nonisolated static func briefStop(_ reply: BriefReply) -> String? {
        if reply.plan != "used" {
            return "The coverage plan is missing or out of date. Plan coverage again: open Plan Coverage, choose Start over and tick Plan the graphics again too."
        }
        if reply.scenes > 0 { return nil }
        if let lost = reply.notFound, !lost.isEmpty {
            return "None of the planned sentences was found in the cut: \(lost.joined(separator: ", "))."
        }
        return "This plan has no motion graphics. Nothing to align."
    }

    @discardableResult
    private func graphicsCall(_ engine: EngineClient, _ method: String, _ params: [String: Any]) async throws -> Data {
        guard await beginBrollMutation(engine) else { throw AppError("The engine is not available.") }
        defer { endBrollMutation(engine) }
        return try await engine.call(method, params)
    }

    func graphicsHelperEvent(_ event: GraphicsHelperEvent) {
        switch event.event {
        case "step" where event.step == "build" && graphicsRun?.generate != nil:
            graphicsRun?.generate?.stage = .building
            graphicsRun?.state = .preparing("Building scenes…")
            guard let engine else { return }
            Task {
                _ = try? await engine.call("graphics.preview.stop")
                liveGraphics.serverStopped()
            }
        case "build":
            graphicsRun?.generate?.built = Set(event.built ?? [])
            graphicsRun?.generate?.total = event.total ?? 0
        case "status":
            graphicsRun?.generate?.line = event.line
        case "built" where graphicsRun?.generate != nil:
            graphicsRun?.generate?.stage = .previews
            if event.result == "findings", let report = event.report {
                graphicsRun?.notes.append("The build's check left findings. Ask the chat to fix them:\n\(report)")
            }
            if ["verified", "findings"].contains(event.result), let refit = graphicsRun?.generate?.refit, !refit.isEmpty,
               let engine {
                Task { _ = try? await engine.call("motion_graphics.refit_done", ["scenes": refit]) }
            }
            refreshGraphicsState()
        case "step":
            let steps = ["timing": "Timing scenes…", "render": "Planning the render…", "waiting": "Waiting for a graphics fix to be applied…"]
            graphicsRun?.state = .preparing(steps[event.step ?? ""] ?? "Checking scenes…")
        case "plan":
            graphicsRun?.state = .rendering(finished: 0, toRender: event.toRender ?? 0, reused: event.reused ?? 0,
                                            segments: event.segments ?? 0, lastFile: nil)
        case "segment":
            if case .rendering(_, let toRender, let reused, let segments, _) = graphicsRun?.state {
                graphicsRun?.state = .rendering(finished: event.rendered ?? 0, toRender: toRender, reused: reused,
                                                segments: segments, lastFile: event.file)
            }
        case "staged":
            guard let staged = event.staged, let published = event.published else { return }
            graphicsStaged = GraphicsStaged(staged: staged, published: published, rendered: event.toRender ?? 0, reused: event.reused ?? 0)
            graphicsRun?.generate?.stage = .placing
            Task { await placeGraphics(byHand: false) }
        case "error":
            graphicsFinal = event
            graphicsDone?(event)
        case "done":
            graphicsDone?(event)
        default:
            break
        }
    }

    func graphicsHelperExited(_ code: Int32) {
        graphicsDone?(nil)
        graphicsHelper = nil
        endGraphicsAwake()
        guard let run = graphicsRun, run.isActive, run.state != .placing else { return }
        if graphicsStaged != nil {
            graphicsStaged = nil
            failGraphicsRun("The graphics render stopped before its files were placed. Run it again.")
        } else if graphicsFinal?.kind == "cancelled" {
            graphicsRun = nil
        } else {
            failGraphicsRun(graphicsFinal?.message ?? "The graphics render stopped unexpectedly.",
                            detail: Array((graphicsFinal?.detail ?? []).prefix(3)), showLog: graphicsFinal?.kind == "failed")
        }
    }

    func failGraphicsRun(_ message: String, detail: [String] = [], showLog: Bool = false) {
        endGraphicsAwake()
        graphicsRun?.state = .failed(message: message, detail: detail, showLog: showLog)
    }

    private func endGraphicsAwake() {
        if let graphicsAwake { ProcessInfo.processInfo.endActivity(graphicsAwake) }
        graphicsAwake = nil
    }

    func placeGraphics(byHand: Bool) async {
        guard let staged = graphicsStaged, let engine, let run = graphicsRun, run.isActive, run.state != .placing,
              let work = graphicsWorkFolder else { return }
        let token = graphicsRunToken
        let mine = { self.graphicsRunToken == token && self.engine === engine && self.graphicsStaged == staged }
        while mine() {
            if engine.terminationError != nil {
                cancelGraphicsRun(keepCard: true)
                failGraphicsRun("The engine stopped, so the render was thrown away.")
                return
            }
            if !byHand, canRedo { graphicsRun?.state = .ready; return }
            if canEditTimeline, !engine.runsOperation, !brollPreparationInFlight, brollMutationCount == 0 { break }
            graphicsRun?.state = .waiting
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        guard mine() else { return }
        graphicsRun?.state = .placing
        defer { if quitAfterGraphicsImport { NSApp.reply(toApplicationShouldTerminate: true) } }
        guard await beginBrollMutation(engine) else {
            if mine() {
                cancelGraphicsRun(keepCard: true)
                failGraphicsRun("The engine stopped, so the render was thrown away.")
            }
            return
        }
        defer { endBrollMutation(engine) }
        do {
            let now = work.appendingPathComponent("words-now.srt")
            _ = try await engine.call("export", ["out_srt": now.path, "graphics": true])
            guard mine() else { return }
            if try Data(contentsOf: now) != graphicsWords {
                if graphicsRun?.notes.contains(GraphicsRun.narrationNote) == false { graphicsRun?.notes.append(GraphicsRun.narrationNote) }
                if !byHand { graphicsRun?.state = .ready; return }
            }
            if !byHand, canRedo { graphicsRun?.state = .ready; return }
            let data = try await engine.call("motion_graphics.import", ["folder": staged.published, "staged": staged.staged])
            let counts = try EngineClient.decoder().decode(GraphicsImportReply.self, from: data).motionGraphics
            let result = try EngineClient.decoder().decode(EditResult.self, from: data)
            let timing = await finishHelper().flatMap { end in
                end.event == "error" ? "Live timing not updated: \(end.message ?? "the helper stopped")"
                    : end.note.flatMap { $0.hasPrefix("live timing not updated") ? $0.prefix(1).uppercased() + $0.dropFirst() : nil }
            }
            guard self.engine === engine else { return }
            let summary = Self.graphicsSummary(staged, counts)
            let reason = counts.status == "placed" ? nil : counts.reason ?? "the step could not be saved"
            let failure = reason.map { "Graphics published but not placed: \($0). Run Align and Render Graphics again to place them." + (counts.note.map { " \($0)" } ?? "") }
            graphicsNotPlaced = reason
            graphicsOutcome = ChatJobOutcome(ok: failure == nil, text: failure ?? summary)
            let notes = graphicsRun?.notes ?? []
            finishGraphicsRun()
            guard self.engine === engine, !quitAfterGraphicsImport else { return }
            await applyEditResult(result)
            guard self.engine === engine else { return }
            if let failure {
                errorMessage = failure
            } else {
                toast = Toast(kind: .success, title: "Graphics aligned",
                              detail: ([summary] + notes + [counts.note, timing].compactMap { $0 }).joined(separator: "\n"), sticky: true)
            }
            refreshGraphicsState()
        } catch {
            guard mine() else { return }
            if graphicsHelper == nil {
                graphicsStaged = nil
                failGraphicsRun("The graphics render stopped before its files were placed. Run it again.")
            } else if !FileManager.default.fileExists(atPath: staged.staged) {
                cancelGraphicsRun(keepCard: true)
                failGraphicsRun("\(error)")
            } else {
                graphicsRun?.state = .couldNotPlace("\(error)")
            }
        }
    }

    nonisolated static func graphicsSummary(_ staged: GraphicsStaged, _ counts: GraphicsImportReply.Counts) -> String {
        let covered = counts.overwritten ?? 0
        return "\(staged.rendered) rendered, \(staged.reused) reused. \(counts.placed) clip\(counts.placed == 1 ? "" : "s") placed, "
            + "\(counts.kept) kept as you changed them, \(counts.removed) removed."
            + (covered == 0 ? "" : " A new scene covered \(covered) graphic\(covered == 1 ? "" : "s") you had changed. "
                + "Undo brings \(covered == 1 ? "it" : "them") back.")
    }

    private func finishHelper() async -> GraphicsHelperEvent? {
        guard let helper = graphicsHelper else { return nil }
        return await withCheckedContinuation { continuation in
            var waiting = true
            let finish: (GraphicsHelperEvent?) -> Void = { event in
                guard waiting else { return }
                waiting = false
                self.graphicsDone = nil
                continuation.resume(returning: event)
            }
            graphicsDone = finish
            helper.send("done")
            Task {
                try? await Task.sleep(nanoseconds: 10_000_000_000)
                finish(nil)
            }
        }
    }

    private func finishGraphicsRun() {
        endGraphicsAwake()
        graphicsRunToken = nil; graphicsHelper = nil; graphicsStaged = nil; graphicsRun = nil
    }

    func cancelGraphicsRun(keepCard: Bool = false) {
        guard graphicsRun != nil else { return }
        graphicsOutcome = ChatJobOutcome(ok: false, text: "Cancelled.")
        if graphicsStaged != nil { graphicsHelper?.send("discard") } else { graphicsHelper?.terminate() }
        endGraphicsAwake()
        graphicsRunToken = keepCard ? graphicsRunToken : nil
        graphicsHelper = nil; graphicsStaged = nil
        if !keepCard { graphicsRun = nil }
    }

    private var graphicsJobs: [String] {
        (graphicsRun?.isActive == true && graphicsRun?.state != .placing ? ["Graphics render"] : [])
            + (liveGraphicsJobIDs.isEmpty ? [] : ["Chat graphics fix"])
    }

    var runningJobs: [String] {
        let jobs = [("Build cut", phase == .running && engine?.runsOperation == true), ("AI edit", aiBusy), (brollJobName, brollBusy),
                    ("Footage map", footageMapping), ("Plan Coverage", coveragePlanning), ("Shorts search", shortsFinder.running),
                    ("Shorts build", shortsBuildTask?.isCancelled == false), ("Export", isExporting), ("Chat answer", chat.turn != nil),
                    ("Graphics records update", graphicsOperation != nil)]
        return graphicsJobs + jobs.filter(\.1).map(\.0)
    }

    static func stopJobsQuestion(_ jobs: [String], _ action: String) -> String {
        guard jobs.count > 1, let last = jobs.last else { return "\(jobs.joined()) is running. Stop it and \(action)?" }
        return "\(jobs.dropLast().joined(separator: ", ")) and \(last) are running. Stop them and \(action)?"
    }

    func mayDropGraphicsRun(_ action: String) -> Bool { mayStop(graphicsJobs, action) }

    func mayStopJobs(_ action: String) -> Bool { mayStop(runningJobs, action) }

    private func mayStop(_ jobs: [String], _ action: String) -> Bool {
        if graphicsRun?.state == .placing { NSSound.beep(); return false }
        guard jobs.isEmpty || confirmStopJobs(jobs, action) else { return false }
        if graphicsRun?.state == .placing { NSSound.beep(); return false }
        cancelGraphicsRun()
        liveGraphicsJobIDs = []
        return true
    }
}
