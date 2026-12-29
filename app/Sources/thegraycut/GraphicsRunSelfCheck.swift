import Foundation

@MainActor
func runGraphicsRunSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-graphics-run-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        func wait(_ what: String, _ condition: () -> Bool) throws {
            let deadline = Date().addingTimeInterval(20)
            while !condition(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(condition(), "timed out waiting for \(what)")
        }

        func card(_ state: GraphicsRunState) -> GraphicsRun {
            GraphicsRun(state: state, startedAt: Date(), log: root.appendingPathComponent("render.log"))
        }
        let some = card(.rendering(finished: 2, toRender: 7, reused: 47, segments: 54, lastFile: "002__Hook__SceneH1ThreeMajorReleases.mov"))
        try expect(some.title == "Rendering 3 of 7" && some.subtitle == "Finished H1ThreeMajorReleases · 47 reused",
                   "the rendering card reads “\(some.title)” / “\(some.subtitle ?? "")”")
        let everything = card(.rendering(finished: 0, toRender: 54, reused: 0, segments: 54, lastFile: nil))
        try expect(everything.title == "Rendering 1 of 54 (everything)" && everything.subtitle == nil,
                   "the full render card reads “\(everything.title)” / “\(everything.subtitle ?? "")”")
        try expect(card(.rendering(finished: 7, toRender: 7, reused: 0, segments: 54, lastFile: nil)).title == "Rendering 7 of 7",
                   "the last segment counts past the total")
        try expect(card(.ready).title == "Graphics are ready", "the ready card has the wrong title")
        var draftCard = some
        draftCard.draft = true
        try expect(draftCard.title == "Rendering drafts 3 of 7", "the draft card reads “\(draftCard.title)”")
        let counts = try EngineClient.decoder().decode(GraphicsImportReply.self, from: Data(
            #"{"motion_graphics": {"placed": 5, "kept": 2, "gaps": 8, "removed": 1, "status": "placed"}}"#.utf8)).motionGraphics
        try expect(AppModel.graphicsSummary(GraphicsStaged(staged: "", published: "", rendered: 7, reused: 47), counts)
                   == "7 rendered, 47 reused. 5 clips placed, 2 kept as you changed them, 1 removed.", "the summary is wrong")
        try expect(AppModel.graphicsSummary(GraphicsStaged(staged: "", published: "", rendered: 7, reused: 47),
                                            GraphicsImportReply.Counts(placed: 1, kept: 2, removed: 1, status: "placed"))
                   .contains("1 clip placed,"), "one placed clip is not singular")
        let covered = try EngineClient.decoder().decode(GraphicsImportReply.self, from: Data(
            #"{"motion_graphics": {"placed": 1, "kept": 0, "overwritten": 1, "gaps": 0, "removed": 0, "status": "placed"}}"#.utf8)).motionGraphics
        try expect(AppModel.graphicsSummary(GraphicsStaged(staged: "", published: "", rendered: 1, reused: 1), covered)
                   == "1 rendered, 1 reused. 1 clip placed, 0 kept as you changed them, 0 removed. "
                   + "A new scene covered 1 graphic you had changed. Undo brings it back.", "the covered clip is not reported")

        let folder = root.appendingPathComponent("videos/demo-video")
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let script = root.appendingPathComponent("script.md")
        try "# Demo\n\n### Hook\n\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
        let dir = root.appendingPathComponent("A.thegraycut")
        let (bundle, meta) = try ProjectBundle.create(at: dir, scriptSource: script, inputs: [])
        let helper = root.appendingPathComponent("helper.sh")
        try graphicsHelperStub.write(to: helper, atomically: true, encoding: .utf8)
        let rpc = GraphicsRunRPC()
        let model = AppModel()
        defer { model.cancelGraphicsRun(); model.teardown() }
        model.adopt(bundle, meta)
        model.phase = .review
        model.videoFolder = folder
        model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.graphicsHelperCommand = ["/bin/sh", helper.path]
        var asked = 0, replace = true, dropAsked = 0, drop = false
        model.confirmFolderOverwrite = { _ in asked += 1; return replace }
        model.confirmStopJobs = { _, _ in dropAsked += 1; return drop }

        let target = folder.appendingPathComponent("words.srt")
        let words = dir.appendingPathComponent("cache/graphics/words.srt")
        let first = Data("1\n00:00:00,000 --> 00:00:00,500\nFirst\n".utf8)
        let second = Data("1\n00:00:00,000 --> 00:00:00,600\nFirst\n".utf8)
        let summary = "1 rendered, 1 reused. 5 clips placed, 2 kept as you changed them, 1 removed."
        rpc.words = [first]
        func record() throws -> String? { try ProjectBundle.open(dir).1.folderExports?["words.srt"] }
        func answer() -> String? {
            (try? String(contentsOf: root.appendingPathComponent("answer"), encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        func args() -> [String] {
            ((try? String(contentsOf: root.appendingPathComponent("args"), encoding: .utf8)) ?? "").split(separator: "\n").map(String.init)
        }
        func begin(_ mode: String) throws {
            try mode.write(to: root.appendingPathComponent("mode"), atomically: true, encoding: .utf8)
            for name in ["args", "answer", "note"] { try? fm.removeItem(at: root.appendingPathComponent(name)) }
            rpc.requests = []; rpc.exports = 0
            model.errorMessage = nil; model.toast = nil
        }
        func failure() -> (message: String, detail: [String], showLog: Bool)? {
            if case .failed(let message, let detail, let showLog) = model.graphicsRun?.state { return (message, detail, showLog) }
            return nil
        }
        func rendering() -> Bool { if case .rendering = model.graphicsRun?.state { return true } else { return false } }
        func couldNotPlace() -> String? { if case .couldNotPlace(let reason) = model.graphicsRun?.state { return reason } else { return nil } }
        func toEnd() throws { try wait("the end of the round trip") { model.graphicsRun == nil && model.toast?.title == "Graphics aligned" } }
        func timeline(locked: Bool, behind: Bool?) throws -> Timeline {
            let track = #"{"id": "v3", "kind": "video", "name": "Graphics", "muted": false, "gain_db": 0, "visible": true, "required": false, "locked": \#(locked)}"#
            let flag = behind.map { #", "graphics_behind": \#($0)"# } ?? ""
            return try EngineClient.decoder().decode(Timeline.self, from: Data(#"""
                {"timebase": 30, "segments": [], "assets": {}, "sequence_format": {"width": 160, "height": 90, "fps": 30},
                 "track_layout": {"version": 1, "tracks": [\#(track)], "clips": []}\#(flag)}
                """#.utf8))
        }

        model.videoFolder = nil
        try expect(model.graphicsRunBlocker == "Link a video folder first.", "no linked folder does not block the run")
        model.startGraphicsRun()
        try expect(model.graphicsRun == nil, "a run started without a linked folder")
        model.videoFolder = folder
        try expect(model.graphicsRunBlocker == nil, "a ready project is blocked: \(model.graphicsRunBlocker ?? "")")
        model.capabilities["import_motion_graphics"] = "Add takes first"
        try expect(model.graphicsRunBlocker == "Add takes first", "the engine's reason does not block the run")
        model.capabilities = [:]
        model.timeline = try timeline(locked: true, behind: nil)
        try expect(model.graphicsRunBlocker?.contains("“Graphics” is locked") == true, "a locked Graphics track does not block the run")
        model.timeline = try timeline(locked: false, behind: nil)
        try expect(model.graphicsRunBlocker == nil, "an unlocked Graphics track blocks the run")
        try expect(timeline(locked: false, behind: true).graphicsBehind && !model.timeline!.graphicsBehind,
                   "graphics_behind is not read")

        try begin("refuse")
        let plan = Data("plan".utf8), hand = Data("hand words".utf8)
        try plan.write(to: folder.appendingPathComponent("visual-plan.md"))
        try hand.write(to: target)
        let revision = model.editRevision
        model.reportJobFailure("An earlier run failed")
        model.startGraphicsRun()
        try expect(model.errorMessage == nil, "a graphics run keeps an earlier failure: \(model.errorMessage ?? "")")
        try wait("the refusal") { failure() != nil }
        let refused = failure()!
        try expect(refused.message == "The Remotion project is set up for “demo-video”, but this project is linked to “other-video”. Nothing was changed."
                   && !refused.showLog, "the refusal reads “\(refused.message)”")
        try expect(rpc.requests == ["motion_graphics.recover"], "a refusal sent \(rpc.requests)")
        try expect(Data(contentsOf: folder.appendingPathComponent("visual-plan.md")) == plan && Data(contentsOf: target) == hand,
                   "a refusal changed the video folder")
        try expect(record() == nil && asked == 0 && !fm.fileExists(atPath: words.path) && model.editRevision == revision,
                   "a refusal wrote the words, asked, or changed the timeline")
        model.cancelGraphicsRun()
        try expect(model.graphicsRun == nil, "Dismiss left the refusal card")

        try begin("fail")
        model.startGraphicsRun()
        try wait("the failed step") { failure() != nil }
        let failed = failure()!
        try expect(failed.message == "The scene check failed." && failed.detail == ["Error: a cue runs past its scene"] && failed.showLog,
                   "the failed step reads “\(failed.message)” \(failed.detail)")
        try expect(!rpc.requests.contains("motion_graphics.import") && model.editRevision == revision, "a failed step placed graphics")
        let lines = args()
        try expect(lines.count == 2 && lines[0].contains("--preflight") && lines[1].contains("--srt \(words.path)")
                   && lines[1].contains("--log ") && lines[1].hasSuffix("render.log") && !lines[1].contains("--all")
                   && !lines.contains { $0.contains("--plan") }, "the helper got \(lines)")

        try begin("ok")
        try fm.removeItem(at: target)
        model.startGraphicsRun()
        try toEnd()
        try expect(Array(rpc.requests.prefix(4)) == ["motion_graphics.recover", "export", "export", "motion_graphics.import"],
                   "the round trip sent \(rpc.requests)")
        try expect(rpc.importParams["folder"] as? String == root.appendingPathComponent("out").path
                   && rpc.importParams["staged"] as? String == root.appendingPathComponent("out.staging").path,
                   "the import got \(rpc.importParams)")
        try wait("the helper to hear done") { answer() == "done" }
        try expect(Data(contentsOf: target) == first && record() == FolderExport.digest(first), "the words copy or its record is wrong")
        try expect(model.toast?.detail == summary && model.toast?.sticky == true, "the done toast reads “\(model.toast?.detail ?? "")”")

        try begin("hang")
        model.startGraphicsRun()
        try wait("rendering") { rendering() }
        try expect(model.canEditTimeline && model.graphicsRunBlocker == "A graphics render is already running.",
                   "a running render blocks editing or a second run")
        try expect(model.importMotionGraphicsBlocker == "A graphics render is already running.",
                   "a running render leaves Import Motion Graphics… open")
        let ask = model.confirmStopJobs
        model.confirmStopJobs = { _, _ in model.graphicsRun?.state = .placing; return true }
        try expect(!model.mayDropGraphicsRun("quit") && model.graphicsRun?.state == .placing,
                   "a run that began placing during the question was dropped")
        try expect(model.runExports([(.mp4, root.appendingPathComponent("placing.mp4"))]) == "Wait for the graphics to be placed."
                   && !model.isExporting, "an export started while the graphics were being placed")
        model.exportSelected([.srt])
        try expect(model.exportResult == .failed("Wait for the graphics to be placed.") && !model.isExporting,
                   "a subtitle export during placing did not say why it waited")
        model.exportResult = nil
        model.confirmStopJobs = ask
        model.cancelGraphicsRun()
        try expect(model.importMotionGraphicsBlocker == nil, "Import Motion Graphics… stays blocked after Cancel")
        try expect(model.graphicsRun == nil, "Cancel left the card")
        try wait("the helper to get the terminate signal") { answer() == "terminated" }

        try begin("ok")
        replace = false
        let mine = Data("my own words".utf8)
        try mine.write(to: target)
        let askedBefore = asked, recordBefore = try record()
        model.startGraphicsRun()
        try toEnd()
        try expect(asked == askedBefore + 1 && Data(contentsOf: target) == mine && record() == recordBefore,
                   "Keep changed the words file or its record")
        try expect(model.toast?.detail == summary + "\nwords.srt in the video folder was kept as it is.",
                   "the kept note reads “\(model.toast?.detail ?? "")”")
        try expect(args().last?.contains("--srt \(words.path)") == true, "the helper did not get the project's own words")
        try wait("the helper to hear done after Keep") { answer() == "done" }

        try begin("ok")
        replace = true
        model.canRedo = true
        model.startGraphicsRun()
        try wait("Ready") { model.graphicsRun?.state == .ready }
        try expect(!rpc.requests.contains("motion_graphics.import") && answer() == nil, "steps to redo did not stop the import")
        Task { await model.placeGraphics(byHand: true) }
        try wait("Place on Timeline") { model.graphicsRun == nil }
        try expect(rpc.requests.contains("motion_graphics.import"), "Place on Timeline sent no import")
        try wait("the helper to hear done after Place on Timeline") { answer() == "done" }
        model.canRedo = false

        try begin("ok")
        rpc.importError = "V3 Graphics is locked. Unlock it before importing graphics."
        model.startGraphicsRun()
        try wait("Could not place") { couldNotPlace() != nil }
        try expect(couldNotPlace() == rpc.importError && answer() == nil, "a refused import reads “\(couldNotPlace() ?? "")” or ended the helper")
        rpc.importError = nil
        Task { await model.placeGraphics(byHand: true) }
        try wait("Try Again") { model.graphicsRun == nil }
        try wait("the helper to hear done after Try Again") { answer() == "done" }

        try begin("ok")
        rpc.importError = "V3 Graphics is locked. Unlock it before importing graphics."
        model.startGraphicsRun()
        try wait("Could not place before Discard") { couldNotPlace() != nil }
        model.cancelGraphicsRun()
        try wait("the helper to hear discard") { answer() == "discard" }
        rpc.importError = nil

        try begin("ok")
        rpc.importError = "zz__q7 was placed after this render started; the staged graphics were discarded. Render again."
        rpc.importDropsStaged = true
        model.startGraphicsRun()
        try wait("the end of a run whose staged graphics are gone") { failure() != nil }
        try expect(failure()?.message == rpc.importError, "a refusal that dropped the staged graphics reads “\(failure()?.message ?? "")”")
        try wait("the helper to hear discard after the staged graphics are gone") { answer() == "discard" }
        try expect(rpc.requests.filter { $0 == "motion_graphics.import" }.count == 1, "the gone staged graphics were imported again: \(rpc.requests)")
        model.cancelGraphicsRun()
        rpc.importError = nil
        rpc.importDropsStaged = false

        try begin("ok")
        rpc.words = [first, second]
        model.startGraphicsRun()
        try wait("Ready after a changed narration") { model.graphicsRun?.state == .ready }
        try expect(!rpc.requests.contains("motion_graphics.import") && answer() == nil, "a changed narration did not stop the import")
        try expect(model.graphicsRun?.subtitle?.contains("narration changed") == true,
                   "the ready card does not say the narration changed: “\(model.graphicsRun?.subtitle ?? "")”")
        Task { await model.placeGraphics(byHand: true) }
        try toEnd()
        try expect(model.toast?.detail?.contains("The narration changed during the render. Run again to re-align.") == true,
                   "a changed narration is not noted: “\(model.toast?.detail ?? "")”")
        try wait("the helper to hear done after a changed narration") { answer() == "done" }
        rpc.words = [first]

        try begin("ok")
        rpc.status = "published_not_placed"
        model.startGraphicsRun()
        try wait("the published-not-placed message") { model.errorMessage?.contains("published but not placed") == true }
        try wait("the helper to hear done after publishing") { answer() == "done" }
        try expect(model.graphicsRun == nil && model.toast?.kind == .error, "published-not-placed left a card or a success toast")
        rpc.status = "placed"

        try fm.removeItem(at: folder.appendingPathComponent("visual-plan.md"))
        let briefNames = ["motion-graphics-brief.json", "motion-graphics-brief.md"]
        let ownBrief = briefNames.map { dir.appendingPathComponent($0) }
        let briefCopies = briefNames.map { folder.appendingPathComponent($0) }
        let briefData = [Data("{\"version\": 1}\n".utf8), Data("# Brief\n".utf8)]
        for (file, data) in zip(ownBrief, briefData) { try data.write(to: file) }
        func briefReply(_ extra: [String: Any] = [:]) -> [String: Any] {
            ["path": ownBrief[1].path, "json_path": ownBrief[0].path, "plan": "used", "timing": "recorded", "scenes": 2,
             "not_found": [String](), "split": [String](), "words_sha256": FolderExport.digest(first)].merging(extra) { $1 }
        }
        let planArgument = "--plan \(ownBrief[0].path)"
        let wordsBefore = try Data(contentsOf: target), exportsBefore = try ProjectBundle.open(dir).1.folderExports
        let revisionBefore = model.editRevision
        func untouched() throws -> Bool {
            try !briefCopies.contains { fm.fileExists(atPath: $0.path) } && Data(contentsOf: target) == wordsBefore
                && ProjectBundle.open(dir).1.folderExports == exportsBefore && model.editRevision == revisionBefore
        }
        let scriptChanged = "The script changed since the cut was built. Open the project again, then write the brief."
        let stops: [([String: Any]?, String)] = [
            (nil, scriptChanged),
            (briefReply(["plan": "stale", "scenes": 0]),
             "The coverage plan is missing or out of date. Plan coverage again: open Plan Coverage, choose Start over and tick Plan the graphics again too."),
            (briefReply(["scenes": 0, "not_found": ["SceneLost"]]), "None of the planned sentences was found in the cut: SceneLost."),
            (briefReply(["scenes": 0]), "This plan has no motion graphics. Nothing to align."),
        ]
        for (reply, message) in stops {
            try begin("ok")
            rpc.brief = reply
            rpc.briefError = reply == nil ? scriptChanged : nil
            model.startGraphicsRun()
            try wait("the stop “\(message)”") { failure() != nil }
            try expect(failure()?.message == message && failure()?.showLog == false, "a brief that cannot be used reads “\(failure()?.message ?? "")”")
            try expect(rpc.requests == ["motion_graphics.recover", "motion_graphics.brief"] && args().isEmpty,
                       "the stop “\(message)” sent \(rpc.requests) or started the helper \(args())")
            try expect(untouched(), "the stop “\(message)” changed the video folder, its record or the timeline")
            model.cancelGraphicsRun()
        }
        try expect(model.briefInfo?.line == "0 scenes · in project", "the card after a stopped round trip reads “\(model.briefInfo?.line ?? "")”")
        rpc.briefError = nil

        try begin("refuse")
        rpc.brief = briefReply()
        model.startGraphicsRun()
        try wait("the refusal of a video without visual-plan.md") { failure() != nil }
        try expect(failure()?.message == "The Remotion project is set up for “demo-video”, but this project is linked to “other-video”. The video folder and the timeline were not changed.",
                   "the refusal of a video without visual-plan.md reads “\(failure()?.message ?? "")”")
        try expect(rpc.requests == ["motion_graphics.recover", "motion_graphics.brief"] && args().count == 1
                   && args()[0].contains("--preflight") && args()[0].contains(planArgument) && untouched(),
                   "a refused check sent \(rpc.requests), started \(args()) or changed the video folder")
        model.cancelGraphicsRun()

        try begin("ok")
        rpc.words = [second]
        model.startGraphicsRun()
        try wait("the changed narration") { failure() != nil }
        try expect(failure()?.message == "The narration changed while the round trip was starting. Run again.",
                   "words that are not the brief's read “\(failure()?.message ?? "")”")
        try expect(rpc.requests == ["motion_graphics.recover", "motion_graphics.brief", "export"] && args().count == 1 && untouched(),
                   "words that are not the brief's sent \(rpc.requests), started \(args()) or changed the video folder")
        model.cancelGraphicsRun()
        rpc.words = [first]

        try begin("ok")
        let warning = "Graphics cover 35.0% of the recorded narration, over the 30% cap."
        rpc.brief = briefReply(["not_found": ["SceneLost"], "split": ["SceneSplit", "SceneBroken"], "warning": warning])
        model.startGraphicsRun()
        try toEnd()
        try expect(Array(rpc.requests.prefix(5)) == ["motion_graphics.recover", "motion_graphics.brief", "export", "export", "motion_graphics.import"],
                   "the round trip from the brief sent \(rpc.requests)")
        try expect(args().count == 2 && args().allSatisfy { $0.contains(planArgument) } && args()[1].contains("--srt \(words.path)"),
                   "the helper of a video without visual-plan.md got \(args())")
        try expect(briefCopies.map { try? Data(contentsOf: $0) } == briefData
                   && briefNames.map { try? ProjectBundle.open(dir).1.folderExports?[$0] } == briefData.map(FolderExport.digest),
                   "the brief's two files or their records are wrong after a round trip")
        try expect(model.toast?.detail == summary + "\n" + warning
                   + "\nIn the cut in more than one piece, so the graphic covers the first piece only: SceneSplit, SceneBroken.",
                   "the done toast of a split scene reads “\(model.toast?.detail ?? "")”")
        try expect(model.briefInfo == BriefInfo(url: briefCopies[1], sceneCount: 2, notFound: 1, recorded: true,
                                               place: .videoFolder, warning: warning),
                   "the card after a round trip: \(String(describing: model.briefInfo))")
        try wait("the helper to hear done after the brief") { answer() == "done" }

        try begin("ok")
        rpc.brief = briefReply()
        replace = false
        let kept = Data("# My own brief\n".utf8)
        try kept.write(to: briefCopies[1])
        model.startGraphicsRun()
        try toEnd()
        try expect(Data(contentsOf: briefCopies[1]) == kept && model.briefInfo?.place == .keptOlder
                   && model.toast?.detail == summary + "\nThe motion-graphics brief in the video folder was kept as it is."
                   && args().last?.contains(planArgument) == true, "Keep on the brief: “\(model.toast?.detail ?? "")” \(args())")
        try wait("the helper to hear done after Keep on the brief") { answer() == "done" }
        replace = true

        let scenesState = try EngineClient.decoder().decode(GraphicsState.self, from: Data(#"""
            {"slug": "demo-video", "published": "\#(root.path)/out", "problems": [], "jobs": {}, "scenes": [
             {"id": "Hook__SceneOne", "section": "Hook", "name": "SceneOne", "start_s": 0, "end_s": 4, "source": "present", "media": "stale",
              "blocked": null, "file": "002__Hook__SceneOne.mov", "overlay": false, "hint": false, "uses_webgl": false, "preview": "", "label": "Changed"}]}
            """#.utf8))
        model.liveGraphics.adopt(state: scenesState)
        rpc.brief = briefReply()
        try begin("ok")
        try expect(model.startGraphicsRun(only: "Hook__SceneOne") == nil && model.graphicsRun?.only == "Hook__SceneOne",
                   "Render one did not start or forgot its scene")
        try toEnd()
        try expect(args().last?.contains("--only Hook__SceneOne --placed Hook__SceneTwo") == true && args().last?.contains("--all") == false,
                   "Render one gave the helper \(args())")
        try expect(model.toast?.detail == summary, "a render whose timing was updated reads “\(model.toast?.detail ?? "")”")
        try wait("the helper to hear done after Render one") { answer() == "done" }

        try begin("ok")
        model.startGraphicsRun(all: true)
        try toEnd()
        try expect(args().last?.contains("--all") == true && args().last?.contains("--only") == false && !rpc.requests.contains("graphics.placed")
                   && !args().contains { $0.contains("--draft") },
                   "Render All Graphics Again gave the helper \(args()) and sent \(rpc.requests)")
        try wait("the helper to hear done after Render All Graphics Again") { answer() == "done" }

        try begin("ok")
        model.startGraphicsRun()
        try toEnd()
        try expect(args().count == 2 && !args().contains { $0.contains("--draft") || $0.contains("--all") },
                   "Render All gave the helper \(args())")
        try wait("the helper to hear done after Render All") { answer() == "done" }

        try begin("hang")
        try expect(model.startGraphicsRun(draft: true) == nil && model.graphicsRun?.draft == true, "a draft run did not start as a draft")
        try wait("rendering drafts") { rendering() }
        try expect(model.graphicsRun?.title.hasPrefix("Rendering drafts") == true, "the draft card reads “\(model.graphicsRun?.title ?? "")”")
        model.cancelGraphicsRun()
        try wait("the draft helper to get the signal") { answer() == "terminated" }

        try begin("ok")
        try expect(model.startGraphicsRun(draft: true) == nil, "a draft run did not start")
        try toEnd()
        try expect(args().count == 2 && args()[0].contains("--preflight") && args().allSatisfy { $0.contains("--draft") && !$0.contains("--all") }
                   && rpc.requests.contains("motion_graphics.import"), "a draft run gave the helper \(args()) and sent \(rpc.requests)")
        try wait("the helper to hear done after a draft run") { answer() == "done" }

        try begin("refuse-draft")
        model.startGraphicsRun(draft: true)
        try wait("the refusal of a draft run") { failure() != nil }
        try expect(failure()?.message == "The render script in this repository cannot render drafts yet. Update the video repo first. The video folder and the timeline were not changed."
                   && rpc.exports == 0, "a refused draft run reads “\(failure()?.message ?? "")” after \(rpc.exports) word exports")
        model.cancelGraphicsRun()

        let refusal = "Hook__SceneOne would shorten 002__Hook__SceneOne.mov, which other projects may trim; use Render all, and re-import in other projects that share the folder"
        try begin("refuse-only")
        model.startGraphicsRun(only: "Hook__SceneOne")
        try wait("the refusal of Render one") { failure() != nil }
        try expect(failure()?.message == refusal && failure()?.detail == [], "Render one's refusal reads “\(failure()?.message ?? "")”")
        model.cancelGraphicsRun()

        try begin("waiting")
        model.startGraphicsRun(only: "Hook__SceneOne")
        try wait("the wait for a graphics fix") { model.graphicsRun?.title == "Waiting for a graphics fix to be applied…" }
        model.cancelGraphicsRun()
        try expect(model.graphicsRun == nil, "Cancel left the waiting card")
        try wait("the waiting helper to get the terminate signal") { answer() == "terminated" }

        try begin("ok")
        try "live timing not updated: words.json changed".write(to: root.appendingPathComponent("note"), atomically: true, encoding: .utf8)
        model.startGraphicsRun()
        try toEnd()
        try expect(model.toast?.detail == summary + "\nLive timing not updated: words.json changed",
                   "the timing note reads “\(model.toast?.detail ?? "")”")

        try begin("timingfail")
        model.startGraphicsRun()
        try toEnd()
        try expect(model.toast?.detail == summary + "\nLive timing not updated: The graphics render stopped: disk full",
                   "a timing failure after done reads “\(model.toast?.detail ?? "")”")

        let shared = "Other projects that use this graphics folder must import it again before they export."
        try begin("ok")
        rpc.importNote = shared
        model.startGraphicsRun()
        try toEnd()
        try expect(model.toast?.detail == summary + "\n" + shared, "the import's note reads “\(model.toast?.detail ?? "")”")
        rpc.importNote = nil

        try begin("silent")
        let silentStart = Date()
        model.startGraphicsRun()
        try toEnd()
        try expect(Date().timeIntervalSince(silentStart) < 13 && model.toast?.detail == summary,
                   "a helper that never answers done took \(Date().timeIntervalSince(silentStart)) s or left “\(model.toast?.detail ?? "")”")
        model.liveGraphics.adopt(state: nil)

        try plan.write(to: folder.appendingPathComponent("visual-plan.md"))

        try begin("ok")
        try expect(model.startGraphicsRun(draft: true) == "Drafts need a video that uses the motion-graphics brief."
                   && model.graphicsRun == nil && args().isEmpty, "a draft run on the old plan started \(args())")

        try begin("hang")
        model.startGraphicsRun()
        try wait("rendering before the question") { rendering() }
        drop = false
        var questions = dropAsked
        try expect(!model.mayDropGraphicsRun("quit") && dropAsked == questions + 1 && rendering(), "Keep Running dropped the run")
        drop = true
        try expect(model.mayDropGraphicsRun("quit") && model.graphicsRun == nil, "Stop kept the run")
        try wait("the helper to get the signal after the question") { answer() == "terminated" }
        questions = dropAsked
        try expect(model.mayDropGraphicsRun("quit") && dropAsked == questions, "the question was asked with no run")

        try begin("hang")
        model.startGraphicsRun()
        try wait("rendering before teardown") { rendering() }
        questions = dropAsked
        model.teardown()
        try expect(model.graphicsRun == nil && dropAsked == questions, "teardown kept the run or asked")
        try wait("the helper to get the signal at teardown") { answer() == "terminated" }

        try begin("ok")
        model.engine = EngineClient(requestHandler: { method, params in
            if method == "script.get" { await model.teardown() }
            return try await rpc.call(method, params)
        })
        model.canRedo = true
        model.startGraphicsRun()
        try wait("Ready before the project closes") { model.graphicsRun?.state == .ready }
        var placed = false
        Task { await model.placeGraphics(byHand: true); placed = true }
        try wait("the end of a placement whose project closed") { placed }
        try expect(model.engine == nil && model.toast?.title != "Graphics aligned", "a placement told the next project “\(model.toast?.title ?? "")”")

        print("PASS  graphics run: refusal, failure, placing, the redo wait, retry, cancel, the words copy, and the brief’s scene list for a video without visual-plan.md")
        return true
    } catch {
        print("FAIL  graphics run: \(error)")
        return false
    }
}

@MainActor
final class GraphicsRunRPC {
    var requests: [String] = []
    var states = 0
    var words: [Data] = []
    var exports = 0
    var importError: String?
    var importDropsStaged = false
    var status = "placed"
    var importParams: [String: Any] = [:]
    var brief: [String: Any]?
    var briefError: String?
    var importNote: String?
    var chatMessages: [String: [String: Any]] = [:]
    var refitDone: [[String]] = []

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        if method == "graphics.state" {
            states += 1
            throw AppError("The graphics list is not stubbed.")
        }
        requests.append(method)
        switch method {
        case "graphics.placed":
            return Data(#"{"placed": ["Hook__SceneTwo"]}"#.utf8)
        case "motion_graphics.recover":
            return Data(#"{"ok": true}"#.utf8)
        case "graphics.preview.stop":
            return Data(#"{"stopped": true}"#.utf8)
        case "motion_graphics.refit_done":
            refitDone.append(params?["scenes"] as? [String] ?? [])
            return Data(#"{"refit": []}"#.utf8)
        case "chat.job":
            guard let id = params?["message_id"] as? String, var message = chatMessages[id],
                  var job = message["job"] as? [String: Any] else { throw AppError("Unknown chat job card") }
            job["state"] = params?["state"]
            job["text"] = params?["text"]
            message["job"] = job
            chatMessages[id] = message
            return try JSONSerialization.data(withJSONObject: ["message": message])
        case "export":
            guard let path = params?["out_srt"] as? String else { throw AppError("export without out_srt") }
            let url = URL(fileURLWithPath: path)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try words[min(exports, words.count - 1)].write(to: url)
            exports += 1
            return Data("{}".utf8)
        case "motion_graphics.brief":
            if let briefError { throw RpcError(code: -32602, message: briefError) }
            guard let brief else { throw AppError("Unexpected brief request") }
            return try JSONSerialization.data(withJSONObject: brief)
        case "motion_graphics.import":
            importParams = params ?? [:]
            if let importError {
                if importDropsStaged, let staged = params?["staged"] as? String { try? FileManager.default.removeItem(atPath: staged) }
                throw RpcError(code: -32602, message: importError)
            }
            return try JSONSerialization.data(withJSONObject: ["revision": 1, "can_undo": true, "can_redo": false, "log": [],
                "timeline": ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
                             "track_layout": ["version": 1, "tracks": [], "clips": []]],
                "motion_graphics": ["placed": 5, "kept": 2, "gaps": 8, "removed": 1, "status": status, "note": importNote as Any? ?? NSNull()]])
        default:
            throw AppError("Unexpected graphics run request \(method)")
        }
    }
}

@MainActor
func graphicsSelfCheckModel(_ root: URL, _ rpc: GraphicsRunRPC) throws -> AppModel {
    let folder = root.appendingPathComponent("videos/demo-video"), dir = root.appendingPathComponent("A.thegraycut")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    let script = root.appendingPathComponent("script.md")
    try "# Demo\n\n### Hook\n\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
    let (bundle, meta) = try ProjectBundle.create(at: dir, scriptSource: script, inputs: [])
    let helper = root.appendingPathComponent("helper.sh")
    try graphicsHelperStub.write(to: helper, atomically: true, encoding: .utf8)
    let model = AppModel()
    model.adopt(bundle, meta)
    model.phase = .review
    model.videoFolder = folder
    model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    model.graphicsHelperCommand = ["/bin/sh", helper.path]
    model.confirmFolderOverwrite = { _ in true }
    model.confirmGraphicsArchive = { _, _ in false }
    let briefs = ["motion-graphics-brief.json", "motion-graphics-brief.md"].map { dir.appendingPathComponent($0) }
    for (file, text) in zip(briefs, ["{\"version\": 1}\n", "# Brief\n"]) { try Data(text.utf8).write(to: file) }
    let words = Data("1\n00:00:00,000 --> 00:00:00,500\nFirst\n".utf8)
    rpc.words = [words]
    rpc.brief = ["path": briefs[1].path, "json_path": briefs[0].path, "plan": "used", "timing": "recorded", "scenes": 3,
                 "not_found": [String](), "split": [String](), "words_sha256": FolderExport.digest(words)]
    return model
}

let graphicsHelperStub = #"""
dir=$(dirname "$0")
gate() { while [ ! -f "$dir/go$1" ]; do [ -d "$dir" ] || exit 1; sleep 0.05; done; }
echo "$@" >> "$dir/args"
mode=$(cat "$dir/mode")
case " $* " in *" --preflight "*)
  if [ "$mode" = refuse ]; then
    echo '{"event": "error", "kind": "refused", "message": "The Remotion project is set up for “demo-video”, but this project is linked to “other-video”."}'
    exit 2
  fi
  case " $* " in *" --draft "*)
    if [ "$mode" = refuse-draft ]; then
      echo '{"event": "error", "kind": "refused", "message": "The render script in this repository cannot render drafts yet. Update the video repo first."}'
      exit 2
    fi;;
  esac
  if [ "$mode" = archive ]; then
    echo '{"event": "ok", "active": "old-video"}'
    exit 0
  fi
  echo '{"event": "ok"}'
  exit 0;;
esac
if [ "$mode" = refuse-only ]; then
  case " $* " in *" --only "*)
    echo '{"event": "error", "kind": "refused", "message": "Hook__SceneOne would shorten 002__Hook__SceneOne.mov, which other projects may trim; use Render all, and re-import in other projects that share the folder"}'
    exit 2;;
  esac
fi
case $mode in waiting|hang-build)
  sleep 30 &
  sleeper=$!
  trap 'kill $sleeper; echo terminated > "$dir/answer"; exit 130' TERM
  echo "{\"event\": \"step\", \"step\": \"${mode#hang-}\"}"
  wait
  exit 0;;
esac
if [ "$mode" = build ]; then
  echo '{"event": "step", "step": "build"}'
  gate 1
  echo '{"event": "build", "built": ["Hook__SceneA", "Hook__SceneB"], "total": 3}'
  echo '{"event": "status", "line": "Writing SceneC"}'
  gate 2
  echo "{\"event\": \"built\", \"result\": \"$(cat "$dir/result" 2>/dev/null || echo findings)\", \"report\": \"SceneC overlaps the caption.\"}"
  gate 3
fi
echo '{"event": "step", "step": "timing"}'
if [ "$mode" = fail ]; then
  echo '{"event": "error", "kind": "failed", "step": "scene-fit", "message": "The scene check failed.", "detail": ["Error: a cue runs past its scene"], "tail": []}'
  exit 1
fi
if [ "$mode" = hang ]; then
  sleep 30 &
  sleeper=$!
  trap 'kill $sleeper; echo terminated > "$dir/answer"; echo "{\"event\": \"error\", \"kind\": \"cancelled\", \"message\": \"The graphics render was cancelled.\"}"; exit 130' TERM
fi
echo '{"event": "step", "step": "render"}'
echo '{"event": "plan", "to_render": 1, "reused": 1, "segments": 2}'
[ "$mode" = build ] && gate 4
if [ "$mode" = hang ]; then
  wait
fi
echo '{"event": "segment", "rendered": 1, "number": 2, "file": "002__Hook__SceneOne.mov"}'
mkdir -p "$dir/out.staging"
echo "{\"event\": \"staged\", \"staged\": \"$dir/out.staging\", \"published\": \"$dir/out\", \"to_render\": 1, \"reused\": 1, \"segments\": 2}"
read answer
echo "$answer" > "$dir/answer"
if [ "$answer" = done ]; then
  if [ "$mode" = silent ]; then
    sleep 12
    exit 0
  fi
  if [ "$mode" = timingfail ]; then
    echo '{"event": "error", "kind": "failed", "step": null, "message": "The graphics render stopped: disk full", "detail": [], "tail": []}'
    exit 1
  fi
  note=$(cat "$dir/note" 2>/dev/null || echo "live timing updated")
  echo "{\"event\": \"done\", \"note\": \"$note\"}"
fi
"""#
