import AppKit
import SwiftUI

private final class ShortsRequests: @unchecked Sendable {
    var calls: [(String, [String: Any]?)] = []
}

@MainActor
func runShortsSheetSelfCheck() async -> Bool {
    do {
        let ideas = #"""
        {"ideas": [{"id": "i1", "title": "Why RTK stopped mattering", "hook": "One flag.", "seconds": 75.0,
                    "pieces": [{"text": "So I tried RTK again."}, {"text": "And it was gone."}], "older": true,
                    "built": {"sequence": "legacy", "fill": null}},
                   {"id": "i2", "title": "Second", "hook": "Two.", "seconds": 20.0, "pieces": [{"text": "Text."}],
                    "older": false, "built": {"sequence": "saved", "fill": null}},
                   {"id": "new", "title": "New idea", "hook": "Three.", "seconds": 30.0, "pieces": [],
                    "older": false, "built": null}],
         "last_run": {"provider": "claude", "model": "claude-opus-5-5", "at": "2026-11-20T15:04:05Z", "cost": {"usd": 0.4213}}}
        """#
        let sequences = #"""
        {"open": "main", "sequences": [{"id": "main", "name": "Main"},
            {"id": "legacy", "name": "Legacy Short", "width": 1080, "height": 1920},
            {"id": "saved", "name": "Saved Short", "width": 1080, "height": 1920, "shorts_layout": "headless"}]}
        """#
        let codex = #"""
        {"ideas": [{"id": "i3", "title": "Third", "hook": "Three.", "seconds": 30.0, "pieces": [{"text": "More."}],
                    "older": false, "built": null}],
         "last_run": {"provider": "codex", "model": "gpt-6.1-sol", "at": "2026-11-20T15:04:05Z",
                      "cost": {"input_tokens": 50431, "output_tokens": 2000}}}
        """#
        let requests = ShortsRequests()
        let release = AsyncStream<Void>.makeStream()
        let engine = EngineClient(requestHandler: { method, params in
            requests.calls.append((method, params))
            switch method {
            case "shorts.ideas": return Data(ideas.utf8)
            case "sequences.list": return Data(sequences.utf8)
            case "shorts.create":
                guard params?["idea_id"] as? String == "new", let layout = params?["layout"] as? String else {
                    throw AppError("Wrong create request: \(params ?? [:])")
                }
                return Data(#"{"sequence":{"id":"new-short","name":"New Short","shorts_layout":"\#(layout)"}}"#.utf8)
            case "shorts.find":
                for await _ in release.stream { break }
                return Data(codex.utf8)
            default: throw AppError("Unexpected request \(method)")
            }
        })
        let finder = ShortsFinder()
        await finder.load(engine: engine)
        guard finder.ideas.map(\.id) == ["i1", "i2", "new"], finder.ideas[0].older, !finder.ideas[1].older,
              finder.ideas[0].pieces.map(\.text) == ["So I tried RTK again.", "And it was gone."],
              let claude = finder.lastRun, ShortsFinder.costLine(claude) == "Last run: $0.421 · claude-opus-5-5" else {
            throw AppError("The saved ideas did not load: \(finder.ideas.map(\.id)) \(finder.lastRun.map(ShortsFinder.costLine) ?? "no run")")
        }
        finder.ticked.formUnion(["i1", "i2"])
        guard finder.ticked == ["i1", "i2"] else { throw AppError("Ticks were lost") }
        finder.notes = "More about Codex"
        let job = Task { await finder.find(engine: engine, params: ["provider": "codex", "model": "gpt-6.1-sol"]) }
        while requests.calls.count < 2 { await Task.yield() }
        guard finder.running, finder.startedAt != nil else { throw AppError("The finder was not running while the engine worked") }
        release.continuation.yield(())
        await job.value
        let sent = requests.calls[1]
        guard sent.0 == "shorts.find", sent.1?["notes"] as? String == "More about Codex",
              sent.1?["provider"] as? String == "codex", sent.1?["model"] as? String == "gpt-6.1-sol" else {
            throw AppError("The find request was \(sent.0) \(sent.1 ?? [:])")
        }
        guard !finder.running, finder.ideas.map(\.id) == ["i3"], finder.error == nil, let run = finder.lastRun,
              ShortsFinder.costLine(run) == "Last run: 52,431 tokens · cost unavailable · gpt-6.1-sol" else {
            throw AppError("The reply was not adopted: \(finder.ideas.map(\.id)) \(finder.lastRun.map(ShortsFinder.costLine) ?? "no run")")
        }
        guard finder.ticked.isEmpty else { throw AppError("Ticks of replaced ideas stayed") }
        let empty = ShortsRun(provider: "claude", model: "x", at: "", cost: ShortsCost())
        guard ShortsFinder.costLine(empty) == "Last run: cost unavailable · x",
              ShortsFinder.costLine(ShortsRun(provider: "claude", model: "x", at: "", cost: ShortsCost(usd: 0.0004)))
                == "Last run: under $0.001 · x" else {
            throw AppError("Cost text was wrong")
        }
        await finder.find(engine: EngineClient(requestHandler: { _, _ in throw RpcError(code: -32004, message: "cancelled") }),
                          params: ["provider": "claude", "model": "x"])
        guard finder.error == nil, !finder.running else { throw AppError("A cancelled run showed an error") }
        await finder.find(engine: EngineClient(requestHandler: { _, _ in
            throw RpcError(code: -32005, message: "The AI ended without a valid list of ideas.") }),
                          params: ["provider": "claude", "model": "x"])
        guard finder.error == "The AI ended without a valid list of ideas.", !finder.running else {
            throw AppError("A failed run hid its message: \(finder.error ?? "none")")
        }
        await finder.load(engine: engine)
        guard finder.error == nil else { throw AppError("Reopening kept the old error: \(finder.error ?? "")") }
        let tall = "Open a wide sequence to find new ideas."
        let blockers = [ShortsFinder.blocker(width: 3840, height: 2160, hasTakes: true),
                        ShortsFinder.blocker(width: 1080, height: 1920, hasTakes: true),
                        ShortsFinder.blocker(width: 1080, height: 1080, hasTakes: true),
                        ShortsFinder.blocker(width: 3840, height: 2160, hasTakes: false)]
        guard blockers == [nil, tall, tall, "Find shorts needs a wide sequence with talking-head takes."] else {
            throw AppError("The find blocker was wrong: \(blockers)")
        }
        let building = ShortsBuilder.buildingLine(order: ["a", "b", "c", "d"],
                                                  rows: ["a": .built("Done"), "b": .filling, "c": .framing, "d": .waiting])
        guard building == "Building 4 shorts: 1 done, 2 running…",
              ShortsBuilder.buildLine(provider: "Claude Code · m").contains("up to three shorts at a time") else {
            throw AppError("The build lines were wrong: \(building)")
        }
        print("PASS shorts sheet: saved ideas, older label, costs in dollars and tokens, find request with notes, running state, cancel and errors, reopening clears an old error, ticks, find blocker")
        try await checkShortsPicker(engine: engine)
        return true
    } catch {
        print("FAIL shorts sheet: \(error)")
        return false
    }
}

@MainActor
private func checkShortsPicker(engine: EngineClient) async throws {
    let suite = "shorts-sheet-\(UUID().uuidString)"
    guard let defaults = UserDefaults(suiteName: suite) else { throw AppError("No scratch settings") }
    let settings = AppSettings.shared
    AppSettings.shared = AppSettings(defaults: defaults)
    AppSettings.shared.aiModel = "test-model"
    defer { AppSettings.shared = settings; defaults.removePersistentDomain(forName: suite) }

    let model = AppModel()
    defer { model.teardown() }
    let bundle = ProjectBundle(dir: FileManager.default.temporaryDirectory.appendingPathComponent("shorts-sheet-\(UUID().uuidString)"))
    model.adopt(bundle, ProjectMeta(name: "Shorts", inputs: ["/take.mp4"], script: nil, lastRun: nil))
    model.engine = engine
    model.phase = .review
    let zero = Rational(num: 0, den: 1), second = Rational(num: 1, den: 1)
    let take = Segment(segId: "take", spanId: nil, kind: "speech", assetId: "take", sourceIn: zero, sourceOut: second,
                       timelineStart: zero, duration: second, confidence: 1, markers: [], reasons: [], boundarySource: "test", alternates: [])
    model.timeline = Timeline(timebase: 30, segments: [take], assets: [:], sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    await model.refreshSequences()

    NSApplication.shared.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    let host = NSHostingView(rootView: RootView().environmentObject(model))
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 800),
                          styleMask: [.titled], backing: .buffered, defer: false)
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    defer { window.orderOut(nil) }

    func elements(in view: NSView?) -> [AnyObject] {
        view?.layoutSubtreeIfNeeded()
        var queue = (view?.accessibilityChildren() ?? []).map { $0 as AnyObject }
        var result: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            result.append(element)
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return result
    }
    func button(_ title: String, in view: NSView?) -> AnyObject? {
        elements(in: view).first { $0.accessibilityRole?() == .button
            && ($0.accessibilityLabel?() == title || $0.accessibilityTitle?() == title) }
    }
    func waitFor(_ expectation: String, _ predicate: () -> Bool) async throws {
        for _ in 0..<120 {
            if predicate() { return }
            try await Task.sleep(nanoseconds: 25_000_000)
        }
        throw AppError("Find shorts did not show \(expectation)")
    }
    func open() async throws {
        try await waitFor("the toolbar button") { button("Find shorts", in: host) != nil }
        guard button("Find shorts", in: host)?.accessibilityPerformPress?() == true else {
            throw AppError("Could not press Find shorts in the toolbar")
        }
        try await waitFor("Face Card selected") {
            button("Face Card", in: window.attachedSheet?.contentView)?.isAccessibilitySelected?() == true
        }
    }

    try await open()
    let tiles = ["Talking Head Below", "Face Card", "Wide Slice", "Headless"]
    let sheet = window.attachedSheet?.contentView
    guard let sheet, abs(sheet.bounds.height - 720) < 2, tiles.allSatisfy({ button($0, in: sheet) != nil }) else {
        throw AppError("The 720-point Find shorts sheet did not show all four layout tiles")
    }
    try await waitFor("the saved ideas") { model.shortsFinder.ideas.count == 3 }
    model.shortsFinder.ticked = ["i1", "new"]
    guard button("Wide Slice", in: sheet)?.accessibilityPerformPress?() == true else {
        throw AppError("Could not choose Wide Slice")
    }
    func rowLayouts() -> Set<String> {
        Set(elements(in: sheet).compactMap { element in
            guard element.accessibilityRole?() == .staticText, let text = element as? NSObject,
                  text.responds(to: #selector(NSAccessibilityProtocol.accessibilityValue)) else { return nil }
            return text.value(forKey: "accessibilityValue") as? String
        })
    }
    try await waitFor("Wide Slice selected and the existing Face Card and Headless rows") {
        button("Wide Slice", in: sheet)?.isAccessibilitySelected?() == true
            && button("Face Card", in: sheet)?.isAccessibilitySelected?() == false
            && rowLayouts().isSuperset(of: ["Face Card", "Headless"])
    }
    guard button("Build 2 shorts", in: sheet)?.accessibilityPerformPress?() == true else {
        throw AppError("Could not press Build")
    }
    try await waitFor("a Wide Slice Short from the Build button") {
        model.shortsBuildTask == nil && model.sequences.first { $0.id == "new-short" }?.shortsLayout == .wideSlice
            && rowLayouts().isSuperset(of: ["Face Card", "Wide Slice", "Headless"])
    }
    guard button("Done", in: sheet)?.accessibilityPerformPress?() == true else { throw AppError("Could not close Find shorts") }
    try await waitFor("the dismissed sheet") { window.attachedSheet == nil }
    model.activeSequenceID = "legacy"
    engine.setSequence("legacy")
    model.timeline = Timeline(timebase: 30, segments: [take], assets: [:], sequenceFormat: SequenceFormat(width: 1080, height: 1920, fps: 30))
    try await open()
    guard model.shortsFinder.ticked == ["i1", "new"] else { throw AppError("Reopening Find shorts lost the checked ideas") }
    try await waitFor("Build enabled and Find again disabled on an open Short") {
        let reopened = window.attachedSheet?.contentView
        return button("Find again", in: reopened)?.isAccessibilityEnabled?() == false
            && button("Build 1 short", in: reopened)?.isAccessibilityEnabled?() == true
    }
    guard button("Build 1 short", in: window.attachedSheet?.contentView)?.accessibilityPerformPress?() == true else {
        throw AppError("Could not build another short while a short was open")
    }
    try await waitFor("only the new idea built from the open Short") {
        model.shortsBuildTask == nil && model.shortsBuilder.order == ["new"]
    }
    model.timeline = Timeline(timebase: 30, segments: [take], assets: [:], sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    try await waitFor("Find again enabled on a wide sequence") {
        button("Find again", in: window.attachedSheet?.contentView)?.isAccessibilityEnabled?() == true
    }
    model.reportJobFailure("An earlier run failed")
    guard button("Find again", in: window.attachedSheet?.contentView)?.accessibilityPerformPress?() == true, model.errorMessage == nil else {
        throw AppError("Find again kept an earlier failure: \(model.errorMessage ?? "the button did not press")")
    }
    print("PASS native Find shorts picker: four tiles, Face Card on open and reopen, Wide Slice through Build, existing layout labels, ticks, Build from an open Short")
}
