import AppKit
import AVFoundation
import Combine
import Foundation
import UniformTypeIdentifiers

private final class RunOwnershipPlayer: AVPlayer {
    var targets: [Double] = []
    var completions: [(Bool) -> Void] = []

    override func seek(to time: CMTime, toleranceBefore: CMTime, toleranceAfter: CMTime,
                       completionHandler: @escaping @Sendable (Bool) -> Void) {
        targets.append(time.seconds)
        completions.append(completionHandler)
    }

    func complete() { completions.removeFirst()(true) }
}

@MainActor
final class RunOwnershipRPC {
    var heldMethod: String
    var pending: CheckedContinuation<Data, Error>?
    var requests: [String] = []
    var opened: [String: Any]?
    var editOps: [[String: Any]] = []
    var capabilities: [String: Any] = [:]
    var screencasts: [[String: Any]] = []

    init(heldMethod: String) { self.heldMethod = heldMethod }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        let key = method == "transcript.get" && params?["original"] as? Bool == true
            ? "transcript.original" : method
        requests.append(key)
        if method == "project.open" { opened = params }
        if method == "edits.apply", let op = params?["op"] as? [String: Any] { editOps.append(op) }
        if key == heldMethod {
            return try await withCheckedThrowingContinuation { pending = $0 }
        }
        return try reply(method)
    }

    func reply(_ method: String) throws -> Data {
        let tag = heldMethod.isEmpty ? "current" : "stale"
        let timeline: [String: Any] = ["timebase": 30, "segments": [], "assets": [:],
                                       "sequence_format": ["width": 160, "height": 90, "fps": 30]]
        let object: [String: Any]
        switch method {
        case "initialize":
            object = ["engine": ["selected": "local", "available": ["local"], "ready": true,
                                  "missing": [], "message": "", "requires_model": false, "requires_api_key": false],
                      "tools": ["ffmpeg": "ffmpeg", "ffprobe": "ffprobe"]]
        case "project.open": object = ["warnings": [tag], "source_generation": "fixture"]
        case "ai.check", "history.recover": object = [:]
        case "align":
            object = ["takes": 1, "sentences": 0, "segments": 0, "spans_covered": 0,
                      "spans_uncovered": 0, "flagged_segments": 0, "seconds": 0]
        case "context.list", "context.add", "context.remove": object = ["files": [["id": tag, "name": tag]]]
        case "broll.settings.save": object = ["notes": "", "selected_section_ids": ["a"]]
        case "broll.run": throw RpcError(code: -32004, message: "fixture stops before matching")
        case "timeline.get": object = timeline
        case "edits.apply", "edits.undo", "media.add", "media.hide", "motion_graphics.import", "transcript.correct",
             "camera.run":
            object = ["revision": 1, "can_undo": true, "can_redo": false, "log": [], "timeline": timeline]
        case "audio.prepare": object = ["paths": [:]]
        case "waveform.get": object = ["rate": 20, "peaks": tag == "current" ? [0.25, 1.0] : [0.9],
                                       "regions": [[0.123, 1.9]]]
        case "script.get": object = ["spans": [], "source": "fixture"]
        case "words.get": object = ["words": []]
        case "transcript.get", "transcript.original": object = ["cues": []]
        case "history.recovery": object = ["options": []]
        case "sequences.create": object = ["sequence": ["id": "late", "name": "Late"]]
        case "ai.details": object = ["before": timeline, "after": timeline, "summary": tag, "folder": tag, "warnings": []]
        case "feedback.list", "feedback.save", "feedback.dismiss": object = ["notes": [["id": tag, "text": tag, "kind": "point"]]]
        case "ai.constraints": object = ["constraints": [["id": tag, "asset_id": tag, "start": 0, "end": 1, "reason": tag]]]
        case "ai.runs": object = ["runs": [["id": tag, "summary": tag, "active": true]]]
        case "edits.list": object = ["log": [], "revision": 0, "can_undo": false, "can_redo": false]
        case "media.list": object = ["media": []]
        case "broll.sections": object = ["sections": [], "section_script_name": tag, "capabilities": capabilities]
        case "broll.settings.get": object = ["notes": tag, "selected_section_ids": []]
        case "review.get": object = ["items": [], "counts": [tag: 1]]
        case "export": object = ["warnings": [tag]]
        case "screen_text.sources": object = ["sources": screencasts, "warnings": [tag]]
        case "qa.run", "render.preflight": object = [:]
        default: throw AppError("Unexpected ownership RPC: \(method)")
        }
        return try JSONSerialization.data(withJSONObject: object)
    }

    func release(_ result: Result<Data, Error>) {
        pending?.resume(with: result)
        pending = nil
    }
}

@MainActor
private final class ReferenceProviderGate {
    var completion: ((Data?, Error?) -> Void)?
}

@MainActor
private func waitForRunOwnership(_ label: String, _ condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(10)
    while !condition() {
        guard Date() < deadline else { throw AppError("Timed out: \(label)") }
        try await Task.sleep(nanoseconds: 1_000_000)
    }
}

@MainActor
private func runOwnershipState(_ model: AppModel) -> String {
    let state: [Any] = [model.aiAttachments, model.feedbackNotes, model.keepConstraints, model.aiRuns,
                        model.aiSummary, model.reviewCounts, model.reviewItems, model.openWarnings,
                        model.brollNotes, model.sectionScriptName as Any, model.autoScript as Any,
                        model.spans, model.words, model.transcriptCues, model.originalCues,
                        model.summary as Any, model.timeline as Any, model.waveforms, model.playheadS]
    return String(reflecting: state)
}

