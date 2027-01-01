import Foundation

@MainActor
func runBriefFolderSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-brief-folder-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        func wait(_ what: String, _ done: () -> Bool) throws {
            let deadline = Date().addingTimeInterval(5)
            while !done(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(done(), "timed out waiting for \(what)")
        }

        let olderReply = try EngineClient.decoder().decode(BriefReply.self, from: Data(#"{"path":"/p/brief.md","plan":"used","scenes":1}"#.utf8))
        try expect(olderReply.jsonPath == nil && olderReply.wordsSha256 == nil && olderReply.record == nil && olderReply.warning == nil,
                   "an older engine's brief reply no longer decodes")

        let anywhere = URL(fileURLWithPath: "/p/motion-graphics-brief.md")
        let cards = [
            BriefInfo(url: anywhere, sceneCount: 13, place: .videoFolder),
            BriefInfo(url: anywhere, sceneCount: 13, place: .keptOlder),
            BriefInfo(url: anywhere, sceneCount: 13, place: .projectOnly),
            BriefInfo(url: anywhere, sceneCount: 13, place: .oldFlow),
            BriefInfo(url: anywhere, sceneCount: 12, notFound: 1, recorded: true, place: .videoFolder),
            BriefInfo(url: anywhere, sceneCount: 0, planned: false, place: .videoFolder),
            BriefInfo(url: anywhere, sceneCount: 0, planned: false, recorded: true, place: .projectOnly),
            BriefInfo(url: anywhere, sceneCount: 1, notFound: 2, recorded: true, place: .keptOlder),
        ]
        try expect(cards.map(\.line) == ["13 scenes · in folder", "13 scenes · older kept", "13 scenes · in project", "13 scenes · old flow",
                                         "12 scenes · 1 not found", "No scenes · plan first", "No scenes · open Plan Coverage",
                                         "1 scene · 2 not found"], "the card's lines are wrong: \(cards.map(\.line))")
        try expect(cards.map(\.detail) == [
            "13 scenes · brief and scene list in the video folder",
            "13 scenes · kept the older brief in the video folder",
            "13 scenes · in the project only",
            "13 scenes · in the project only: the video folder holds visual-plan.md, so this video stays on the old flow",
            "12 scenes · 1 planned sentence was not found in the cut · brief and scene list in the video folder",
            "No scenes: the coverage plan is missing or out of date. Run Plan Coverage first.",
            "No scenes: the coverage plan is missing or out of date. Open Plan Coverage, choose Start over and tick Plan the graphics again too.",
            "1 scene · 2 planned sentences were not found in the cut · kept the older brief in the video folder",
        ], "the card's tooltips are wrong: \(cards.map(\.detail))")

        func reply(plan: String = "used", scenes: Int = 13, notFound: [String] = []) -> BriefReply {
            BriefReply(path: "/p/motion-graphics-brief.md", plan: plan, scenes: scenes, jsonPath: "/p/motion-graphics-brief.json",
                       timing: "recorded", notFound: notFound)
        }
        try expect(AppModel.briefStop(reply()) == nil && AppModel.briefStop(reply(scenes: 12, notFound: ["SceneLost"])) == nil,
                   "a brief with scenes stops the round trip")
        try expect(AppModel.briefStop(reply(plan: "stale", scenes: 0))
                   == "The coverage plan is missing or out of date. Plan coverage again: open Plan Coverage, choose Start over and tick Plan the graphics again too."
                   && AppModel.briefStop(reply(plan: "none", scenes: 0)) == AppModel.briefStop(reply(plan: "stale", scenes: 0)),
                   "a missing or stale plan does not stop the round trip with its sentence")
        try expect(AppModel.briefStop(reply(scenes: 0, notFound: ["SceneOne", "SceneTwo"]))
                   == "None of the planned sentences was found in the cut: SceneOne, SceneTwo.",
                   "planned sentences that are all missing do not stop the round trip with their names")
        try expect(AppModel.briefStop(reply(scenes: 0)) == "This plan has no motion graphics. Nothing to align.",
                   "a plan without graphics does not stop the round trip with its sentence")

        let folder = root.appendingPathComponent("videos/demo-video")
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("A.thegraycut"), scriptSource: nil, inputs: [])
        let model = AppModel()
        defer { model.teardown() }
        model.adopt(bundle, meta)
        model.phase = .review
        model.videoFolder = folder
        var questions: [String] = []
        var replace = false
        var shown: [URL] = []
        model.confirmFolderOverwrite = { questions.append($0.lastPathComponent); return replace }
        model.showInFinder = { shown.append($0) }
        let names = ["motion-graphics-brief.json", "motion-graphics-brief.md"]
        let own = names.map { bundle.dir.appendingPathComponent($0) }
        let copy = names.map { folder.appendingPathComponent($0) }
        let stub = BriefFolderStub(data: own[0], text: own[1])
        model.engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
        func digests() throws -> [String?] { try names.map { try ProjectBundle.open(bundle.dir).1.folderExports?[$0] } }
        func inFolder() -> [Data?] { copy.map { try? Data(contentsOf: $0) } }
        func plan(_ data: String, _ text: String = "# Brief\n") throws {
            (stub.data, stub.text) = (Data(data.utf8), Data(text.utf8))
            let before = stub.calls.count
            model.planCoverage()
            try wait("the plan") { !model.coveragePlanning && stub.calls.count == before + 1 }
        }
        func brief(_ data: String, _ text: String = "# Brief\n") throws {
            (stub.data, stub.text) = (Data(data.utf8), Data(text.utf8))
            let before = stub.calls.count
            model.writeMotionGraphicsBrief()
            try wait("the brief") { stub.calls.count == before + 1 && model.brollMutationCount == 0 && !model.writingBrief }
        }

        let ref = Data("jpeg".utf8)
        try fm.createDirectory(at: bundle.dir.appendingPathComponent("motion-graphics-refs"), withIntermediateDirectories: true)
        try ref.write(to: bundle.dir.appendingPathComponent("motion-graphics-refs/SceneA-1.jpg"))
        try plan("{\"version\": 1}\n")
        try wait("the graphics list to be read after the plan") { stub.listReads > 0 }
        try expect(inFolder() == [stub.data, stub.text] && digests() == [stub.data, stub.text].map(FolderExport.digest) && questions.isEmpty,
                   "a plan did not copy the brief's two files into the video folder and record them")
        try expect((try? Data(contentsOf: folder.appendingPathComponent("motion-graphics-refs/SceneA-1.jpg"))) == ref,
                   "a plan did not copy the brief's ref frames into the video folder")
        try expect(model.briefInfo == BriefInfo(url: copy[1], sceneCount: 13, place: .videoFolder) && shown.isEmpty,
                   "card after a plan: \(String(describing: model.briefInfo))")

        try brief("{\"version\": 1, \"second\": true}\n", "# Brief\n\nsecond\n")
        try expect(inFolder() == [stub.data, stub.text] && digests() == [stub.data, stub.text].map(FolderExport.digest) && questions.isEmpty
                   && shown == [copy[1]] && model.briefInfo?.place == .videoFolder,
                   "the hand action did not replace the app's own copies without a question: \(questions) \(shown)")
        let second = [stub.data, stub.text]

        let hand = Data("{\"changed\": \"by hand\"}\n".utf8)
        try hand.write(to: copy[0])
        try brief("{\"version\": 1, \"third\": true}\n", "# Brief\n\nthird\n")
        try expect(questions == [names[0]] && inFolder() == [hand, second[1]] && digests() == second.map(FolderExport.digest),
                   "Keep changed the hand-edited scene list or its record: \(questions)")
        try expect(model.briefInfo == BriefInfo(url: own[1], sceneCount: 13, place: .keptOlder) && shown.last == own[1],
                   "card after Keep: \(String(describing: model.briefInfo))")

        replace = true
        try plan("{\"version\": 1, \"fourth\": true}\n", "# Brief\n\nfourth\n")
        try expect(questions == [names[0], names[0]] && inFolder() == [stub.data, stub.text]
                   && digests() == [stub.data, stub.text].map(FolderExport.digest) && model.briefInfo?.place == .videoFolder
                   && model.briefInfo?.url == copy[1], "Replace did not write the scene list: \(questions)")
        let fourth = [stub.data, stub.text], recorded = try digests()

        stub.brief = false
        stub.extra = ["warning": "The clips were placed, but the motion-graphics brief or the record list could not be saved: disk full"]
        try plan("{\"version\": 1, \"unsaved\": true}\n")
        try expect(inFolder() == fourth && digests() == recorded && model.errorMessage?.contains("disk full") == true
                   && model.briefInfo?.place == .videoFolder, "a plan without a brief copied something or hid the warning")
        stub.brief = true
        stub.extra = [:]
        model.errorMessage = nil

        try Data("old plan".utf8).write(to: folder.appendingPathComponent("visual-plan.md"))
        try plan("{\"version\": 1, \"old flow\": true}\n")
        try expect(inFolder() == fourth && digests() == recorded && questions.count == 2
                   && model.briefInfo == BriefInfo(url: own[1], sceneCount: 13, place: .oldFlow),
                   "a folder with visual-plan.md got a copy: \(String(describing: model.briefInfo))")
        try brief("{\"version\": 1, \"old flow\": 2}\n")
        try expect(inFolder() == fourth && model.briefInfo?.place == .oldFlow && shown.last == own[1],
                   "the hand action copied into a folder with visual-plan.md")
        try fm.removeItem(at: folder.appendingPathComponent("visual-plan.md"))
        try fm.createDirectory(at: folder.appendingPathComponent("visual-plan.md"), withIntermediateDirectories: true)
        try expect(!model.videoFolderOnOldFlow, "a folder named visual-plan.md counts as the old plan")
        try fm.removeItem(at: folder.appendingPathComponent("visual-plan.md"))

        stub.extra = ["plan": "stale", "scenes": 0]
        try brief("{\"version\": 1, \"plan\": \"stale\"}\n")
        try expect(model.briefInfo?.line == "No scenes · plan first" && inFolder() == [stub.data, stub.text],
                   "a brief without a plan: \(String(describing: model.briefInfo))")
        stub.extra = ["plan": "stale", "scenes": 0, "timing": "recorded"]
        try brief("{\"version\": 1, \"plan\": \"stale\", \"recorded\": true}\n")
        try expect(model.briefInfo?.line == "No scenes · open Plan Coverage", "a brief without a plan, with a cut: \(model.briefInfo?.line ?? "nil")")
        stub.extra = ["scenes": 12, "not_found": ["SceneLost"], "timing": "recorded"]
        try brief("{\"version\": 1, \"not_found\": [\"SceneLost\"]}\n")
        try expect(model.briefInfo?.line == "12 scenes · 1 not found" && model.briefInfo?.url == copy[1],
                   "a brief with a sentence that was not found: \(String(describing: model.briefInfo))")
        let warning = "Graphics cover 35.0% of the recorded narration, over the 30% cap."
        stub.extra["warning"] = warning
        try brief("{\"version\": 1, \"over_cap\": true}\n")
        try expect(model.briefInfo?.line == "12 scenes · over cap" && model.briefInfo?.detail.contains(warning) == true
                   && model.toast?.detail == warning && inFolder() == [stub.data, stub.text],
                   "a brief over the recorded cap does not show a warning and continue")
        stub.extra = [:]

        for index in names.indices {
            let saved = inFolder(), savedDigests = try digests(), asked = questions.count
            try hand.write(to: copy[index])
            replace = false
            try brief("{\"version\": 1, \"kept\": \(index)}\n", "# Changed brief \(index)\n")
            var expected = saved
            expected[index] = hand
            try expect(inFolder() == expected && digests() == savedDigests && questions.count == asked + 1
                       && questions.last == names[index] && model.briefInfo?.place == .keptOlder,
                       "Keep did not preserve both files when \(names[index]) was changed")
            replace = true
            try brief("{\"version\": 1, \"replaced\": \(index)}\n", "# Replaced brief \(index)\n")
            try expect(inFolder() == [stub.data, stub.text] && digests() == [stub.data, stub.text].map(FolderExport.digest),
                       "Replace did not update both files when \(names[index]) was changed")
        }

        try hand.write(to: copy[0])
        try hand.write(to: copy[1])
        let bothEdited = inFolder(), bothDigests = try digests()
        model.confirmFolderOverwrite = { questions.append($0.lastPathComponent); return $0 == copy[0] }
        try brief("{\"version\": 1, \"mixed_answers\": true}\n", "# Mixed answers\n")
        try expect(inFolder() == bothEdited && digests() == bothDigests && Array(questions.suffix(2)) == names
                   && model.briefInfo?.place == .keptOlder, "Replace then Keep changed one of the brief files")
        model.confirmFolderOverwrite = { questions.append($0.lastPathComponent); return replace }
        try brief("{\"version\": 1, \"both_replaced\": true}\n", "# Both replaced\n")

        model.writingBrief = true
        let briefBlocker = model.graphicsRunBlocker
        model.startGraphicsRun()
        try expect(briefBlocker != nil && model.graphicsRun == nil,
                   "Align and Render Graphics can start while a brief request is waiting")
        model.writingBrief = false

        let callsBeforeRender = stub.calls.count, filesBeforeRender = inFolder()
        model.graphicsRun = GraphicsRun(state: .preparing("Checking…"), startedAt: Date(), log: root.appendingPathComponent("render.log"))
        let renderBlocker = model.briefBlocker
        model.writeMotionGraphicsBrief()
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
        try expect(renderBlocker != nil && stub.calls.count == callsBeforeRender && inFolder() == filesBeforeRender,
                   "Write Motion-Graphics Brief can replace the scene list while graphics timing is starting")
        model.graphicsRun = nil

        let savedPair = inFolder(), savedDigests = try digests()
        try Data("new scene list\n".utf8).write(to: own[0])
        try Data("new brief\n".utf8).write(to: own[1])
        let fresh = BriefReply(path: own[1].path, plan: "used", scenes: 13, jsonPath: own[0].path)
        do {
            try fm.setAttributes([.immutable: true], ofItemAtPath: copy[1].path)
            defer { try? fm.setAttributes([.immutable: false], ofItemAtPath: copy[1].path) }
            let info = model.copyBrief(fresh)
            try expect(info.place == .projectOnly && inFolder() == savedPair && digests() == savedDigests
                       && model.errorMessage?.contains("Could not copy") == true,
                       "a second-file write failure did not restore both brief files and their digests")
        }
        model.errorMessage = nil
        let savedMeta = try Data(contentsOf: bundle.metaPath)
        try fm.removeItem(at: bundle.metaPath)
        try fm.createDirectory(at: bundle.metaPath, withIntermediateDirectories: false)
        let failedSave = model.copyBrief(fresh)
        try expect(failedSave.place == .projectOnly && inFolder() == savedPair && model.errorMessage?.contains("Could not copy") == true,
                   "a digest-save failure did not restore both brief files")
        try fm.removeItem(at: bundle.metaPath)
        try savedMeta.write(to: bundle.metaPath)
        try expect(try digests() == savedDigests, "a failed copy changed the saved digests")
        model.errorMessage = nil

        let before = try digests(), asked = questions.count
        func alone(_ linked: URL?, _ what: String) throws {
            model.videoFolder = linked
            try plan("{\"version\": 1, \"alone\": \"\(what)\"}\n")
            try expect(model.briefInfo == BriefInfo(url: own[1], sceneCount: 13, place: .projectOnly) && questions.count == asked
                       && digests() == before && model.errorMessage == nil, "\(what): \(String(describing: model.briefInfo))")
        }
        try alone(nil, "no video folder")
        try alone(root.appendingPathComponent("videos/gone"), "a video folder that is gone")
        try alone(bundle.dir, "a video folder that is the project")
        try expect(try Data(contentsOf: own[0]) == stub.data, "the project's own scene list was touched")

        model.videoFolder = folder
        try fm.removeItem(at: copy[0])
        try fm.createDirectory(at: copy[0], withIntermediateDirectories: true)
        try plan("{\"version\": 1, \"unwritable\": true}\n")
        try expect(model.briefInfo?.place == .projectOnly && model.briefInfo?.url == own[1]
                   && model.errorMessage?.hasPrefix("Could not copy the motion-graphics brief to the video folder") == true,
                   "a failed copy: \(String(describing: model.briefInfo)) \(model.errorMessage ?? "nil")")

        model.resetToSetup()
        try expect(model.briefInfo == nil, "the card outlives the project")

        print("PASS  brief folder: the brief and its scene list are copied to the video folder behind the guard, and the card says where they are")
        return true
    } catch {
        print("FAIL  brief folder: \(error)")
        return false
    }
}

