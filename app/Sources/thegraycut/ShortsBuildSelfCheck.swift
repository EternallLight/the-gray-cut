import Foundation
import os

@MainActor
private final class FakeBuildSteps: ShortsBuildSteps {
    var calls: [String] = []
    var trace: [(call: String, progress: Double, rows: [String: ShortBuildRow])] = []
    weak var builder: ShortsBuilder?
    var refused: [String: String] = [:]
    var fillFailures: [String: String] = [:]
    var blockerAt: (call: Int, text: String)?
    var holds: Set<String> = []
    var framing: Set<String> = []
    var held: [String: CheckedContinuation<ChatJobOutcome?, Never>] = [:]
    private(set) var inFlight = 0
    private(set) var maxInFlight = 0
    private var blockerCalls = 0

    private func snap(_ call: String) { trace.append((call, builder?.progress ?? -1, builder?.rows ?? [:])) }

    func shortsBlocker() async -> String? {
        snap("blocker")
        defer { blockerCalls += 1 }
        return blockerAt?.call == blockerCalls ? blockerAt?.text : nil
    }

    func createShort(_ ideaID: String, layout: ShortsLayout) async throws -> String {
        calls.append("create \(ideaID)")
        snap("create \(ideaID)")
        if let text = refused[ideaID] { throw AppError(text) }
        return ideaID.uppercased()
    }

    func fillShort(_ id: String) async -> ChatJobOutcome {
        calls.append("fill \(id)")
        inFlight += 1
        maxInFlight = max(maxInFlight, inFlight)
        defer { inFlight -= 1 }
        if framing.contains(id) { builder?.framing(sequence: id) }
        snap("fill \(id)")
        if holds.contains(id), let outcome = await withCheckedContinuation({ held[id] = $0 }) { return outcome }
        if let text = fillFailures[id] { return ChatJobOutcome(ok: false, text: text) }
        return ChatJobOutcome(ok: true, text: "Done")
    }

    func release(_ id: String) { held.removeValue(forKey: id)?.resume(returning: nil) }

    func stopShortFills() async {
        calls.append("stop fills")
        for continuation in held.values { continuation.resume(returning: ChatJobOutcome(ok: false, text: "Face only: the Fill run was cancelled.")) }
        held = [:]
    }

}

