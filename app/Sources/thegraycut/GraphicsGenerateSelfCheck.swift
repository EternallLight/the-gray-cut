import Foundation

@MainActor
func runGraphicsGenerateSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-graphics-generate-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    func expect(_ condition: Bool, _ message: String) throws {
        guard condition else { throw AppError(message) }
    }
    func wait(_ what: String, _ condition: () -> Bool) throws {
        let deadline = Date().addingTimeInterval(20)
        while !condition(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
        try expect(condition(), "timed out waiting for \(what)")
    }

    let folder = root.appendingPathComponent("videos/demo-video")
    let dir = root.appendingPathComponent("A.thegraycut")
    let work = dir.appendingPathComponent("cache/graphics")
    let briefNames = ["motion-graphics-brief.json", "motion-graphics-brief.md"]
    let ownBrief = briefNames.map { dir.appendingPathComponent($0) }
    let briefCopies = briefNames.map { folder.appendingPathComponent($0) }
    let rpc = GraphicsRunRPC()
    let model: AppModel
    do {
        model = try graphicsSelfCheckModel(root, rpc)
    } catch {
        print("FAIL  generate: set-up: \(error)")
        return false
    }
    defer { model.cancelGraphicsRun(); model.teardown() }
    var replace = true, archiveAnswer = false
    var archiveAsked: [[String]] = []
    model.confirmFolderOverwrite = { _ in replace }
    model.confirmGraphicsArchive = { other, this in archiveAsked.append([other, this]); return archiveAnswer }

    func file(_ name: String) -> URL { root.appendingPathComponent(name) }
    func answer() -> String? {
        (try? String(contentsOf: file("answer"), encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    func args() -> [String] {
        ((try? String(contentsOf: file("args"), encoding: .utf8)) ?? "").split(separator: "\n").map(String.init)
    }
    func begin(_ mode: String) throws {
        try mode.write(to: file("mode"), atomically: true, encoding: .utf8)
        for name in ["args", "answer", "go1", "go2", "go3", "go4"] { try? fm.removeItem(at: file(name)) }
        rpc.requests = []; rpc.exports = 0
        model.errorMessage = nil; model.toast = nil
        archiveAsked = []
    }
    func go(_ gate: Int) throws { try Data().write(to: file("go\(gate)")) }
    func failure() -> String? {
        if case .failed(let message, _, _) = model.graphicsRun?.state { return message } else { return nil }
    }
    func toEnd() throws { try wait("the end of the round trip") { model.graphicsRun == nil && model.toast?.title == "Graphics aligned" } }
    func state(_ problems: String, label: String) throws -> GraphicsState {
        try EngineClient.decoder().decode(GraphicsState.self, from: Data(#"""
            {"slug": "demo-video", "published": "\#(root.path)/out", "problems": [\#(problems)], "jobs": {}, "scenes": [
             {"id": "Hook__SceneOne", "section": "Hook", "name": "SceneOne", "start_s": 0, "end_s": 4, "source": "missing", "media": "none",
              "blocked": null, "file": null, "overlay": false, "hint": false, "uses_webgl": false, "preview": "", "label": "\#(label)"}]}
            """#.utf8))
    }
    let offText = "Live preview is off while scenes are built."

    var ok = true
    func check(_ name: String, _ body: () throws -> Void) {
        do {
            try body()
            print("PASS  generate: \(name)")
        } catch {
            ok = false
            print("FAIL  generate: \(name): \(error)")
            model.cancelGraphicsRun()
        }
    }

    check("G1 the Generate blocker lets unbuilt scenes and another current video through") {
        try expect(model.generateBlocker == nil, "a ready project blocks Generate: \(model.generateBlocker ?? "")")
        model.liveGraphics.adopt(state: try state("", label: "Not built"))
        try expect(model.generateBlocker == nil, "unbuilt scenes block Generate: \(model.generateBlocker ?? "")")
        try expect(model.graphicsRenderBlocker(only: nil) == graphicsUnbuiltBlocker(1, of: 1),
                   "Render All no longer refuses unbuilt scenes: \(model.graphicsRenderBlocker(only: nil) ?? "")")
        for kind in ["other-video", "no-video", "not-in-plan"] {
            model.liveGraphics.adopt(state: try state(#"{"kind": "\#(kind)", "message": "Not this video.", "blocking": true}"#, label: "Not built"))
            try expect(model.generateBlocker == nil, "a \(kind) problem blocks Generate: \(model.generateBlocker ?? "")")
        }
        model.liveGraphics.adopt(state: try state(#"{"kind": "old-manifest", "message": "The manifest is old.", "blocking": true}"#, label: "Not built"))
        try expect(model.generateBlocker == "The manifest is old.", "another blocking problem reads \(model.generateBlocker ?? "nil")")
        model.liveGraphics.adopt(state: nil)
        model.liveGraphicsJobIDs = ["job-1"]
        try expect(model.generateBlocker == "A graphics fix is running or waiting for your answer in the chat. Generate when it ends.",
                   "a live fix job reads \(model.generateBlocker ?? "nil")")
        try expect(model.startGenerate() == model.generateBlocker && model.graphicsRun == nil, "Generate started during a fix job")
        model.liveGraphicsJobIDs = []
        let plan = folder.appendingPathComponent("visual-plan.md")
        try Data("plan".utf8).write(to: plan)
        try expect(model.generateBlocker == "This video still uses visual-plan.md. Generate needs the motion-graphics brief: plan coverage again.",
                   "the old flow reads \(model.generateBlocker ?? "nil")")
        try fm.removeItem(at: plan)
        model.videoFolder = nil
        try expect(model.generateBlocker == "Link a video folder first.", "no linked folder reads \(model.generateBlocker ?? "nil")")
        model.videoFolder = folder
    }

    check("G2 a kept older brief stops Generate before the helper starts") {
        try begin("ok")
        replace = false
        defer { replace = true }
        try Data("# My own brief\n".utf8).write(to: briefCopies[1])
        try expect(model.startGenerate() == nil && model.graphicsRun?.generate?.stage == .brief, "Generate did not start at the brief")
        try wait("the kept-older stop") { failure() != nil }
        try expect(failure() == "You kept the older brief in the video folder. Generate stopped, because the build and the render would read different briefs.",
                   "the kept brief reads \(failure() ?? "")")
        try expect(!args().isEmpty && args().allSatisfy { $0.contains("--preflight") }, "the helper started: \(args())")
        model.cancelGraphicsRun()
    }

    check("G3 the archive question") {
        try begin("archive")
        archiveAnswer = false
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the archive question") { !archiveAsked.isEmpty }
        try expect(archiveAsked == [["old-video", "demo-video"]] && model.graphicsRun == nil,
                   "No to the question asked \(archiveAsked) or kept the run")
        try expect(args().count == 1 && args()[0].contains("--preflight") && args()[0].contains("--build \(work.path)"),
                   "No to the question started the helper: \(args())")
        try begin("archive")
        archiveAnswer = true
        try expect(model.startGenerate() == nil, "Generate did not start after Yes")
        try toEnd()
        let run = args().last ?? ""
        try expect(archiveAsked.count == 1 && args().count == 2, "Yes asked \(archiveAsked) and ran \(args())")
        for part in ["--build \(work.path)", "--archive old-video", "--draft", "--plan \(ownBrief[0].path)", "--video-folder \(folder.path)"] {
            try expect(run.contains(part), "the helper's arguments lack \(part): \(run)")
        }
        try wait("the helper to hear done after the archive") { answer() == "done" }
    }

    check("G4 notes become build notes") {
        try begin("ok")
        try expect(model.startGenerate(notes: ["A", "B"]) == nil, "Generate with notes did not start")
        try toEnd()
        try expect(args().last?.contains("--build-note A --build-note B") == true && archiveAsked.isEmpty,
                   "the notes reached the helper as \(args()) or the question was asked \(archiveAsked)")
        try wait("the helper to hear done after notes") { answer() == "done" }
    }

    check("G5 the build's events move the stages") {
        try begin("build")
        let states = rpc.states
        model.canRedo = true
        defer { model.canRedo = false }
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the build step") { model.graphicsBuilding && rpc.requests.contains("graphics.preview.stop") }
        try expect(rpc.requests.filter { $0 == "graphics.preview.stop" }.count == 1 && model.graphicsRun?.stageLine == "Building scenes",
                   "the build step sent \(rpc.requests) and reads \(model.graphicsRun?.stageLine ?? "nil")")
        try go(1)
        try wait("the build count") { model.graphicsRun?.stageLine == "Building scenes · 2 of 3" && model.graphicsRun?.generate?.line == "Writing SceneC" }
        try go(2)
        try wait("the passed build") { model.graphicsRun?.generate?.stage == .previews && rpc.states == states + 1 }
        try expect(model.graphicsRun?.notes == ["The build's check left findings. Ask the chat to fix them:\nSceneC overlaps the caption."],
                   "the findings note reads \(model.graphicsRun?.notes ?? [])")
        try expect(model.graphicsRun?.stageLine == "Making previews", "before the plan the stage reads \(model.graphicsRun?.stageLine ?? "nil")")
        try go(3)
        try wait("the previews") { model.graphicsRun?.stageLine == "Making previews · 1 of 1" }
        try go(4)
        try wait("the staged files") { model.graphicsRun?.state == .ready }
        try expect(model.graphicsRun?.generate?.stage == .placing && model.graphicsRun?.stageLine == "Placing on the timeline"
                   && rpc.requests.filter { $0 == "graphics.preview.stop" }.count == 1,
                   "after staged the stage is \(String(describing: model.graphicsRun?.generate?.stage))")
        Task { await model.placeGraphics(byHand: true) }
        try toEnd()
        try expect(model.toast?.detail?.contains("Ask the chat to fix them:\nSceneC overlaps the caption.") == true,
                   "the toast lacks the findings: \(model.toast?.detail ?? "")")
        try wait("the helper to hear done after the build") { answer() == "done" }
    }

    check("G6 the live preview is off while scenes are built") {
        try begin("build")
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the build step") { model.graphicsBuilding }
        try expect(model.liveGraphics.label == offText, "the live label reads \(model.liveGraphics.label ?? "nil")")
        try go(1)
        try go(2)
        try wait("the passed build") { model.graphicsRun?.generate?.stage == .previews }
        try expect(model.liveGraphics.label != offText, "the live label stays off after the build")
        model.cancelGraphicsRun()
    }

    check("G7 Stop during the build ends the helper") {
        try begin("hang-build")
        let states = rpc.states
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the build step") { model.graphicsBuilding }
        model.cancelGraphicsRun()
        try expect(model.graphicsRun == nil && !model.graphicsBuilding && model.liveGraphics.label != offText,
                   "Stop kept the run or the live label")
        try wait("the helper to get the terminate signal") { answer() == "terminated" }
        try wait("a list refresh after the stopped build") { rpc.states > states }
    }

    check("G8 the idle card picks its button, counts and caption") {
        func card(_ labels: [String], cut: Bool = false, old: Bool = false, generate: String? = "G", render: String? = "R") -> GraphicsCardModel {
            graphicsCardModel(rows: labels.enumerated().map { row("Hook__Scene\($0.offset)", $0.element) },
                              generateBlocker: generate, renderBlocker: render, awaitsCut: cut, oldFlow: old)
        }
        let cut = "Build the cut first. Generate times the scenes to the real voice."
        let cases: [(String, GraphicsCardModel, GraphicsCardModel)] = [
            ("f", card(["Rendered"], cut: true, generate: nil), GraphicsCardModel(primary: .generate, blocker: "Build the cut first.", caption: cut)),
            ("old plan", card([], old: true, render: nil),
             GraphicsCardModel(primary: .renderAll, blocker: nil, caption: "This video uses visual-plan.md. Render All times, renders and places its scenes.")),
            ("f with another blocker", card([], cut: true), GraphicsCardModel(primary: .generate, blocker: "G", caption: cut)),
            ("a", card([]), GraphicsCardModel(primary: .generate, blocker: "G",
                                              caption: "Writes the brief, builds every scene and puts drafts on the timeline. About an hour.")),
            ("unbuilt", card(["Rendered", "Not built", "Missing", "Source missing"]),
             GraphicsCardModel(title: "2 of 4 built", primary: .generate, blocker: "G",
                               caption: "Generate builds the rest and puts drafts on the timeline.", progress: 0.5)),
            ("all missing", card(["Missing", "Missing", "Missing"]),
             GraphicsCardModel(title: "3 scenes built", primary: .generate, blocker: "G", caption: "Generate puts drafts on the timeline.")),
            ("all drafts", card(["Draft", "Draft"]),
             GraphicsCardModel(title: "2 drafts ready", subtitle: "Quarter-size drafts on the Graphics track", primary: .renderAll,
                               blocker: "R", caption: "2 to render")),
            ("mixed", card(["Rendered", "Missing", "Draft", "Changed", "Draft", "Rendered"]),
             GraphicsCardModel(title: "2 of 6 rendered", subtitle: "1 changed · 2 drafts · 1 missing", primary: .renderAll, blocker: "R",
                               caption: "4 to render", progress: 2.0 / 6)),
            ("all rendered", card(["Rendered", "Rendered"], render: nil),
             GraphicsCardModel(title: "2 of 2 rendered", primary: .renderAll, blocker: nil, caption: "Every scene is rendered", progress: 1)),
        ]
        for (name, got, want) in cases { try expect(got == want, "\(name) reads \(got), not \(want)") }
    }

    check("G9 the … menu holds four items and Open brief needs a brief") {
        model.briefInfo = nil
        let sections = model.graphicsMenuItems
        let items = sections.flatMap { $0 }
        try expect(items.map(\.title) == ["Generate Motion Graphics", "Write brief only", "Import motion graphics…", "Open brief in Finder"]
                   && sections.map(\.count) == [3, 1], "the menu reads \(sections.map { $0.map(\.title) })")
        try expect(items[0].blocker == model.generateBlocker && items[1].blocker == model.briefBlocker,
                   "Generate and Write brief only read \(items.map(\.blocker))")
        try expect(items[3].blocker == "No brief yet.", "Open brief in Finder without a brief reads \(items[3].blocker ?? "nil")")
        model.briefInfo = BriefInfo(url: ownBrief[1], sceneCount: 3, place: .videoFolder)
        try expect(model.graphicsMenuItems.flatMap { $0 }[3].blocker == nil, "Open brief in Finder stays blocked with a brief")
    }

    check("G10 unbuilt rows read Built or Waiting only while scenes are built") {
        let rows = [row("Hook__A", "Not built"), row("Hook__B", "Source missing"), row("Hook__C", "Rendered")]
        var run = GraphicsRun(state: .preparing("Building scenes…"), startedAt: Date(), log: root,
                              generate: GenerateProgress(stage: .building, built: ["Hook__A", "Hook__C"], total: 3))
        try expect(graphicsBuildRows(rows, run: run).map(\.label) == ["Built", "Waiting", "Rendered"],
                   "during the build the rows read \(graphicsBuildRows(rows, run: run).map(\.label))")
        run.generate?.stage = .previews
        try expect(graphicsBuildRows(rows, run: run) == rows, "after the build the rows read \(graphicsBuildRows(rows, run: run).map(\.label))")
        try expect(graphicsBuildRows(rows, run: nil) == rows, "without a run the rows changed")
        run.generate?.stage = .building
        run.state = .failed(message: "21 scenes are not built.", detail: [], showLog: false)
        try expect(graphicsBuildRows(rows, run: run) == rows, "after a failed build the rows read \(graphicsBuildRows(rows, run: run).map(\.label))")
    }

    check("G11 a build that fails turns the live preview back on") {
        try begin("hang-build")
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the build step") { model.graphicsBuilding }
        model.failGraphicsRun("21 scenes are not built.")
        try expect(!model.graphicsBuilding && model.liveGraphics.label != offText,
                   "the failed build keeps the live label: \(model.liveGraphics.label ?? "nil")")
        model.cancelGraphicsRun()
        try wait("the helper to get the terminate signal") { answer() == "terminated" }
    }

    check("G12 the helper stub stops waiting once its folder is gone") {
        let own = root.appendingPathComponent("orphan")
        try fm.createDirectory(at: own, withIntermediateDirectories: true)
        let stub = own.appendingPathComponent("helper.sh")
        try graphicsHelperStub.write(to: stub, atomically: true, encoding: .utf8)
        try "build".write(to: own.appendingPathComponent("mode"), atomically: true, encoding: .utf8)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        process.arguments = [stub.path]
        process.standardOutput = FileHandle.nullDevice
        try process.run()
        defer { if process.isRunning { process.terminate() } }
        try wait("the stub to reach its first gate") { fm.fileExists(atPath: own.appendingPathComponent("args").path) }
        try fm.removeItem(at: own)
        try wait("the stub to exit after its folder was removed") { !process.isRunning }
    }

    return ok
}

private func row(_ id: String, _ label: String) -> GraphicsListRow {
    GraphicsListRow(id: id, number: nil, title: id, section: "Hook", file: nil, durationS: 4, label: label, blocked: nil,
                    jobID: nil, mediaID: nil, placed: false, seekS: 0)
}
