import AppKit
import SwiftUI

@MainActor
func runCoverageCardSelfCheck(showWindow: Bool) -> Bool {
    let model = AppModel()
    defer { model.teardown() }
    let host: InspectorHost?
    if showWindow {
        _ = NSApplication.shared
        host = InspectorHost(MediaBinView().environmentObject(model), size: NSSize(width: 268, height: 760))
    } else {
        host = nil
    }
    defer { host?.close() }
    let fillTitle = "Plan Coverage: Start over"
    let cameraTitle = "AI camera is framing the short…"
    model.brollBusy = true
    model.brollProgress = ["short": BrollProgress(sectionId: "short", phase: "validated", text: nil, clipCount: 1, totalSections: 1)]
    model.coverageRunChoice = .startOver
    host?.settle()
    guard MediaBinView.coverageCardTitle(model) == fillTitle, host?.has(fillTitle) != false else {
        print("FAIL Fill card did not show the Fill phase")
        return false
    }
    model.cameraRunning = true
    host?.settle()
    let title = MediaBinView.coverageCardTitle(model)
    guard title == cameraTitle, host?.has(cameraTitle) != false, host?.has("Cancel") != false else {
        print("FAIL Fill card during camera: expected \(cameraTitle), got \(title ?? "no card")")
        return false
    }
    model.cancelBroll()
    guard model.cameraStopped, !model.brollFillCancelled else {
        print("FAIL Fill card Cancel did not stop the camera")
        return false
    }
    model.cameraRunning = false
    model.brollBusy = false
    host?.settle()
    guard MediaBinView.coverageCardTitle(model) == nil, host?.has(cameraTitle) != true, host?.has("Cancel") != true else {
        print("FAIL Fill card stayed visible after framing")
        return false
    }
    print("PASS Fill card shows the camera phase, can cancel it, and clears when it ends")
    return true
}

