import Foundation

@MainActor
func runRecordListSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-record-list-\(UUID().uuidString)")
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
        func pause(_ seconds: Double) { RunLoop.main.run(until: Date().addingTimeInterval(seconds)) }

        let verdicts = ["motion_graphics": 12, "screencast": 62, "talking_head": 36, "weak": 34]
        let graphics = PlanGraphics(seconds: 57.9, narrationS: 543.8, cap: 0.3)
        func asked(_ items: Int) -> PlanRecord { PlanRecord(path: "/p/record-this.md", items: items, seconds: 75) }
        let long = "Plan saved: 12 graphics (11%, cap 30%), 62 screencast, 36 talking head, 34 weak · 18 to record"
        var lines = AppModel.coverageSummary(verdicts: verdicts, graphics: graphics, record: asked(18), cutShort: 0)
        try expect(lines == [long, "Plan saved: 11% graphics, cap 30% · 18 to record", "11% graphics · 18 to record", "11% · 18 rec"],
                   "plan lines: \(lines)")
        lines = AppModel.coverageSummary(verdicts: verdicts, graphics: graphics, record: asked(18), cutShort: 1)
        try expect(lines == [long + " · 1 section cut short", "Plan saved: 11% graphics, cap 30% · 18 to record · 1 cut short",
                             "11% graphics · 18 to record", "11% · 18 rec"], "plan lines with a section cut short: \(lines)")
        lines = AppModel.coverageSummary(verdicts: ["motion_graphics": 2, "screencast": 3], graphics: graphics, record: asked(0), cutShort: 2)
        try expect(lines[0] == "Plan saved: 2 graphics (11%, cap 30%), 3 screencast, 0 talking head · nothing to record · 2 sections cut short"
                   && lines[3] == "11% · 0 rec", "plan lines with nothing to record: \(lines)")
        lines = AppModel.coverageSummary(verdicts: verdicts, graphics: nil, record: nil, cutShort: 0)
        try expect(lines == ["Plan saved: 12 graphics, 62 screencast, 36 talking head, 34 weak"], "plan line of an older reply: \(lines)")
        lines = AppModel.coverageSummary(verdicts: [:], graphics: PlanGraphics(seconds: 0, narrationS: 0, cap: 0.3), record: nil, cutShort: 0)
        try expect(lines[2] == "0% graphics", "plan line of an empty script: \(lines)")

        let anywhere = URL(fileURLWithPath: "/p/record-this.md")
        func card(_ items: Int, _ place: RecordListInfo.Place) -> RecordListInfo {
            RecordListInfo(url: anywhere, items: items, seconds: 75, place: place)
        }
        try expect([card(18, .videoFolder), card(18, .keptOlder), card(18, .projectOnly), card(0, .videoFolder), card(1, .projectOnly)].map(\.line)
                   == ["18 to record · in folder", "18 to record · older kept", "18 to record · in project", "Nothing to record",
                       "1 to record · in project"], "the card's lines are wrong")
        try expect([card(18, .videoFolder), card(18, .keptOlder), card(18, .projectOnly), card(0, .keptOlder), card(1, .projectOnly)].map(\.detail)
                   == ["18 recordings · 1 min 15 s of narration · in the video folder", "18 recordings · kept the older list in the video folder",
                       "18 recordings · in the project only", "Nothing to record", "1 recording · in the project only"],
                   "the card's tooltips are wrong")

        let folder = root.appendingPathComponent("videos/demo-video")
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("A.thegraycut"), scriptSource: nil, inputs: [])
        let model = AppModel()
        defer { model.teardown() }
        model.adopt(bundle, meta)
        model.phase = .review
        model.videoFolder = folder
        var questions = 0
        var replace = false
        var shown: [URL] = []
        model.confirmFolderOverwrite = { _ in questions += 1; return replace }
        model.showInFinder = { shown.append($0) }
        let own = bundle.dir.appendingPathComponent("record-this.md")
        let copy = folder.appendingPathComponent("record-this.md")
        let stub = RecordListStub(file: own)
        model.engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
        func digest() throws -> String? { try ProjectBundle.open(bundle.dir).1.folderExports?["record-this.md"] }
        func plan(_ text: String, items: Int = 18, _ extra: [String: Any] = [:]) throws {
            stub.list = Data(text.utf8)
            stub.items = items
            stub.extra = extra
            let before = stub.calls.count
            model.planCoverage()
            try wait("the plan") { !model.coveragePlanning && stub.calls.count == before + 1 }
        }

        try plan("# Record this\n\nfirst\n")
        try expect(model.coverageStatus == long && model.coverageStatusShorter.count == 3 && model.errorMessage == nil,
                   "status after a plan: \(model.coverageStatus ?? "nil") \(model.coverageStatusShorter) \(model.errorMessage ?? "")")
        try expect(model.recordInfo == RecordListInfo(url: copy, items: 18, seconds: 75, place: .videoFolder),
                   "card after a plan: \(String(describing: model.recordInfo))")
        try expect(try Data(contentsOf: copy) == stub.list && digest() == FolderExport.digest(stub.list) && questions == 0,
                   "the list was not copied into the video folder and recorded")
        model.coverageStatus = "Planning coverage…"
        try expect(model.coverageStatusShorter.isEmpty, "the shorter plan lines outlive the plan line")

        try plan("# Record this\n\nsecond\n", ["cut_short": 1])
        try expect(try Data(contentsOf: copy) == stub.list && questions == 0, "the app's own copy was not replaced without a question")
        try expect(model.coverageStatus == long + " · 1 section cut short", "status with a section cut short: \(model.coverageStatus ?? "nil")")
        let second = stub.list

        let hand = Data("# Record this\n\n- [x] ticked by hand\n".utf8)
        try hand.write(to: copy)
        try plan("# Record this\n\nthird\n")
        try expect(questions == 1 && (try Data(contentsOf: copy)) == hand && digest() == FolderExport.digest(second),
                   "Keep changed the hand-edited list or its record")
        try expect(model.recordInfo == RecordListInfo(url: own, items: 18, seconds: 75, place: .keptOlder),
                   "card after Keep: \(String(describing: model.recordInfo))")

        replace = true
        model.brollPreparationInFlight = true
        model.writeMotionGraphicsBrief()
        model.writeMotionGraphicsBrief()
        pause(0.3)
        try expect(!stub.calls.contains("motion_graphics.brief"), "the brief was sent during a transcription")
        model.brollPreparationInFlight = false
        try wait("the brief") { model.briefInfo != nil && model.brollMutationCount == 0 }
        try expect(stub.calls.filter { $0 == "motion_graphics.brief" }.count == 1 && questions == 2 && (try Data(contentsOf: copy)) == stub.list
                   && digest() == FolderExport.digest(stub.list) && model.recordInfo?.place == .videoFolder && model.recordInfo?.url == copy
                   && model.briefInfo?.sceneCount == 14 && shown == [bundle.dir.appendingPathComponent("motion-graphics-brief.md")],
                   "the hand-written brief did not replace the list after Replace: \(stub.calls) \(questions) \(String(describing: model.recordInfo))")

        stub.hold = "plan.coverage"
        model.planCoverage()
        try wait("a held plan") { stub.release != nil }
        try expect(model.briefBlocker == "Wait for the current task to finish.", "the brief is offered during a plan")
        model.writeMotionGraphicsBrief()
        pause(0.2)
        try expect(stub.calls.filter { $0 == "motion_graphics.brief" }.count == 1, "the brief was sent during a plan")
        stub.hold = nil
        stub.release?.resume()
        stub.release = nil
        try wait("the held plan to end") { !model.coveragePlanning }
        try expect(model.briefBlocker == nil, "the brief stays blocked after the plan")
        model.capabilities = ["motion_graphics_brief": "Add a script first"]
        try expect(model.briefBlocker == "Add a script first", "the engine's reason for the brief is hidden")
        model.capabilities = [:]

        try plan("# Record this\n\nNothing to record.\n", items: 0)
        try expect(model.recordInfo?.line == "Nothing to record" && model.recordInfo?.url == copy && (try Data(contentsOf: copy)) == stub.list,
                   "a plan with nothing to record did not replace the list")

        stub.hold = "motion_graphics.import"
        model.importMotionGraphics(folder)
        try wait("a held graphics import") { stub.release != nil }
        try expect(model.briefBlocker == "Wait for the current task to finish.", "the brief is offered during a graphics import")
        model.writeMotionGraphicsBrief()
        pause(0.2)
        try expect(stub.calls.filter { $0 == "motion_graphics.brief" }.count == 1, "the brief was queued during a graphics import")
        stub.hold = nil
        stub.release?.resume()
        stub.release = nil
        try wait("the graphics import to end") { model.brollMutationCount == 0 }
        try expect(model.briefBlocker == nil, "the brief stays blocked after a graphics import")

        stub.record = false
        model.writeMotionGraphicsBrief()
        try wait("a brief without a list") { stub.calls.filter { $0 == "motion_graphics.brief" }.count == 2 && model.brollMutationCount == 0 }
        try expect(model.recordInfo == nil, "a brief without a list kept the card")
        try plan("# Record this\n\nolder engine\n")
        try expect(model.recordInfo == nil && model.coverageStatus == "Plan saved: 12 graphics, 62 screencast, 36 talking head, 34 weak"
                   && model.coverageStatusShorter.isEmpty && model.errorMessage == nil,
                   "a reply without the new keys: \(model.coverageStatus ?? "nil") \(model.errorMessage ?? "")")
        stub.record = true

        try plan("# Record this\n\nwarned\n", ["warning": "The clips were placed, but the motion-graphics brief or the record list could not be saved: disk full"])
        try expect(model.coverageStatus == nil && model.errorMessage?.contains("disk full") == true, "a warning did not replace the plan line")
        model.errorMessage = nil

        let before = try digest()
        func alone(_ linked: URL?, _ what: String) throws {
            model.videoFolder = linked
            try plan("# Record this\n\n\(what)\n")
            try expect(model.recordInfo == RecordListInfo(url: own, items: 18, seconds: 75, place: .projectOnly) && questions == 2
                       && digest() == before && model.errorMessage == nil, "\(what): \(String(describing: model.recordInfo)) \(questions)")
        }
        try alone(nil, "no video folder")
        try alone(root.appendingPathComponent("videos/gone"), "a video folder that is gone")
        try alone(bundle.dir, "a video folder that is the project")
        let link = root.appendingPathComponent("link-to-project")
        try fm.createSymbolicLink(at: link, withDestinationURL: bundle.dir)
        try alone(link, "a video folder that links to the project")
        try expect(try Data(contentsOf: own) == stub.list, "the project's own list was touched")

        try fm.createDirectory(at: bundle.exportsDir, withIntermediateDirectories: true)
        model.videoFolder = bundle.exportsDir
        try plan("# Record this\n\nexports\n")
        let exported = bundle.exportsDir.appendingPathComponent("record-this.md")
        try expect(model.recordInfo?.place == .videoFolder && model.recordInfo?.url == exported && (try Data(contentsOf: exported)) == stub.list,
                   "a video folder that is the exports folder did not get the list")
        try expect(try model.exportToVideoFolder(Data("x".utf8), as: "chapters.txt") == .noFolder,
                   "an export is copied into a video folder that is the exports folder")

        model.videoFolder = folder
        try fm.removeItem(at: copy)
        try fm.createDirectory(at: copy, withIntermediateDirectories: true)
        try plan("# Record this\n\nunwritable\n")
        try expect(model.recordInfo?.place == .projectOnly && model.recordInfo?.url == own
                   && model.errorMessage?.hasPrefix("Could not copy record-this.md to the video folder") == true,
                   "a failed copy: \(String(describing: model.recordInfo)) \(model.errorMessage ?? "nil")")

        model.resetToSetup()
        try expect(model.recordInfo == nil, "the card outlives the project")

        print("PASS  record list: the plan line shows the share and the requests, and the list is copied to the video folder behind the guard")
        return true
    } catch {
        print("FAIL  record list: \(error)")
        return false
    }
}

