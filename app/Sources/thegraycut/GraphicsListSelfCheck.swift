import Foundation

@MainActor
func runGraphicsListSelfCheck() async -> Bool {
    let check = SelfCheckLog()
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-graphics-list-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: root) }
    do {
        let fixture = try GraphicsListFixture(root: root)
        graphicsRowChecks(check, fixture)
        try graphicsDraftChecks(check, fixture)
        await graphicsBlockerChecks(check, fixture)
        graphicsExportCheckRules(check, fixture)
        await graphicsOperationChecks(check)
        try await graphicsSetupChecks(check, root.appendingPathComponent("Setup.thegraycut"))
        try await graphicsExportFlowChecks(check, fixture)
    } catch {
        check("the graphics list fixture", false, "\(error)")
    }
    return !check.failed
}

struct GraphicsListFixture {
    let root: URL
    let published: URL
    let json: [String: Any]
    let state: GraphicsState
    let timeline: Timeline
    let entries: [MediaEntry]

    init(root: URL) throws {
        self.root = root
        published = root.appendingPathComponent("out/demo-timeline")
        try FileManager.default.createDirectory(at: published, withIntermediateDirectories: true)
        json = graphicsListJSON(published: published.path, scenes: [
            ("Hook__SceneOne", "Rendered", "001__Hook__SceneOne.mov", nil, 0, 4),
            ("Hook__SceneTwo", "Changed", "002__Hook__SceneTwo__hint.mp4", nil, 4, 10),
            ("Hook__SceneThree", "Missing", nil, nil, 10, 13),
            ("Body__SceneFour", "Not built", nil, nil, 20, 22),
            ("Body__SceneFive", "Source missing", "005__Body__SceneFive.mov", nil, 22, 30),
            ("Body__SceneSix", "Blocked", nil, "built for another sentence", 30, 31.5)], jobs: ["Hook__SceneTwo": "j1"])
        state = try EngineClient.decoder().decode(GraphicsState.self, from: JSONSerialization.data(withJSONObject: json))
        func asset(_ id: String, _ path: URL) -> AssetInfo {
            AssetInfo(id: id, path: path.path, filename: path.lastPathComponent, width: 160, height: 90,
                      fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)
        }
        var timeline = Timeline(timebase: 30, segments: [], assets: [
            "two": asset("two", published.appendingPathComponent("002__Hook__SceneTwo__hint.mp4"))],
            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
        timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v3", kind: "video", name: "V3", muted: false, gainDb: 0)],
                                           clips: [liveCheckClip("late", track: "v3", asset: "two", start: 1200, frames: 60, policy: "motion_graphics"),
                                                   liveCheckClip("early", track: "v3", asset: "two", start: 360, frames: 60, policy: "motion_graphics")])
        self.timeline = timeline
        func entry(_ id: String, _ path: URL) -> MediaEntry {
            let asset = BrollAsset(id: id, path: path.path, filename: path.lastPathComponent, sha256: "", size: 0,
                                   mtime: 0, durationS: 4, timebase: 30, width: 160, height: 90, rFrameRate: "30/1",
                                   avgFrameRate: "30/1", isVfr: false, hasAudio: false, audioChannels: 0, audioSampleRate: 0,
                                   rotation: 0, wavPath: "", isExternal: true)
            return MediaEntry(id: id, role: "motion_graphics", asset: asset, readiness: "ready", progress: 1, available: true, usageCount: 1)
        }
        entries = [entry("m1", published.appendingPathComponent("001__Hook__SceneOne.mov")),
                   entry("m2", published.appendingPathComponent("002__Hook__SceneTwo__hint.mp4")),
                   entry("mz", root.appendingPathComponent("elsewhere/zz.mov"))]
    }
}

func graphicsListState(published: String?, scenes: [(String, String, String?, String?, Double, Double)],
                       problems: [(String, String)] = [], jobs: [String: String] = [:]) throws -> GraphicsState {
    try EngineClient.decoder().decode(GraphicsState.self, from: JSONSerialization.data(withJSONObject: graphicsListJSON(
        published: published, scenes: scenes, problems: problems, jobs: jobs)))
}