@MainActor
func runRunOwnershipSelfCheck() async -> Bool {
    let defaults = UserDefaults.standard
    defaults.setVolatileDomain(defaults.volatileDomain(forName: UserDefaults.argumentDomain).merging(["aiModel": "fixture-model"]) { $1 },
                               forName: UserDefaults.argumentDomain)
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-run-ownership-\(UUID())")
    let recent = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer {
        try? FileManager.default.removeItem(at: root)
        UserDefaults.standard.set(recent, forKey: "recentProjects")
        UserDefaults.standard.set(dates, forKey: "recentProjectDates")
    }
    do {
        let input = root.appendingPathComponent("take.mp4")
        let (a, aMeta) = try ProjectBundle.create(at: root.appendingPathComponent("A.thegraycut"), scriptSource: nil, inputs: [input])
        let (b, bMeta) = try ProjectBundle.create(at: root.appendingPathComponent("B.thegraycut"), scriptSource: nil, inputs: [input])
        let (empty, _) = try ProjectBundle.create(at: root.appendingPathComponent("Empty.thegraycut"), scriptSource: nil, inputs: [])
        try await checkReferenceOwnership(root: root)
        try await checkEngineExitDuringWrite()
        try await checkScriptOnlyRun(root: root)
        try await checkBuildCut(root: root)
        try await checkRetell(root: root, take: input)
        try await checkChatReprocess(bundle: a, meta: aMeta, input: input)
        try await checkStopQuestion(root: root, input: input)
        try await checkTranscriptionKey(bundle: a, meta: aMeta, input: input)
        try await checkOpenWithoutTranscription(root: root, take: input)
        let methods = ["initialize", "project.open", "align", "context.list", "context.add", "timeline.get",
                       "audio.prepare", "script.get", "words.get", "transcript.get", "transcript.original",
                       "feedback.list", "ai.constraints", "ai.runs", "edits.list", "media.list", "broll.sections",
                       "broll.settings.get", "review.get"]
        var cases = 0
        for method in methods {
            for outcome in ["success", "failure", "cancelled"] {
                for action in method == "initialize" ? ["new", "open", "reprocess", "empty"] : ["new", "empty"] {
                    let old = RunOwnershipRPC(heldMethod: method)
                    let current = RunOwnershipRPC(heldMethod: "")
                    let oldEngine = EngineClient(requestHandler: { method, params in try await old.call(method, params) })
                    let currentEngine = EngineClient(requestHandler: { method, params in try await current.call(method, params) })
                    let model = AppModel()
                    defer { model.teardown() }
                    model.adopt(a, aMeta)
                    model.inputURLs = [input]
                    model.aiContextURLs = [root.appendingPathComponent("context.txt")]
                    model.engineFactory = { oldEngine }
                    model.confirmStopJobs = { _, _ in true }
                    model.run()
                    guard let oldTask = model.runTask else { throw AppError("Missing retained run task") }
                    try await waitForRunOwnership("A \(method)") { old.pending != nil }
                    try await Task.sleep(nanoseconds: 20_000_000)
                    let oldProgress = oldEngine.onProgress
                    oldProgress?("[9/9] queued stale progress")
                    model.engineFactory = { currentEngine }
                    switch action {
                    case "open": model.openProject(at: b.dir)
                    case "empty": model.openProject(at: empty.dir)
                    case "reprocess": model.run()
                    default:
                        model.resetToSetup()
                        model.adopt(b, bMeta)
                        model.inputURLs = [input]
                        model.run()
                    }
                    if action != "empty" {
                        try await waitForRunOwnership("B completed") { model.runTask == nil }
                        guard model.phase == .review, model.engine === currentEngine, model.errorMessage == nil,
                              model.timeline != nil, model.player != nil else { throw AppError("B did not finish: \(model.errorMessage ?? "no error")") }
                    }
                    if action == "empty" {
                        guard model.feedbackNotes.isEmpty, model.keepConstraints.isEmpty, model.aiRuns.isEmpty,
                              model.player == nil, model.timeline == nil else {
                            throw AppError("Empty replacement kept A feedback, history or player at \(method)")
                        }
                    }
                    let metadata = try Data(contentsOf: action == "reprocess" ? a.metaPath : action == "empty" ? empty.metaPath : b.metaPath)
                    let state = runOwnershipState(model)
                    let player = model.player
                    let name = model.projectName
                    let phase = model.phase
                    let stage = model.stage
                    let progress = model.progress
                    let requestCount = old.requests.count
                    oldProgress?("[9/9] late stale progress")
                    let reply = try old.reply(method)
                    old.release(outcome == "success" ? .success(reply) : .failure(RpcError(code: outcome == "cancelled" ? -32004 : -32603, message: "old failure")))
                    await oldTask.value
                    try await Task.sleep(nanoseconds: 5_000_000)
                    guard oldTask.isCancelled, old.requests.count == requestCount,
                          model.engine === (action == "empty" ? nil : currentEngine), model.runTask == nil,
                          model.phase == phase, model.stage == stage, model.progress == progress,
                          model.projectName == name, model.errorMessage == nil, model.player === player,
                          runOwnershipState(model) == state,
                          model.progressLog.allSatisfy({ !$0.contains("stale progress") }),
                          model.aiContextURLs.isEmpty,
                          try Data(contentsOf: action == "reprocess" ? a.metaPath : action == "empty" ? empty.metaPath : b.metaPath) == metadata
                    else { throw AppError("Stale \(outcome) changed B at \(method) after \(action)") }
                    cases += 1
                }
            }
        }
        do {
            let rpc = RunOwnershipRPC(heldMethod: "")
            let model = AppModel()
            defer { model.teardown() }
            model.adopt(a, aMeta)
            model.inputURLs = [input]
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            model.run()
            try await waitForRunOwnership("A feedback loaded") { model.runTask == nil }
            guard !model.feedbackNotes.isEmpty, !model.keepConstraints.isEmpty, !model.aiRuns.isEmpty else {
                throw AppError("A feedback fixture was not populated")
            }
            let current = RunOwnershipRPC(heldMethod: "")
            model.engineFactory = { EngineClient(requestHandler: { method, params in
                if method == "feedback.list" || method == "ai.runs" { throw AppError("fixture refresh failed") }
                return try await current.call(method, params)
            }) }
            model.openProject(at: b.dir)
            try await waitForRunOwnership("B refresh failed") { model.runTask == nil }
            guard model.phase == .review, model.errorMessage?.contains("fixture refresh failed") == true,
                  model.feedbackNotes.isEmpty, model.keepConstraints.isEmpty, model.aiRuns.isEmpty else {
                throw AppError("Failed B refresh kept A feedback or history")
            }
        }
        do {
            let rpc = RunOwnershipRPC(heldMethod: "")
            let model = AppModel()
            defer { model.teardown() }
            model.adopt(a, aMeta)
            model.inputURLs = [input]
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            model.run()
            try await waitForRunOwnership("A player attached") { model.runTask == nil }
            guard let oldPlayer = model.player else { throw AppError("A player missing") }
            oldPlayer.rate = 1
            model.isPlaying = true
            model.playheadS = 3.5
            let current = RunOwnershipRPC(heldMethod: "initialize")
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await current.call(method, params) }) }
            model.run()
            let task = model.runTask
            try await waitForRunOwnership("B held before composition") { current.pending != nil }
            try await Task.sleep(nanoseconds: 5_000_000)
            let retired = oldPlayer.rate == 0 && model.player === oldPlayer && model.showBuildCutProgress
                && !model.isPlaying && model.playheadS == 3.5
            model.resetToSetup()
            current.release(.failure(AppError("cleanup")))
            await task?.value
            guard retired else { throw AppError("Reprocess lost the paused preview or kept old player ticks") }
        }
        do {
            let model = AppModel()
            defer { model.teardown() }
            let rpc = RunOwnershipRPC(heldMethod: "")
            let old = RunOwnershipPlayer()
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            model.playerFactory = { _ in old }
            model.adopt(a, aMeta)
            model.inputURLs = [input]
            model.run()
            try await waitForRunOwnership("A initial seek held") { model.runTask == nil }
            model.resetToSetup()
            let current = RunOwnershipPlayer()
            model.playerFactory = { _ in current }
            model.openProject(at: b.dir)
            try await waitForRunOwnership("B initial seek held") { model.runTask == nil }
            model.seek(toSeconds: 2)
            guard old.targets == [0], current.targets == [0] else { throw AppError("Initial seek fixture did not hold") }
            old.complete()
            try await Task.sleep(nanoseconds: 5_000_000)
            let unchanged = current.targets == [0] && model.playheadS == 2
            current.complete()
            try await waitForRunOwnership("current seek pumps its queued target") { current.targets.count == 2 }
            current.complete()
            guard unchanged, current.targets == [0, 2] else { throw AppError("Old seek completion pumped the new player") }
        }
        for code in [-32603, -32004] {
            let rpc = RunOwnershipRPC(heldMethod: "initialize")
            let model = AppModel()
            defer { model.teardown() }
            model.adopt(a, aMeta)
            model.inputURLs = [input]
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            model.run()
            let task = model.runTask
            try await waitForRunOwnership("active failure") { rpc.pending != nil }
            rpc.release(.failure(RpcError(code: code, message: "active failure")))
            await task?.value
            guard model.phase == .setup, model.engine == nil, model.runTask == nil,
                  model.stage == (code == -32004 ? "cancelled" : "failed"),
                  (code == -32004 ? model.errorMessage == nil : model.errorMessage == "active failure")
            else { throw AppError("Active failure or cancellation was hidden") }
        }
        let waveformSegments: [[String: Any]] = ["one", "two"].enumerated().map { index, id in
            ["seg_id": id, "span_id": index, "kind": "speech", "asset_id": id,
             "source_in": ["num": 0, "den": 30], "source_out": ["num": 30, "den": 30],
             "timeline_start": ["num": index * 30, "den": 30], "duration": ["num": 30, "den": 30],
             "confidence": 1, "markers": [], "reasons": [], "boundary_source": "fixture", "alternates": []]
        }
        let waveformData = try JSONSerialization.data(withJSONObject: [
            "timebase": 30, "segments": waveformSegments, "assets": [:],
            "sequence_format": ["width": 160, "height": 90, "fps": 30]
        ])
        let waveformDecoder = JSONDecoder()
        waveformDecoder.keyDecodingStrategy = .convertFromSnakeCase
        let waveformTimeline = try waveformDecoder.decode(Timeline.self, from: waveformData)
        for outcome in ["success", "failure", "cancelled"] {
            let old = RunOwnershipRPC(heldMethod: "waveform.get")
            let current = RunOwnershipRPC(heldMethod: "")
            let model = AppModel()
            defer { model.teardown() }
            let oldEngine = EngineClient(requestHandler: { method, params in try await old.call(method, params) })
            let currentEngine = EngineClient(requestHandler: { method, params in try await current.call(method, params) })
            model.engine = oldEngine
            model.fetchWaveforms(waveformTimeline)
            try await waitForRunOwnership("old waveform held") { old.pending != nil }
            model.engine = currentEngine
            model.fetchWaveforms(waveformTimeline)
            try await waitForRunOwnership("current waveforms loaded") { model.waveforms.count == 2 }
            let reply = try old.reply("waveform.get")
            old.release(outcome == "success" ? .success(reply) : .failure(RpcError(
                code: outcome == "cancelled" ? -32004 : -32603, message: "old waveform failed")))
            try await Task.sleep(nanoseconds: 5_000_000)
            model.fetchWaveforms(waveformTimeline)
            try await Task.sleep(nanoseconds: 5_000_000)
            guard old.requests == ["waveform.get"], current.requests.count == 2,
                  model.waveforms.values.allSatisfy({ $0.rate == 20 && $0.peaks == [0.25, 1.0]
                      && $0.regions == [[0.123, 1.9]] }) else {
                throw AppError("Retired waveform request continued or replaced current data after \(outcome)")
            }
        }
        for (hold, fails) in [("edits.apply", false), ("edits.apply", true), ("script.get", false)] {
            let old = RunOwnershipRPC(heldMethod: "")
            let current = RunOwnershipRPC(heldMethod: "")
            let model = AppModel()
            defer { model.teardown() }
            model.adopt(a, aMeta)
            model.inputURLs = [input]
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await old.call(method, params) }) }
            model.run()
            try await waitForRunOwnership("A ready for edits") { model.runTask == nil }
            old.heldMethod = hold
            model.setClipSelection(["segment:one", "segment:two", "segment:three"])
            model.deleteSelected()
            try await waitForRunOwnership("A edit held at \(hold)") { old.pending != nil }
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await current.call(method, params) }) }
            model.openProject(at: b.dir)
            try await waitForRunOwnership("B opened over held \(hold)") { model.runTask == nil }
            let spans = String(reflecting: model.spans)
            let requests = current.requests
            let stale: [String: Any] = ["source": "stale", "spans": [["span_id": 99, "section_idx": 0, "text": "stale A sentence",
                                                                       "end_punct": ".", "para_end": false, "is_numeral": false]]]
            let reply = try hold == "script.get" ? JSONSerialization.data(withJSONObject: stale) : old.reply(hold)
            old.release(fails ? .failure(AppError("The editing engine stopped.")) : .success(reply))
            try await Task.sleep(nanoseconds: 50_000_000)
            guard current.requests == requests, String(reflecting: model.spans) == spans, model.errorMessage == nil,
                  old.requests.filter({ $0 == "edits.apply" }).count == 1 else {
                throw AppError("A edit held at \(hold) reached B: \(current.requests.dropFirst(requests.count))")
            }
        }
        let cue = TranscriptCue(id: "cue", segId: "one", assetId: "take", startMs: 0, endMs: 1, sourceStart: 0, sourceEnd: 1, text: "Cue")
        let note = FeedbackDraft(noteId: nil, target: nil, revision: 0, text: "")
        let lateCalls: [(String, @MainActor (AppModel) async -> Void)] = [
            ("media.add", { $0.addProjectMedia([input], role: nil) }),
            ("media.hide", { $0.hideProjectMedia("clip") }),
            ("motion_graphics.import", { $0.importMotionGraphics(root) }),
            ("motion_graphics.brief", { $0.writeMotionGraphicsBrief() }),
            ("edits.undo", { $0.undo() }),
            ("feedback.save", { _ = await $0.saveFeedback(note, text: "Late") }),
            ("feedback.dismiss", { $0.dismissFeedback("note") }),
            ("transcript.correct", { _ = await $0.correctCue(cue, text: "Late") }),
            ("ai.details", { $0.reviewAIRun("run") }),
            ("sequences.create", { await $0.createSequence(tall: false) }),
            ("sequences.list", { await $0.createSequence(tall: false) }),
            ("sequences.rename", { await $0.renameSequence(MainSequence.id, to: "Late") }),
            ("sequences.update", { await $0.setCaptions(on: true, style: "default") }),
            ("camera.run", { _ = await $0.frameShort(CameraRequest(sequence: MainSequence.id, fillRunID: "run", revision: 0), on: $0.engine!) }),
            ("history.recovery", { $0.inspectRecovery() }),
            ("history.recover", { $0.recoverRevision(1) }),
        ]
        var leaks: [String] = []
        for (method, start) in lateCalls {
            for late in ["error", "reply", "error in A"] {
                let old = RunOwnershipRPC(heldMethod: "")
                let current = RunOwnershipRPC(heldMethod: "")
                let model = AppModel()
                defer { model.teardown() }
                model.adopt(a, aMeta)
                model.inputURLs = [input]
                model.engineFactory = { EngineClient(requestHandler: { method, params in try await old.call(method, params) }) }
                model.run()
                try await waitForRunOwnership("A ready for \(method)") { model.runTask == nil }
                old.heldMethod = method
                model.canUndo = true
                Task { await start(model) }
                try await waitForRunOwnership("A \(method) held") { old.pending != nil }
                if late != "error in A" {
                    model.engineFactory = { EngineClient(requestHandler: { method, params in try await current.call(method, params) }) }
                    model.openProject(at: b.dir)
                    try await waitForRunOwnership("B opened over held \(method)") { model.runTask == nil }
                }
                let engine = model.engine
                let state = runOwnershipState(model)
                old.release(late == "reply" ? Result { try old.reply(method) } : .failure(AppError("engine exited unexpectedly")))
                try await Task.sleep(nanoseconds: 50_000_000)
                if late == "error in A" {
                    if model.errorMessage == nil { leaks.append("\(method) hid its error in A") }
                } else if model.errorMessage != nil || model.engine !== engine || model.showRecovery || model.runReview != nil
                            || runOwnershipState(model) != state {
                    leaks.append("\(method) \(late) reached B: \(model.errorMessage ?? "changed state")")
                }
            }
        }
        guard leaks.isEmpty else { throw AppError("Late calls of A: \(leaks.joined(separator: "; "))") }
        let retiredModel = AppModel()
        weak var retiredEngine: EngineClient?
        var retiredProgress: ((String) -> Void)?
        var retiredBroll: ((String, Data) -> Void)?
        do {
            let rpc = RunOwnershipRPC(heldMethod: "initialize")
            retiredModel.adopt(a, aMeta)
            retiredModel.inputURLs = [input]
            retiredModel.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            retiredModel.run()
            let task = retiredModel.runTask
            try await waitForRunOwnership("retired callback setup") { rpc.pending != nil }
            retiredEngine = retiredModel.engine
            retiredProgress = retiredModel.engine?.onProgress
            retiredBroll = retiredModel.engine?.onBrollNotification
            retiredModel.resetToSetup()
            rpc.release(.failure(AppError("retired")))
            await task?.value
        }
        try await waitForRunOwnership("retired engine released") { retiredEngine == nil }
        retiredModel.brollSections = [ScriptSection(id: "section", title: "Section", headingIndex: 0,
                                                   spanIds: [], spokenRanges: [], slots: [])]
        retiredProgress?("[9/9] deallocated stale progress")
        retiredBroll?("broll.progress", Data("{\"section_id\":\"section\",\"phase\":\"stale\"}".utf8))
        try await Task.sleep(nanoseconds: 5_000_000)
        guard retiredModel.phase == .setup, retiredModel.engine == nil, retiredModel.progressLog.isEmpty,
              retiredModel.stage.isEmpty, retiredModel.brollProgress.isEmpty else {
            throw AppError("Deallocated engine callback changed setup")
        }
        let queued = AppModel()
        queued.adopt(a, aMeta)
        queued.inputURLs = [input]
        var calls = 0
        queued.engineFactory = { EngineClient(requestHandler: { _, _ in
            await MainActor.run { calls += 1 }
            throw AppError("A cancelled task started")
        }) }
        queued.run()
        let queuedTask = queued.runTask
        queued.resetToSetup()
        await queuedTask?.value
        guard calls == 0, queued.engine == nil, queued.runTask == nil, queued.phase == .setup else {
            throw AppError("A queued task survived New Project")
        }
        print("PASS run ownership: \(cases) stale reply cases, engine exit during a write, failed refresh, retired playback/seeks, held bulk edits, \(lateCalls.count) late calls, active failure/cancel, retired callbacks, queued cancellation, script-only create and open, edit lock during a plan run, added takes saved only after alignment")
        return true
    } catch {
        print("FAIL run ownership: \(error)")
        return false
    }
}

