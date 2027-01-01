import Foundation

struct GraphicsListRow: Identifiable, Equatable {
    let id: String
    let number: String?
    let title: String
    let section: String
    let file: String?
    let durationS: Double
    var label: String
    let blocked: String?
    let jobID: String?
    let mediaID: String?
    let placed: Bool
    let seekS: Double
}

struct GraphicsOperation: Equatable {
    let kind: String
    var line: String?
    var job: String { kind == "setup" ? "Motion graphics setup" : "Graphics records update" }
    var blocker: String { kind == "setup" ? "Motion graphics are being set up." : "The graphics records are being updated." }
}

struct GraphicsNote: Equatable {
    let ok: Bool
    let text: String
}

func graphicsSceneTitle(_ name: String) -> String {
    name.count > 5 && name.hasPrefix("Scene") ? String(name.dropFirst(5)) : name
}

func graphicsListRows(_ state: GraphicsState, entries: [MediaEntry], timeline: Timeline?) -> (rows: [GraphicsListRow], loose: [MediaEntry]) {
    let published = state.published.map { URL(fileURLWithPath: $0).resolvingSymlinksInPath().path }
    func publishedName(_ path: String) -> String? {
        let url = URL(fileURLWithPath: path).resolvingSymlinksInPath()
        return url.deletingLastPathComponent().path == published ? url.lastPathComponent : nil
    }
    let files = Set(state.scenes.compactMap(\.file))
    var media: [String: String] = [:]
    var loose: [MediaEntry] = []
    for entry in entries where entry.role == "motion_graphics" {
        if let name = publishedName(entry.asset.path), files.contains(name), media[name] == nil {
            media[name] = entry.id
        } else {
            loose.append(entry)
        }
    }
    var starts: [String: Int] = [:]
    if let timeline, let layout = timeline.trackLayout {
        for clip in layout.clips where clip.policy == "motion_graphics" {
            if let path = timeline.assets[clip.assetId]?.path, let name = publishedName(path) {
                starts[name] = min(starts[name] ?? .max, clip.startFrame)
            }
        }
    }
    let rate = Double(max(timeline?.timebase ?? 1, 1))
    let rows = state.scenes.map { scene in
        let prefix = scene.file.flatMap { file in file.range(of: "__").map { String(file[..<$0.lowerBound]) } }
        let start = scene.file.flatMap { starts[$0] }
        return GraphicsListRow(
            id: scene.id, number: prefix.flatMap { !$0.isEmpty && $0.allSatisfy { ("0"..."9").contains($0) } ? $0 : nil },
            title: graphicsSceneTitle(scene.name), section: scene.section, file: scene.file, durationS: scene.endS - scene.startS,
            label: scene.label, blocked: scene.blocked, jobID: state.jobs[scene.id], mediaID: scene.file.flatMap { media[$0] },
            placed: start != nil, seekS: start.map { Double($0) / rate } ?? scene.startS)
    }
    return (rows, loose)
}

func graphicsDraftPaths(_ state: GraphicsState?) -> Set<String> {
    guard let state, let published = state.published else { return [] }
    let resolved = URL(fileURLWithPath: published).resolvingSymlinksInPath().path
    return Set(state.scenes.compactMap { $0.label == "Draft" ? $0.file.map { "\(resolved)/\($0)" } : nil })
}

func graphicsDraftAssetIDs(_ assets: [String: AssetInfo], drafts: Set<String>) -> Set<String> {
    drafts.isEmpty ? [] : Set(assets.values.filter { drafts.contains($0.path) }.map(\.id))
}

let graphicsUnbuiltLabels: Set = ["Not built", "Source missing", "Blocked"]

func graphicsUnbuiltBlocker(_ unbuilt: Int, of total: Int) -> String {
    unbuilt == 1 ? "1 of \(total) scenes isn't built yet. Build it in the video repo, then render."
        : "\(unbuilt) of \(total) scenes aren't built yet. Build them in the video repo, then render."
}