@MainActor
private final class BriefFolderStub {
    let files: [URL]
    var calls: [String] = []
    var listReads = 0
    var data = Data()
    var text = Data()
    var brief = true
    var extra: [String: Any] = [:]

    init(data: URL, text: URL) { files = [data, text] }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        guard ["plan.coverage", "motion_graphics.brief"].contains(method) else {
            if method == "graphics.state" { listReads += 1 }
            return Data(#"{"runs": [], "notes": [], "constraints": [], "items": [], "counts": {}, "media": [], "sections": []}"#.utf8)
        }
        calls.append(method)
        try data.write(to: files[0])
        try text.write(to: files[1])
        let written: [String: Any] = ["path": files[1].path, "json_path": files[0].path, "plan": "used", "timing": "estimated",
                                      "scenes": 13, "not_found": [String](), "split": [String]()]
        if method == "motion_graphics.brief" { return try JSONSerialization.data(withJSONObject: written.merging(extra) { $1 }) }
        var reply: [String: Any] = ["revision": 1, "can_undo": true, "can_redo": false, "log": [], "passages": 144,
            "verdicts": ["motion_graphics": 13, "screencast": 62],
            "timeline": ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
                         "track_layout": ["version": 1, "tracks": [], "clips": []]]]
        if brief { reply["brief"] = written }
        return try JSONSerialization.data(withJSONObject: reply.merging(extra) { $1 })
    }
}