func graphicsListJSON(published: String?, scenes: [(String, String, String?, String?, Double, Double)],
                      problems: [(String, String)] = [], jobs: [String: String] = [:]) -> [String: Any] {
    [
        "slug": "demo-video", "published": published as Any? ?? NSNull(), "jobs": jobs,
        "problems": problems.map { ["kind": $0.0, "message": $0.1, "blocking": true] },
        "scenes": scenes.map { id, label, file, blocked, start, end in
            let parts = id.components(separatedBy: "__")
            return ["id": id, "section": parts[0], "name": parts[1], "start_s": start, "end_s": end, "source": "present",
                    "media": "fresh", "blocked": blocked as Any? ?? NSNull(), "file": file as Any? ?? NSNull(), "overlay": false,
                    "hint": file?.contains("__hint") == true, "uses_webgl": false, "preview": "scene=\(id)", "label": label] as [String: Any]
        }]
}

@MainActor
private func graphicsRowChecks(_ check: SelfCheckLog, _ fixture: GraphicsListFixture) {
    let (rows, loose) = graphicsListRows(fixture.state, entries: fixture.entries, timeline: fixture.timeline)
    check("rows follow the plan with titles, numbers and durations",
          rows.map(\.title) == ["One", "Two", "Three", "Four", "Five", "Six"]
          && rows.map(\.number) == ["001", "002", nil, nil, "005", nil] && rows.map(\.durationS) == [4, 6, 3, 2, 8, 1.5],
          "\(rows.map { ($0.title, $0.number ?? "-", $0.durationS) })")
    let two = rows[1], three = rows[2]
    check("a placed hint scene maps through its file to the earliest clip and its media entry",
          two.placed && two.seekS == 12 && two.jobID == "j1" && two.mediaID == "m2" && rows[0].mediaID == "m1", "\(two)")
    check("an unplaced scene seeks to its planned start", !three.placed && three.seekS == 10 && three.mediaID == nil, "\(three)")
    check("only files outside the published folder stay loose", loose.map(\.id) == ["mz"], "\(loose.map(\.id))")
    let model = AppModel()
    defer { model.teardown() }
    let reveal = model.revealGen
    model.seek(toSeconds: two.seekS, reveal: true)
    check("a row click moves the playhead and scrolls the timeline", model.playheadS == 12 && model.revealGen == reveal + 1,
          "\(model.playheadS) \(model.revealGen)")
}

@MainActor
private func graphicsDraftChecks(_ check: SelfCheckLog, _ fixture: GraphicsListFixture) throws {
    let link = fixture.root.appendingPathComponent("linked-out")
    try FileManager.default.createSymbolicLink(at: link, withDestinationURL: fixture.published)
    let real = fixture.published.resolvingSymlinksInPath().path
    let state = try graphicsListState(published: link.path, scenes: [
        ("Hook__SceneOne", "Draft", "001__Hook__SceneOne.mov", nil, 0, 4),
        ("Hook__SceneTwo", "Rendered", "002__Hook__SceneTwo.mov", nil, 4, 8),
        ("Hook__SceneThree", "Changed", "003__Hook__SceneThree.mov", nil, 8, 12),
        ("Body__SceneFour", "Draft", nil, nil, 12, 16),
        ("Body__SceneFive", "Draft", "005__Body__SceneFive.mov", nil, 16, 20)])
    let paths = graphicsDraftPaths(state)
    let expected: Set = ["\(real)/001__Hook__SceneOne.mov", "\(real)/005__Body__SceneFive.mov"]
    func asset(_ id: String, _ path: String) -> AssetInfo {
        AssetInfo(id: id, path: path, filename: (path as NSString).lastPathComponent, width: 160, height: 90,
                  fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)
    }
    let assets = ["one": asset("one", "\(real)/001__Hook__SceneOne.mov"), "two": asset("two", "\(real)/002__Hook__SceneTwo.mov"),
                  "three": asset("three", "\(real)/003__Hook__SceneThree.mov"), "five": asset("five", "\(real)/005__Body__SceneFive.mov")]
    check("draft paths resolve the published link and hold only drafts with a file",
          paths == expected && graphicsDraftPaths(nil).isEmpty
          && graphicsDraftAssetIDs(assets, drafts: paths) == ["one", "five"] && graphicsDraftAssetIDs(assets, drafts: []).isEmpty,
          "\(paths) \(graphicsDraftAssetIDs(assets, drafts: paths))")
    let model = AppModel()
    defer { model.teardown() }
    model.liveGraphics.adopt(state: state)
    let adopted = model.graphicsDraftPaths
    model.liveGraphics.adopt(state: nil)
    check("the graphics list fills and empties the timeline's draft paths", adopted == expected && model.graphicsDraftPaths.isEmpty,
          "\(adopted) \(model.graphicsDraftPaths)")
}