@MainActor
private final class RecordListStub {
    let file: URL
    var calls: [String] = []
    var list = Data()
    var items = 18
    var extra: [String: Any] = [:]
    var record = true
    var hold: String?
    var release: CheckedContinuation<Void, Never>?

    init(file: URL) { self.file = file }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        guard ["plan.coverage", "motion_graphics.brief", "motion_graphics.import"].contains(method) else {
            return Data(#"{"runs": [], "notes": [], "constraints": [], "items": [], "counts": {}, "media": [], "sections": []}"#.utf8)
        }
        calls.append(method)
        if hold == method { await withCheckedContinuation { release = $0 } }
        try list.write(to: file)
        var reply: [String: Any] = method != "motion_graphics.brief"
            ? ["revision": 1, "can_undo": true, "can_redo": false, "log": [], "passages": 144,
               "verdicts": ["motion_graphics": 12, "screencast": 62, "talking_head": 36, "weak": 34],
               "timeline": ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
                            "track_layout": ["version": 1, "tracks": [], "clips": []]]]
            : ["path": file.deletingLastPathComponent().appendingPathComponent("motion-graphics-brief.md").path, "plan": "used", "scenes": 14]
        if record {
            reply["graphics"] = ["seconds": 57.9, "narration_s": 543.8, "cap": 0.3]
            reply["record"] = ["path": file.path, "items": items, "seconds": 75.0]
            if method == "plan.coverage" { reply["cut_short"] = 0 }
        }
        return try JSONSerialization.data(withJSONObject: reply.merging(extra) { $1 })
    }
}
