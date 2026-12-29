import Foundation

@MainActor
func runGraphicsScenesSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-graphics-scenes-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    func expect(_ condition: Bool, _ message: String) throws {
        guard condition else { throw AppError(message) }
    }
    func wait(_ what: String, _ condition: () -> Bool) throws {
        let deadline = Date().addingTimeInterval(20)
        while !condition(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
        try expect(condition(), "timed out waiting for \(what)")
    }

    let rpc = GraphicsRunRPC()
    let model: AppModel
    do {
        model = try graphicsSelfCheckModel(root, rpc)
    } catch {
        print("FAIL  graphics scenes: set-up: \(error)")
        return false
    }
    defer { model.cancelGraphicsRun(); model.teardown() }
    let brief = rpc.brief ?? [:]
    let note = "The voiceover of these scenes changed. Refit their beats and sound cues; keep the design: Hook/SceneA."

    func file(_ name: String) -> URL { root.appendingPathComponent(name) }
    func args() -> [String] {
        ((try? String(contentsOf: file("args"), encoding: .utf8)) ?? "").split(separator: "\n").map(String.init)
    }
    func answer() -> String? {
        (try? String(contentsOf: file("answer"), encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    func begin(_ mode: String, refit: [String]?, result: String? = nil) throws {
        try mode.write(to: file("mode"), atomically: true, encoding: .utf8)
        for name in ["args", "answer", "result", "go1", "go2", "go3", "go4"] { try? fm.removeItem(at: file(name)) }
        if let result { try result.write(to: file("result"), atomically: true, encoding: .utf8) }
        rpc.brief = brief.merging(refit.map { ["refit": $0] } ?? [:]) { $1 }
        rpc.refitDone = []
        model.toast = nil
    }
    func go(_ gate: Int) throws { try Data().write(to: file("go\(gate)")) }
    func toEnd() throws {
        try wait("the end of the round trip") { model.graphicsRun == nil && model.toast?.title == "Graphics aligned" }
        try wait("the helper to hear done") { answer() == "done" }
    }
    func build(_ result: String) throws {
        try begin("build", refit: ["Hook/SceneA"], result: result)
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the build step") { model.graphicsBuilding }
        try go(1)
        try go(2)
        try wait("the end of the build") { model.graphicsRun?.generate?.stage == .previews }
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        try go(3)
        try go(4)
        try toEnd()
    }

    var ok = true
    func check(_ name: String, _ body: () throws -> Void) {
        do {
            try body()
            print("PASS  graphics scenes: \(name)")
        } catch {
            ok = false
            print("FAIL  graphics scenes: \(name): \(error)")
            model.cancelGraphicsRun()
        }
    }

    check("C1 an answer keeps its scene cards in order and drops broken ones") {
        let message = ChatMessage(["id": "m1", "role": "assistant", "graphics_scenes": [
            ["summary": "Scene added: Demo__SceneC", "details": ["0:40.7–0:46.0 · built when Generate runs", "To take it back, ask to delete it."]],
            ["details": ["no summary"]],
            ["summary": "Scene deleted: 009 Hook__SceneB"]]])
        try expect(message?.sceneChanges.map(\.summary) == ["Scene added: Demo__SceneC", "Scene deleted: 009 Hook__SceneB"]
                   && message?.sceneChanges.first?.details.count == 2 && message?.sceneChanges.last?.details == [],
                   "the cards read \(message?.sceneChanges ?? [])")
        try expect(ChatMessage(["id": "m2", "role": "assistant"])?.sceneChanges == [], "a message without cards has some")
    }

    check("C2 the tool lines name the added idea and the deleted scene") {
        let add = ChatTool(name: "graphics_add", summary: "Three tools side by side", applied: true)
        let delete = ChatTool(name: "graphics_delete", summary: "Hook__SceneB", applied: true)
        try expect(add.line == "Added a graphics scene: Three tools side by side" && add.symbol == "plus.rectangle",
                   "graphics_add reads \(add.line) with \(add.symbol)")
        try expect(delete.line == "Deleted graphics scene Hook__SceneB" && delete.symbol == "minus.rectangle",
                   "graphics_delete reads \(delete.line) with \(delete.symbol)")
        let refusedAdd = ChatTool(name: "graphics_add", summary: "Three tools side by side", applied: false)
        let refusedDelete = ChatTool(name: "graphics_delete", summary: "Hook__SceneB", applied: false)
        try expect(refusedAdd.line == "Could not add a graphics scene."
                   && refusedDelete.line == "Could not delete graphics scene Hook__SceneB.",
                   "refused changes read \(refusedAdd.line) and \(refusedDelete.line)")
    }

    check("C3 the refit note names the scenes") {
        let text = graphicsRefitNote(["Hook/SceneA", "Demo/SceneC"])
        try expect(text == "The voiceover of these scenes changed. Refit their beats and sound cues; keep the design: Hook/SceneA, Demo/SceneC.",
                   "the note reads \(text)")
    }

    check("C4 a brief with scenes to refit sends one build note") {
        try begin("ok", refit: ["Hook/SceneA"])
        try expect(model.startGenerate() == nil, "Generate did not start")
        try toEnd()
        try expect(args().last?.contains("--build-note \(note)") == true, "the helper's arguments lack the note: \(args().last ?? "")")
        try begin("ok", refit: nil)
        try expect(model.startGenerate() == nil, "Generate without refit did not start")
        try toEnd()
        try expect(args().last?.contains("--build-note") == false, "a brief without refit sent a note: \(args().last ?? "")")
    }

    check("C5 only a build that ends verified or with findings clears the refit list") {
        try build("verified")
        try expect(rpc.refitDone == [["Hook/SceneA"]], "a verified build sent \(rpc.refitDone)")
        try build("stopped")
        try expect(rpc.refitDone == [], "a stopped build sent \(rpc.refitDone)")
        try begin("fail", refit: ["Hook/SceneA"])
        try expect(model.startGenerate() == nil, "Generate did not start")
        try wait("the failed run") { if case .failed = model.graphicsRun?.state { return true } else { return false } }
        try expect(rpc.refitDone == [], "a failed run sent \(rpc.refitDone)")
        model.cancelGraphicsRun()
    }

    return ok
}