private final class KeyShelf: @unchecked Sendable {
    private let lock = NSLock()
    private var key: String?
    private var failure: Error?
    private var gate: DispatchSemaphore?
    private var readCount = 0
    private var readOnMain = false

    var reads: Int { lock.withLock { readCount } }
    var usedMain: Bool { lock.withLock { readOnMain } }
    func set(_ key: String?, failure: Error? = nil, gate: DispatchSemaphore? = nil) {
        lock.withLock { self.key = key; self.failure = failure; self.gate = gate }
    }

    func read() throws -> String? {
        let gate = lock.withLock { () -> DispatchSemaphore? in
            readCount += 1
            if Thread.isMainThread { readOnMain = true }
            return self.gate
        }
        gate?.wait()
        return try lock.withLock {
            if let failure { throw failure }
            return key
        }
    }
}

@MainActor
private final class KeyedRPC {
    let base = RunOwnershipRPC(heldMethod: "")
    var rows: [(id: String, readiness: String, kind: String?)]
    var accepted: Set<String> = []
    var needsKey = true
    var needsModel = false
    var work: (takes: Int, screencasts: Int)?
    var cut = false
    var onCount: () -> Void = {}
    var holdsPrepare = false
    var held: CheckedContinuation<Void, Never>?
    var building: () -> Bool = { false }
    var progress: (Data) -> Void = { _ in }
    var sent: [String] = []
    private var key = ""
    private var preparing = false

    init(_ rows: [(id: String, readiness: String, kind: String?)]) { self.rows = rows }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        switch method {
        case "initialize":
            let value = (params?["apiKeys"] as? [String: String])?["elevenlabs"]
            sent.append("key " + (value.map { "'\($0)'" } ?? "not given"))
            guard !preparing, !building() else { throw RpcError(code: -32001, message: "initialize rejected: an operation is running") }
            key = value ?? key
            return try JSONSerialization.data(withJSONObject: [
                "engine": ["selected": "fixture", "available": ["fixture"], "ready": !needsKey || !key.isEmpty,
                           "missing": needsModel ? ["model"] : needsKey && key.isEmpty ? ["apiKey"] : [], "message": "no key",
                           "requires_model": needsModel, "requires_api_key": needsKey],
                "tools": ["ffmpeg": "ffmpeg", "ffprobe": "ffprobe"]])
        case "project.open" where cut:
            return try JSONSerialization.data(withJSONObject: ["warnings": []])
        case "model.download":
            sent.append(method)
            return Data("{}".utf8)
        case "lexicon.get":
            sent.append(method)
            onCount()
            guard let work else { throw RpcError(code: -32603, message: "fixture cannot count") }
            return try JSONSerialization.data(withJSONObject: ["lexicon": [:], "vocabulary": [], "transcription": [
                "engine": params?["engine"] ?? "", "talking_head": work.takes, "screencasts": work.screencasts, "saved_talking_head": 0]])
        case "media.list":
            return try JSONSerialization.data(withJSONObject: ["media": rows.map { row -> [String: Any] in
                ["id": row.id, "role": "screencast", "readiness": row.readiness, "progress": 0, "available": true, "usage_count": 0,
                 "error": row.readiness == "failed" ? "fixture failure" : NSNull(), "error_kind": row.kind ?? NSNull(),
                 "asset": ["id": row.id, "path": "/fixture/\(row.id).mov", "filename": "\(row.id).mov", "sha256": "x",
                           "size": 1, "mtime": 0, "duration_s": 2, "timebase": 30, "width": 160, "height": 90, "r_frame_rate": "30/1",
                           "avg_frame_rate": "30/1", "is_vfr": false, "has_audio": true, "audio_channels": 1,
                           "audio_sample_rate": 48000, "rotation": 0, "wav_path": "", "is_external": false]]
            }])
        case "media.prepare":
            let id = (params?["media_ids"] as? [String])?.first ?? ""
            sent.append("\(id) with '\(key)'")
            preparing = true
            defer { preparing = false }
            let used = key
            try update(id, "transcribing", nil)
            if holdsPrepare { await withCheckedContinuation { held = $0 } }
            if accepted.contains(used) { try update(id, "ready", nil) }
            else { try update(id, "failed", used.isEmpty ? "missing_key" : "auth_rejected") }
            return try JSONSerialization.data(withJSONObject: ["media": []])
        default: return try await base.call(method, params)
        }
    }

    private func update(_ id: String, _ readiness: String, _ kind: String?) throws {
        guard let index = rows.firstIndex(where: { $0.id == id }) else { return }
        rows[index].readiness = readiness
        rows[index].kind = kind
        let event: [String: Any] = ["media_id": id, "readiness": readiness, "progress": 0, "error_kind": kind ?? NSNull()]
        progress(try JSONSerialization.data(withJSONObject: event))
    }

    func release() {
        holdsPrepare = false
        held?.resume()
        held = nil
    }
}