@MainActor
private func graphicsBlockerChecks(_ check: SelfCheckLog, _ fixture: GraphicsListFixture) async {
    let model = AppModel()
    defer { model.teardown() }
    var calls: [String] = []
    let message: [String: Any] = ["id": "m1", "role": "assistant", "status": "done", "parts": [["text": "Render it?"]],
                                  "job": ["kind": "render_graphics", "revision": model.editRevision, "scene_id": "Hook__SceneTwo",
                                          "folder": fixture.root.path]]
    model.engine = EngineClient(requestHandler: { method, _ in
        try await MainActor.run {
            calls.append(method)
            let reply: [String: Any] = switch method {
            case "chat.list": ["chat_id": "a", "messages": [message], "chats": [["id": "a", "title": "A", "created_at": "2026-11-19T00:00:00Z"]]]
            case "graphics.jobs": ["jobs": [Any]()]
            case "graphics.state": ["state": NSNull()]
            default: throw AppError("unexpected \(method)")
            }
            return try JSONSerialization.data(withJSONObject: reply)
        }
    })
    model.phase = .review
    model.videoFolder = fixture.root
    let live = model.liveGraphics
    live.adopt(state: fixture.state)
    let unbuilt = "3 of 6 scenes aren't built yet. Build them in the video repo, then render."
    check("one unbuilt scene reads in the singular",
          graphicsUnbuiltBlocker(1, of: 16) == "1 of 16 scenes isn't built yet. Build it in the video repo, then render.",
          graphicsUnbuiltBlocker(1, of: 16))
    check("unbuilt scenes block Render one and Render all but not the forced run",
          model.graphicsRenderBlocker(only: "Hook__SceneOne") == unbuilt && model.graphicsRenderBlocker(only: nil) == unbuilt
          && model.graphicsRenderBlocker(only: nil, forced: true) == nil, model.graphicsRenderBlocker(only: nil) ?? "nil")

    func built(_ problems: [(String, String)]) -> GraphicsState? {
        try? graphicsListState(published: fixture.published.path, scenes: [("Hook__SceneOne", "Rendered", "001__Hook__SceneOne.mov", nil, 0, 4)],
                               problems: problems)
    }
    live.adopt(state: built([("not-in-plan", "SceneX is not in the plan.")]))
    let notInPlan = (model.graphicsRenderBlocker(only: "Hook__SceneOne"), model.graphicsRenderBlocker(only: nil))
    live.adopt(state: built([("old-plan-format", "This video uses the old plan format"), ("listing", "The listing failed.")]))
    let soft = model.graphicsRenderBlocker(only: nil)
    live.adopt(state: built([("old-manifest", "Rendered by an older version.")]))
    let manifest = (model.graphicsRenderBlocker(only: "Hook__SceneOne"), model.graphicsRenderBlocker(only: nil))
    check("list problems block both renders except an old plan or a failed listing",
          notInPlan == ("SceneX is not in the plan.", "SceneX is not in the plan.") && soft == nil
          && manifest == ("Rendered by an older version.", "Rendered by an older version."), "\(notInPlan) \(soft ?? "nil") \(manifest)")

    live.adopt(state: built([]))
    model.graphicsOperation = GraphicsOperation(kind: "migration", line: nil)
    let updating = model.graphicsRenderBlocker(only: nil)
    model.graphicsOperation = nil
    let unknown = model.graphicsRenderBlocker(only: "Hook__SceneNine")
    live.adopt(state: nil)
    check("the migration, a loading list and an unknown scene block as they should",
          updating == "The graphics records are being updated." && model.graphicsRenderBlocker(only: nil) == nil
          && model.graphicsRenderBlocker(only: "Hook__SceneOne") == "The graphics list is still loading."
          && unknown == "Hook__SceneNine is not a scene of this video.", "\(updating ?? "nil") \(unknown ?? "nil")")

    let draft = ("Hook__SceneOne", "Draft", "001__Hook__SceneOne.mov" as String?, nil as String?, 0.0, 4.0)
    let drafts = try? graphicsListState(published: fixture.published.path, scenes: [draft])
    live.adopt(state: drafts)
    let draftRows = drafts.map { graphicsListRows($0, entries: [], timeline: nil).rows.map(\.label) }
    let draftsOnly = model.graphicsRenderBlocker(only: nil)
    live.adopt(state: try? graphicsListState(published: fixture.published.path, scenes: [draft, ("Body__SceneFour", "Not built", nil, nil, 20, 22)]))
    let refused = model.startGraphicsRun(draft: true)
    live.adopt(state: nil)
    check("a draft row reads Draft and blocks nothing, but an unbuilt scene refuses a draft run",
          draftRows == ["Draft"] && draftsOnly == nil && refused == graphicsUnbuiltBlocker(1, of: 2) && model.graphicsRun == nil,
          "\(String(describing: draftRows)) \(draftsOnly ?? "nil") \(refused ?? "nil")")

    var job = message["job"] as! [String: Any]
    let parsed = ChatJob(job)
    job["scene_id"] = nil
    let all = ChatJob(job)
    job["scene_id"] = ""
    check("a render card parses with and without a scene and refuses an empty one",
          parsed?.sceneId == "Hook__SceneTwo" && all != nil && all?.sceneId == nil && ChatJob(job) == nil)
    live.adopt(state: fixture.state)
    check("the render card names its scene", AppModel.chatJobTitle("render_graphics") == "Render graphics"
          && parsed.map { model.chatJobTarget($0, messageID: "m1") } == "Two"
          && all.map { model.chatJobTarget($0, messageID: "m1") } == "Every scene at full size")
    await model.refreshChat()
    if let card = model.chat.messages.last {
        await model.runChatJob(card, chatID: "a")
    }
    check("a blocked render card shows the blocker", model.chat.jobNotes["m1"] == unbuilt && model.graphicsRun == nil,
          "\(model.chat.jobNotes) \(calls)")
    model.videoFolder = fixture.published
    if let card = model.chat.messages.last {
        await model.runChatJob(card, chatID: "a")
    }
    check("a render card offered for another linked folder refuses",
          model.chat.jobNotes["m1"] == "The linked video folder changed since this was offered. Ask again to get a new button."
          && model.graphicsRun == nil, "\(model.chat.jobNotes)")
    model.videoFolder = fixture.root
    let completion = ChatJobCompletion(.graphics, messageID: "m1", filename: "")
    model.chat.jobCompletion = completion
    model.graphicsRun = GraphicsRun(state: .preparing("Checking…"), startedAt: Date(), log: fixture.root)
    model.graphicsRun?.state = .failed(message: "The render broke.", detail: [], showLog: false)
    check("a failed render fills the waiting card's outcome", completion.outcome == ChatJobOutcome(ok: false, text: "The render broke."),
          "\(String(describing: completion.outcome))")
    model.chat.jobCompletion = nil
    model.graphicsRun = nil
}