@MainActor
func runCoverageSheetSelfCheck() async -> Bool {
    var failures: [String] = []
    func check(_ name: String, _ run: () throws -> Void) {
        do { try run(); print("PASS \(name)") }
        catch { failures.append(name); print("FAIL \(name): \(error)") }
    }
    let decoder = EngineClient.decoder()
    check("actual and legacy coverage progress totals") {
        let actual = try decoder.decode(BrollProgress.self, from: Data(#"{"section_id":"a","phase":"matching","total_sections":1}"#.utf8))
        let legacy = try decoder.decode(BrollProgress.self, from: Data(#"{"section_id":"a","phase":"matching"}"#.utf8))
        guard actual.totalSections == 1, legacy.totalSections == nil else { throw AppError("coverage progress lost its actual total or legacy fallback") }
    }
    check("actual and legacy emphasis availability replies") {
        let legacy = try decoder.decode(StaleReply.self, from: Data(#"{"refusal":null,"snapshot":true,"stale":0,"moves":0,"report":{"moved":[],"removed":[],"out_of_footage":[],"left":[]}}"#.utf8))
        let current = try decoder.decode(StaleReply.self, from: Data(#"{"refusal":null,"snapshot":true,"stale":0,"moves":0,"report":{"moved":[],"removed":[],"out_of_footage":[],"left":[]},"emphasis_targets":{"a":["overlay:ai"]}}"#.utf8))
        guard legacy.emphasisTargets == nil, current.emphasisTargets == ["a": ["overlay:ai"]] else {
            throw AppError("emphasis availability failed to decode")
        }
    }
    check("keep reply without a broll revision") {
        let data = Data(#"{"revision":1,"can_undo":true,"can_redo":false,"log":[],"timeline":{"timebase":30,"segments":[],"assets":{},"sequence_format":{"width":160,"height":90,"fps":30}},"broll":{"run_id":"keep","added":[{"clip_id":"a","track_id":"v2","start_frame":0,"duration_frames":30,"filename":"new.mp4"}]}}"#.utf8)
        _ = try decoder.decode(EditResult.self, from: data)
    }
    check("Keep availability follows the checked sections") {
        let data = Data(#"{"files":[{"asset_id":"new","filename":"new.mp4","readiness":"ready","section_ids":["section:1"]}],"refusal":null}"#.utf8)
        let files = try decoder.decode(NewFilesReply.self, from: data)
        guard files.forSections(["section:0"]).refusal == "No new footage since the last run",
              files.forSections(["section:1"]).files.map(\.assetId) == ["new"],
              files.forSections(["section:0", "section:1"]).refusal == nil else {
            throw AppError("Keep lost the file's section ownership")
        }
        let legacy = NewFilesReply(files: [NewFile(assetId: "old", filename: "old.mp4", readiness: "ready")])
        guard legacy.forSections(["section:0"]).files.count == 1 else { throw AppError("Legacy availability failed") }
    }
    check("rebuild reads screencast updates") {
        let data = Data(#"[{"id":1,"kind":"screencast_update","status":"applied","note":"","run_id":"zoom","results":[{"section_id":"a","clip_ids":["clip"],"effect_count":2}]}]"#.utf8)
        let log = try decoder.decode([OpRecord].self, from: data)
        guard BrollRunResult.active(log: log, revision: 1)?.results.count == 1 else {
            throw AppError("expected one section from screencast_update, got none")
        }
    }
    check("pure coverage helpers") { try checkCoverageHelpers() }
    check("merge coverage history") { try checkCoverageRebuild() }
    do { try await checkCoverageRuns() }
    catch { failures.append("run lifecycle"); print("FAIL run lifecycle: \(error)") }
    print("coverage sheet selfcheck: \(failures.isEmpty ? "passed" : "failed")")
    return failures.isEmpty
}

@MainActor
private func checkCoverageHelpers() throws {
    func expect(_ condition: Bool, _ message: String) throws {
        if !condition { throw AppError(message) }
    }
    var facts = CoverageFacts(cutBuilt: false, readyScreencasts: 1, hasModel: true, ticked: 2)
    try expect(Coverage.blocker(.zooms, facts) == "Needs the talking head.", "zooms before takes")
    try expect(Coverage.blocker(.keep, facts) == "Checking for new footage…", "keep while checking")
    for reason in ["Nothing has been planned yet", "No new footage since the last run"] {
        facts.newFiles = NewFilesReply(refusal: reason)
        try expect(Coverage.blocker(.keep, facts) == reason, "keep lost its refusal")
    }
    facts.planBlocker = "The section script replaced the original script."
    try expect(Coverage.blocker(.startOver, facts) == facts.planBlocker, "section script allowed a plan")
    facts.planBlocker = nil
    facts.newFiles = NewFilesReply()
    facts.ticked = 0
    for choice in [CoverageChoice.startOver, .keep] {
        try expect(Coverage.blocker(choice, facts) == "Tick at least one section.", "empty sections allowed \(choice)")
    }
    facts.cutBuilt = true
    facts.selectedScreencastClips = 2
    try expect(Coverage.blocker(.zooms, facts) == nil, "selected clips need no ticks")
    facts.stale = StaleReply(refusal: "script_changed", snapshot: true, stale: 3, moves: 0, report: MoveReport())
    facts.ticked = 2
    try expect(Coverage.blocker(.zooms, facts) == "The script changed after the plan; use Start over."
               && Coverage.blocker(.startOver, facts) == nil, "changed script blockers")
    facts.stale?.stale = 0
    try expect(Coverage.blocker(.zooms, facts) == nil, "zero stale clips blocked zooms")
    facts.hasModel = false
    for choice in CoverageChoice.allCases {
        try expect(Coverage.blocker(choice, facts) == "Choose an AI model in Settings first.", "missing model allowed \(choice)")
    }
    facts.hasModel = true
    facts.stale = StaleReply(refusal: nil, snapshot: true, stale: 3, moves: 3, report: MoveReport())
    for choice in CoverageChoice.allCases { try expect(Coverage.blocker(choice, facts) == nil, "valid \(choice) blocked") }
    facts.readyScreencasts = 0
    facts.busy = "Busy"
    for choice in CoverageChoice.allCases { try expect(Coverage.blocker(choice, facts) == "Busy", "busy precedence") }
    facts.busy = nil
    for choice in CoverageChoice.allCases {
        try expect(Coverage.blocker(choice, facts) == "No switched-on screencast is ready yet.", "no ready footage")
    }
    facts.sectionScriptName = "new.md"
    try expect(Coverage.replanBlocker(facts) == "The section script new.md replaced the original script.", "replan section script")
    print("PASS coverage blockers")

    for cut in [false, true] {
        for choice in CoverageChoice.allCases {
            for clips in [[], ["clip-a", "clip-b"]] {
                for replan in [false, true] {
                    let call = Coverage.call(choice: choice, cutBuilt: cut, sectionIDs: ["a", "b"], clipIDs: clips, replan: replan)
                    let method = choice == .startOver ? (cut ? "broll.run" : "plan.coverage") : choice == .keep ? "broll.keep" : "broll.emphasize"
                    var expected: [String: Any] = choice == .zooms && !clips.isEmpty ? ["clip_ids": clips] : ["section_ids": ["a", "b"]]
                    if cut && choice == .startOver { expected["replan_graphics"] = replan }
                    try expect(call.method == method && NSDictionary(dictionary: call.params).isEqual(to: expected), "routing \(choice), cut \(cut), clips \(clips), replan \(replan)")
                }
            }
        }
    }
    try expect(EngineClient.asyncMethods.isSuperset(of: ["broll.keep", "broll.emphasize"]), "long calls missing")
    print("PASS coverage routing")

    for choice in CoverageChoice.allCases {
        for cut in [false, true] {
            for replan in [false, true] {
                for changed in [false, true] {
                    try expect(Coverage.forcesAllSections(choice: choice, cutBuilt: cut, replan: replan,
                        newFiles: NewFilesReply(planScriptChanged: changed)) == (changed && choice == .startOver && (!cut || replan)), "forced sections")
                }
            }
        }
    }
    print("PASS forced sections")
    let left = [LeftClip(clipId: "manual1", filename: "hand.mp4", startFrame: 30, reason: "placed_by_hand"),
                LeftClip(clipId: "manual2", filename: "hand.mp4", startFrame: 60, reason: "placed_by_hand"),
                LeftClip(clipId: "old", filename: "old.mp4", startFrame: 90, reason: "other_script")]
    let stale = StaleReply(refusal: nil, snapshot: true, stale: 6, moves: 3, report: MoveReport(left: left))
    try expect(Coverage.stateLines(cutBuilt: true, stale: stale) == ["Cut built",
        "3 screencasts still sit at estimated times; any choice moves them first",
        "2 placed by hand will stay at their estimated times", "1 stays where it is"], "state lines")
    try expect(Coverage.stateLines(cutBuilt: false, stale: nil) == ["No talking head yet: times are estimated"], "before cut state")
    try expect(Coverage.stateLines(cutBuilt: true, stale: StaleReply(refusal: nil, snapshot: true, stale: 0, moves: 0, report: MoveReport())) == ["Cut built"], "empty state")
    try expect(Coverage.leftHelp(stale.report, timebase: 30) == "old.mp4 at 0:03: planned on another script", "left clip help")
    let trimmed = LeftClip(clipId: "trimmed", filename: "trimmed.mp4", startFrame: 60, reason: "linked_audio_edited")
    try expect(Coverage.leftHelp(MoveReport(left: [trimmed]), timebase: 30) ==
        "trimmed.mp4 at 0:02: its linked audio timing was edited", "edited linked audio help")
    let one = StaleReply(refusal: nil, snapshot: true, stale: 1, moves: 1, report: MoveReport())
    try expect(Coverage.stateLines(cutBuilt: true, stale: one)[1] == "1 screencast still sits at estimated times; any choice moves them first", "singular state")
    let added = AddedClip(clipId: "a", trackId: "v2", startFrame: 0, durationFrames: 30, filename: "new.mp4")
    let reply = CoverageReply(results: [BrollSectionResult(sectionId: "a", draft: .null, clips: [.null], effectCount: 3)],
                              report: MoveReport(moved: ["a"]), added: [added, added], trimmed: ["weak"])
    try expect(Coverage.finishedLine(choice: .startOver, reply: reply, sections: 2) == "1 of 2 sections filled · 1 moved to the cut", "fill finish")
    try expect(Coverage.finishedLine(choice: .keep, reply: reply, sections: 2) == "2 clips added from new footage · 1 weak clips shortened · 1 moved to the cut", "keep finish")
    try expect(Coverage.finishedLine(choice: .zooms, reply: reply, sections: 2) == "3 zooms and highlights added · 1 moved to the cut", "zoom finish")
    print("PASS state and finished lines")
}

@MainActor
private func checkCoverageRebuild() throws {
    let data = Data(#"[{"id":1,"kind":"broll_replace","status":"applied","note":"","run_id":"fill","section_ids":["a","b"],"results":[{"section_id":"a","draft":{"matches":[]},"clips":[{"clip_id":"old"}]},{"section_id":"b","clips":[]}]},{"id":2,"kind":"screencast_update","status":"applied","note":"","run_id":"zoom","results":[{"section_id":"a","clip_ids":["old"],"effect_count":2},{"section_id":"c","clip_ids":["extra"],"effect_count":1}],"failed":[{"section_id":"b","error":"No effects"}],"report":{"moved":["old"],"removed":[],"out_of_footage":[],"left":[]}},{"id":3,"kind":"screencast_update","status":"orphaned","note":"","run_id":"ignored","results":[{"section_id":"orphan"}]},{"id":4,"kind":"timeline_edit","status":"applied","note":"","run_id":"ignored","results":[{"section_id":"edit"}]}]"#.utf8)
    let decoder = EngineClient.decoder()
    let log = try decoder.decode([OpRecord].self, from: data)
    guard let result = BrollRunResult.active(log: log, revision: 4), result.results.map(\.sectionId) == ["a", "b", "c"],
          result.runId == "zoom", result.choice == .zooms, result.report?.moved == ["old"],
          result.results[0].clips.count == 1, result.results[0].effectCount == 2, result.results[0].clipIds == nil,
          result.results[1].clips.isEmpty, result.results[1].error == "No effects", result.results[1].choice == .zooms,
          !result.results[2].isNoMatch else { throw AppError("emphasis lost clips, failure, summary, or last report") }
    let fill = try decoder.decode([OpRecord].self, from: Data(#"[{"id":5,"kind":"screencast_update","status":"applied","note":"","run_id":"newfill","fill":{"section_ids":["a"],"results":[{"section_id":"a","clips":[]}]},"report":{"moved":[],"removed":["old"],"out_of_footage":[],"left":[]}}]"#.utf8))
    guard let replaced = BrollRunResult.active(log: log + fill, revision: 5), replaced.results[0].isNoMatch,
          replaced.results[0].choice == .startOver, replaced.report?.removed == ["old"], replaced.choice == .startOver else {
        throw AppError("fill update did not replace its own section")
    }
    let keep = try decoder.decode([OpRecord].self, from: Data(#"[{"id":6,"kind":"screencast_update","status":"applied","note":"","run_id":"keep","keep_run_id":"picked","results":[{"section_id":"a","clip_ids":["new"],"effect_count":0}]}]"#.utf8))
    guard let kept = BrollRunResult.active(log: log + keep, revision: 6), kept.choice == .keep,
          kept.results[0].clips == result.results[0].clips, kept.results[0].clipIds == ["new"], kept.report == nil else {
        throw AppError("keep summary lost the earlier clips or kept the wrong report")
    }
    print("PASS applied fill, keep and emphasis result rebuild")
}

@MainActor
private final class CoverageSheetRPC {
    var calls: [(String, [String: Any])] = []
    var held: CheckedContinuation<Data, Error>?
    var heldMethod = "broll.keep"
    var response: [String: Any]

    init(response: [String: Any]) { self.response = response }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        calls.append((method, params ?? [:]))
        if method == heldMethod { return try await withCheckedThrowingContinuation { held = $0 } }
        if method == "cancel" { release(cancelled: true) }
        let object: [String: Any]
        switch method {
        case "broll.keep", "broll.emphasize", "plan.coverage", "edits.undo": object = response
        case "review.get": object = ["counts": [:], "items": []]
        case "feedback.list": object = ["notes": []]
        case "ai.constraints": object = ["constraints": []]
        case "ai.runs": object = ["runs": []]
        case "script.get": object = ["spans": []]
        case "inset.sources": object = ["sources": [], "warnings": []]
        case "audio.prepare": object = ["paths": [:]]
        case "broll.new_files": object = ["files": [], "refusal": "No new footage since the last run"]
        case "broll.stale": object = ["refusal": NSNull(), "snapshot": true, "stale": 0, "moves": 0,
                                      "report": ["moved": [], "removed": [], "out_of_footage": [], "left": []]]
        default: object = [:]
        }
        return try JSONSerialization.data(withJSONObject: object)
    }

    func release(cancelled: Bool = false) {
        if cancelled { held?.resume(throwing: RpcError(code: -32004, message: "Cancelled")) }
        else { held?.resume(returning: try! JSONSerialization.data(withJSONObject: response)) }
        held = nil
    }
}

@MainActor
private func checkCoverageRuns() async throws {
    func until(_ label: String, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            if Date() >= deadline { throw AppError("Timed out: \(label)") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent("app/.build/coverage-check-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let script = root.appendingPathComponent("script.md")
    try "# One\nOpen the screen.".write(to: script, atomically: true, encoding: .utf8)
    let timeline: [String: Any] = ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30]]
    let asset: [String: Any] = ["id": "screen", "path": root.appendingPathComponent("screen.mp4").path, "filename": "screen.mp4", "sha256": String(repeating: "a", count: 64), "size": 1, "mtime": 0, "duration_s": 2, "timebase": 30, "width": 160, "height": 90, "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "is_vfr": false, "has_audio": true, "audio_channels": 1, "audio_sample_rate": 48000, "rotation": 0, "wav_path": "", "is_external": true]
    let section: [String: Any] = ["id": "a", "title": "One", "heading_index": 0, "span_ids": [0], "spoken_ranges": [["start_frame": 0, "end_frame": 60]], "slots": [["section_id": "a", "start_frame": 0, "end_frame": 60, "text": "Open the screen."]]]
    let media: [[String: Any]] = [["id": "screen", "role": "screencast", "asset": asset, "readiness": "ready", "progress": 1, "available": true, "usage_count": 0]]
    let addition: [String: Any] = ["clip_id": "new", "track_id": "v2", "start_frame": 0, "duration_frames": 30, "filename": "new.mp4"]
    var response: [String: Any] = ["revision": 1, "can_undo": true, "can_redo": false, "log": [], "timeline": timeline,
        "sections": [section], "media": media, "broll": ["run_id": "keep", "added": [addition, addition]],
        "verdicts": ["screencast": 1], "estimated_ranges": ["a": [["start_frame": 0, "end_frame": 60]]]]
    let decoder = EngineClient.decoder()
    let initial = try decoder.decode(EditResult.self, from: JSONSerialization.data(withJSONObject: response))
    guard initial.broll?.added?.count == 2, initial.estimatedRanges["a"]?.count == 1 else { throw AppError("optional keep reply lost additions or estimates") }
    func model(_ rpc: CoverageSheetRPC, cut: Bool) throws -> AppModel {
        let value = AppModel()
        let bundle = try ProjectBundle.create(at: root.appendingPathComponent("\(UUID().uuidString).thegraycut"),
                                             scriptSource: script, inputs: cut ? [root.appendingPathComponent("take.mp4")] : [])
        value.adopt(bundle.0, bundle.1)
        value.phase = .review
        value.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        value.timeline = initial.timeline
        value.adoptBroll(initial)
        value.brollSelection = ["a"]
        value.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: "screen", filename: "screen.mp4", readiness: "ready")])
        value.coverageChoice = .keep
        value.showCoverageSheet = true
        return value
    }
    let saved = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = saved }
    let rpc = CoverageSheetRPC(response: response)
    let keep = try model(rpc, cut: true)
    defer { keep.teardown() }
    guard Coverage.blocker(.zooms, keep.coverageFacts) == "Checking clips and estimated times…" else {
        throw AppError("zooms enabled before checking clips")
    }
    keep.coverageStaleError = "The clip check failed."
    guard Coverage.blocker(.zooms, keep.coverageFacts) == keep.coverageStaleError else { throw AppError("clip check failure lost its reason") }
    keep.coverageStaleError = nil
    keep.coverageStale = StaleReply(refusal: nil, snapshot: true, stale: 0, moves: 0, report: MoveReport(), emphasisTargets: [:])
    guard Coverage.blocker(.zooms, keep.coverageFacts) == "No clips in this selection need zooms or highlights." else {
        throw AppError("empty target sections enabled zooms")
    }
    keep.coverageStale?.moves = 1
    guard Coverage.blocker(.zooms, keep.coverageFacts) == nil else { throw AppError("move-only run blocked") }
    keep.coverageStale?.moves = 0
    keep.coverageStale?.report.removed = ["old"]
    guard Coverage.blocker(.zooms, keep.coverageFacts) == nil else { throw AppError("removal-only run blocked") }
    keep.coverageStale?.report.removed = []
    keep.coverageStale?.emphasisTargets = ["a": ["overlay:ai"]]
    let clip = OverlayClip(clipId: "hand", assetId: "screen", sourceIn: Rational(num: 0, den: 30),
        sourceOut: Rational(num: 30, den: 30), timelineStart: Rational(num: 0, den: 30),
        duration: Rational(num: 30, den: 30), speed: 1, ownerSectionId: nil, runId: nil)
    keep.timeline?.overlays = [clip]
    keep.selectOverlay(clip)
    guard Coverage.blocker(.zooms, keep.coverageFacts) != nil else { throw AppError("hand-only selection enabled zooms") }
    keep.brollSelection = []
    guard keep.coverageRetryBlocker(.zooms, sectionIDs: ["a"]) == nil,
          keep.coverageRetryBlocker(.keep, sectionIDs: ["a"]) == nil else { throw AppError("Retry used the sheet selection instead of its sections") }
    let retryRPC = CoverageSheetRPC(response: response)
    retryRPC.heldMethod = "broll.emphasize"
    let retry = try model(retryRPC, cut: true)
    defer { retry.teardown() }
    retry.timeline?.overlays = [clip]
    retry.selectOverlay(clip)
    retry.brollSelection = []
    retry.coverageStale = keep.coverageStale
    retry.retryCoverage(.zooms, sectionIDs: ["a"])
    try await until("retry uses its own sections") { retryRPC.held != nil }
    guard retryRPC.calls.last?.1["section_ids"] as? [String] == ["a"],
          retryRPC.calls.last?.1["clip_ids"] == nil else { throw AppError("Retry sent the current clip selection") }
    retry.cancelBroll()
    try await until("retry cancelled") { !retry.brollBusy }
    retry.coverageStale = nil
    guard retry.coverageRetryBlocker(.zooms, sectionIDs: ["a"]) == "Checking clips and estimated times…" else {
        throw AppError("Retry enabled while checking")
    }
    retry.coverageStale = StaleReply(refusal: nil, snapshot: true, stale: 0, moves: 0, report: MoveReport(), emphasisTargets: [:])
    guard retry.coverageRetryBlocker(.zooms, sectionIDs: ["a"]) != nil else { throw AppError("Retry enabled with no eligible targets") }
    print("PASS Retry uses its own sections and shares its disabled reason")
    keep.brollSelection = ["a"]
    keep.zoomSelectedClips = false
    guard Coverage.blocker(.zooms, keep.coverageFacts) == nil else { throw AppError("eligible ticked section blocked zooms") }
    keep.coverageStale?.emphasisTargets = ["unticked": ["overlay:ai"]]
    guard Coverage.blocker(.zooms, keep.coverageFacts) != nil else { throw AppError("unticked targets enabled zooms") }
    keep.timeline = initial.timeline
    keep.clearSelection()
    keep.zoomSelectedClips = true
    print("PASS zooms checks targets in its scope and allows move-only or removal-only runs")
    var newAsset = asset
    newAsset["id"] = "new"
    var newMedia = media[0]
    newMedia["id"] = "new"
    newMedia["asset"] = newAsset
    newMedia["readiness"] = "pending"
    keep.mediaEntries.append(try decoder.decode(MediaEntry.self, from: JSONSerialization.data(withJSONObject: newMedia)))
    keep.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: "new", filename: "new.mp4", readiness: "pending")])
    for readiness in ["pending", "transcribing", "failed", "missing", "no_audio"] {
        keep.mediaEntries[1].readiness = readiness
        guard Coverage.blocker(.keep, keep.coverageFacts) == "No new screencast is ready. Check its preparation or footage map." else {
            throw AppError("old ready footage enabled Keep with new \(readiness) footage")
        }
        keep.startCoverage()
        guard !keep.brollBusy, keep.showCoverageSheet else { throw AppError("unready new footage started Keep") }
    }
    keep.mediaEntries[1].footageMap = FootageMapState(state: "mapped", doneS: 2)
    guard Coverage.blocker(.keep, keep.coverageFacts) == nil else { throw AppError("mapped silent new footage blocked Keep") }
    keep.mediaEntries[1].footageMap = nil
    keep.mediaEntries[1].readiness = "ready"
    guard Coverage.blocker(.keep, keep.coverageFacts) == nil else { throw AppError("prepared new footage did not enable Keep") }
    keep.mediaEntries[1].enabled = false
    guard Coverage.blocker(.keep, keep.coverageFacts) != nil else { throw AppError("switched-off new footage enabled Keep") }
    keep.mediaEntries = initial.media
    keep.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: "screen", filename: "screen.mp4", readiness: "ready")])
    print("PASS Keep waits for new footage and accepts prepared or mapped files")
    keep.startCoverage()
    try await until("keep held") { rpc.held != nil }
    guard rpc.calls.prefix(2).map(\.0) == ["broll.settings.save", "broll.keep"],
          rpc.calls[1].1["section_ids"] as? [String] == ["a"], keep.brollBusy, !keep.canEditTimeline,
          keep.chatJob == "Plan Coverage", !keep.showCoverageSheet else { throw AppError("keep routing or busy state") }
    keep.showCoverageSheet = true
    rpc.release()
    try await until("keep finished") { !keep.brollBusy }
    guard keep.coverageRunChoice == nil, keep.toast?.title == "2 clips added from new footage", keep.errorMessage == nil else {
        throw AppError("keep cleanup: \(keep.errorMessage ?? "no error"), toast \(keep.toast?.title ?? "none")")
    }
    print("PASS keep settings, route, locks, sheet dismissal and success toast")
    try await until("open sheet refresh after keep") { keep.coverageNewFiles?.refusal == "No new footage since the last run" }
    guard Coverage.blocker(.keep, keep.coverageFacts) == "No new footage since the last run" else {
        throw AppError("open sheet kept its old new-footage state")
    }
    print("PASS an open sheet refreshes after a coverage run")
    keep.showCoverageSheet = false
    keep.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: "screen", filename: "screen.mp4", readiness: "ready")])
    keep.startCoverage()
    try await until("cancellable keep held") { rpc.held != nil }
    keep.cancelBroll()
    try await until("cancel finished") { !keep.brollBusy }
    guard rpc.calls.contains(where: { $0.0 == "cancel" }), keep.errorMessage == nil else { throw AppError("cancel did not reach the engine quietly") }
    print("PASS keep cancellation")
    keep.brollSections.append(ScriptSection(id: "unspoken", title: "Unspoken", headingIndex: 1,
        spanIds: [1], spokenRanges: [], slots: []))
    keep.coverageChoice = .startOver
    keep.replanGraphics = true
    keep.coverageNewFiles = NewFilesReply(planScriptChanged: true)
    rpc.heldMethod = "broll.run"
    keep.startCoverage()
    try await until("forced replan held") { rpc.held != nil }
    guard rpc.calls.last?.1["section_ids"] as? [String] == ["a", "unspoken"],
          keep.brollRunningSectionIDs == ["a", "unspoken"] else { throw AppError("forced replan omitted an unspoken section") }
    keep.cancelBroll()
    try await until("forced replan cancelled") { !keep.brollBusy }
    print("PASS forced replan includes sections with no retained narration")
    let planRPC = CoverageSheetRPC(response: response)
    planRPC.heldMethod = "plan.coverage"
    let plan = try model(planRPC, cut: false)
    defer { plan.teardown() }
    plan.coverageChoice = .startOver
    plan.mediaEntries.append(try decoder.decode(MediaEntry.self, from: JSONSerialization.data(withJSONObject: newMedia)))
    plan.brollPreparationInFlight = true
    plan.preparingBrollMediaID = "new"
    plan.startCoverage()
    try await until("plan queued behind screencast preparation") { plan.brollMutationCount == 1 }
    try await Task.sleep(nanoseconds: 150_000_000)
    guard plan.coveragePlanning, planRPC.calls.isEmpty else { throw AppError("plan sent RPC during screencast preparation") }
    plan.cancelCoveragePlan()
    try await until("queued plan cancelled") { !plan.coveragePlanning }
    guard planRPC.calls.isEmpty, plan.brollMutationCount == 0, plan.errorMessage == nil else {
        throw AppError("cancelled queued plan reached the engine or kept the edit lock")
    }
    plan.mediaEntries[1].readiness = "ready"
    plan.brollPreparationInFlight = false
    plan.preparingBrollMediaID = nil
    print("PASS planning waits for screencast preparation and cancels without an RPC")
    plan.startCoverage()
    try await until("plan held") { planRPC.held != nil }
    guard plan.coveragePlanning, !plan.brollBusy, !plan.canEditTimeline,
          planRPC.calls.first?.0 == "broll.settings.save",
          planRPC.calls.first(where: { $0.0 == "plan.coverage" })?.1["section_ids"] as? [String] == ["a"] else { throw AppError("before-cut route or busy state") }
    planRPC.release()
    try await until("plan finished") { !plan.coveragePlanning }
    guard plan.coverageRunChoice == nil, plan.brollStartedAt == nil, plan.brollRunningSectionIDs.isEmpty else { throw AppError("plan cleanup") }
    print("PASS before-cut planning and cleanup")
    let record = root.appendingPathComponent("record-this.md")
    try "Record one screen.".write(to: record, atomically: true, encoding: .utf8)
    let brief = root.appendingPathComponent("motion-graphics-brief.md")
    try "No graphics.".write(to: brief, atomically: true, encoding: .utf8)
    response["plan_files"] = ["path": brief.path, "plan": "used", "scenes": 0,
                              "record": ["path": record.path, "items": 1, "seconds": 2]]
    let undo = try decoder.decode(EditResult.self, from: JSONSerialization.data(withJSONObject: response))
    keep.adoptPlanFiles(undo.planFiles, undo.planFilesWarning)
    guard keep.recordInfo?.items == 1, keep.recordInfo?.url == record else { throw AppError("undo files lost the record list") }
    print("PASS undo reply files and record adoption")
}