@MainActor
private func checkTranscriptionKey(bundle: ProjectBundle, meta: ProjectMeta, input: URL) async throws {
    let keys = ["fixture-key-one", "fixture-key-two", "fixture-key-three"]
    let mixed: [(id: String, readiness: String, kind: String?)] = [
        ("new", "pending", nil), ("missing", "failed", "missing_key"),
        ("rejected", "failed", "auth_rejected"), ("offline", "failed", "unreachable")]
    var failures: [String] = [], shown: [String] = []

    func scenario(_ name: String, rows: [(id: String, readiness: String, kind: String?)], key: String?,
                  setUp: (KeyedRPC, KeyShelf) -> Void = { _, _ in },
                  _ body: (AppModel, KeyedRPC, KeyShelf, _ expect: (String, [String]) -> Void) async throws -> Void) async {
        let rpc = KeyedRPC(rows), shelf = KeyShelf(), model = AppModel()
        shelf.set(key)
        setUp(rpc, shelf)
        rpc.building = { [weak model] in model?.shortsBuilder.running == true }
        rpc.progress = { [weak model] in model?.receiveBrollNotification("media.progress", data: $0) }
        model.adopt(bundle, meta)
        model.inputURLs = [input]
        model.readTranscriptionKey = { try shelf.read() }
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        let errors = model.$errorMessage.sink { shown.append($0 ?? "") }
        defer { errors.cancel(); rpc.release(); model.teardown() }
        func expect(_ step: String, _ wanted: [String]) {
            if rpc.sent != wanted { failures.append("\(name), \(step): sent \(rpc.sent), wanted \(wanted)") }
            rpc.sent = []
        }
        do {
            guard model.run() else { throw AppError("run did not start") }
            try await waitForRunOwnership("\(name) opened") { model.runTask == nil }
            try await body(model, rpc, shelf, expect)
        } catch { failures.append("\(name): \(error)") }
        if shelf.usedMain { failures.append("\(name): read the key on the main thread") }
        shown += model.progressLog + [String(reflecting: model.toast), String(reflecting: model.mediaEntries)]
    }
    func settle(_ model: AppModel) async throws {
        try await waitForRunOwnership("screencast queue settled") { model.brollScheduler == nil && model.brollMutationCount == 0 }
        try await Task.sleep(nanoseconds: 20_000_000)
    }
    func edit(_ model: AppModel) async throws {
        model.scheduleBrollWork()
        try await settle(model)
    }
    func tries(_ ids: [String], _ key: String) -> [String] { ids.map { "\($0) with '\(key)'" } }
    let failed = ["new", "missing", "rejected"]

    await scenario("open", rows: mixed, key: keys[0]) { model, rpc, shelf, expect in
        try await settle(model)
        expect("each key failure is tried once", ["key not given", "key '\(keys[0])'"] + tries(failed, keys[0]))
        try await edit(model)
        expect("nothing is tried again after an edit", [])
        shelf.set(keys[1])
        model.transcriptionKeyChanged(saved: true)
        try await settle(model)
        try await edit(model)
        expect("a new key gives one more try", ["key '\(keys[1])'"] + tries(failed, keys[1]))
        rpc.accepted = [keys[2]]
        shelf.set(keys[2])
        model.transcriptionKeyChanged(saved: true)
        try await settle(model)
        try await edit(model)
        expect("a good key", ["key '\(keys[2])'"] + tries(failed, keys[2]))
        if model.mediaEntries.map(\.readiness) != ["ready", "ready", "ready", "failed"] || shelf.reads != 3 {
            failures.append("a good key left \(model.mediaEntries.map(\.readiness)) after \(shelf.reads) reads")
        }
    }

    await scenario("open that transcribes takes", rows: mixed, key: keys[0], setUp: { rpc, _ in rpc.cut = true }) { model, _, _, expect in
        try await settle(model)
        expect("the key is sent once", ["key not given", "key '\(keys[0])'"] + tries(failed, keys[0]))
    }

    await scenario("engine without a key", rows: [("new", "pending", nil)], key: keys[0], setUp: { rpc, _ in
        rpc.needsKey = false
        rpc.accepted = [""]
    }) { model, _, shelf, expect in
        try await settle(model)
        model.transcriptionKeyChanged(saved: true)
        try await settle(model)
        expect("the Keychain is left alone", ["key not given"] + tries(["new"], ""))
        if shelf.reads != 0 { failures.append("an engine without a key read the Keychain") }
    }

    for switched in [false, true] {
        await scenario("key saved during a try, sequence switched \(switched)", rows: Array(mixed.dropFirst()), key: keys[0]) { model, rpc, shelf, expect in
            try await settle(model)
            rpc.sent = []
            rpc.holdsPrepare = true
            shelf.set(keys[1])
            model.transcriptionKeyChanged(saved: true)
            try await waitForRunOwnership("a try is held") { rpc.held != nil }
            shelf.set(keys[2])
            model.transcriptionKeyChanged(saved: true)
            if switched {
                model.switchingSequence = true
                model.resetBrollJobs()
                model.switchingSequence = false
                model.scheduleBrollWork()
            }
            try await Task.sleep(nanoseconds: 300_000_000)
            expect("nothing starts inside a running try", ["key '\(keys[1])'"] + tries(["missing"], keys[1]))
            rpc.release()
            try await waitForRunOwnership("the row is tried again") { rpc.sent.count >= 3 }
            try await settle(model)
            try await edit(model)
            if switched, rpc.sent.count == 3 { rpc.sent = rpc.sent.prefix(1) + rpc.sent.dropFirst().sorted() }
            expect("one more try with the new key", ["key '\(keys[2])'"] + tries(["missing", "rejected"], keys[2]))
        }
    }

    await scenario("sequence switched while the Keychain answers", rows: [("missing", "failed", "missing_key")], key: keys[0]) { model, rpc, shelf, expect in
        try await settle(model)
        rpc.sent = []
        let gate = DispatchSemaphore(value: 0)
        let reads = shelf.reads
        shelf.set(keys[1], gate: gate)
        model.transcriptionKeyChanged(saved: true)
        try await waitForRunOwnership("the Keychain is asked") { shelf.reads == reads + 1 }
        model.resetBrollJobs()
        model.scheduleBrollWork()
        try await Task.sleep(nanoseconds: 50_000_000)
        expect("no try starts before the key arrives", [])
        shelf.set(keys[1])
        gate.signal(); gate.signal()
        try await waitForRunOwnership("the queued row is tried") { rpc.sent.count >= 2 }
        try await settle(model)
        expect("the queued try survives", ["key '\(keys[1])'"] + tries(["missing"], keys[1]))
    }

    await scenario("removed key", rows: Array(mixed.dropFirst()), key: keys[0]) { model, rpc, shelf, expect in
        try await settle(model)
        rpc.sent = []
        rpc.holdsPrepare = true
        shelf.set(keys[1])
        model.transcriptionKeyChanged(saved: true)
        try await waitForRunOwnership("a try is held") { rpc.held != nil }
        model.transcriptionKeyChanged(saved: true)
        shelf.set(nil)
        model.transcriptionKeyChanged(saved: false)
        rpc.release()
        try await settle(model)
        expect("a removed key gives no new try", ["key '\(keys[1])'"] + tries(["missing"], keys[1]))
        try await edit(model)
        expect("nothing is tried without a key", [])
        rpc.rows.append(("new", "pending", nil))
        await model.refreshBroll()
        try await edit(model)
        expect("the next try goes out without the old key", ["key ''"] + tries(["new"], ""))
    }

    await scenario("busy", rows: [("missing", "failed", "missing_key")], key: keys[0]) { model, rpc, shelf, expect in
        try await settle(model)
        rpc.sent = []
        model.aiBusy = true
        shelf.set(keys[1])
        model.transcriptionKeyChanged(saved: true)
        try await Task.sleep(nanoseconds: 500_000_000)
        expect("nothing is sent during an AI edit", [])
        if model.screencastWaitStatus != "Waiting for screencasts: 0 of 1 ready" {
            failures.append("a queued retry shows \(model.screencastWaitStatus ?? "no wait") and “\(model.noReadyScreencastText)”")
        }
        model.aiBusy = false
        try await settle(model)
        expect("the try runs after the AI edit", ["key '\(keys[1])'"] + tries(["missing"], keys[1]))
        let steps = HeldFillSteps()
        let build = Task { await model.shortsBuilder.run(["idea"], steps: steps) }
        try await waitForRunOwnership("shorts are being built") { steps.held != nil }
        rpc.rows.append(("new", "pending", nil))
        await model.refreshBroll()
        try await edit(model)
        expect("a screencast does not wait for shorts when no key is owed", tries(["new"], keys[1]))
        shelf.set(keys[2])
        model.transcriptionKeyChanged(saved: true)
        try await Task.sleep(nanoseconds: 500_000_000)
        expect("nothing is sent while shorts are built", [])
        steps.resume(ChatJobOutcome(ok: true, text: "Done"))
        await build.value
        try await settle(model)
        expect("the tries run after the build", ["key '\(keys[2])'"] + tries(["missing", "new"], keys[2]))
    }

    await scenario("locked Keychain", rows: [("new", "pending", nil), ("missing", "failed", "missing_key")], key: nil, setUp: { _, shelf in
        shelf.set(keys[0], failure: APIKeyStoreError.denied(errSecInteractionNotAllowed))
    }) { model, rpc, shelf, expect in
        try await settle(model)
        try await edit(model)
        expect("the rows fail for free", ["key not given"] + tries(["new", "missing"], ""))
        if model.errorMessage?.contains("macOS denied access to the Keychain") != true || shelf.reads != 1 {
            failures.append("a locked Keychain showed \(model.errorMessage ?? "nothing") after \(shelf.reads) reads")
        }
        shelf.set(keys[0])
        model.retryProjectMedia("missing")
        try await settle(model)
        expect("Retry reads the key again", ["key '\(keys[0])'"] + tries(["missing"], keys[0]))
    }

    await scenario("process again", rows: [("new", "pending", nil)], key: nil, setUp: { rpc, _ in
        rpc.cut = true
        rpc.needsKey = false
    }) { model, rpc, shelf, expect in
        try await settle(model)
        rpc.sent = []
        rpc.needsKey = true
        rpc.work = (takes: 0, screencasts: 1)
        shelf.set(nil, failure: APIKeyStoreError.denied(errSecInteractionNotAllowed))
        model.run()
        await model.runTask?.value
        try await settle(model)
        expect("a locked Keychain opens the project", ["key not given", "lexicon.get"] + tries(["new"], ""))
        if model.phase != .review || model.errorMessage?.contains("macOS denied access to the Keychain") != true {
            failures.append("a screencast left with a locked Keychain showed \(model.errorMessage ?? "nothing") in \(model.phase)")
        }
        shelf.set(nil)
        rpc.work = (takes: 1, screencasts: 0)
        rpc.onCount = { [weak model] in
            shelf.set(keys[0])
            model?.transcriptionKeyChanged(saved: true)
        }
        model.run()
        await model.runTask?.value
        try await settle(model)
        expect("a key saved during the count is used", ["key not given", "key ''", "lexicon.get", "key '\(keys[0])'"] + tries(["new"], keys[0]))
        if model.phase != .review || model.errorMessage != nil {
            failures.append("a key saved during the count left \(model.errorMessage ?? "no error") in \(model.phase)")
        }
    }

    if let leak = shown.first(where: { text in keys.contains { text.contains($0) } }) { failures.append("the key is shown: \(leak)") }
    guard failures.isEmpty else { throw AppError("transcription key\n  " + failures.joined(separator: "\n  ")) }
    print("PASS a saved, replaced or removed key reaches the open project before its next transcription, with one try per key failure")
}

@MainActor
private func checkOpenWithoutTranscription(root: URL, take: URL) async throws {
    let source = root.appendingPathComponent("open.md")
    try "# Hook\nFirst sentence.\n".write(to: source, atomically: true, encoding: .utf8)
    let keyed = ["key not given", "key ''"], local = ["key not given"]
    let cases: [(name: String, takes: [URL], cut: Bool, model: Bool, aiEdit: Bool, work: (Int, Int)?, sent: [String], phase: AppModel.Phase, step: ErrorStep?)] = [
        ("no key, no takes", [], false, false, false, (0, 0), keyed + ["lexicon.get"], .review, nil),
        ("no key, saved transcripts", [take], true, false, false, (0, 0), keyed + ["lexicon.get"], .review, nil),
        ("no key, only screencasts left", [take], true, false, false, (0, 2), keyed + ["lexicon.get"], .review, nil),
        ("no key, one take left", [take], true, false, false, (1, 0), keyed + ["lexicon.get"], .setup, .addKey),
        ("no key, no count", [take], true, false, false, nil, keyed + ["lexicon.get"], .setup, .addKey),
        ("no key, first cut", [take], false, false, false, (0, 0), keyed, .setup, .addKey),
        ("no model, saved transcripts", [take], true, true, false, (0, 0), local + ["lexicon.get"], .review, nil),
        ("no model, only screencasts left", [take], true, true, false, (0, 2), local + ["lexicon.get", "model.download"], .review, nil),
        ("no model, first cut", [take], false, true, false, (0, 0), local + ["model.download"], .review, nil),
        ("no model, AI edit", [take], true, true, true, (0, 0), local + ["lexicon.get", "model.download"], .setup, nil),
    ]
    let denied = APIKeyStoreError.denied(errSecInteractionNotAllowed)
    var failures: [String] = []
    for (index, (fixture, locked)) in cases.flatMap({ [($0, false), ($0, true)] }).enumerated() {
        let (bundle, created) = try ProjectBundle.create(at: root.appendingPathComponent("Open-\(index).thegraycut"),
                                                         scriptSource: source, inputs: fixture.takes)
        var meta = created
        if fixture.cut { meta.lastRun = LastRun(date: "", segments: 1, sentences: 1, spansCovered: 1, flaggedSegments: 0, seconds: 1) }
        let rpc = KeyedRPC([]), model = AppModel()
        defer { model.teardown() }
        rpc.cut = true
        rpc.needsKey = !fixture.model
        rpc.needsModel = fixture.model
        rpc.work = fixture.work.map { (takes: $0.0, screencasts: $0.1) }
        model.readTranscriptionKey = { if locked { throw denied } else { return nil } }
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        model.adopt(bundle, meta)
        model.scriptURL = bundle.scriptPath
        model.inputURLs = fixture.takes
        guard model.run(aiEdit: fixture.aiEdit) else { throw AppError("\(fixture.name) did not start: \(model.errorMessage ?? "")") }
        await model.runTask?.value
        let sent = locked ? fixture.sent.filter { $0 != "key ''" } : fixture.sent
        let step = locked && fixture.step != nil ? .replaceKey : fixture.step
        let keyError = locked ? denied.description : AppModel.missingKeyMessage(AppSettings.shared.transcriptionEngine)
        let rightMessage = fixture.phase == .review ? model.errorMessage == nil : (model.errorMessage == keyError) == (fixture.step != nil)
        if rpc.sent != sent || model.phase != fixture.phase || model.errorStep != step || !rightMessage {
            failures.append("\(fixture.name), Keychain locked \(locked): sent \(rpc.sent), phase \(model.phase), step \(String(describing: model.errorStep)), error \(model.errorMessage ?? "none")")
        }
    }
    guard failures.isEmpty else { throw AppError("open without transcription\n  " + failures.joined(separator: "\n  ")) }
    print("PASS a missing key or model matters only when something is left to transcribe")
}