extension AppModel {
    func graphicsRenderBlocker(only: String?, forced: Bool = false) -> String? {
        if let blocker = graphicsRunBlocker { return blocker }
        if let graphicsOperation { return graphicsOperation.blocker }
        if forced { return nil }
        guard let state = liveGraphics.state else { return only == nil ? nil : "The graphics list is still loading." }
        if let problem = state.problems.first(where: { $0.blocking && !["old-plan-format", "listing"].contains($0.kind) }) {
            return problem.message
        }
        let unbuilt = state.scenes.filter { graphicsUnbuiltLabels.contains($0.label) }.count
        if unbuilt > 0 { return graphicsUnbuiltBlocker(unbuilt, of: state.scenes.count) }
        if let only, !state.scenes.contains(where: { $0.id == only }) { return "\(only) is not a scene of this video." }
        return nil
    }
}

func graphicsWarningText(_ rows: [GraphicsListRow]) -> (title: String, lead: String) {
    let drafts = rows.filter { $0.label == "Draft" }.count
    if drafts == 0 {
        return ("Some graphics are not rendered", "The export uses the rendered graphics files. These scenes do not match their source:")
    }
    if drafts == rows.count {
        return ("Some graphics are drafts",
                "The export uses the graphics files as they are. These scenes are quarter-size drafts; Render All makes them full size:")
    }
    return ("Some graphics are drafts or not rendered",
            "The export uses the graphics files as they are. Drafts are quarter size, and the other scenes do not match their source:")
}

enum GraphicsExportCheck: Equatable {
    case none
    case note(String)
    case warn([GraphicsListRow], fresh: Bool)
}

func graphicsExportCheck(_ state: GraphicsState?, fresh: Bool, rows: [GraphicsListRow]) -> GraphicsExportCheck {
    guard let state else { return .note("Graphics were not checked: the graphics list could not be read.") }
    if let problem = state.problems.first(where: { $0.kind == "old-manifest" }) ?? (state.scenes.isEmpty ? state.problems.first : nil) {
        return .note("Graphics were not checked: \(problem.message)")
    }
    let stale = rows.filter { $0.label != "Rendered" }
    if stale.isEmpty, !fresh { return .note("Graphics were not checked: the graphics list could not be refreshed.") }
    return stale.isEmpty ? .none : .warn(stale, fresh: fresh)
}

extension AppModel {
    func freshGraphicsState() async -> (GraphicsState?, fresh: Bool) {
        let deadline = Date().addingTimeInterval(graphicsStateTimeout)
        let request = refreshGraphicsState()
        var ticket: Int?, replied = request == nil
        Task { ticket = await request?.value; replied = true }
        func answered() -> Bool { ticket.map { graphicsStateTicket >= $0 } == true }
        while !replied || ticket != nil && !answered(), Date() < deadline {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        return (liveGraphics.state, answered() && !graphicsStateSkipped)
    }

    @discardableResult
    func exportKinds(_ kinds: [ExportKind], notes: [String] = []) -> String? {
        guard let dir = defaultExportDir else { return "This project has no export folder." }
        return runExports(kinds.map { ($0, $0.destination(in: dir, project: exportName)) }, notes: notes)
    }

    func needsGraphicsCheck(_ kinds: [ExportKind]) -> Bool {
        videoFolder != nil && activeSequenceID == MainSequence.id && kinds.contains { [.xml, .resolve, .otio, .mp4].contains($0) }
    }

    func exportWithGraphicsCheck(_ kinds: [ExportKind], fromChat: Bool) async {
        guard needsGraphicsCheck(kinds) else {
            exportKinds(kinds)
            return
        }
        showExportModal = true
        exportResult = .graphicsCheck(fromChat: fromChat)
        graphicsExportChecks += 1
        let check = graphicsExportChecks
        let (state, fresh) = await freshGraphicsState()
        guard check == graphicsExportChecks, exportResult == .graphicsCheck(fromChat: fromChat) else { return }
        let rows = state.map { graphicsListRows($0, entries: mediaEntries, timeline: timeline).rows } ?? []
        switch graphicsExportCheck(state, fresh: fresh, rows: rows) {
        case .none: finishGraphicsExport(kinds, notes: [])
        case .note(let text): finishGraphicsExport(kinds, notes: [text])
        case let check: exportResult = .graphicsWarning(check, jobs: kinds, fromChat: fromChat)
        }
    }

    func confirmGraphicsExport() {
        guard case .graphicsWarning(_, let kinds, _) = exportResult else { return }
        finishGraphicsExport(kinds, notes: [])
    }

    func backFromGraphicsWarning() {
        switch exportResult {
        case .graphicsCheck(true), .graphicsWarning(_, _, true):
            dismissExportModal()
            captureChatJobOutcome(.export, ChatJobOutcome(ok: false, text: "Cancelled."))
        default:
            exportResult = .selection
        }
    }

    private func finishGraphicsExport(_ kinds: [ExportKind], notes: [String]) {
        guard let refusal = exportKinds(kinds, notes: notes) else { return }
        exportResult = .failed(refusal)
        captureChatJobOutcome(.export, ChatJobOutcome(ok: false, text: refusal))
    }
}

extension AppModel {
    func startGraphicsMigration() {
        if graphicsRun?.isActive == true {
            graphicsOperationNote = GraphicsNote(ok: false, text: "Wait for the graphics render to finish.")
            return
        }
        guard graphicsOperation == nil, let engine else { return }
        graphicsOperation = GraphicsOperation(kind: "migration", line: nil)
        graphicsOperationNote = nil
        Task {
            do {
                _ = try await engine.call("graphics.migrate")
            } catch {
                guard self.engine === engine else { return }
                graphicsOperation = nil
                graphicsOperationNote = GraphicsNote(ok: false, text: "\(error)")
            }
        }
    }