@MainActor
private func graphicsExportCheckRules(_ check: SelfCheckLog, _ fixture: GraphicsListFixture) {
    let rows = graphicsListRows(fixture.state, entries: [], timeline: nil).rows
    let other = try? graphicsListState(published: nil, scenes: [], problems: [("other-video", "Another video is active.")])
    let manifest = try? graphicsListState(published: fixture.published.path, scenes: [("Hook__SceneOne", "Rendered", nil, nil, 0, 4)],
                                          problems: [("old-manifest", "Rendered by an older version.")])
    let rendered = try? graphicsListState(published: fixture.published.path, scenes: [("Hook__SceneOne", "Rendered", nil, nil, 0, 4)])
    let warned = graphicsExportCheck(fixture.state, fresh: false, rows: rows)
    check("the export check reads the list",
          graphicsExportCheck(nil, fresh: true, rows: []) == .note("Graphics were not checked: the graphics list could not be read.")
          && graphicsExportCheck(other, fresh: true, rows: []) == .note("Graphics were not checked: Another video is active.")
          && graphicsExportCheck(manifest, fresh: true, rows: rows) == .note("Graphics were not checked: Rendered by an older version.")
          && graphicsExportCheck(rendered, fresh: true, rows: graphicsListRows(rendered!, entries: [], timeline: nil).rows) == .none
          && graphicsExportCheck(rendered, fresh: false, rows: graphicsListRows(rendered!, entries: [], timeline: nil).rows)
            == .note("Graphics were not checked: the graphics list could not be refreshed.")
          && warned == .warn(Array(rows.dropFirst()), fresh: false), "\(warned)")

    let drafted = try? graphicsListState(published: fixture.published.path, scenes: [
        ("Hook__SceneOne", "Draft", "001__Hook__SceneOne.mov", nil, 0, 4), ("Hook__SceneTwo", "Changed", "002__Hook__SceneTwo.mov", nil, 4, 10)])
    let mixed = drafted.map { graphicsListRows($0, entries: [], timeline: nil).rows } ?? []
    let onlyDrafts = Array(mixed.prefix(1)), noDrafts = Array(mixed.dropFirst())
    let texts = [onlyDrafts, mixed, noDrafts].map { graphicsWarningText($0) }
    check("the export warning names drafts",
          texts.map(\.title) == ["Some graphics are drafts", "Some graphics are drafts or not rendered", "Some graphics are not rendered"]
          && texts.map(\.lead) == [
            "The export uses the graphics files as they are. These scenes are quarter-size drafts; Render All makes them full size:",
            "The export uses the graphics files as they are. Drafts are quarter size, and the other scenes do not match their source:",
            "The export uses the rendered graphics files. These scenes do not match their source:"]
          && graphicsExportCheck(drafted, fresh: true, rows: onlyDrafts) == .warn(onlyDrafts, fresh: true),
          "\(texts)")
}