@MainActor
private func checkStopQuestion(root: URL, input: URL) async throws {
    let (a, aMeta) = try ProjectBundle.create(at: root.appendingPathComponent("Busy.thegraycut"), scriptSource: nil, inputs: [input])
    let (b, _) = try ProjectBundle.create(at: root.appendingPathComponent("Next.thegraycut"), scriptSource: nil, inputs: [input])
    let render = root.appendingPathComponent("render.mp4")
    try Data().write(to: render)
    var wrong: [String] = []
    func expect(_ ok: Bool, _ label: String) { if !ok { wrong.append(label) } }
    func open(_ rpc: RunOwnershipRPC, exported: Bool = false) async throws -> AppModel {
        let model = AppModel()
        var meta = aMeta
        if exported { meta.lastExports = ["mp4": render.path] }
        model.adopt(a, meta)
        model.inputURLs = [input]
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        model.run()
        try await waitForRunOwnership("busy project opened") { rpc.pending != nil || model.runTask == nil }
        let next = RunOwnershipRPC(heldMethod: "")
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await next.call(method, params) }) }
        return model
    }
    func graphics(_ state: GraphicsRunState) -> GraphicsRun { GraphicsRun(state: state, startedAt: Date(), log: root) }
    let jobs: [([String], @MainActor (AppModel) -> Void)] = [
        ([], { _ in }),
        (["Graphics render"], { $0.graphicsRun = graphics(.waiting) }),
        (["Chat graphics fix"], { $0.liveGraphicsJobIDs = ["fix"] }),
        (["Graphics records update"], { $0.graphicsOperation = GraphicsOperation(kind: "migration", line: nil) }),
        (["Build cut"], { _ in }),
        (["AI edit"], { $0.aiBusy = true }),
        (["Zooms and highlights"], { $0.brollBusy = true; $0.coverageRunChoice = .zooms }),
        (["Footage map"], { $0.footageRun = FootageRun(mediaIDs: [], total: 1) }),
        (["Plan Coverage"], { $0.coveragePlanning = true }),
        (["Shorts search"], { $0.shortsFinder.running = true }),
        (["Shorts build"], { $0.shortsBuildTask = Task { try? await Task.sleep(nanoseconds: 60_000_000_000) } }),
        (["Export"], { $0.isExporting = true }),
        (["Chat answer"], { $0.chat.turn = ChatTurn(token: "turn") }),
        (["AI edit", "Chat answer"], { $0.aiBusy = true; $0.chat.turn = ChatTurn(token: "turn") }),
        (["Graphics render", "Chat graphics fix"], { $0.graphicsRun = graphics(.waiting); $0.liveGraphicsJobIDs = ["fix"] }),
    ]
    for (names, start) in jobs {
        for way in ["open", "new", "window", "quit"] {
            for stop in [false, true] {
                let label = "\(names) \(way) \(stop ? "Stop" : "Keep"):"
                let rpc = RunOwnershipRPC(heldMethod: names == ["Build cut"] ? "align" : "")
                let model = try await open(rpc)
                defer { rpc.release(.failure(AppError("retired"))); model.teardown() }
                start(model)
                let engine = model.engine
                var asked: [String] = []
                model.confirmStopJobs = { asked.append("\($0) \($1)"); return stop }
                let delegate = AppDelegate()
                delegate.model = model
                delegate.window = NSWindow(contentRect: .zero, styleMask: .titled, backing: .buffered, defer: true)
                delegate.window.isReleasedWhenClosed = false
                switch way {
                case "open": model.openProject(at: b.dir)
                case "new": model.resetToSetup()
                case "window":
                    let closes = delegate.windowShouldClose(delegate.window)
                    expect(closes == (stop || names.isEmpty), "\(label) window closes \(closes)")
                    if closes { expect(delegate.applicationShouldTerminate(.shared) == .terminateNow, "\(label) the closed window did not quit") }
                default:
                    let quits = delegate.applicationShouldTerminate(.shared) == .terminateNow
                    expect(quits == (stop || names.isEmpty), "\(label) quits \(quits)")
                }
                let action = ["open", "new"].contains(way) ? "close this project" : "quit"
                expect(asked == (names.isEmpty ? [] : ["\(names) \(action)"]), "\(label) asked \(asked)")
                if stop || names.isEmpty, way == "open" || way == "new" || way == "window" && !names.isEmpty {
                    expect(model.projectName == (way == "open" ? "Next" : "") && model.engine !== engine, "\(label) the project stayed open")
                    expect(model.runningJobs.isEmpty && !model.aiBusy && !model.isExporting && !model.brollBusy && !model.coveragePlanning
                           && model.footageRun == nil && model.graphicsRun == nil && model.chat.turn == nil, "\(label) a job flag stayed")
                    guard way == "open" else { continue }
                    try await waitForRunOwnership("next project opened") { model.runTask == nil }
                    expect(model.phase == .review && model.errorMessage == nil, "\(label) the next project did not open")
                } else if !stop {
                    expect(model.projectName == "Busy" && model.engine === engine && model.runningJobs == names,
                           "\(label) left \(model.projectName) with \(model.runningJobs)")
                }
            }
        }
    }
    for (answer, ended, reply) in [(false, false, NSApplication.TerminateReply.terminateCancel), (true, false, .terminateLater), (true, true, .terminateNow)] {
        let model = try await open(RunOwnershipRPC(heldMethod: ""))
        defer { model.graphicsRun = nil; model.teardown() }
        let delegate = AppDelegate()
        delegate.model = model
        model.graphicsRun = graphics(.placing)
        var asked: [[String]] = []
        model.confirmStopJobs = { jobs, _ in asked.append(jobs); if ended { model.graphicsRun = nil }; return answer }
        let alone = delegate.applicationShouldTerminate(.shared)
        expect(alone == .terminateLater && asked.isEmpty, "placing graphics alone: \(alone.rawValue) \(asked)")
        model.quitAfterGraphicsImport = false
        model.aiBusy = true
        let both = delegate.applicationShouldTerminate(.shared)
        expect(both == reply && asked == [["AI edit"]] && model.quitAfterGraphicsImport == (reply == .terminateLater),
               "placing graphics and an AI edit, answer \(answer), ended \(ended): \(both.rawValue) \(asked)")
    }
    for held in ["export", "screen_text.sources", "qa.run"] {
        for fails in [false, true] {
            let old = RunOwnershipRPC(heldMethod: "")
            let model = try await open(old, exported: held == "qa.run")
            defer { model.teardown() }
            old.heldMethod = held
            if held == "qa.run" { model.runOutputQA() }
            else { model.runExports([(held == "export" ? .srt : .xml, root.appendingPathComponent("late/words.srt"))]) }
            try await waitForRunOwnership("late \(held) held") { old.pending != nil }
            model.confirmStopJobs = { _, _ in true }
            model.openProject(at: b.dir)
            try await waitForRunOwnership("next project opened over \(held)") { model.runTask == nil }
            let saved = try Data(contentsOf: b.metaPath)
            model.exportResult = .failed("next")
            model.exportWarnings = ["next"]
            model.isExporting = true
            let reply = try old.reply(held)
            old.heldMethod = ""
            old.release(fails ? .failure(AppError("engine exited unexpectedly")) : .success(reply))
            try await Task.sleep(nanoseconds: 50_000_000)
            let unchanged = try Data(contentsOf: b.metaPath) == saved
            expect(model.projectName == "Next" && model.exportResult == .failed("next") && model.exportWarnings == ["next"] && model.isExporting
                   && model.errorMessage == nil && unchanged,
                   "late \(held) \(fails ? "failure" : "reply") reached \(model.projectName): \(String(describing: model.exportResult)) \(model.exportWarnings) exporting \(model.isExporting)")
        }
    }
    let screencast = root.appendingPathComponent("screencast.mp4")
    try generate(["-f", "lavfi", "-i", "color=gray:s=160x90:r=30:d=1", "-pix_fmt", "yuv420p", screencast.path], screencast)
    let timeline = try EngineClient.decoder().decode(Timeline.self, from: JSONSerialization.data(withJSONObject: [
        "timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "track_layout": ["version": 1, "tracks": [], "clips": []], "export_refusals": ["mp4": "fixture"]] as [String: Any]))
    let xml: @MainActor (AppModel, EngineClient) async throws -> Void = {
        _ = try await $0.exportTrackXML(using: $1, to: root.appendingPathComponent("late.xml"), finishing: [:])
    }
    let steps: [(String, @MainActor (AppModel) -> Bool, @MainActor (AppModel, EngineClient) async throws -> Void)] = [
        ("highlights", { $0.focusExportTask != nil }, xml),
        ("captions", { $0.captionExportTask != nil }, xml),
        ("MP4", { $0.movieExportTask != nil }, { _ = try await $0.exportNativeMP4(using: $1, to: root.appendingPathComponent("late.mp4")) }),
        ("private text", { $0.screenTextTask != nil }, { try await $0.checkScreenText(using: $1) }),
    ]
    for (step, held, start) in steps {
        let old = RunOwnershipRPC(heldMethod: "")
        old.screencasts = [["asset_id": "screen", "path": screencast.path, "sha256": "", "ranges": [[0, 1]]]]
        let model = try await open(old)
        defer { model.teardown() }
        model.timeline = timeline
        model.confirmStopJobs = { _, _ in true }
        guard let engine = model.engine else { throw AppError("The busy project has no engine") }
        let screens = Task<[ScreenTextHit], Error> { [] }, highlights = Task<[FocusExportMedia], Error> { [] }
        let captions = Task<CaptionClip?, Error> { nil }, movie = Task<Void, Error> {}
        var ended = false
        let export = Task { defer { ended = true }; try await start(model, engine) }
        func openNext() {
            // The main queue runs in order, so the held step cannot end first.
            DispatchQueue.main.async {
                guard !ended else { return }
                guard held(model) else { return openNext() }
                model.openProject(at: b.dir)
                model.isExporting = true
                model.exportPhaseText = "next"
                model.exportProgress = 0.5
                (model.screenTextTask, model.focusExportTask) = (screens, highlights)
                (model.captionExportTask, model.movieExportTask) = (captions, movie)
            }
        }
        openNext()
        _ = await export.result
        let kept = [model.screenTextTask == screens, model.focusExportTask == highlights,
                    model.captionExportTask == captions, model.movieExportTask == movie]
        expect(kept == [true, true, true, true] && model.exportPhaseText == "next" && model.exportProgress == 0.5,
               "late export step \(step) reached \(model.projectName): handles kept \(kept), “\(model.exportPhaseText)” \(model.exportProgress)")
    }
    var (short, shortMeta) = try ProjectBundle.create(at: root.appendingPathComponent("Short.thegraycut"), scriptSource: nil, inputs: [input])
    shortMeta.openSequences = OpenSequences(tabs: [MainSequence.id, "short"], active: "short")
    try short.write(shortMeta)
    for held in ["project.open", "script.get"] {
        let old = RunOwnershipRPC(heldMethod: held == "project.open" ? held : "")
        let model = try await open(old)
        defer { model.teardown() }
        let opening = model.runTask
        old.heldMethod = held
        let edit = opening == nil ? Task { await model.sendEdit(["kind": "drop_span", "span_id": 0]) } : nil
        try await waitForRunOwnership("late \(held) held") { old.pending != nil }
        model.confirmStopJobs = { _, _ in true }
        model.openProject(at: short.dir)
        try await waitForRunOwnership("short opened over \(held)") { model.runTask == nil }
        old.heldMethod = ""
        old.release(.failure(AppError("engine exited unexpectedly")))
        await opening?.value
        let edited = await edit?.value
        expect(model.projectName == "Short" && model.activeSequenceID == "short" && model.errorMessage == nil,
               "late \(held) failure left \(model.projectName) on \(model.activeSequenceID): \(model.errorMessage ?? "no error")")
        expect(edited == nil, "an edit of the closed project reported success in the next one")
    }
    let model = try await open(RunOwnershipRPC(heldMethod: ""))
    defer { model.teardown() }
    model.isExporting = true
    model.confirmStopJobs = { _, _ in
        var finished = aMeta
        finished.lastExports = ["srt": "finished.srt"]
        try? a.write(finished)
        return true
    }
    model.openProject(at: a.dir)
    try await waitForRunOwnership("same project opened again") { model.runTask == nil }
    let exports = try ProjectBundle.open(a.dir).1.lastExports
    expect(exports == ["srt": "finished.srt"], "opening the same project dropped an export that finished during the question")
    let one = AppModel.stopJobsQuestion(["AI edit"], "quit"), two = AppModel.stopJobsQuestion(["AI edit", "Chat answer"], "quit")
    expect(one == "AI edit is running. Stop it and quit?", "one job reads “\(one)”")
    expect(two == "AI edit and Chat answer are running. Stop them and quit?", "two jobs read “\(two)”")
    guard wrong.isEmpty else { throw AppError("Leaving a busy project, \(wrong.count) wrong:\n  \(wrong.joined(separator: "\n  "))") }
    print("PASS leaving a busy project asks once, names every job, and keeps late replies out of the next project")
}

@MainActor
private func checkScriptOnlyRun(root: URL) async throws {
    let script = root.appendingPathComponent("script.md")
    try "# Hook\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
    let project = root.appendingPathComponent("Script only.thegraycut")
    let noTakes = "Add talking-head takes first"
    for action in ["create", "open"] {
        let rpc = RunOwnershipRPC(heldMethod: "")
        rpc.capabilities = ["cut": noTakes, "fill_screencasts": noTakes, "plan_coverage": "Add a screencast first",
                            "motion_graphics_brief": NSNull(), "import_motion_graphics": noTakes,
                            "export": noTakes, "render": noTakes]
        let model = AppModel()
        defer { model.teardown() }
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        if action == "create" {
            model.scriptURL = script
            model.newProject(at: project)
            model.run(aiEdit: false)
        } else {
            model.openProject(at: project)
        }
        try await waitForRunOwnership("script-only \(action)") { model.runTask == nil }
        guard model.phase == .review, model.errorMessage == nil, model.timeline?.segments.isEmpty == true,
              rpc.requests.contains("review.get"), model.capabilities["fill_screencasts"] != nil,
              model.planCoverageBlocker == "Add a screencast first", model.briefBlocker == nil
        else { throw AppError("Script-only \(action) did not reach review: \(model.errorMessage ?? "no error")") }
        model.coveragePlanning = true
        model.canUndo = true
        model.undo()
        let edited = await model.sendEdit(["kind": "drop_span", "span_id": 0])
        model.exportSelected([.xml])
        try await Task.sleep(nanoseconds: 20_000_000)
        guard !model.canEditTimeline, edited == nil, !model.isExporting,
              !rpc.requests.contains(where: ["edits.undo", "edits.apply", "export"].contains)
        else { throw AppError("A running coverage plan left edits, undo or export enabled: \(rpc.requests.suffix(3))") }
    }
}

@MainActor
private func checkChatReprocess(bundle: ProjectBundle, meta: ProjectMeta, input: URL) async throws {
    for result in ["success", "cancel", "leave project", "leave after finish", "align error", "open error"] {
        let model = AppModel()
        defer { model.teardown() }
        model.adopt(bundle, meta)
        model.inputURLs = [input]
        model.phase = .review
        var job: [String: Any] = ["kind": "reprocess", "revision": 0]
        var states: [String] = []
        let rpc = RunOwnershipRPC(heldMethod: result == "open error" ? "project.open" : "align")
        defer { rpc.release(.failure(AppError("Reprocess check ended"))) }
        let resultWrite = RunOwnershipRPC(heldMethod: "chat.job")
        defer { resultWrite.release(.failure(AppError("Result write check ended"))) }
        func message() -> [String: Any] {
            ["id": "card", "role": "assistant", "reply_to": "question", "status": "done",
             "parts": [["text": "Process again."]], "job": job]
        }
        let chatRPC: @MainActor @Sendable (String, [String: Any]?) throws -> Data? = { method, params in
            let reply: [String: Any]
            switch method {
            case "lexicon.get":
                reply = ["lexicon": [:], "vocabulary": [], "transcription": [
                    "engine": "local", "talking_head": 0, "screencasts": 0, "saved_talking_head": 0]]
            case "lexicon.save": reply = [:]
            case "chat.list":
                let id = params?["chat_id"] as? String ?? "newer-chat"
                reply = ["chat_id": id, "messages": id == "original-chat" ? [message()] : []]
            case "chat.job":
                guard params?["chat_id"] as? String == "original-chat", params?["message_id"] as? String == "card",
                      let state = params?["state"] as? String else { throw AppError("Wrong reprocess card") }
                if state != "started", params?["project"] as? String != bundle.dir.path {
                    throw AppError("Wrong reprocess project")
                }
                if state != "started", job["state"] as? String != "started" {
                    throw AppError("The job already saved its result")
                }
                states.append(state)
                job["state"] = state
                job["text"] = params?["text"]
                reply = ["message": message()]
            default: return nil
            }
            return try JSONSerialization.data(withJSONObject: reply)
        }
        let original = EngineClient(requestHandler: { method, params in
            guard let reply = try await chatRPC(method, params) else { throw AppError("Unexpected original RPC: \(method)") }
            return reply
        })
        model.engine = original
        model.confirmStopJobs = { _, _ in true }
        model.chat.currentID = "original-chat"
        await model.refreshChat()
        guard let card = model.chat.messages.last else { throw AppError("Missing reprocess card") }
        model.engineFactory = { EngineClient(requestHandler: { method, params in
            if method == "cancel", result == "cancel" {
                await rpc.release(.failure(RpcError(code: -32004, message: "Cancelled")))
                return Data("{}".utf8)
            }
            if method == "chat.job", result == "leave after finish", params?["state"] as? String == "done",
               await resultWrite.requests.isEmpty {
                return try await resultWrite.call(method, params)
            }
            if let reply = try await chatRPC(method, params) { return reply }
            if method == "project.open", params?["expected_revision"] as? Int != 0 {
                throw AppError("Wrong reprocess revision")
            }
            return try await rpc.call(method, params)
        }) }
        await model.loadChatJobPreview(card.id)
        await model.runChatJob(card, chatID: "original-chat")
        try await waitForRunOwnership("chat reprocess \(result) started") { rpc.pending != nil }
        guard !model.canSendChat, model.chat.jobsRunning == [card.id] else {
            throw AppError("Chat could send while reprocessing was still running")
        }
        let run = model.runTask
        let expected: ChatJobPhase
        switch result {
        case "success":
            expected = .done("The project was processed again.")
            rpc.release(.success(try rpc.reply("align")))
        case "cancel":
            expected = .failed("Cancelled.")
            model.cancel()
        case "leave project":
            expected = .failed("Cancelled.")
            model.resetToSetup()
            rpc.release(.failure(AppError("Retired engine")))
        case "leave after finish":
            expected = .done("The project was processed again.")
            rpc.release(.success(try rpc.reply("align")))
            try await waitForRunOwnership("reprocess result write started") { resultWrite.pending != nil }
            model.resetToSetup()
            resultWrite.release(.failure(AppError("Retired engine")))
        default:
            expected = .failed("Fixture \(result).")
            rpc.release(.failure(AppError("Fixture \(result).")))
        }
        try await waitForRunOwnership("chat reprocess \(result) finished") { model.runTask == nil }
        await run?.value
        let live = model.chat.messages.last?.job
        if result == "success" {
            guard model.engine !== original, model.phase == .review, model.chat.jobsRunning.isEmpty,
                  live.map({ ChatJob.phase($0, revision: 0, running: false) }) == expected else {
                throw AppError("Reprocess did not show its successful result on the original card (\(states))")
            }
        }
        model.engine = EngineClient(requestHandler: { method, params in
            guard let reply = try await chatRPC(method, params) else { throw AppError("Unexpected reopen RPC: \(method)") }
            return reply
        })
        model.chat.currentID = "original-chat"
        await model.refreshChat()
        let reloaded = model.chat.messages.last?.job.map { ChatJob.phase($0, revision: 0, running: false) }
        let expectedState = ["success", "leave after finish"].contains(result) ? "done" : "failed"
        guard states == ["started", expectedState], reloaded == expected else {
            throw AppError("Reopened reprocess card did not show \(result) (\(states))")
        }
    }
    print("PASS chat reprocessing keeps the original revision and saves results after cancel, failure, or leaving")
}

@MainActor
private func checkBuildCut(root: URL) async throws {
    let script = root.appendingPathComponent("planning.md")
    try "# Hook\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
    let project = root.appendingPathComponent("Planning.thegraycut")
    let takes = (1...3).map { root.appendingPathComponent("\($0).mp4") }
    let dated = ["newer.mp4", "older.mp4"].map { root.appendingPathComponent($0) }
    for url in takes + dated { try Data().write(to: url) }
    for (index, url) in (takes + [dated[1]]).enumerated() {
        try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: Double(5 - index) * 1_000)], ofItemAtPath: url.path)
    }
    func savedInputs() throws -> [String] { try ProjectBundle.open(project).1.inputs }
    let model = AppModel()
    defer { model.teardown() }
    func serve(_ heldMethod: String) -> RunOwnershipRPC {
        let rpc = RunOwnershipRPC(heldMethod: heldMethod)
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        return rpc
    }
    _ = serve("")
    model.scriptURL = script
    model.newProject(at: project)
    model.run()
    try await waitForRunOwnership("planning project opened") { model.runTask == nil }
    guard model.phase == .review, model.awaitsCut, model.inputURLs.isEmpty else { throw AppError("planning project did not await a cut") }
    model.addTakes(dated)
    guard model.inputURLs == dated.reversed() else { throw AppError("added takes were not ordered by modification time: \(model.inputURLs)") }
    model.openProject(at: project)
    try await waitForRunOwnership("planning project reopened") { model.runTask == nil }
    guard model.inputURLs.isEmpty, try savedInputs().isEmpty else { throw AppError("takes added but not built survived reopening") }
    model.addTakes([takes[1], takes[0]])
    model.addTakes([takes[2], takes[0]])
    guard model.inputURLs == takes else { throw AppError("added takes were not ordered by number: \(model.inputURLs)") }

    let aligning = serve("align")
    model.run()
    try await waitForRunOwnership("Build cut aligning") { aligning.pending != nil }
    guard try savedInputs().isEmpty else { throw AppError("takes were saved before alignment succeeded") }
    let failed = model.runTask
    aligning.release(.failure(RpcError(code: -32603, message: "alignment failed")))
    await failed?.value
    guard try savedInputs().isEmpty, model.inputURLs == takes else { throw AppError("a failed alignment saved or dropped the takes") }

    let aligned = serve("timeline.get")
    model.run()
    try await waitForRunOwnership("Build cut aligned") { aligned.pending != nil }
    guard try savedInputs() == takes.map(\.path) else { throw AppError("takes were not saved once alignment succeeded") }
    let built = model.runTask
    aligned.release(.success(try aligned.reply("timeline.get")))
    await built?.value
    _ = serve("")
    model.openProject(at: project)
    try await waitForRunOwnership("built project reopened") { model.runTask == nil }
    guard model.phase == .review, model.inputURLs == takes, !model.awaitsCut else { throw AppError("built takes did not reopen locked") }
}