    func graphicsNeedsSetup(_ state: GraphicsState?) -> Bool {
        guard hasProject else { return false }
        guard let videoFolder else { return true }
        return state?.problems.contains { $0.kind == "link" } == true && VideoFolder(url: videoFolder).exists
    }

    var graphicsSetupBlocker: String? {
        firstSequenceBlocker ?? graphicsOperation?.blocker ?? (canEditTimeline ? nil : "Wait for the current task to finish.")
    }

    func startGraphicsSetup() {
        guard graphicsSetupBlocker == nil, let engine else { return }
        graphicsOperation = GraphicsOperation(kind: "setup", line: nil)
        graphicsSetupError = nil
        Task {
            do {
                _ = try await engine.call("graphics.setup")
            } catch {
                guard self.engine === engine else { return }
                graphicsOperation = nil
                graphicsSetupError = "\(error)"
            }
        }
    }

    func pickGraphicsLook(_ name: String) {
        guard let engine, var state = liveGraphics.state else { return }
        state.look = name
        liveGraphics.adopt(state: state)
        Task {
            do {
                _ = try await engine.call("graphics.look", ["name": name])
            } catch {
                guard self.engine === engine else { return }
                errorMessage = "\(error)"
                refreshGraphicsState()
            }
        }
    }

    func graphicsOperationNotification(_ method: String, _ params: [String: Any]) {
        guard let kind = params["operation"] as? String, ["migration", "setup"].contains(kind) else { return }
        if method == "graphics.progress" {
            graphicsOperation?.line = params["line"] as? String
            return
        }
        graphicsOperation = nil
        let ok = params["ok"] as? Bool == true, text = params["message"] as? String ?? ""
        if kind == "migration" {
            graphicsOperationNote = GraphicsNote(ok: ok, text: text)
        } else if ok, let folder = params["folder"] as? String {
            let url = URL(fileURLWithPath: folder)
            linkVideoFolder(url)
            if videoFolder == url.standardizedFileURL { toast = Toast(kind: .success, title: "Motion graphics are ready", detail: text) }
        } else {
            graphicsSetupError = text
        }
    }

    func discardUnfinishedGraphics(id: String) async {
        guard let engine else { return }
        do {
            _ = try await engine.call("graphics.discard_unfinished", ["confirm": true, "id": id])
            guard self.engine === engine else { return }
            graphicsOperationNote = GraphicsNote(ok: true, text: "The unfinished change was discarded. Its records stay in its job folder.")
        } catch {
            guard self.engine === engine else { return }
            graphicsOperationNote = GraphicsNote(ok: false, text: "\(error)")
        }
        refreshGraphicsState()
    }
}