@MainActor
private func graphicsExportFlowChecks(_ check: SelfCheckLog, _ fixture: GraphicsListFixture) async throws {
    let script = fixture.root.appendingPathComponent("script.md")
    try "# Demo\n\n### Hook\n\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
    let (bundle, meta) = try ProjectBundle.create(at: fixture.root.appendingPathComponent("A.thegraycut"), scriptSource: script, inputs: [])
    let model = AppModel()
    defer { model.teardown() }
    model.adopt(bundle, meta)
    var calls: [String] = []
    var reply: [String: Any] = ["state": NSNull()]
    var notice: [String: Any]?
    var tickets = 0, lag = 0
    weak var client: EngineClient?
    let engine = EngineClient(requestHandler: { method, _ in
        await MainActor.run { calls.append(method) }
        guard method == "graphics.state" else {
            try await Task.sleep(nanoseconds: 300_000_000)
            throw AppError("The export is not stubbed.")
        }
        return try await MainActor.run {
            tickets += 1
            if let notice, let client {
                let params = notice.merging(["ticket": tickets - lag]) { $1 }
                Task { @MainActor in
                    client.handleLine(try! JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "graphics.state", "params": params]))
                }
            }
            return try JSONSerialization.data(withJSONObject: reply.merging(["ticket": tickets]) { $1 })
        }
    })
    client = engine
    model.engine = engine
    model.videoFolder = fixture.root
    func end() async {
        if model.isExporting { model.cancelExport() }
        for _ in 0..<150 where model.isExporting { try? await Task.sleep(nanoseconds: 20_000_000) }
        model.dismissExportModal()
    }

    await model.exportWithGraphicsCheck([.srt, .wordsTxt], fromChat: false)
    check("an export without timelines starts at once", model.isExporting && !calls.contains("graphics.state"), "\(calls)")
    await end()

    calls = []
    reply = ["state": fixture.json, "linked": fixture.root.path]
    notice = reply
    model.exportResult = .selection
    model.showExportModal = true
    await model.exportWithGraphicsCheck([.xml], fromChat: false)
    let warning = model.exportResult
    let warnedRows: Int? = if case .graphicsWarning(.warn(let rows, true), [.xml], false) = warning { rows.count } else { nil }
    check("an XML export with changed scenes stops at the warning", warnedRows == 5 && !model.isExporting && calls == ["graphics.state"],
          "\(String(describing: warning)) \(calls)")
    model.backFromGraphicsWarning()
    check("Back returns to the selection", model.exportResult == .selection && model.showExportModal)
    await model.exportWithGraphicsCheck([.xml], fromChat: false)
    model.confirmGraphicsExport()
    check("Export Anyway starts the export", model.isExporting)
    await end()

    notice = nil
    model.graphicsStateTimeout = 0.3
    await model.exportWithGraphicsCheck([.otio], fromChat: false)
    let stale: Bool = if case .graphicsWarning(.warn(_, false), _, _) = model.exportResult { true } else { false }
    check("a list that is not refreshed in time is marked stale", stale, "\(String(describing: model.exportResult))")
    model.backFromGraphicsWarning()
    model.dismissExportModal()

    notice = reply
    lag = 1
    await model.exportWithGraphicsCheck([.otio], fromChat: false)
    let older: Bool = if case .graphicsWarning(.warn(_, false), _, _) = model.exportResult { true } else { false }
    check("a refresh asked before the export does not count as fresh", older, "\(String(describing: model.exportResult))")
    model.backFromGraphicsWarning()
    model.dismissExportModal()
    lag = 0

    let newer = model.liveGraphics.state
    let late = graphicsListJSON(published: nil, scenes: [], problems: [("other-video", "Another video is active.")])
    client?.handleLine(try JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "graphics.state",
        "params": ["state": late, "linked": fixture.root.path, "ticket": 1]]))
    try await Task.sleep(nanoseconds: 200_000_000)
    check("a late notice from an older refresh does not replace the list", model.liveGraphics.state == newer && newer != nil)

    model.liveGraphics.adopt(state: nil)
    reply = ["state": fixture.json, "linked": "/elsewhere"]
    notice = reply
    await model.exportWithGraphicsCheck([.otio], fromChat: false)
    check("a list made for another folder is not taken", model.liveGraphics.state == nil && model.isExporting
          && model.exportWarnings.first == "Graphics were not checked: the graphics list could not be read.",
          "\(String(describing: model.exportResult)) \(model.exportWarnings)")
    await end()

    let other = graphicsListJSON(published: nil, scenes: [], problems: [("other-video", "Another video is active.")])
    reply = ["state": other, "linked": fixture.root.path]
    notice = reply
    await model.exportWithGraphicsCheck([.xml], fromChat: false)
    check("a list that cannot be built exports with a note", model.isExporting
          && model.exportWarnings.first == "Graphics were not checked: Another video is active.", "\(model.exportWarnings)")
    await end()

    calls = []
    model.videoFolder = nil
    await model.exportWithGraphicsCheck([.xml], fromChat: false)
    check("a project without a video folder is not checked", !calls.contains("graphics.state") && model.isExporting, "\(calls)")
    await end()

    calls = []
    model.videoFolder = fixture.root
    model.activeSequenceID = "short"
    await model.exportWithGraphicsCheck([.xml, .mp4], fromChat: false)
    check("an export outside the first sequence is not checked", !calls.contains("graphics.state") && model.isExporting
          && model.exportWarnings.isEmpty, "\(calls) \(model.exportWarnings)")
    await end()
    model.brollBusy = true
    let busyRefusal = model.exportXMLFromChat()
    check("the chat's XML export outside the first sequence is refused while Fill runs",
          busyRefusal == "Wait for the current task to finish." && !model.isExporting, "\(busyRefusal ?? "nil") \(model.isExporting)")
    model.brollBusy = false
    let idleRefusal = model.exportXMLFromChat()
    check("the chat's XML export outside the first sequence starts at once",
          idleRefusal == nil && model.isExporting, "\(idleRefusal ?? "nil") \(model.isExporting)")
    await end()
    model.activeSequenceID = MainSequence.id
    reply = ["state": fixture.json, "linked": fixture.root.path]
    notice = reply
    let completion = ChatJobCompletion(.export, messageID: "x", filename: "")
    model.chat.jobCompletion = completion
    let refusal = model.exportXMLFromChat()
    var fromChat = false
    for _ in 0..<150 where !fromChat {
        if case .graphicsWarning(_, _, true) = model.exportResult { fromChat = true } else { try? await Task.sleep(nanoseconds: 20_000_000) }
    }
    check("the chat's XML export shows the warning", refusal == nil && fromChat, "\(refusal ?? "") \(String(describing: model.exportResult))")
    model.backFromGraphicsWarning()
    check("Cancel on the chat's warning cancels the card", completion.outcome == ChatJobOutcome(ok: false, text: "Cancelled.")
          && !model.showExportModal, "\(String(describing: completion.outcome))")
    model.chat.jobCompletion = nil

    model.graphicsRun = GraphicsRun(state: .preparing("Checking…"), startedAt: Date(), log: fixture.root)
    model.linkVideoFolder(fixture.published)
    check("a relink waits for the graphics run", model.videoFolder == fixture.root
          && model.errorMessage == "Finish or close the graphics run before linking another folder.",
          "\(String(describing: model.videoFolder)) \(model.errorMessage ?? "nil")")
    model.graphicsRun = nil
}