@MainActor
private func checkRetell(root: URL, take: URL) async throws {
    let source = root.appendingPathComponent("retell.md")
    try "# Hook\nFirst sentence.\n".write(to: source, atomically: true, encoding: .utf8)
    for (index, (marked, script, retold, takes, sent, checked)) in [
        (true, true, false, [take], true, true), (true, true, true, [take], true, false), (true, true, false, [], true, false),
        (false, true, false, [take], false, false), (true, false, false, [take], false, false),
    ].enumerated() {
        let label = "marked \(marked), script \(script), retold \(retold), takes \(takes.count)"
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Retell-\(index).thegraycut"),
                                                      scriptSource: script ? source : nil, inputs: takes)
        if retold { try "# Hook\nWhat I said.\n".write(to: bundle.retoldScriptPath, atomically: true, encoding: .utf8) }
        let model = AppModel()
        defer { model.teardown() }
        model.adopt(bundle, meta)
        model.scriptURL = script ? bundle.scriptPath : nil
        model.inputURLs = takes
        model.setRetell(marked)
        let rpc = RunOwnershipRPC(heldMethod: "")
        model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
        guard model.run() else { throw AppError("Run did not start (\(label)): \(model.errorMessage ?? "")") }
        await model.runTask?.value
        let retell = rpc.opened?["retell"] as? [String: Any]
        guard let opened = rpc.opened, (opened["retell"] != nil) == sent, (retell?["provider"] != nil) == sent,
              retell?["model"] as? String == (sent ? "fixture-model" : nil),
              opened["script"] as? String == (script ? bundle.scriptPath.path : nil) else {
            throw AppError("project.open got the wrong retell or script (\(label)): \(String(describing: rpc.opened))")
        }
        let calls = rpc.requests.filter { ["project.open", "ai.check", "align"].contains($0) }
        guard calls == (checked ? ["project.open", "ai.check", "align"] : ["project.open", "align"]) else {
            throw AppError("Retell run called \(calls) (\(label))")
        }
    }
    print("PASS project.open carries retell only for a marked project with a script, and the model is checked only before sorting")
}