@MainActor
func runShortsBuildSelfCheck() async -> Bool {
    var ok = true
    func check(_ name: String, _ passed: Bool, _ why: @autoclosure () -> String) {
        print(passed ? "PASS  \(name)" : "FAIL  \(name): \(why())")
        ok = ok && passed
    }
    func near(_ a: Double?, _ b: Double) -> Bool { a.map { abs($0 - b) < 1e-9 } ?? false }
    func until(_ condition: () -> Bool) async {
        for _ in 0..<500 where !condition() { try? await Task.sleep(nanoseconds: 10_000_000) }
    }
    func build(_ ids: [String] = ["a", "b", "c"], _ setup: (FakeBuildSteps) -> Void = { _ in }) async -> (ShortsBuilder, FakeBuildSteps) {
        let builder = ShortsBuilder(), steps = FakeBuildSteps()
        setup(steps)
        steps.builder = builder
        await builder.run(ids, steps: steps)
        return (builder, steps)
    }
    func start(_ ids: [String], holds: Set<String>, _ setup: (FakeBuildSteps) -> Void = { _ in })
        -> (ShortsBuilder, FakeBuildSteps, Task<Void, Never>) {
        let builder = ShortsBuilder(), steps = FakeBuildSteps()
        steps.holds = holds
        setup(steps)
        steps.builder = builder
        return (builder, steps, Task { await builder.run(ids, steps: steps) })
    }
    let five = ["a", "b", "c", "d", "e"]
    let done = ShortBuildRow.built("Done")

    let (wide, wideSteps, wideRun) = start(five, holds: ["A", "B", "C", "D", "E"])
    await until { wideSteps.held.count == 3 }
    let first = (wideSteps.maxInFlight, ["a", "b", "c", "d", "e"].map { wide.rows[$0] }, wide.building)
    let before = wideSteps.calls
    await wide.run(["x"], steps: wideSteps)
    let ignored = wideSteps.calls == before && wide.order == five
    wideSteps.release("A")
    await until { wideSteps.held["D"] != nil }
    let dMaking = wideSteps.trace.contains { $0.call == "create d" && $0.rows["d"] == .making }
    let second = (wideSteps.maxInFlight, wide.rows["d"], wide.rows["e"])
    while wide.running {
        for id in Array(wideSteps.held.keys) { wideSteps.release(id) }
        try? await Task.sleep(nanoseconds: 10_000_000)
    }
    await wideRun.value
    check("three at once", first.0 == 3 && first.1 == [.filling, .filling, .filling, .waiting, .waiting]
          && first.2 == ["A", "B", "C"] && ignored && dMaking && second.0 == 3 && second.1 == .filling && second.2 == .waiting
          && five.allSatisfy { wide.rows[$0] == done } && near(wide.progress, 1) && wide.building.isEmpty && !wide.running,
          "first \(first) ignored \(ignored) second \(second) end \(wide.rows) \(wideSteps.calls)")

    let (ordered, orderSteps, orderRun) = start(["a", "b", "c"], holds: ["A", "B", "C"])
    await until { orderSteps.held.count == 3 }
    for id in ["C", "A", "B"] {
        orderSteps.release(id)
        await until { ordered.rows[id.lowercased()] == done }
    }
    await orderRun.value
    let values = orderSteps.trace.map(\.progress)
    check("progress never goes back", values.first == 0 && zip(values, values.dropFirst()).allSatisfy { $0 <= $1 }
          && near(ordered.progress, 1) && ordered.rows.values.allSatisfy { $0 == done },
          "\(orderSteps.trace.map { "\($0.call) \($0.progress)" })")

    let (framed, framedSteps, framedRun) = start(["a", "b", "c"], holds: ["B"]) { $0.framing = ["B"] }
    await until { framedSteps.held["B"] != nil }
    let bFraming = framed.rows["b"] == .framing
    let rowsBefore = framed.rows
    framed.framing(sequence: "Z")
    let unknownIgnored = framed.rows == rowsBefore
    framedSteps.release("B")
    await framedRun.value
    framed.framing(sequence: "B")
    check("framing from the engine step", bFraming && unknownIgnored && framed.rows["b"] == done
          && framedSteps.trace.contains { $0.call == "fill B" && $0.rows["b"] == .framing },
          "framing \(bFraming) unknown \(unknownIgnored) end \(framed.rows)")

    let (stopper, stopSteps, stopRun) = start(five, holds: ["A", "B", "C", "D", "E"])
    await until { stopSteps.held.count == 3 }
    let heldProgress = stopper.progress
    stopper.stop()
    stopper.stop()
    let stopped = ShortBuildRow.notBuilt("Stopped before this short.")
    let atOnce = stopper.rows["d"] == stopped && stopper.rows["e"] == stopped
    await stopRun.value
    stopper.stop()
    try? await Task.sleep(nanoseconds: 20_000_000)
    let cancelled = ShortBuildRow.faceOnly("Face only: the Fill run was cancelled.")
    check("stop during three running shorts", atOnce && stopSteps.calls.filter { $0 == "stop fills" }.count == 1
          && ["a", "b", "c"].allSatisfy { stopper.rows[$0] == cancelled } && !stopSteps.calls.contains("create d")
          && !stopSteps.calls.contains("create e") && heldProgress > 0 && near(stopper.progress, 1) && !stopper.running
          && stopper.building.isEmpty,
          "\(stopSteps.calls) \(stopper.rows) held progress \(heldProgress)")

    let usage = "Face only: usage limit"
    let (failed, _) = await build { $0.fillFailures["B"] = usage }
    check("one failing, two built", failed.rows == ["a": done, "b": .faceOnly(usage), "c": done], "\(failed.rows)")

    let already = "This idea is already built as “X”."
    let (refused, _) = await build { $0.refused["b"] = already }
    check("refused create continues", refused.rows == ["a": done, "b": .notBuilt(already), "c": done]
          && Set(refused.shorts.values) == ["A", "C"], "\(refused.rows) \(refused.shorts)")

    let export = "An export is running. Wait for it to finish."
    let (blocked, blockedSteps) = await build { $0.blockerAt = (0, export) }
    check("blocker stops before any short", blocked.rows.values.allSatisfy { $0 == .notBuilt(export) }
          && !blockedSteps.calls.contains { $0.hasPrefix("create") } && near(blocked.progress, 1) && !blocked.running,
          "\(blockedSteps.calls) \(blocked.rows)")

    let fillGate = AsyncStream<Void>.makeStream(), editGate = AsyncStream<Void>.makeStream()
    let engine = EngineClient(requestHandler: { method, _ in
        if method == "shorts.fill" { for await _ in fillGate.stream { break } }
        if method == "edits.apply" { for await _ in editGate.stream { break } }
        return Data("{}".utf8)
    })
    let filling = Task { _ = try? await engine.call("shorts.fill", ["sequence": "s1"]) }
    try? await Task.sleep(nanoseconds: 20_000_000)
    let idleWhileFilling = engine.isIdle && !engine.runsOperation
    let editing = Task { _ = try? await engine.call("edits.apply", [:]) }
    try? await Task.sleep(nanoseconds: 20_000_000)
    let busyWhileEditing = !engine.isIdle
    editGate.continuation.yield(())
    fillGate.continuation.yield(())
    await editing.value
    await filling.value
    check("a build leaves the engine idle for background work", idleWhileFilling && busyWhileEditing && engine.isIdle,
          "idle while filling \(idleWhileFilling) busy while editing \(busyWhileEditing) idle after \(engine.isIdle)")

    let editSent = AsyncStream<Int>.makeStream(), idleAfterReply = AsyncStream<Bool>.makeStream()
    weak var wireEngine: EngineClient?
    let wire = EngineClient(writeLine: { line in
        let request = try JSONSerialization.jsonObject(with: line) as? [String: Any]
        guard let id = request?["id"] as? Int else { throw AppError("Missing request ID") }
        if request?["method"] as? String == "edits.apply" {
            editSent.continuation.yield(id)
        } else {
            wireEngine?.handleLine(Data("{\"id\":\(id),\"result\":{}}".utf8))
            idleAfterReply.continuation.yield(wireEngine?.isIdle ?? true)
        }
    })
    wireEngine = wire
    let editOnWire = Task { _ = try? await wire.call("edits.apply") }
    var editsOnWire = editSent.stream.makeAsyncIterator()
    if let editID = await editsOnWire.next() {
        _ = try? await wire.fillShort(["sequence": "s1"])
        var observations = idleAfterReply.stream.makeAsyncIterator()
        let reportedIdle = await observations.next()
        wire.handleLine(Data("{\"id\":\(editID),\"result\":{}}".utf8))
        await editOnWire.value
        check("a fill reply leaves a pending edit busy", reportedIdle == false && wire.isIdle, "idle \(String(describing: reportedIdle))")
    }

    let empty = ShortsBuilder().progress
    check("empty builder", empty == 0, "\(empty)")

    do {
        let data = Data(#"{"sequence":"s1","built":{"sequence":"s1","at":"2026-11-22T10:00:00Z","fill":{"status":"placed","clips":3,"cost":{"usd":0.5},"error":null},"camera":{"status":"framed","clips":3,"shots":4,"cost":{"usd":0.6},"error":null}}}"#.utf8)
        let reply = try EngineClient.decoder().decode(ShortFillReply.self, from: data)
        let cancelledReply = try EngineClient.decoder().decode(ShortFillReply.self, from: Data(
            String(decoding: data, as: UTF8.self).replacingOccurrences(of: #""status":"placed""#, with: #""status":"cancelled""#).utf8))
        let good = ShortsBuilder.outcome(reply.built), bad = ShortsBuilder.outcome(cancelledReply.built)
        check("fill reply decodes", reply.sequence == "s1" && good == ChatJobOutcome(ok: true, text: "Done")
              && bad == ChatJobOutcome(ok: false, text: "Face only: the Fill run was cancelled.")
              && !EngineClient.asyncMethods.contains("shorts.fill"), "\(good) \(bad)")
    } catch {
        check("fill reply decodes", false, "\(error)")
    }

    let dollars = ShortsBuilder.buildCostLine([ShortsCost(usd: 0.21), ShortsCost(usd: 0.42)], model: "m")
    let tokens = ShortsBuilder.buildCostLine([ShortsCost(inputTokens: 1000, outputTokens: 200),
                                              ShortsCost(inputTokens: 2000, outputTokens: 300)], model: "m")
    let tiny = ShortsBuilder.buildCostLine([ShortsCost(usd: 0.0004)], model: "m")
    check("cost line", dollars == "This build: $0.630 · 2 shorts · m"
          && tokens == "This build: 3,500 tokens · cost unavailable · 2 shorts · m"
          && tiny == "This build: under $0.001 · 1 short · m"
          && ShortsBuilder.buildCostLine([], model: "m") == nil, "\(dollars ?? "nil") | \(tokens ?? "nil") | \(tiny ?? "nil")")

    do {
        func idea(_ built: String) throws -> ShortIdea {
            try EngineClient.decoder().decode(ShortIdea.self, from: Data(#"""
            {"id": "i", "title": "T", "hook": "H", "seconds": 20, "pieces": [], "older": false, "built": \#(built)}
            """#.utf8))
        }
        let nothing = try idea(#"{"sequence": "abcdefabcdef", "fill": {"status": "nothing", "clips": 0, "cost": {}, "error": null}}"#)
        let placed = try idea(#"{"sequence": "abcdefabcdef", "fill": {"status": "placed", "clips": 3, "cost": {"usd": 0.841}, "error": null}}"#)
        let a = ShortsBuilder.rowText(nothing, row: nil), b = ShortsBuilder.rowText(placed, row: nil)
        let c = ShortsBuilder.rowText(placed, row: .notBuilt("Stopped before this short."))
        check("row texts", a.title == "Face only" && a.detail == "Face only: the AI placed no screencast."
              && b.title == "Built" && b.detail == "3 screencasts · $0.841"
              && c.title == "Not built" && c.detail == "Stopped before this short.", "\(a) \(b) \(c)")
    } catch {
        check("row texts", false, "\(error)")
    }

    let blockedSwitch = AppModel()
    blockedSwitch.phase = .review
    blockedSwitch.cameraRunning = true
    let cameraBlocker = blockedSwitch.sequenceBlocker
    blockedSwitch.brollBusy = true
    check("camera blocks switching", cameraBlocker == "The camera is framing the short. Wait for it to finish."
          && !blockedSwitch.canEditTimeline, "\(cameraBlocker ?? "nil") \(blockedSwitch.canEditTimeline)")

    do {
        func reply(_ broll: String) throws -> EditResult {
            try EngineClient.decoder().decode(EditResult.self, from: Data(#"""
            {"revision": 9, "can_undo": true, "can_redo": false, "sequence": "s1", "log": [],
             "timeline": {"timebase": 30, "segments": [], "assets": {}, "sequence_format": {"width": 1080, "height": 1920, "fps": 30}},
             "broll": \#(broll)}
            """#.utf8))
        }
        let placed = try reply(#"{"run_id": "r1", "revision": 7, "results": [{"section_id": "s", "draft": {}, "clips": [{}]}]}"#)
        let empty = try reply(#"{"run_id": "r1", "revision": 7, "results": [{"section_id": "s", "draft": {}, "clips": []}]}"#)
        let unnamed = try reply(#"{"revision": 7, "results": [{"section_id": "s", "draft": {}, "clips": [{}]}]}"#)
        let request = CameraRequest.after(placed, method: "broll.run", tall: true)
        check("camera request comes from the fill reply",
              request == CameraRequest(sequence: "s1", fillRunID: "r1", revision: 7)
              && CameraRequest.after(placed, method: "broll.run", tall: false) == nil
              && CameraRequest.after(placed, method: "broll.emphasize", tall: true) == nil
              && CameraRequest.after(empty, method: "broll.run", tall: true) == nil
              && CameraRequest.after(unnamed, method: "broll.run", tall: true) == nil,
              "\(String(describing: request))")
    } catch {
        check("camera request comes from the fill reply", false, "\(error)")
    }

    do {
        let placedFill = #"{"status": "placed", "clips": 3, "cost": {"usd": 0.412}, "error": null}"#
        func idea(_ camera: String, fill: String = placedFill) throws -> ShortIdea {
            try EngineClient.decoder().decode(ShortIdea.self, from: Data(#"""
            {"id": "i", "title": "T", "hook": "H", "seconds": 20, "pieces": [], "older": false,
             "built": {"sequence": "abcdefabcdef", "fill": \#(fill)\#(camera)}}
            """#.utf8))
        }
        func camera(_ status: String, error: String = "null", cost: String = #"{"usd": 0.12}"#) -> String {
            #", "camera": {"status": "\#(status)", "clips": 3, "shots": 7, "cost": \#(cost), "error": \#(error)}"#
        }
        func detail(_ idea: ShortIdea) -> String { ShortsBuilder.rowText(idea, row: nil).detail ?? "nil" }
        let framedIdea = try idea(camera("framed"))
        let details = [detail(framedIdea), detail(try idea(camera("cancelled"))), detail(try idea(camera("failed", error: #""x""#))),
                       detail(try idea(camera("stale"))), detail(try idea(""))]
        let tokens = try idea(camera("framed", cost: #"{"input_tokens": 5, "output_tokens": 1}"#),
                              fill: #"{"status": "placed", "clips": 3, "cost": {"input_tokens": 10, "output_tokens": 2}, "error": null}"#)
        let total = framedIdea.built?.totalCost
        let line = ShortsBuilder.buildCostLine([total, total].compactMap { $0 }, model: "m")
        let tokenLine = ShortsBuilder.buildCostLine([tokens.built?.totalCost].compactMap { $0 }, model: "m")
        check("row texts with the camera", details == ["3 screencasts · $0.412 · camera 3 clips $0.120",
                                                       "3 screencasts · $0.412 · The camera was stopped.",
                                                       "3 screencasts · $0.412 · The camera did not run: x",
                                                       "3 screencasts · $0.412 · The camera did not run: the short changed after the Fill.",
                                                       "3 screencasts · $0.412"]
              && total?.usd.map { abs($0 - 0.532) < 1e-9 } == true && line == "This build: $1.064 · 2 shorts · m"
              && tokenLine == "This build: 18 tokens · cost unavailable · 1 short · m",
              "\(details) \(String(describing: total)) \(line ?? "nil") \(tokenLine ?? "nil")")
    } catch {
        check("row texts with the camera", false, "\(error)")
    }

    func keepsWindow(_ name: String, failingFill: String?) async {
        do {
            let ideas = try ["x", "y"].map { id in
                try EngineClient.decoder().decode(ShortIdea.self, from: Data(
                    #"{"id": "\#(id)", "title": "T", "hook": "H", "seconds": 20, "pieces": [], "older": false, "built": null}"#.utf8))
            }
            let model = AppModel(), fake = FakeBuildSteps()
            model.shortsFinder.ideas = ideas
            model.shortsFinder.ticked = ["x", "y"]
            model.showShortsSheet = true
            fake.holds = ["X"]
            if let failingFill { fake.fillFailures["Y"] = failingFill }
            model.buildTickedShorts(steps: fake)
            await until { fake.held["X"] != nil }
            let openDuring = model.showShortsSheet && model.shortsBuilder.running && model.shortsBuilder.order == ["x", "y"]
            model.showShortsSheet = false
            fake.release("X")
            while model.shortsBuilder.running { try? await Task.sleep(nanoseconds: 10_000_000) }
            try? await Task.sleep(nanoseconds: 10_000_000)
            let builder = model.shortsBuilder
            let ending = failingFill.map { builder.rows["y"] == .faceOnly($0) && model.showShortsSheet }
                ?? (builder.rows["y"] == done && model.toast?.title == "Built 2 shorts." && !model.showShortsSheet)
            check(name, openDuring && fake.calls.contains("create y") && builder.rows["x"] == done
                  && near(builder.progress, 1) && ending,
                  "open during \(openDuring) \(fake.calls) \(builder.rows) sheet \(model.showShortsSheet) toast \(model.toast?.title ?? "nil")")
        } catch {
            check(name, false, "\(error)")
        }
    }
    await keepsWindow("Build keeps the window open", failingFill: nil)
    await keepsWindow("Build with a failure reopens a hidden window", failingFill: "picker broke")

    do {
        let suite = "shorts-build-\(UUID().uuidString)"
        guard let defaults = UserDefaults(suiteName: suite) else { throw AppError("No scratch settings") }
        let settings = AppSettings.shared
        AppSettings.shared = AppSettings(defaults: defaults)
        AppSettings.shared.aiModel = "test-model"
        defer { AppSettings.shared = settings; defaults.removePersistentDomain(forName: suite) }
        let asset = BrollAsset(id: "screen", path: "/screen.mp4", filename: "screen.mp4", sha256: "test", size: 0,
                               mtime: 0, durationS: 2, timebase: 30, width: 160, height: 90, rFrameRate: "30/1", avgFrameRate: "30/1",
                               isVfr: false, hasAudio: true, audioChannels: 1, audioSampleRate: 48000, rotation: 0, wavPath: "", isExternal: true)
        let ids = ["a", "b", "c"]
        for layout in [ShortsLayout.faceCard, .wideSlice] {
            let model = AppModel()
            defer { model.teardown() }
            model.phase = .review
            model.mediaEntries = [MediaEntry(id: "screen", role: "screencast", asset: asset, readiness: "ready",
                                             progress: 1, available: true, usageCount: 0)]
            let mixed = layout == .wideSlice
            let ticked = mixed ? ["old"] + ids : ids
            model.shortsFinder.ideas = try ticked.map { id in
                let built = id == "old" ? #"{"sequence":"old-short","fill":null}"# : "null"
                return try EngineClient.decoder().decode(ShortIdea.self, from: Data(#"""
                {"id":"\#(id)","title":"\#(id)","hook":"H","seconds":20,"pieces":[],"older":false,"built":\#(built)}
                """#.utf8))
            }
            model.shortsFinder.ticked = Set(ticked)
            if mixed {
                model.sequences = try [EngineClient.decoder().decode(SequenceInfo.self, from: Data(
                    #"{"id":"old-short","name":"Old","width":1080,"height":1920,"shorts_layout":"face_card"}"#.utf8))]
            }
            let creates = OSAllocatedUnfairLock(initialState: [[String: String]]())
            let fills = OSAllocatedUnfairLock(initialState: [String]())
            weak var rpc: EngineClient?
            let engine = EngineClient(writeLine: { line in
                guard let request = try JSONSerialization.jsonObject(with: line) as? [String: Any],
                      let requestID = request["id"] as? Int, let params = request["params"] as? [String: Any] else {
                    throw AppError("Invalid Shorts request")
                }
                let result: String
                switch request["method"] as? String {
                case "shorts.create":
                    guard let ideaID = params["idea_id"] as? String else { throw AppError("Missing idea ID") }
                    let layout = params["layout"] as? String ?? "(missing)"
                    creates.withLock { $0.append(["idea_id": ideaID, "layout": layout]) }
                    result = #"{"sequence":{"id":"\#(ideaID)-short","name":"\#(ideaID)","width":1080,"height":1920,"shorts_layout":"\#(layout == "(missing)" ? "face_card" : layout)"}}"#
                case "shorts.fill":
                    guard let sequence = params["sequence"] as? String else { throw AppError("Missing Fill sequence") }
                    fills.withLock { $0.append(sequence) }
                    result = #"{"sequence":"\#(sequence)","built":{"sequence":"\#(sequence)","fill":{"status":"placed","clips":1,"cost":{}}}}"#
                default: throw AppError("Unexpected request \(request)")
                }
                rpc?.handleLine(Data(#"{"id":\#(requestID),"result":\#(result)}"#.utf8))
            })
            rpc = engine
            model.engine = engine
            if let blocker = model.shortsStartBlocker { throw AppError(blocker) }
            if mixed { model.buildTickedShorts(layout: .wideSlice) } else { model.buildTickedShorts() }
            await until { model.shortsBuildTask == nil }
            let requests = creates.withLock { $0 }
            let fillTargets = fills.withLock { $0.sorted() }
            let expected = ids.map { ["idea_id": $0, "layout": layout.rawValue] }
            check("all three creates send \(layout.rawValue) on the wire",
                  requests.sorted { ($0["idea_id"] ?? "") < ($1["idea_id"] ?? "") } == expected
                    && model.sequences.filter { $0.id != "old-short" }.map(\.shortsLayout) == Array(repeating: layout, count: 3),
                  "requests \(requests), sequences \(model.sequences)")
            if mixed {
                check("Wide Slice retries the existing Face Card on its saved sequence",
                      fillTargets == ticked.map { "\($0)-short" }.sorted()
                        && model.sequences.first(where: { $0.id == "old-short" })?.shortsLayout == .faceCard
                        && model.shortsFinder.ideas.first?.finished == true,
                      "Fill targets \(fillTargets), sequences \(model.sequences), rows \(model.shortsBuilder.rows)")
            } else {
                check("all three new sequences finish Fill", fillTargets == ids.map { "\($0)-short" } && model.shortsFinder.ticked.isEmpty,
                      "Fill targets \(fillTargets), rows \(model.shortsBuilder.rows)")
            }
        }
    } catch {
        check("layout requests on the wire", false, "\(error)")
    }

    do {
        func idea(_ id: String, _ fill: String) throws -> ShortIdea {
            try EngineClient.decoder().decode(ShortIdea.self, from: Data(#"""
            {"id": "\#(id)", "title": "T", "hook": "H", "seconds": 20, "pieces": [], "older": false,
             "built": {"sequence": "\#(id)-short", "fill": \#(fill)}}
            """#.utf8))
        }
        func fill(_ status: String) -> String { #"{"status": "\#(status)", "clips": 0, "cost": {}, "error": null}"# }
        let model = AppModel(), fake = FakeBuildSteps()
        model.shortsFinder.ideas = try [idea("f", fill("failed")), idea("n", fill("nothing")), idea("c", fill("cancelled")),
                                        idea("u", "null"), idea("p", fill("placed"))]
        model.shortsFinder.ticked = ["f", "n", "c", "u", "p"]
        model.reportJobFailure("An earlier run failed")
        model.buildTickedShorts(steps: fake)
        check("a new build clears an earlier failure", model.errorMessage == nil, model.errorMessage ?? "")
        await until { model.shortsBuildTask == nil }
        model.engine = EngineClient(requestHandler: { method, _ in throw AppError("Unexpected \(method)") })
        let reused = try? await model.createShort("f", layout: .wideSlice)
        let unfinished = ShortsBuilder.rowText(model.shortsFinder.ideas[3], row: nil)
        check("a face-only short builds again on its own sequence",
              model.shortsBuilder.order == ["f", "n", "c", "u"] && reused == "f-short"
              && unfinished.title == "Face only" && unfinished.detail == "Face only: the Fill run did not finish.",
              "order \(model.shortsBuilder.order) reused \(reused ?? "nil") unfinished \(unfinished)")
    } catch {
        check("a face-only short builds again on its own sequence", false, "\(error)")
    }

    do {
        let model = AppModel(), fake = FakeBuildSteps()
        let ids = ["a", "b", "c", "d"]
        model.engine = EngineClient()
        model.shortsFinder.ideas = try ids.map { id in
            try EngineClient.decoder().decode(ShortIdea.self, from: Data(
                #"{"id": "\#(id)", "title": "T", "hook": "H", "seconds": 20, "pieces": [], "older": false}"#.utf8))
        }
        model.shortsFinder.ticked = Set(ids)
        model.showShortsSheet = true
        fake.holds = ["A", "B", "C"]
        model.buildTickedShorts(steps: fake)
        await until { fake.held.count == 3 }
        let blocked = !model.run() && model.errorMessage == AppModel.buildingShortsText
        let closedDuringThree = fake.held.count == 3
        model.teardown()
        model.engine = EngineClient()
        for id in ["A", "B", "C"] { fake.release(id) }
        await until { model.shortsBuildTask == nil }
        check("reprocessing waits and an old build stops at project close",
              blocked && closedDuringThree && !fake.calls.contains("create d") && !model.showShortsSheet
                  && !model.shortsBuilder.running && model.shortsBuilder.building.isEmpty
                  && model.shortsBuilder.rows.isEmpty && model.shortsFinder.ideas.isEmpty && model.shortsFinder.ticked.isEmpty,
              "blocked \(blocked) calls \(fake.calls) sheet \(model.showShortsSheet)")
    } catch {
        check("reprocessing waits and an old build stops at project close", false, "\(error)")
    }
    return ok
}