@MainActor
private func graphicsOperationChecks(_ check: SelfCheckLog) async {
    let model = AppModel()
    defer { model.teardown() }
    var calls: [(String, [String: Any])] = []
    var refuse: String?
    let engine = EngineClient(requestHandler: { method, params in
        try await MainActor.run {
            calls.append((method, params ?? [:]))
            if let refuse, method != "graphics.state" { throw RpcError(code: -32602, message: refuse) }
            return try JSONSerialization.data(withJSONObject: method == "graphics.state" ? ["state": NSNull()] : ["started": true])
        }
    })
    model.engine = engine
    model.videoFolder = FileManager.default.temporaryDirectory
    func notify(_ method: String, _ params: [String: Any]) {
        engine.handleLine(try! JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": method, "params": params]))
    }
    func until(_ condition: () -> Bool) async -> Bool {
        for _ in 0..<100 where !condition() { try? await Task.sleep(nanoseconds: 20_000_000) }
        return condition()
    }

    model.startGraphicsMigration()
    let sent = await until { calls.contains { $0.0 == "graphics.migrate" } }
    notify("graphics.progress", ["operation": "migration", "line": "Rendering 004 Cost chart at one-tenth size (4 of 8)"])
    let line = await until { model.graphicsOperation?.line == "Rendering 004 Cost chart at one-tenth size (4 of 8)" }
    notify("graphics.operation", ["operation": "migration", "ok": false, "message": "x"])
    let ended = await until { model.graphicsOperation == nil }
    check("the migration runs, shows its progress and ends with its message",
          sent && line && ended && model.graphicsOperationNote == GraphicsNote(ok: false, text: "x"), "\(calls.map(\.0))")

    refuse = "A graphics fix is being applied."
    model.startGraphicsMigration()
    let refused = await until { model.graphicsOperationNote?.text == "A graphics fix is being applied." }
    check("a refused migration leaves its reason and no operation", refused && model.graphicsOperation == nil
          && model.graphicsOperationNote?.ok == false, "\(String(describing: model.graphicsOperationNote))")

    calls = []
    await model.discardUnfinishedGraphics(id: "jx")
    let discardRefused = model.graphicsOperationNote == GraphicsNote(ok: false, text: "A graphics fix is being applied.")
    refuse = nil
    await model.discardUnfinishedGraphics(id: "jx")
    let asked = await until { calls.last?.0 == "graphics.state" }
    let discard = calls.first { $0.0 == "graphics.discard_unfinished" }
    check("the discard is confirmed, refreshes the list, and shows a refusal",
          discard?.1["confirm"] as? Bool == true && discard?.1["id"] as? String == "jx" && asked && discardRefused
          && model.graphicsOperationNote == GraphicsNote(ok: true, text: "The unfinished change was discarded. Its records stay in its job folder."),
          "\(calls.map(\.0)) \(String(describing: model.graphicsOperationNote))")
}

@MainActor
private func graphicsSetupChecks(_ check: SelfCheckLog, _ project: URL) async throws {
    let model = AppModel()
    defer { model.teardown() }
    let withoutProject = model.graphicsNeedsSetup(nil)
    let (bundle, meta) = (ProjectBundle(dir: project), ProjectMeta(name: "Setup", inputs: [], script: nil, lastRun: nil))
    try FileManager.default.createDirectory(at: project, withIntermediateDirectories: true)
    try bundle.write(meta)
    model.adopt(bundle, meta)
    var calls: [String] = []
    var refuse: String? = "Motion graphics are already being set up."
    let engine = EngineClient(requestHandler: { method, _ in
        try await MainActor.run {
            calls.append(method)
            if let refuse, method == "graphics.setup" { throw RpcError(code: -32602, message: refuse) }
            return try JSONSerialization.data(withJSONObject: method == "graphics.state" ? ["state": NSNull()] : ["started": true])
        }
    })
    model.engine = engine
    func notify(_ method: String, _ params: [String: Any]) {
        engine.handleLine(try! JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": method, "params": params]))
    }
    func until(_ condition: () -> Bool) async -> Bool {
        for _ in 0..<100 where !condition() { try? await Task.sleep(nanoseconds: 20_000_000) }
        return condition()
    }
    func start() async -> Bool {
        let before = calls.filter { $0 == "graphics.setup" }.count
        model.startGraphicsSetup()
        return await until { calls.filter { $0 == "graphics.setup" }.count > before }
    }

    let asked = await start()
    let refused = await until { model.graphicsSetupError == "Motion graphics are already being set up." }
    check("a refused setup leaves its reason and a button that works again",
          !withoutProject && model.graphicsNeedsSetup(nil) && asked && refused && model.graphicsSetupBlocker == nil,
          "\(calls) \(model.graphicsSetupError ?? "nil") \(model.graphicsSetupBlocker ?? "nil")")
    refuse = nil
    let started = await start()
    let busy = model.graphicsSetupError == nil && model.graphicsSetupBlocker == "Motion graphics are being set up."
        && model.runningJobs == ["Motion graphics setup"]
    model.linkVideoFolder(project)
    let waits = model.videoFolder == nil && model.errorMessage == "Wait for the motion graphics setup to finish before linking another folder."
    model.errorMessage = nil
    notify("graphics.progress", ["operation": "setup", "line": "Installing packages…"])
    let line = await until { model.graphicsOperation?.line == "Installing packages…" }
    notify("graphics.operation", ["operation": "setup", "ok": false, "message": "No internet."])
    let failed = await until { model.graphicsSetupError == "No internet." }
    check("a setup shows its progress and a failure that can be tried again",
          started && busy && waits && line && failed && model.videoFolder == nil && model.graphicsSetupBlocker == nil,
          "\(model.runningJobs) \(model.graphicsSetupError ?? "nil")")
    _ = await start()
    notify("graphics.operation", ["operation": "setup", "ok": true, "message": "Ready.", "folder": project.path])
    let linked = await until { model.videoFolder?.path == project.standardizedFileURL.path }
    let saved = try bundle.read().videoFolder
    func state(_ kind: String) -> GraphicsState {
        GraphicsState(slug: nil, published: nil, problems: [GraphicsProblem(kind: kind, message: "", blocking: true)], scenes: [])
    }
    check("a finished setup links its folder", linked && saved == model.videoFolder?.path && model.toast?.title == "Motion graphics are ready",
          "\(saved ?? "nil") \(model.errorMessage ?? "nil")")
    check("only a linked folder without a Remotion project offers a setup",
          !model.graphicsNeedsSetup(nil) && !model.graphicsNeedsSetup(state("listing")) && model.graphicsNeedsSetup(state("link")))
    model.videoFolder = project.appendingPathComponent("gone")
    check("a linked folder that is missing never offers a setup", !model.graphicsNeedsSetup(state("link")))
    model.liveGraphics.adopt(state: try EngineClient.decoder().decode(GraphicsState.self, from: Data(
        #"{"slug": null, "published": null, "problems": [], "scenes": [], "jobs": {}, "looks": ["night", "paper"], "look": "night"}"#.utf8)))
    model.pickGraphicsLook("paper")
    let shown = model.liveGraphics.state?.look == "paper"
    let sent = await until { calls.contains("graphics.look") }
    check("a picked look shows at once and goes to the engine", shown && sent && model.errorMessage == nil, "\(calls)")
}