private func checkEngineExitDuringWrite() async throws {
    var engine: EngineClient?
    defer { engine = nil }
    engine = EngineClient(writeLine: { _ in
        engine?.onExit(1)
        throw AppError("write failed")
    })
    do {
        _ = try await engine?.call("align")
        throw AppError("Engine exit during a write returned a result")
    } catch let error as AppError where error.message == "The editing engine stopped." && error.details == "Exit status 1\n" {}
    let crashed = EngineClient()
    try crashed.start(command: ["/bin/sh", "-c", "echo boom >&2; sleep 0.5; exit 3"], cwd: "/")
    try await waitForRunOwnership("a crashed engine") { crashed.terminationError != nil }
    guard crashed.terminationError?.details == "Exit status 3\nboom\n" else {
        throw AppError("A crashed engine lost its output: \(crashed.terminationError?.details ?? "none")")
    }
    let closed = EngineClient()
    try closed.start(command: ["/bin/sleep", "60"], cwd: "/")
    closed.terminate()
    try await waitForRunOwnership("a closed engine") { closed.terminationError != nil }
}

@MainActor
private func checkReferenceOwnership(root: URL) async throws {
    let source = root.appendingPathComponent("reference.markdown")
    try "Reference research".write(to: source, atomically: true, encoding: .utf8)
    let unsupported = root.appendingPathComponent("reference.csv")
    try "unsupported".write(to: unsupported, atomically: true, encoding: .utf8)
    let staged = AppModel()
    staged.addAIContext([source, unsupported])
    guard staged.aiContextURLs == [source], staged.errorMessage?.contains("Unsupported type") == true else {
        throw AppError("Reference validation hid an unsupported file or rejected Markdown")
    }
    staged.removePendingAIContext(source)
    guard staged.aiContextURLs.isEmpty else { throw AppError("Pending reference removal failed") }
    for method in ["context.add", "context.remove"] {
        for outcome in ["success", "queued switch", "active switch", "cancel"] {
            let model = AppModel()
            defer { model.teardown() }
            let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Offline-\(method)-\(outcome).thegraycut"),
                                                        scriptSource: nil, inputs: [])
            model.adopt(bundle, meta)
            let rpc = RunOwnershipRPC(heldMethod: method)
            model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
            if method == "context.add" { model.addAIContext([source]) }
            else { model.removeAIContext("old") }
            if outcome == "queued switch" {
                model.resetToSetup()
                try await Task.sleep(nanoseconds: 10_000_000)
                guard rpc.requests.isEmpty, !model.aiContextImporting, model.brollMutationCount == 0 else {
                    throw AppError("Retired offline reference update began in replacement setup")
                }
                continue
            }
            try await waitForRunOwnership("offline reference mutation held") { rpc.pending != nil }
            guard model.engine == nil, model.aiContextImporting else { throw AppError("Offline reference update changed the project engine") }
            if outcome == "active switch" {
                model.resetToSetup()
                model.aiAttachments = [ContextFile(id: "current", name: "current")]
            }
            rpc.release(outcome == "cancel" ? .failure(RpcError(code: -32004, message: "Cancelled offline reference update"))
                        : .success(try rpc.reply(method)))
            try await waitForRunOwnership("offline reference mutation settled") { !model.aiContextImporting }
            try await Task.sleep(nanoseconds: 10_000_000)
            if outcome == "active switch" {
                guard model.aiAttachments.map(\.id) == ["current"], model.errorMessage == nil else {
                    throw AppError("Retired offline reference reply changed replacement setup")
                }
            } else if outcome == "cancel" {
                guard model.errorMessage != nil, !model.aiContextImporting, model.brollMutationCount == 0 else {
                    throw AppError("Cancelled offline reference update kept setup busy")
                }
            } else if model.engine != nil || model.aiAttachments.map(\.id) != ["stale"] || !model.aiContextURLs.isEmpty {
                throw AppError("Offline setup could not update copied project references")
            }
        }
    }
    for outcome in ["success", "failure", "queued switch", "active switch", "run"] {
        let model = AppModel()
        defer { model.teardown() }
        model.inputURLs = [root.appendingPathComponent("take.mp4")]
        if outcome == "run" {
            let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Drop.thegraycut"), scriptSource: nil,
                                                        inputs: model.inputURLs)
            model.adopt(bundle, meta)
        }
        model.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("Run passed pending reference drop") }) }
        let gate = ReferenceProviderGate()
        let provider = NSItemProvider()
        provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
            Task { @MainActor in gate.completion = completion }
            return nil
        }
        guard model.dropAIContext([provider]), model.aiContextImporting else { throw AppError("Reference drop did not reserve setup") }
        model.newProject(at: root.appendingPathComponent("Premature.thegraycut"))
        model.run()
        guard model.phase == .setup, model.engine == nil,
              !FileManager.default.fileExists(atPath: root.appendingPathComponent("Premature.thegraycut").path) else {
            throw AppError("Create or Run passed a pending reference drop")
        }
        if outcome == "queued switch" {
            model.resetToSetup()
            try await Task.sleep(nanoseconds: 10_000_000)
            guard gate.completion == nil, !model.aiContextImporting, model.aiContextURLs.isEmpty else {
                throw AppError("Retired reference drop began loading in a replacement setup")
            }
            continue
        }
        try await waitForRunOwnership("reference provider held") { gate.completion != nil }
        if outcome == "active switch" { model.resetToSetup() }
        gate.completion?(outcome == "failure" ? nil : source.dataRepresentation, nil)
        try await waitForRunOwnership("reference provider settled") { !model.aiContextImporting }
        if outcome == "success" || outcome == "run" {
            guard model.aiContextURLs == [source] else { throw AppError("Completed reference drop lost its selection") }
        } else if outcome == "failure" {
            guard model.aiContextURLs.isEmpty, model.errorMessage?.contains("Nothing was added") == true else {
                throw AppError("Reference provider failure added a partial selection or hid its error")
            }
        } else {
            try await Task.sleep(nanoseconds: 10_000_000)
            guard model.aiContextURLs.isEmpty, model.errorMessage == nil else {
                throw AppError("Delayed reference drop changed replacement setup")
            }
        }
    }
    for cancelled in [false, true] {
        let model = AppModel()
        defer { model.teardown() }
        model.inputURLs = [root.appendingPathComponent("take.mp4")]
        let gate = ReferenceProviderGate()
        let provider = NSItemProvider()
        provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
            Task { @MainActor in gate.completion = completion }
            return nil
        }
        guard let drop = model.inspectNewProjectDrop([provider], destination: nil), model.inspectingNewProject else {
            throw AppError("Whole-window reference drop did not reserve setup synchronously")
        }
        let premature = root.appendingPathComponent("PrematureMixed.thegraycut")
        model.newProject(at: premature)
        guard !model.hasProject, !FileManager.default.fileExists(atPath: premature.path) else {
            throw AppError("Create passed a pending whole-window reference drop")
        }
        try await waitForRunOwnership("whole-window reference provider held") { gate.completion != nil }
        if cancelled { drop.cancel() }
        gate.completion?(source.dataRepresentation, nil)
        await drop.value
        guard !model.inspectingNewProject, model.aiContextURLs == (cancelled ? [] : [source]) else {
            throw AppError("Whole-window reference drop lost its selection or ignored cancellation")
        }
    }
    let script = root.appendingPathComponent("script.md")
    let nextScript = root.appendingPathComponent("replacement.md")
    let otherReference = root.appendingPathComponent("research.json")
    let plainReference = root.appendingPathComponent("notes.txt")
    try "# Script".write(to: script, atomically: true, encoding: .utf8)
    try "# Replacement".write(to: nextScript, atomically: true, encoding: .utf8)
    try "{}".write(to: otherReference, atomically: true, encoding: .utf8)
    try "Plain reference".write(to: plainReference, atomically: true, encoding: .utf8)
    for referenceFirst in [false, true] {
        let model = AppModel()
        defer { model.teardown() }
        let gate = ReferenceProviderGate()
        let provider = NSItemProvider()
        provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
            Task { @MainActor in gate.completion = completion }
            return nil
        }
        var wholeDrop: Task<Void, Never>?
        if referenceFirst { _ = model.dropAIContext([provider]) }
        else { wholeDrop = model.inspectNewProjectDrop([provider], destination: nil) }
        try await waitForRunOwnership("overlapping reference intake held") { gate.completion != nil }
        let second = NSItemProvider(item: plainReference as NSURL, typeIdentifier: UTType.fileURL.identifier)
        if referenceFirst {
            guard model.inspectNewProjectDrop([second], destination: nil) == nil,
                  model.errorMessage?.contains("drop these files again") == true else {
                throw AppError("Whole-window drop overlapped a reserved reference import")
            }
        } else {
            model.addAIContext([plainReference])
            guard model.errorMessage?.contains("add these reference files again") == true else {
                throw AppError("Panel attachment overlapped whole-window inspection without an error")
            }
            model.errorMessage = nil
            guard model.dropAIContext([second]), model.errorMessage == nil else {
                throw AppError("Reference drop during whole-window inspection was refused: \(model.errorMessage ?? "")")
            }
        }
        guard model.aiContextURLs.isEmpty else { throw AppError("Overlapping intake partially changed the reference selection") }
        gate.completion?(source.dataRepresentation, nil)
        await wholeDrop?.value
        try await waitForRunOwnership("first reference intake settled") { !model.aiContextImporting && !model.inspectingNewProject }
        guard model.aiContextURLs == (referenceFirst ? [source] : [source, plainReference]) else {
            throw AppError("Overlapping intake lost a reference or its order")
        }
        await model.inspectNewProjectDrop([second], destination: nil)?.value
        guard Set(model.aiContextURLs) == Set([source, plainReference]) else { throw AppError("Refused reference intake could not be retried") }
    }
    let mixed = AppModel()
    await mixed.inspectNewProjectFiles([script, source, plainReference], destination: nil)?.value
    await mixed.inspectNewProjectFiles([nextScript, otherReference], destination: nil)?.value
    mixed.addAIContext([script])
    guard mixed.scriptURL == script, mixed.newProjectMedia.pendingScripts == [nextScript],
          Set(mixed.aiContextURLs) == Set([source, otherReference, script, plainReference]) else {
        throw AppError("Mixed reference drops replaced the script or lost its pending choice")
    }
    let explicit = AppModel()
    await explicit.inspectNewProjectFiles([plainReference], destination: "script")?.value
    let legacy = AppModel()
    legacy.addFiles([plainReference])
    guard explicit.scriptURL == plainReference, explicit.aiContextURLs.isEmpty, legacy.scriptURL == plainReference else {
        throw AppError("Reference routing changed explicit text scripts or legacy setup")
    }
    let duringInspection = AppModel()
    let removed = root.appendingPathComponent("removed.mp4")
    let moved = root.appendingPathComponent("moved.mp4")
    let incoming = root.appendingPathComponent("incoming.mp4")
    duringInspection.newProjectMedia.talkingHead = [removed]
    duringInspection.newProjectMedia.screencasts = [moved]
    duringInspection.newProjectMedia.script = script
    duringInspection.newProjectMedia.pendingScripts = [nextScript]
    var metadata: CheckedContinuation<TakeInfo?, Never>?
    duringInspection.takeInfoLoader = { _ in await withCheckedContinuation { metadata = $0 } }
    let inspection = duringInspection.inspectNewProjectFiles([incoming], destination: "talkingHead")
    try await waitForRunOwnership("setup metadata inspection held") { metadata != nil }
    duringInspection.newProjectMedia.remove([removed])
    duringInspection.newProjectMedia.move([moved], to: "talkingHead")
    duringInspection.newProjectMedia.resolveScript(replace: true)
    metadata?.resume(returning: TakeInfo(duration: 1, width: 32, height: 32, fps: 30, channels: 1))
    await inspection?.value
    guard Set(duringInspection.inputURLs) == Set([moved, incoming]), duringInspection.screencastURLs.isEmpty,
          duringInspection.scriptURL == nextScript, duringInspection.newProjectMedia.pendingScripts.isEmpty else {
        throw AppError("Metadata inspection restored removed media, an old role or a resolved script choice")
    }
    let clash = root.appendingPathComponent("other/incoming.mp4")
    for outcome in ["success", "failure", "duplicate", "reset"] {
        let model = AppModel()
        defer { model.teardown() }
        var held: CheckedContinuation<TakeInfo?, Never>?
        model.takeInfoLoader = { url in url == incoming ? await withCheckedContinuation { held = $0 } : nil }
        let unreadable = NSItemProvider()
        unreadable.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
            completion(nil, AppError("Unreadable"))
            return nil
        }
        let screens = [moved, nextScript].map { NSItemProvider(item: $0 as NSURL, typeIdentifier: UTType.fileURL.identifier) }
        var drops = [model.inspectNewProjectFiles([incoming, script], destination: "talkingHead")]
        if outcome == "failure" { drops.append(model.inspectNewProjectDrop([unreadable], destination: nil)) }
        if outcome == "duplicate" { drops.append(model.inspectNewProjectFiles([clash], destination: nil)) }
        drops.append(model.inspectNewProjectDrop(screens, destination: "screencast"))
        guard drops.allSatisfy({ $0 != nil }), model.errorMessage == nil else {
            throw AppError("Drop during inspection was refused (\(outcome)): \(model.errorMessage ?? "")")
        }
        try await waitForRunOwnership("first of several drops held") { held != nil && (outcome != "failure" || model.errorMessage != nil) }
        try await Task.sleep(nanoseconds: 10_000_000)
        guard model.inspectingNewProject, model.newProjectMedia.allURLs.isEmpty else {
            throw AppError("Queued drop overtook the one before it (\(outcome))")
        }
        if outcome == "reset" { model.teardown() }
        held?.resume(returning: nil)
        for drop in drops { await drop?.value }
        let media = model.newProjectMedia, kept = outcome != "reset"
        guard model.newProjectImports == 0, media.talkingHead == (kept ? [incoming] : []), media.screencasts == (kept ? [moved] : []),
              media.script == (kept ? script : nil), media.pendingScripts == (kept ? [nextScript] : []),
              media.duplicate?.paths == (outcome == "duplicate" ? [incoming, clash] : nil),
              (model.errorMessage != nil) == (outcome == "failure") else {
            throw AppError("Queued drops were lost, reordered or hid a failure (\(outcome)): \(media), error \(model.errorMessage ?? "none")")
        }
    }
    let conflicting = root.appendingPathComponent("duplicate/script.md")
    try FileManager.default.createDirectory(at: conflicting.deletingLastPathComponent(), withIntermediateDirectories: true)
    try "Duplicate".write(to: conflicting, atomically: true, encoding: .utf8)
    let freshReference = root.appendingPathComponent("captions.srt")
    try "Captions".write(to: freshReference, atomically: true, encoding: .utf8)
    await mixed.inspectNewProjectFiles([conflicting, freshReference], destination: nil)?.value
    guard mixed.newProjectMedia.duplicate != nil, !mixed.aiContextURLs.contains(freshReference),
          mixed.newProjectMedia.pendingScripts == [nextScript], mixed.scriptURL == script else {
        throw AppError("Duplicate-source mixed drop partially changed references or script choices")
    }
    for outcome in ["success", "failure", "cancel"] {
        let rpc = RunOwnershipRPC(heldMethod: "context.add")
        let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        let model = AppModel()
        defer { model.teardown() }
        model.engine = engine
        model.phase = .review
        model.aiContextURLs = [source]
        model.brollBusy = true
        model.pendingBrollRun = PendingBrollRun(sectionIDs: ["a"])
        model.scheduleBrollWork()
        try await waitForRunOwnership("reference import before fill") { rpc.pending != nil }
        model.removePendingAIContext(source)
        model.addAIContext([unsupported])
        model.scriptURL = script
        let referenceDrop = NSItemProvider(item: script as NSURL, typeIdentifier: UTType.fileURL.identifier)
        guard model.dropAIContext([referenceDrop]), model.scriptURL == script,
              model.errorMessage?.contains("drop these reference files again") == true else {
            throw AppError("Busy reference drop fell through to script handling or hid its failure")
        }
        model.errorMessage = nil
        guard model.aiContextURLs == [source], !rpc.requests.contains("broll.run") else {
            throw AppError("Queued fill lost a selected reference or ran before copying it")
        }
        if outcome == "cancel" { model.cancelBroll() }
        rpc.release(outcome == "failure" ? .failure(AppError("Reference copy failed")) : .success(try rpc.reply("context.add")))
        try await waitForRunOwnership("reference queue settled") { model.brollScheduler == nil }
        guard !model.brollBusy else { throw AppError("Reference queue kept a finished fill busy") }
        if outcome == "success" {
            guard rpc.requests.first == "broll.settings.save", rpc.requests.contains("broll.run"), model.aiContextURLs.isEmpty else {
                throw AppError("Fill did not receive the imported references")
            }
        } else if outcome == "failure" {
            guard !rpc.requests.contains("broll.run"), model.aiContextURLs == [source],
                  model.errorMessage?.contains("Reference copy failed") == true else {
                throw AppError("Failed reference import ran matching or hid its error")
            }
        } else if rpc.requests.contains("broll.run") { throw AppError("Cancelled reference import started matching") }
    }
    for method in ["context.add", "context.remove"] {
        for timing in ["queued", "active", "cancel"] {
            let rpc = RunOwnershipRPC(heldMethod: method)
            let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
            let model = AppModel()
            defer { model.teardown() }
            model.engine = engine
            model.phase = .review
            if method == "context.add" { model.addAIContext([source]) }
            else { model.removeAIContext("old") }
            if timing != "queued" { try await waitForRunOwnership("reference mutation held") { rpc.pending != nil } }
            if timing == "cancel" {
                rpc.release(.failure(RpcError(code: -32004, message: "Cancelled reference mutation")))
                try await waitForRunOwnership("reference mutation cancelled") { !model.aiContextImporting }
                guard model.brollMutationCount == 0 else { throw AppError("Cancelled reference mutation leaked its barrier") }
                continue
            }
            let oldOwner = model.aiContextOwner
            model.resetToSetup()
            let current = EngineClient(requestHandler: { _, _ in throw AppError("Stale reference touched new engine") })
            model.engine = current
            model.aiAttachments = [ContextFile(id: "current", name: "current")]
            if timing == "active" { rpc.release(.success(try rpc.reply(method))) }
            try await Task.sleep(nanoseconds: 10_000_000)
            guard model.aiContextOwner != oldOwner, model.aiAttachments.map(\.id) == ["current"],
                  model.errorMessage == nil, !model.aiContextImporting, model.brollMutationCount == 0,
                  timing != "queued" || rpc.requests.isEmpty else {
                throw AppError("Retired reference mutation changed the replacement project")
            }
        }
    }
    print("PASS reference ownership: validation, pending imports, failure, queue capture, cancel, project switch")
}
