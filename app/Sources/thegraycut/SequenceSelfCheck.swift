import AppKit
import AVFoundation
import Combine
import SwiftUI

@MainActor
private final class SequenceRPC {
    struct Sequence {
        let id: String
        var name: String
        var width: Int
        var height: Int
        var revision = 0
        var canUndo = false
        var notes: [[String: Any]] = []
        var constraints: [[String: Any]] = []
        var runs: [[String: Any]] = []
        var review: [[String: Any]] = []
        var log: [[String: Any]] = []
        var warnings: [String] = []
        var extra: [String: Any] = [:]
    }

    static let bound: Set<String> = [
        "align", "ai.prepare", "ai.run", "ai.runs", "ai.constraints", "feedback.list", "feedback.save", "feedback.dismiss",
        "render", "render.preflight", "qa.run", "export", "audio.prepare", "media.list", "media.add", "media.hide",
        "motion_graphics.import", "graphics.placed", "broll.run", "broll.keep", "broll.emphasize", "broll.sections",
        "broll.new_files", "broll.stale", "plan.coverage", "motion_graphics.brief", "inset.sources", "inset.analyze",
        "screen_text.sources", "screen_text.save",
        "timeline.get", "script.get", "script.replace", "words.get", "transcript.get", "transcript.correct", "waveform.get",
        "diagnostics.get", "edits.apply", "clipboard.copy", "edits.undo", "edits.undo_steps", "edits.redo", "edits.list",
        "chat.send", "chat.reply", "chat.job", "chat.compact", "reference.capture", "reference.resolve", "review.get", "review.mark"]

    var sequences: [Sequence]
    var open = MainSequence.id
    var requests: [(method: String, params: [String: Any], open: String)] = []
    var held: String?
    var pending: CheckedContinuation<Data, Error>?
    var refusals: [String: RpcError] = [:]
    var wrongSequenceRefusals = 0
    var created = 0
    var media: [[String: Any]] = []
    var audioPaths: [String: Any] = [:]

    init(_ sequences: [Sequence]) { self.sequences = sequences }

    func index(_ id: String) -> Int? { sequences.firstIndex { $0.id == id } }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        let params = params ?? [:]
        requests.append((method, params, open))
        if let refusal = refusals[method] { throw refusal }
        if Self.bound.contains(method), let wanted = params["sequence"] as? String, wanted != open {
            wrongSequenceRefusals += 1
            throw RpcError(code: -32012, message: "This belongs to sequence “\(wanted)”, which is not open.")
        }
        if method == held {
            held = nil
            return try await withCheckedThrowingContinuation { pending = $0 }
        }
        return try JSONSerialization.data(withJSONObject: reply(method, params))
    }

    func release(_ result: Result<Data, Error>) {
        pending?.resume(with: result)
        pending = nil
    }

    func timeline(_ id: String) -> [String: Any] {
        let s = sequences[index(id)!]
        return ["timebase": 30, "segments": [], "assets": [:], "sequence": id,
                "sequence_format": ["width": s.width, "height": s.height, "fps": 30]].merging(s.extra) { $1 }
    }

    func editResult(_ id: String) -> [String: Any] {
        let s = sequences[index(id)!]
        return ["revision": s.revision, "can_undo": s.canUndo, "can_redo": false, "log": s.log,
                "timeline": timeline(id), "sequence": id]
    }

    func summary(_ id: String) -> [String: Any] {
        ["takes": 1, "sentences": 0, "segments": 0, "spans_covered": 0, "spans_uncovered": 0, "flagged_segments": 0,
         "seconds": 0, "sequence": id, "warnings": sequences[index(id)!].warnings]
    }

    func list() -> [[String: Any]] {
        sequences.map { ["id": $0.id, "name": $0.name, "width": $0.width, "height": $0.height,
                         "captions": ["on": false, "style": "default"]] }
    }

    func entry(_ s: Sequence) -> [String: Any] { ["id": s.id, "name": s.name, "width": s.width, "height": s.height] }

    func reply(_ method: String, _ params: [String: Any], in id: String? = nil) throws -> [String: Any] {
        let id = id ?? open
        let s = sequences[index(id)!]
        switch method {
        case "initialize":
            return ["engine": ["selected": "local", "available": ["local"], "ready": true, "missing": [], "message": "",
                               "requires_model": false, "requires_api_key": false],
                    "tools": ["ffmpeg": "ffmpeg", "ffprobe": "ffprobe"]]
        case "project.open":
            let wanted = params["sequence"] as? String ?? MainSequence.id
            guard index(wanted) != nil else { throw RpcError(code: -32602, message: "No sequence \(wanted) in this project") }
            open = wanted
            return ["warnings": [], "source_generation": "fixture"]
        case "context.list": return ["files": []]
        case "align": return summary(id)
        case "timeline.get": return timeline(id)
        case "audio.prepare": return ["paths": audioPaths]
        case "script.get": return ["spans": [], "source": "fixture"]
        case "words.get": return ["words": []]
        case "transcript.get": return ["cues": []]
        case "feedback.list": return ["notes": s.notes]
        case "ai.constraints": return ["constraints": s.constraints]
        case "ai.runs": return ["runs": s.runs]
        case "edits.list": return ["log": s.log, "revision": s.revision, "can_undo": s.canUndo, "can_redo": false]
        case "media.list": return ["media": media]
        case "broll.sections": return ["sections": [], "capabilities": [:]]
        case "broll.settings.get": return ["notes": "", "selected_section_ids": []]
        case "review.get": return ["items": s.review, "counts": ["total": s.review.count], "cut_numbers": s.review.isEmpty ? "" : "Longest hold 47 s"]
        case "review.mark": return [:]
        case "edits.apply", "edits.undo":
            let i = index(id)!
            sequences[i].revision += 1
            sequences[i].canUndo = method == "edits.apply"
            return editResult(id)
        case "media.add", "media.hide":
            sequences[0].width = method == "media.add" ? 3840 : 1280
            sequences[0].height = method == "media.add" ? 2160 : 720
            return editResult(id)
        case "sequences.list": return ["sequences": list(), "open": open]
        case "sequences.open":
            guard let wanted = params["id"] as? String, index(wanted) != nil else {
                throw RpcError(code: -32602, message: "No such sequence")
            }
            open = wanted
            return editResult(wanted).merging(["summary": summary(wanted), "warnings": sequences[index(wanted)!].warnings,
                                               "seconds": 0.01]) { $1 }
        case "sequences.create", "sequences.duplicate":
            created += 1
            let tall = params["shape"] as? String == "tall"
            let item = method == "sequences.create"
                ? Sequence(id: "new\(created)", name: params["name"] as? String ?? "", width: params["width"] as? Int ?? (tall ? 1080 : 1920),
                           height: params["height"] as? Int ?? (tall ? 1920 : 1080))
                : Sequence(id: "copy\(created)", name: "\(s.name) copy", width: s.width, height: s.height)
            sequences.append(item)
            return ["sequence": entry(item), "sequences": list()]
        case "sequences.rename":
            if let i = index(params["id"] as? String ?? "") { sequences[i].name = params["name"] as? String ?? "" }
            return ["sequences": list()]
        case "sequences.delete":
            let target = params["id"] as? String ?? ""
            guard target != MainSequence.id, target != open else { throw RpcError(code: -32010, message: "refused") }
            sequences.removeAll { $0.id == target }
            return ["sequences": list(), "warnings": []]
        default: throw AppError("Unexpected sequence RPC: \(method)")
        }
    }
}

@MainActor
private func waitForSequence(_ label: String, seconds: Double = 10, _ condition: () -> Bool) async throws {
    let deadline = Date().addingTimeInterval(seconds)
    while !condition() {
        guard Date() < deadline else { throw AppError("Timed out: \(label)") }
        try await Task.sleep(nanoseconds: 1_000_000)
    }
}

@MainActor
private func sequenceFixture() -> SequenceRPC {
    var short = SequenceRPC.Sequence(id: "short1", name: "Short 1", width: 1080, height: 1920, revision: 5, canUndo: true)
    short.notes = [["id": "n1", "text": "Tighten", "kind": "point"]]
    short.constraints = [["id": "k1", "asset_id": "take", "start": 0, "end": 1, "reason": "keep"]]
    short.runs = [["id": "r1", "summary": "AI run", "active": true]]
    short.review = [["key": "k", "kind": "flag", "text": "Check", "detail": "", "reviewed": false]]
    short.log = [["id": 1, "kind": "broll_replace", "status": "applied", "note": "", "run_id": "fill1", "section_ids": ["s1"]]]
    short.warnings = ["Take 3.mp4 changed since this sequence was made.", "A word fix is switched off."]
    let draft = SequenceRPC.Sequence(id: "draft", name: "Draft", width: 1280, height: 720, revision: 2)
    return SequenceRPC([SequenceRPC.Sequence(id: MainSequence.id, name: "Main", width: 1920, height: 1080), short, draft])
}

@MainActor
private func openSequenceModel(_ rpc: SequenceRPC, root: URL, name: String, open: OpenSequences?,
                               factoryCalls: @escaping () -> Void = {}) async throws -> (AppModel, ProjectBundle) {
    let input = root.appendingPathComponent("take.mp4")
    var (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("\(name).thegraycut"), scriptSource: nil, inputs: [input])
    meta.openSequences = open
    try bundle.write(meta)
    let model = AppModel()
    model.adopt(bundle, meta)
    model.inputURLs = [input]
    model.engineFactory = {
        factoryCalls()
        return EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    }
    model.run()
    try await waitForSequence("\(name) opened") { model.runTask == nil }
    guard model.phase == .review else { throw AppError("\(name) did not open: \(model.errorMessage ?? "no error")") }
    return (model, bundle)
}

@MainActor
func runSequenceSelfCheck() async -> Bool {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-sequences-\(UUID())")
    let recent = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer {
        try? FileManager.default.removeItem(at: root)
        UserDefaults.standard.set(recent, forKey: "recentProjects")
        UserDefaults.standard.set(dates, forKey: "recentProjectDates")
    }
    var ok = true
    func check(_ name: String, _ passed: Bool, _ why: @autoclosure () -> String) {
        if passed { print("PASS  \(name)") } else { print("FAIL  \(name): \(why())"); ok = false }
    }
    do {
        let rpc = sequenceFixture()
        var factory = 0
        let (model, bundle) = try await openSequenceModel(rpc, root: root, name: "Seq", open: OpenSequences(tabs: [MainSequence.id, "short1"], active: "short1")) { factory += 1 }
        defer { model.teardown() }
        let openRequest = rpc.requests.first { $0.method == "project.open" }
        check("open lands on the saved tab",
              openRequest?.params["sequence"] as? String == "short1" && model.activeSequenceID == "short1"
                && model.timeline?.sequenceFormat.width == 1080 && model.sequenceTabs == [MainSequence.id, "short1"],
              "open \(openRequest?.params["sequence"] ?? "none") active \(model.activeSequenceID) width \(model.timeline?.sequenceFormat.width ?? 0) tabs \(model.sequenceTabs)")
        let loaded = !model.feedbackNotes.isEmpty && !model.keepConstraints.isEmpty && !model.aiRuns.isEmpty
            && !model.reviewItems.isEmpty && model.cutNumbers == "Longest hold 47 s" && model.brollResult != nil && model.editRevision == 5 && model.canUndo
        check("the saved tab's state is loaded", loaded, "short1 state was not loaded")

        var switches: [(engine: Double, app: Double, shown: Double)?] = []
        let beforeSwitches = rpc.requests.count
        model.lastSequenceSwitch = nil
        model.soloTrackIDs = ["a1"]; model.renamingTrackID = "a1"
        model.liveGraphics.adopt(state: GraphicsState(slug: "demo", published: nil, problems: [], scenes: []))
        let toDraft = await model.switchSequence(to: "draft")
        switches.append(model.lastSequenceSwitch)
        check("nothing of the sequence left stays on screen",
              toDraft && model.feedbackNotes.isEmpty && model.keepConstraints.isEmpty && model.aiRuns.isEmpty
                && model.reviewItems.isEmpty && model.cutNumbers.isEmpty && model.brollResult == nil && model.editRevision == 2 && !model.canUndo
                && model.timeline?.sequenceFormat.width == 1280 && model.soloTrackIDs.isEmpty && model.renamingTrackID == nil
                && model.liveGraphics.state == nil,
              "switched \(toDraft) live \(model.liveGraphics.state != nil) solo \(model.soloTrackIDs) notes \(model.feedbackNotes.count) keeps \(model.keepConstraints.count) runs \(model.aiRuns.count) review \(model.reviewItems.count) fill \(model.brollResult != nil) revision \(model.editRevision) undo \(model.canUndo) error \(model.errorMessage ?? "none")")
        model.switchingSequence = true
        let exportRefusal = model.runExports([(.srt, root.appendingPathComponent("during-switch.srt"))])
        model.switchingSequence = false
        check("no export starts while a sequence opens", exportRefusal != nil && !model.isExporting,
              "refusal \(exportRefusal ?? "none") exporting \(model.isExporting)")
        check("no warnings for a sequence without them", model.sequenceWarnings.isEmpty, "\(model.sequenceWarnings)")
        model.lastSequenceSwitch = nil
        let toShort = await model.switchSequence(to: "short1")
        switches.append(model.lastSequenceSwitch)
        check("warnings are shown", toShort && model.sequenceWarnings == rpc.sequences[1].warnings, "\(model.sequenceWarnings)")
        model.lastSequenceSwitch = nil
        _ = await model.switchSequence(to: "draft")
        switches.append(model.lastSequenceSwitch)
        model.lastSequenceSwitch = nil
        _ = await model.switchSequence(to: "short1")
        switches.append(model.lastSequenceSwitch)
        model.lastSequenceSwitch = nil
        _ = await model.switchSequence(to: "draft")
        switches.append(model.lastSequenceSwitch)
        let during = rpc.requests[beforeSwitches...].map(\.method)
        let forbidden = ["initialize", "project.open", "align", "ai.prepare", "model.download"]
        check("the switch makes no open call and starts no engine",
              factory == 1 && during.filter { $0 == "sequences.open" }.count == 5 && !during.contains { forbidden.contains($0) }
                && switches.allSatisfy { $0 != nil } && model.activeSequenceID == "draft",
              "factory \(factory) opens \(during.filter { $0 == "sequences.open" }.count) forbidden \(during.filter { forbidden.contains($0) }) timings \(switches.map { $0 != nil })")

        let stale = try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject:
            rpc.editResult("short1").merging(["revision": 99]) { $1 }))
        await model.applyEditResult(stale)
        check("a reply for another sequence is dropped", model.timeline?.sequenceFormat.width == 1280 && model.editRevision == 2,
              "width \(model.timeline?.sequenceFormat.width ?? 0) revision \(model.editRevision)")

        func push(_ id: String, revision: Int) throws {
            let result = rpc.editResult(id).merging(["revision": revision]) { $1 }
            let line = try JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "timeline.changed", "params": ["result": result]])
            model.engine?.handleLine(line)
        }
        try push("short1", revision: 50)
        try await Task.sleep(nanoseconds: 50_000_000)
        let ignored = model.timeline?.sequenceFormat.width == 1280 && model.editRevision == 2
        try push("draft", revision: 7)
        try? await waitForSequence("push applied", seconds: 2) { model.editRevision == 7 }
        check("a push for another sequence is dropped and one for this sequence applies", ignored && model.editRevision == 7,
              "ignored \(ignored) revision \(model.editRevision)")

        _ = await model.switchSequence(to: "short1")
        rpc.held = "review.get"
        let review = Task { await model.fetchReview() }
        try await waitForSequence("review held") { rpc.pending != nil }
        let reviewReply = try rpc.reply("review.get", [:], in: "short1")
        let leftBehind = await model.switchSequence(to: "draft")
        rpc.release(.success(try JSONSerialization.data(withJSONObject: reviewReply)))
        await review.value
        check("a held-back list reply is dropped", leftBehind && model.reviewItems.isEmpty && model.activeSequenceID == "draft",
              "switched \(leftBehind) review \(model.reviewItems.count)")

        _ = await model.switchSequence(to: "short1")
        model.errorMessage = nil
        rpc.held = "edits.apply"
        let edit = Task { await model.sendEdit(["kind": "mark", "span_id": 1, "mark": "keep"]) }
        try await waitForSequence("edit held") { rpc.pending != nil }
        let opens = rpc.requests.filter { $0.method == "sequences.open" }.count
        let refused = await model.switchSequence(to: "draft")
        let refusal = model.errorMessage ?? ""
        model.errorMessage = nil
        rpc.release(.failure(RpcError(code: -32012, message: "This belongs to sequence “Short 1”, which is not open.")))
        _ = await edit.value
        let sent = rpc.requests.last { $0.method == "edits.apply" }
        check("a switch waits for a running edit", !refused && refusal.contains("Wait for the current edit to finish.")
                && rpc.requests.filter { $0.method == "sequences.open" }.count == opens && model.activeSequenceID == "short1",
              "refused \(!refused) message \(refusal)")
        check("an edit carries the sequence it was made in and a wrong-sequence refusal shows nothing",
              sent?.params["sequence"] as? String == "short1" && model.errorMessage == nil,
              "sent \(sent?.params["sequence"] ?? "none") error \(model.errorMessage ?? "none")")

        rpc.refusals["sequences.open"] = RpcError(code: -32003, message: "A Fill run is running. Wait for it to finish.")
        let busy = await model.switchSequence(to: "draft")
        let busyMessage = model.errorMessage ?? ""
        rpc.refusals = [:]
        model.errorMessage = nil
        let opensBefore = rpc.requests.filter { $0.method == "sequences.open" }.count
        model.brollBusy = true
        let appRefused = await model.switchSequence(to: "draft")
        let appMessage = model.errorMessage ?? ""
        model.brollBusy = false
        model.errorMessage = nil
        check("a refused switch keeps the open sequence",
              !busy && busyMessage.contains("A Fill run is running. Wait for it to finish.") && model.activeSequenceID == "short1"
                && model.timeline?.sequenceFormat.width == 1080 && !appRefused && appMessage.contains("Fill")
                && rpc.requests.filter { $0.method == "sequences.open" }.count == opensBefore,
              "engine refusal \(busyMessage) app refusal \(appMessage) active \(model.activeSequenceID)")

        try await Task.sleep(nanoseconds: 50_000_000)
        let opened = rpc.requests.firstIndex { $0.method == "project.open" } ?? 0
        let after = rpc.requests[(opened + 1)...]
        let unstamped = after.filter { ($0.params["sequence"] as? String) == nil }.map(\.method)
        let mutations: Set<String> = ["edits.apply", "edits.undo", "edits.redo", "edits.undo_steps", "media.add", "media.hide",
                                      "transcript.correct", "clipboard.copy", "reference.capture", "review.mark", "sequences.open"]
        let mismatched = after.filter { $0.params["sequence"] as? String != $0.open }.map(\.method)
        check("every request carries the open sequence",
              unstamped.isEmpty && !mismatched.contains { mutations.contains($0) } && model.errorMessage == nil,
              "unstamped \(unstamped) mismatched \(mismatched) error \(model.errorMessage ?? "none")")
        let board = NSPasteboard(name: .init("graycut-sequence-cut-"+UUID().uuidString))
        defer { board.releaseGlobally() }
        model.setClipSelection(["c1"])
        rpc.held = "clipboard.copy"
        model.copyClips(cutting: true, pasteboard: board)
        try await waitForSequence("copy held") { rpc.pending != nil }
        let crossed = await model.switchSequence(to: "draft")
        rpc.release(.success(try JSONSerialization.data(withJSONObject: ["clips": [["id": "c1"]], "project": "fixture"])))
        _ = await model.clipboardWriteTask?.value
        let deleted = rpc.requests.contains { ($0.params["op"] as? [String: Any])?["action"] as? String == "delete_clips" }
        check("a Cut answered after a switch deletes nothing", crossed && !deleted, "switched \(crossed) deleted \(deleted)")
        _ = bundle
    } catch {
        print("FAIL  sequence switch: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        let (model, bundle) = try await openSequenceModel(rpc, root: root, name: "Tabs", open: OpenSequences(tabs: [MainSequence.id, "short1"], active: "short1"))
        defer { model.teardown() }
        let opened = await model.openSequenceTab("draft")
        let afterOpen = try bundle.read().openSequences
        check("an opened sequence gets a saved tab",
              opened && afterOpen == OpenSequences(tabs: [MainSequence.id, "short1", "draft"], active: "draft"),
              "opened \(opened) saved \(String(describing: afterOpen))")
        await model.closeSequenceTab("draft")
        await model.closeSequenceTab(MainSequence.id)
        await model.closeSequenceTab("short1")
        let afterClose = try bundle.read().openSequences
        check("closing tabs switches left, keeps the last tab and deletes nothing",
              model.activeSequenceID == "short1" && model.sequenceTabs == ["short1"]
                && afterClose == OpenSequences(tabs: ["short1"], active: "short1")
                && !rpc.requests.contains { $0.method == "sequences.delete" } && rpc.index("draft") != nil,
              "active \(model.activeSequenceID) tabs \(model.sequenceTabs)")

        await model.createSequence(tall: true)
        let create = rpc.requests.last { $0.method == "sequences.create" }
        let newID = model.activeSequenceID
        check("a new tall sequence opens in a tab, ready to rename",
              create?.params["shape"] as? String == "tall" && newID.hasPrefix("new") && model.sequenceTabs.contains(newID)
                && model.renamingSequenceID == newID && model.timeline?.sequenceFormat.height == 1920,
              "create \(create?.params ?? [:]) active \(newID) tabs \(model.sequenceTabs) renaming \(model.renamingSequenceID ?? "none")")
        model.renamingSequenceID = nil
        await model.renameSequence(newID, to: "  Short test  ")
        check("a rename trims and reaches the list", model.sequenceName(newID) == "Short test", model.sequenceName(newID))

        var asked: (title: String, text: String, button: String)?
        model.confirmSequenceChange = { asked = ($0, $1, $2); return false }
        await model.duplicateActiveSequence()
        let declined = !rpc.requests.contains { $0.method == "sequences.duplicate" }
        model.confirmSequenceChange = { asked = ($0, $1, $2); return true }
        await model.duplicateActiveSequence()
        let duplicate = rpc.requests.last { $0.method == "sequences.duplicate" }
        check("duplicate asks first, then copies the open sequence and opens the copy",
              declined && asked?.text == AppModel.duplicateText && asked?.text.contains("Motion graphics clips are left out") == true
                && asked?.title == "Duplicate “Short test”?" && duplicate?.params["id"] as? String == newID
                && model.activeSequenceID.hasPrefix("copy") && model.sequenceTabs.contains(model.activeSequenceID),
              "declined \(declined) asked \(String(describing: asked)) duplicate \(duplicate?.params ?? [:]) active \(model.activeSequenceID)")

        asked = nil
        await model.deleteSequence(MainSequence.id)
        await model.deleteSequence(model.activeSequenceID)
        let refusedQuietly = asked == nil && !rpc.requests.contains { $0.method == "sequences.delete" }
        await model.deleteSequence(newID)
        let delete = rpc.requests.last { $0.method == "sequences.delete" }
        let saved = try bundle.read().openSequences
        check("delete never touches Main or the open sequence and removes a closed one with its tab",
              refusedQuietly && asked?.text == AppModel.deleteText && asked?.title == "Delete “Short test”?"
                && delete?.params["id"] as? String == newID && !model.sequenceTabs.contains(newID)
                && saved?.tabs.contains(newID) == false && !model.sequences.contains { $0.id == newID },
              "quiet \(refusedQuietly) delete \(delete?.params ?? [:]) tabs \(model.sequenceTabs) saved \(String(describing: saved))")
    } catch {
        print("FAIL  tabs and sequence changes: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        let (model, _) = try await openSequenceModel(rpc, root: root, name: "Window", open: nil)
        defer { model.teardown() }
        let delegate = AppDelegate()
        delegate.model = model
        guard let item = makeMainMenu(delegate: delegate).items.compactMap(\.submenu).first(where: { $0.title == "File" })?
            .items.first(where: { $0.title == "New Sequence…" }) else { throw AppError("File has no New Sequence…") }
        let ready = delegate.validateMenuItem(item) && item.toolTip == nil
        model.cameraRunning = true
        let blocked = !delegate.validateMenuItem(item) && item.toolTip == model.sequenceBlocker && item.toolTip != nil
        model.cameraRunning = false
        check("File > New Sequence… is off with the + button, for the same reason", ready && blocked, "ready \(ready) blocked \(blocked)")

        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 800), styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = NSHostingView(rootView: RootView().environmentObject(model))
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }
        (delegate.window, delegate.welcome) = (window, NSWindow())
        model.errorMessage = "Older message."
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        NSApp.sendAction(item.action!, to: item.target, from: item)
        try await waitForSequence("the New Sequence window") { window.attachedSheet != nil }
        guard let sheet = window.attachedSheet, let content = sheet.contentView else { throw AppError("No New Sequence window") }
        func controls<T: NSView>(_ type: T.Type) -> [T] {
            var queue = [content], found: [T] = []
            while !queue.isEmpty {
                let view = queue.removeFirst()
                if let match = view as? T { found.append(match) }
                queue += view.subviews
            }
            return found
        }
        func values() -> [String] { controls(NSTextField.self).filter(\.isEditable).map(\.stringValue) }
        try await waitForSequence("the window's fields") { values().count == 3 }
        func press(_ title: String) -> Bool {
            var queue = content.accessibilityChildren()?.map { $0 as AnyObject } ?? []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                if element.accessibilityLabel?() == title || element.accessibilityTitle?() == title, element.accessibilityPerformPress?() == true { return true }
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return false
        }
        func type(_ text: String, into index: Int) {
            sheet.makeFirstResponder(controls(NSTextField.self).filter(\.isEditable)[index])
            let editor = sheet.firstResponder as? NSTextView
            editor?.selectAll(nil)
            editor?.insertText(text, replacementRange: editor!.selectedRange())
        }
        func popup() -> NSPopUpButton? { controls(NSPopUpButton.self).first }
        check("the window suggests a name and the first preset's size",
              values() == ["Sequence 4", "1920", "1080"] && popup()?.itemTitles == SequencePreset.all.map(\.id), "\(values()) \(popup()?.itemTitles ?? [])")
        model.template = ProjectTemplate(files: ["video", "audio"])
        try await waitForSequence("the sizes of a Blank project") { popup()?.itemTitles == SequencePreset.blank.map(\.id) }
        for preset in SequencePreset.blank.reversed() {
            popup()?.menu?.performActionForItem(at: popup()!.indexOfItem(withTitle: preset.id))
            try await waitForSequence("\(preset.id) fills the size in Blank") { values() == ["Sequence 4", preset.width, preset.height] }
        }
        model.template = nil
        try await waitForSequence("the sizes of a tutorial") { popup()?.itemTitles == SequencePreset.all.map(\.id) }
        for preset in SequencePreset.all.reversed() {
            popup()?.menu?.performActionForItem(at: popup()!.indexOfItem(withTitle: preset.id))
            try await waitForSequence("\(preset.id) fills the size") { values() == ["Sequence 4", preset.width, preset.height] }
        }
        check("each preset fills in its width and height, and an older message stays", model.errorMessage == "Older message.", model.errorMessage ?? "none")
        type("2560", into: 1)
        try await waitForSequence("a typed size shows as Custom") { popup()?.titleOfSelectedItem == "Custom" }
        rpc.refusals["sequences.create"] = RpcError(code: -32602, message: "Choose another size.")
        let pressed = press("Create")
        try await waitForSequence("the refusal") { model.errorMessage != "Older message." }
        check("a refused size stays in the window with the engine's reason",
              pressed && window.attachedSheet === sheet && model.errorMessage == "Could not create the sequence: Choose another size." && values()[1] == "2560",
              "pressed \(pressed) error \(model.errorMessage ?? "none") \(values())")
        rpc.refusals = [:]
        type(" 1440 ", into: 2)
        type("  Big one  ", into: 0)
        _ = press("Create")
        try await waitForSequence("the window to close") { !model.showNewSequence && window.attachedSheet == nil }
        let create = rpc.requests.last { $0.method == "sequences.create" }?.params ?? [:]
        check("Create sends the typed name and size, then opens the sequence",
              create["width"] as? Int == 2560 && create["height"] as? Int == 1440 && create["shape"] == nil
                && (create["name"] as? String)?.contains("Big one") == true && model.activeSequenceID.hasPrefix("new")
                && model.timeline?.sequenceFormat.width == 2560 && model.errorMessage == nil && model.renamingSequenceID == nil,
              "create \(create) active \(model.activeSequenceID) error \(model.errorMessage ?? "none")")
    } catch {
        print("FAIL  New Sequence window: \(error)")
        ok = false
    }
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let screen = root.appendingPathComponent("screen.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=white:s=640x360:r=30:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", screen.path], screen)
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Sizes.thegraycut"), scriptSource: nil, inputs: [])
        let engine = EngineClient(), model = AppModel()
        defer { model.teardown(); engine.terminate() }
        try engine.start()
        let _: Data = try await engine.call("initialize", ["engine": "local"])
        let _: Data = try await engine.call("project.open", ["project": bundle.dir.path, "inputs": [String]()])
        let summary = try await engine.call("align", as: AlignSummary.self)
        model.adopt(bundle, meta)
        model.engine = engine
        try await model.buildReview(timeline: try await engine.call("timeline.get", as: Timeline.self), spans: [], summary: summary, using: engine)
        model.phase = .review
        let added = try await engine.call("media.add", ["paths": [screen.path], "role": "screencast"], as: EditResult.self)
        for (width, height) in [(3840, 2160), (1280, 720), (1080, 1920)] {
            guard await model.createSequence("Size \(width)", ["width": width, "height": height]) != nil else {
                throw AppError(model.errorMessage ?? "the engine made no sequence")
            }
            let placed = try await engine.call("edits.apply", ["kind": "timeline_edit", "action": "place", "asset_id": added.media[0].asset.id,
                                                               "track_id": "v2", "start_frame": 0], as: EditResult.self)
            model.timeline = placed.timeline
            let folder = root.appendingPathComponent("size-\(width)")
            let jobs = [ExportKind.xml, .resolve, .mp4].map { ($0, $0.destination(in: folder, project: model.exportName)) }
            model.runExports(jobs)
            try await waitForSequence("the \(width)×\(height) exports", seconds: 60) { !model.isExporting }
            guard model.exportResult == .finished(written: jobs.map(\.1), notExported: [:]) else { throw AppError("\(String(describing: model.exportResult))") }
            let sizes = try jobs.map { kind, url -> CGSize in
                if kind == .mp4 { return (AVURLAsset(url: url) as SyncTrackAccess).tracks(withMediaType: .video).first?.naturalSize ?? .zero }
                let frame = "/xmeml/sequence/media/video/format/samplecharacteristics/"
                let sides = try ["width", "height"].map { Int(try XMLDocument(contentsOf: url).nodes(forXPath: frame + $0).first?.stringValue ?? "") ?? 0 }
                return CGSize(width: sides[0], height: sides[1])
            }
            check("a \(width)×\(height) sequence keeps its size in the Premiere, Resolve and MP4 files",
                  sizes == Array(repeating: CGSize(width: width, height: height), count: 3), "\(sizes)")
        }
    } catch {
        print("FAIL  exported sizes: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        rpc.sequences[2].canUndo = true
        let (model, _) = try await openSequenceModel(rpc, root: root, name: "Rules", open: nil)
        defer { model.teardown() }
        let only = "Works only in the first sequence (Main)."
        func facts(cutBuilt: Bool) -> CoverageFacts {
            CoverageFacts(cutBuilt: cutBuilt, readyScreencasts: 1, hasModel: true, ticked: 1, firstSequenceOnly: model.firstSequenceBlocker)
        }
        let mainJob = ChatJob(["kind": "redo_section", "revision": 0, "section_id": "s1", "note": "Tighter"])
        let mainRules = [model.firstSequenceBlocker, model.importMotionGraphicsBlocker, model.briefBlocker, model.graphicsRunBlocker,
                         Coverage.blocker(.keep, facts(cutBuilt: false)), Coverage.blocker(.startOver, facts(cutBuilt: false)),
                         Coverage.replanBlocker(facts(cutBuilt: true))]
        let exports = root.appendingPathComponent("exports")
        let mainExport = ExportKind.xml.destination(in: exports, project: model.exportName).lastPathComponent
        _ = await model.switchSequence(to: "draft")
        let otherJob = ChatJob(["kind": "redo_section", "revision": model.editRevision, "section_id": "s1", "note": "Tighter", "sequence": "short1"])
        let edit = { (sequence: String) in ChatEdit(["kind": "timeline", "op_id": 1, "summary": "Cut", "revision_after": model.editRevision, "sequence": sequence])! }
        check("chat offers and undo from another sequence are disabled and named",
              mainJob.map { ChatJob.phase($0, revision: 0, running: false, sequence: MainSequence.id) } == .ready
                && otherJob.map { ChatJob.phase($0, revision: model.editRevision, running: false, sequence: model.activeSequenceID) } == .elsewhere
                && model.canUndo && !model.canUndoChatAnswer([edit("short1")]) && model.canUndoChatAnswer([edit("draft")])
                && model.chatAnswerElsewhere([edit("short1")]) == "Short 1" && model.chatAnswerElsewhere([edit("draft")]) == nil,
              "main job \(String(describing: mainJob)) other job \(String(describing: otherJob)) undo \(model.canUndo)")
        func asked(_ sequence: String) -> String? {
            let message = ChatMessage(["id": "m-\(sequence)", "role": "assistant", "parts": [],
                                       "ask": ["question": "Which?", "choices": [["label": "A"], ["label": "B"]], "sequence": sequence]])!
            model.chat.messages = [message]
            return model.chatChoiceBlocker(message)
        }
        let elsewhereAsk = asked("short1"), hereAsk = asked("draft")
        let reference = ChatMessage(["id": "ref", "role": "user", "parts": [["label": "here", "ref": [
            "kind": "point", "timeline_start": 1.0, "timeline_end": NSNull(), "anchors": [], "sequence": "short1"]]]])!
        let resolves = rpc.requests.filter { $0.method == "reference.resolve" }.count
        model.openChatReference(reference, 0)
        check("a question and a reference from another sequence are named",
              elsewhereAsk == "Asked in sequence “Short 1”. Open it to answer." && hereAsk != elsewhereAsk
                && model.chat.note == "This was marked in sequence “Short 1”."
                && rpc.requests.filter { $0.method == "reference.resolve" }.count == resolves,
              "asked \(elsewhereAsk ?? "nil") here \(hereAsk ?? "nil") note \(model.chat.note ?? "nil")")
        check("first-sequence tools are blocked outside Main and only there",
              mainRules.allSatisfy { $0 != only } && model.firstSequenceBlocker == only && model.importMotionGraphicsBlocker == only
                && model.briefBlocker == only && model.graphicsRunBlocker == only
                && Coverage.blocker(.keep, facts(cutBuilt: false)) == only && Coverage.blocker(.startOver, facts(cutBuilt: false)) == only
                && Coverage.blocker(.keep, facts(cutBuilt: true)) == only && Coverage.replanBlocker(facts(cutBuilt: true)) == only
                && Coverage.blocker(.startOver, facts(cutBuilt: true)) != only,
              "main \(mainRules) here \(model.firstSequenceBlocker ?? "nil")")
        _ = await model.switchSequence(to: "short1")
        let shortExport = ExportKind.xml.destination(in: exports, project: model.exportName).lastPathComponent
        check("a sequence other than Main exports under its own name",
              mainExport == "Rules.xml" && shortExport == "Short 1.xml", "main \(mainExport) short \(shortExport)")
        model.sequences = model.sequences.map { $0.id == "short1" ? SequenceInfo(id: $0.id, name: "Short 1/2: hook", width: $0.width, height: $0.height) : $0 }
        let shortFiles = ExportKind.allCases.map { $0.destination(in: exports, project: model.exportName).lastPathComponent }
        check("every subtitle and word file of a short takes the short's name",
              shortFiles == ["Short 1-2- hook.xml", "Short 1-2- hook Resolve.xml", "Short 1-2- hook.otio", "Short 1-2- hook subtitles.srt", "Short 1-2- hook subtitles.txt",
                             "Short 1-2- hook words.srt", "Short 1-2- hook words.txt", "chapters.txt", "screencasts.txt", "footage map.txt", "Short 1-2- hook.mp4"],
              "\(shortFiles)")
    } catch {
        print("FAIL  chat and first-sequence rules: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        let (model, bundle) = try await openSequenceModel(rpc, root: root, name: "Fallback", open: OpenSequences(tabs: [MainSequence.id, "gone"], active: "gone"))
        defer { model.teardown() }
        let saved = try bundle.read().openSequences
        check("a tab that cannot open falls back to Main",
              model.activeSequenceID == MainSequence.id && model.timeline?.sequenceFormat.width == 1920
                && model.errorMessage?.hasPrefix("Opened Main instead of") == true && saved?.active == MainSequence.id,
              "active \(model.activeSequenceID) error \(model.errorMessage ?? "none") saved \(String(describing: saved))")
    } catch {
        print("FAIL  open on failure: \(error)")
        ok = false
    }
    do {
        let media = root.appendingPathComponent("media")
        try FileManager.default.createDirectory(at: media, withIntermediateDirectories: true)
        let movie = media.appendingPathComponent("take.mp4"), sound = media.appendingPathComponent("take.wav")
        try generate(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=2", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", movie.path], movie)
        try generate(["-f", "lavfi", "-i", "sine=frequency=440:duration=2", sound.path], sound)
        let asset: [String: Any] = ["id": "take", "path": movie.path, "filename": "take.mp4", "width": 160, "height": 90,
                                    "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": true]
        func clip(_ id: String, _ kind: String) -> [String: Any] {
            ["id": id, "origin_id": "seg1", "origin_kind": "segment", "kind": kind, "track_id": kind == "video" ? "v1" : "a1",
             "asset_id": "take", "start_frame": 0, "duration_frames": 60, "source_in": ["num": 0, "den": 30],
             "source_out": ["num": 60, "den": 30], "speed": 1, "visible": true, "opacity": 1, "policy": "speech",
             "talking_head": true, "suppressed": false]
        }
        let audioOnly: [String: Any] = ["assets": ["take": asset], "track_layout": ["version": 1, "clips": [clip("a-1", "audio")],
            "tracks": [["id": "a1", "kind": "audio", "name": "A1", "muted": false, "gain_db": 0, "visible": true, "locked": false, "required": false]]]]
        let picture = try EngineClient.decoder().decode(Timeline.self, from: JSONSerialization.data(withJSONObject: [
            "timebase": 30, "segments": [], "assets": ["take": asset], "sequence_format": ["width": 160, "height": 90, "fps": 30],
            "track_layout": ["version": 1, "clips": [clip("v-1", "video"), clip("a-1", "audio")],
                             "tracks": [["id": "v1", "kind": "video", "name": "V1", "muted": false, "gain_db": 0, "visible": true, "locked": false, "required": false],
                                        ["id": "a1", "kind": "audio", "name": "A1", "muted": false, "gain_db": 0, "visible": true, "locked": false, "required": false]]]]))
        var strict = ""
        do { _ = try await buildPreviewOffMain(picture) } catch { strict = "\(error)" }
        let loose = try await buildPreviewOffMain(picture, allowMissingAudio: true)
        check("a preview without prepared audio shows its picture only when allowed",
              strict.contains("Audio is not prepared") && !loose.comp.tracks(withMediaType: .video).isEmpty
                && loose.comp.tracks(withMediaType: .audio).allSatisfy { $0.segments.isEmpty },
              "strict \(strict) video \(loose.comp.tracks(withMediaType: .video).count) audio \(loose.comp.tracks(withMediaType: .audio).map(\.segments.count))")

        let rpc = sequenceFixture()
        rpc.media = [["id": "m1", "role": "screencast", "readiness": "ready", "progress": 1, "available": true, "usage_count": 0,
                      "asset": ["id": "m1", "path": movie.path, "filename": "take.mp4", "sha256": "x", "size": 1, "mtime": 0,
                                "duration_s": 2, "timebase": 30, "width": 160, "height": 90, "r_frame_rate": "30/1",
                                "avg_frame_rate": "30/1", "is_vfr": false, "has_audio": true, "audio_channels": 1,
                                "audio_sample_rate": 48000, "rotation": 0, "wav_path": sound.path, "is_external": false]]]
        rpc.sequences[1].extra = ["insets": [["id": "i1", "start_frame": 0, "end_frame": 300]],
                                  "track_layout": ["version": 1, "tracks": [], "clips": []]]
        let (model, bundle) = try await openSequenceModel(rpc, root: root, name: "Snap", open: OpenSequences(tabs: [MainSequence.id, "short1"], active: "short1"))
        defer { model.teardown() }
        model.confirmSequenceChange = { _, _, _ in true }
        var binEmissions: [[String]] = []
        let bin = model.$mediaEntries.dropFirst().sink { binEmissions.append($0.map(\.id)) }
        defer { bin.cancel() }
        let startBin = model.mediaEntries.map(\.id)

        model.playheadS = 3
        model.setClipSelection(["c1"])
        let shortPlayer = model.player
        _ = await model.switchSequence(to: "draft")
        let draftIsOwn = model.editRevision == 2 && model.timeline?.sequenceFormat.width == 1280 && model.editLog.isEmpty
        let beforeReturn = rpc.requests.count
        _ = await model.switchSequence(to: "short1")
        let returned = rpc.requests[beforeReturn...].map(\.method)
        let heavy: Set<String> = ["script.get", "words.get", "transcript.get", "audio.prepare", "review.get", "feedback.list", "ai.runs", "ai.constraints"]
        check("a return is instant and makes no heavy call",
              model.player != nil && model.player === shortPlayer && !returned.contains { heavy.contains($0) }
                && ["sequences.open", "edits.list", "timeline.get", "media.list", "broll.sections", "broll.settings.get"].allSatisfy(returned.contains)
                && model.editRevision == 5 && !model.feedbackNotes.isEmpty && !model.reviewItems.isEmpty,
              "same player \(model.player === shortPlayer) calls \(returned) revision \(model.editRevision)")
        check("the playhead stays per sequence and the selection resets",
              draftIsOwn && model.playheadS == 3 && model.selectedClipIDs.isEmpty,
              "draft own \(draftIsOwn) playhead \(model.playheadS) selection \(model.selectedClipIDs)")

        _ = await model.switchSequence(to: "draft")
        rpc.held = "sequences.open"
        let held = Task { await model.switchSequence(to: "short1") }
        try await waitForSequence("return held") { rpc.pending != nil }
        let undosBefore = rpc.requests.filter { $0.method.hasPrefix("edits.undo") }.count
        model.undo()
        let shownEarly = model.activeSequenceID == "short1" && model.timeline?.sequenceFormat.width == 1080 && !model.canEditTimeline
            && rpc.requests.filter { $0.method.hasPrefix("edits.undo") }.count == undosBefore
        rpc.release(.success(try JSONSerialization.data(withJSONObject: rpc.reply("sequences.open", ["id": "short1"]))))
        _ = await held.value
        check("the picture shows before the engine answers and editing waits for it",
              shownEarly && model.canEditTimeline,
              "active \(model.activeSequenceID) width \(model.timeline?.sequenceFormat.width ?? 0) editable \(model.canEditTimeline)")
        check("the bin never empties or reloads on a switch",
              !startBin.isEmpty && binEmissions.allSatisfy { $0 == startBin } && binEmissions.count <= 1,
              "start \(startBin) emissions \(binEmissions)")

        model.errorMessage = nil
        await model.sendEdit(["kind": "mark", "span_id": 1, "mark": "keep"])
        _ = await model.switchSequence(to: "draft")
        let draftAfterEdit = model.editRevision == 2 && !model.canUndo
        let undos = rpc.requests.filter { $0.method == "edits.undo" }.count
        model.undo()
        try await Task.sleep(nanoseconds: 20_000_000)
        let wrongUndo = rpc.requests.filter { $0.method == "edits.undo" }.dropFirst(undos).contains { $0.params["sequence"] as? String != "draft" }
        _ = await model.switchSequence(to: "short1")
        check("an edit and its undo stay in their sequence",
              draftAfterEdit && !wrongUndo && model.editRevision == 6 && model.canUndo && model.errorMessage == nil,
              "draft \(draftAfterEdit) wrong undo \(wrongUndo) short revision \(model.editRevision) undo \(model.canUndo) error \(model.errorMessage ?? "none")")

        _ = await model.switchSequence(to: "draft")
        rpc.sequences[1].revision = 7
        rpc.sequences[1].extra["inset_crops"] = ["take": ["x": 0, "y": 0, "width": 1, "height": 1]]
        var mixed = 0, sawSnapshot = false
        let sampler = Task { @MainActor in
            while !Task.isCancelled {
                if model.activeSequenceID == "short1" {
                    if model.timeline?.sequenceFormat.width != 1080 { mixed += 1 }
                    if model.timeline?.insetCrops.isEmpty == true { sawSnapshot = true }
                }
                try? await Task.sleep(nanoseconds: 1_000_000)
            }
        }
        _ = await model.switchSequence(to: "short1")
        sampler.cancel()
        check("a sequence changed while hidden reloads once, never mixed",
              mixed == 0 && model.editRevision == 7 && model.timeline?.insetCrops.isEmpty == false && model.activeSequenceID == "short1",
              "mixed \(mixed) saw snapshot \(sawSnapshot) revision \(model.editRevision) crops \(model.timeline?.insetCrops.count ?? 0)")

        _ = await model.switchSequence(to: "draft")
        let draftPlayer = model.player
        model.errorMessage = nil
        rpc.refusals["sequences.open"] = RpcError(code: -32602, message: "No such sequence")
        let refusedReturn = await model.switchSequence(to: "short1")
        rpc.refusals = [:]
        check("a refused return puts the open sequence back",
              !refusedReturn && model.activeSequenceID == "draft" && model.player === draftPlayer
                && model.timeline?.sequenceFormat.width == 1280 && model.errorMessage?.hasPrefix("Could not switch sequences") == true
                && model.sequenceSnapshots["short1"] != nil,
              "switched \(refusedReturn) active \(model.activeSequenceID) error \(model.errorMessage ?? "none") kept \(model.sequenceSnapshots["short1"] != nil)")
        model.errorMessage = nil

        let quiet = rpc.requests.count
        let shownTimeline = model.timeline?.sequenceFormat.width
        model.brollBusy = true
        let fillRefused = await model.switchSequence(to: "short1")
        let fillMessage = model.errorMessage ?? ""
        model.brollBusy = false
        model.errorMessage = nil
        model.chat.turn = ChatTurn(token: "t", id: "t")
        let chatRefused = await model.switchSequence(to: "short1")
        let chatMessage = model.errorMessage ?? ""
        model.chat.turn = nil
        model.errorMessage = nil
        check("a running Fill or chat answer blocks a switch",
              !fillRefused && !chatRefused && fillMessage.contains("A Fill or Plan Coverage run is going")
                && chatMessage.contains("A chat answer is running") && rpc.requests.count == quiet
                && model.activeSequenceID == "draft" && model.timeline?.sequenceFormat.width == shownTimeline,
              "fill \(fillMessage) chat \(chatMessage) requests \(rpc.requests.count - quiet)")

        await model.openSequenceTab(MainSequence.id)
        check("only open tabs keep a loaded sequence",
              model.sequenceSnapshots.count == 2 && !model.sequenceSnapshots.keys.contains(model.activeSequenceID),
              "kept \(model.sequenceSnapshots.keys.sorted()) tabs \(model.sequenceTabs)")

        let clip = root.appendingPathComponent("clip.mp4")
        try Data().write(to: clip)
        func lists() -> Int { rpc.requests.filter { $0.method == "sequences.list" }.count }
        func width() -> Int? { model.sequences.first { $0.id == MainSequence.id }?.width }
        let listed = lists()
        model.addProjectMedia([clip], role: "screencast")
        try? await waitForSequence("new size listed", seconds: 2) { width() == 3840 && model.brollMutationCount == 0 }
        let added = width(), once = lists() - listed
        model.addProjectMedia([clip], role: "screencast")
        try? await waitForSequence("same size added", seconds: 2) { rpc.requests.filter { $0.method == "media.add" }.count == 2 && model.brollMutationCount == 0 }
        let again = lists() - listed
        _ = await model.switchSequence(to: "short1")
        model.hideProjectMedia("clip")
        try? await waitForSequence("hidden size listed", seconds: 2) { width() == 1280 && model.brollMutationCount == 0 }
        check("the media list shows the new size after a file is added or hidden",
              added == 3840 && once == 1 && again == 1 && width() == 1280,
              "added \(added ?? 0) list calls \(once) then \(again) hidden \(width() ?? 0) error \(model.errorMessage ?? "none")")
        _ = await model.switchSequence(to: MainSequence.id)

        await model.closeSequenceTab("short1")
        let closedDropped = model.sequenceSnapshots["short1"] == nil
        _ = await model.openSequenceTab("short1")
        _ = await model.switchSequence(to: MainSequence.id)
        rpc.sequences.removeAll { $0.id == "draft" }
        await model.refreshSequences()
        let listDropped = model.sequenceSnapshots["draft"] == nil
        await model.deleteSequence("short1")
        let deletedDropped = model.sequenceSnapshots["short1"] == nil && !model.sequenceTabs.contains("short1")
        check("closing, deleting or losing a tab drops its loaded sequence",
              closedDropped && listDropped && deletedDropped,
              "closed \(closedDropped) list \(listDropped) deleted \(deletedDropped) kept \(model.sequenceSnapshots.keys.sorted())")
        _ = bundle
    } catch {
        print("FAIL  instant sequence switch: \(error)")
        ok = false
    }
    do {
        let movie = root.appendingPathComponent("audio-take.mp4"), sound = root.appendingPathComponent("audio-take.wav")
        try generate(["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac", movie.path], movie)
        try generate(["-f", "lavfi", "-i", "sine=frequency=440:duration=2", sound.path], sound)
        let rpc = sequenceFixture()
        func layout(_ frames: Int) -> [String: Any] {
            ["version": 1,
             "tracks": [["id": "a1", "kind": "audio", "name": "A1", "muted": false, "gain_db": 0, "visible": true, "locked": false, "required": false]],
             "clips": [["id": "a-1", "origin_id": "seg1", "origin_kind": "segment", "kind": "audio",
                        "track_id": "a1", "asset_id": "take", "start_frame": 0, "duration_frames": frames,
                        "source_in": ["num": 0, "den": 30], "source_out": ["num": frames, "den": 30],
                        "speed": 1, "visible": true, "opacity": 1, "policy": "speech",
                        "talking_head": true, "suppressed": false]]]
        }
        rpc.sequences[2].extra = ["assets": ["take": ["id": "take", "path": movie.path, "filename": "take.mp4", "width": 160, "height": 90,
                                                      "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": true]],
                                  "track_layout": layout(60)]
        rpc.audioPaths = ["take": ["speech": sound.path]]
        let (model, _) = try await openSequenceModel(rpc, root: root, name: "Audio", open: OpenSequences(tabs: [MainSequence.id, "short1"], active: "short1"))
        defer { model.teardown() }
        model.player?.isMuted = true
        model.playerFactory = { item in
            let player = AVPlayer(playerItem: item)
            player.isMuted = true
            return player
        }
        let shortPlayer = model.player
        rpc.held = "audio.prepare"
        let visit = Task { await model.openSequenceTab("draft") }
        try await waitForSequence("draft shown before its audio", seconds: 3) {
            model.activeSequenceID == "draft" && rpc.pending != nil && !model.switchingSequence
        }
        let firstVisit = await visit.value
        let shownWithout = firstVisit && model.activeSequenceID == "draft" && model.timeline?.sequenceFormat.width == 1280
            && model.previewRebuilding && model.errorMessage == nil && rpc.pending != nil
        let away = await model.switchSequence(to: "short1")
        let restored = model.player === shortPlayer
        rpc.release(.success(try JSONSerialization.data(withJSONObject: ["paths": rpc.audioPaths])))
        try await Task.sleep(nanoseconds: 50_000_000)
        let untouched = model.player === shortPlayer && model.activeSequenceID == "short1" && !model.previewRebuilding
        let prepares = rpc.requests.filter { $0.method == "audio.prepare" }.count
        _ = await model.switchSequence(to: "draft")
        let draftItem = model.player?.currentItem
        try await waitForSequence("draft audio swapped in", seconds: 5) { !model.previewRebuilding && model.player?.currentItem !== draftItem }
        check("preview audio never blocks a switch and lands only in its own sequence",
              shownWithout && away && restored && untouched && rpc.requests.filter { $0.method == "audio.prepare" }.count == prepares + 1
                && model.errorMessage == nil,
              "shown \(shownWithout) away \(away) restored \(restored) untouched \(untouched) prepares \(rpc.requests.filter { $0.method == "audio.prepare" }.count) error \(model.errorMessage ?? "none")")

        rpc.held = "timeline.get"
        let first = Task { await model.openSequenceTab(MainSequence.id) }
        try await waitForSequence("first visit held") { rpc.pending != nil }
        let oldStays = model.activeSequenceID == "draft" && model.timeline?.sequenceFormat.width == 1280 && model.openingSequenceID == MainSequence.id
        let leftPlayer = model.player
        model.togglePlay()
        rpc.release(.success(try JSONSerialization.data(withJSONObject: rpc.timeline(MainSequence.id))))
        _ = await first.value
        check("a first visit keeps the old sequence until the new one shows at once",
              oldStays && model.activeSequenceID == MainSequence.id && model.timeline?.sequenceFormat.width == 1920
                && model.editRevision == 0 && model.openingSequenceID == nil,
              "old stays \(oldStays) active \(model.activeSequenceID) width \(model.timeline?.sequenceFormat.width ?? 0) opening \(model.openingSequenceID ?? "nil")")
        check("play during a first visit leaves the hidden sequence silent",
              leftPlayer != nil && model.sequenceSnapshots["draft"]?.player === leftPlayer && leftPlayer?.rate == 0 && !model.isPlaying,
              "kept \(model.sequenceSnapshots["draft"]?.player === leftPlayer) hidden rate \(leftPlayer?.rate ?? -1) playing \(model.isPlaying)")

        func shownSeconds() -> Double { (model.player?.currentItem?.asset as? AVComposition)?.duration.seconds ?? 0 }
        let paths = try JSONSerialization.data(withJSONObject: ["paths": rpc.audioPaths])
        func editHeldAtAudio(frames: Int) async throws -> (edit: Task<Void, Never>, audio: CheckedContinuation<Data, Error>) {
            rpc.sequences[2].extra["track_layout"] = layout(frames)
            rpc.sequences[2].revision += 1
            let result = try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: rpc.editResult("draft")))
            rpc.held = "audio.prepare"
            let edit = Task { await model.applyEditResult(result) }
            try await waitForSequence("edit audio held") { rpc.pending != nil }
            defer { rpc.pending = nil }
            return (edit, rpc.pending!)
        }
        _ = await model.switchSequence(to: "draft")
        try await waitForSequence("draft settled") { !model.previewRebuilding }
        let cut = try await editHeldAtAudio(frames: 30)
        let hiddenPlayer = model.player, hiddenItem = model.player?.currentItem
        model.sequenceSnapshots[MainSequence.id] = nil
        rpc.held = "timeline.get"
        let opening = Task { await model.switchSequence(to: MainSequence.id) }
        try await waitForSequence("first visit held during the edit") { rpc.pending != nil }
        cut.audio.resume(returning: paths)
        await cut.edit.value
        rpc.release(.success(try JSONSerialization.data(withJSONObject: rpc.timeline(MainSequence.id))))
        _ = await opening.value
        check("an edit's preview never lands in a sequence that was left",
              model.activeSequenceID == MainSequence.id && hiddenItem != nil && hiddenPlayer?.currentItem === hiddenItem && hiddenPlayer?.rate == 0,
              "active \(model.activeSequenceID) hidden item kept \(hiddenPlayer?.currentItem === hiddenItem) rate \(hiddenPlayer?.rate ?? -1)")

        _ = await model.switchSequence(to: "draft")
        try? await waitForSequence("edited cut after return", seconds: 5) { abs(shownSeconds() - 1) < 0.01 && !model.previewRebuilding }
        check("a return shows the edit whose preview was cut short", abs(shownSeconds() - 1) < 0.01,
              "shown \(shownSeconds()) s rebuilding \(model.previewRebuilding)")

        let trim = try await editHeldAtAudio(frames: 45)
        rpc.refusals["sequences.open"] = RpcError(code: -32003, message: "A Fill run is running. Wait for it to finish.")
        let refusedMidEdit = await model.switchSequence(to: MainSequence.id)
        rpc.refusals = [:]
        trim.audio.resume(returning: paths)
        await trim.edit.value
        try? await waitForSequence("edited cut after a refusal", seconds: 5) { abs(shownSeconds() - 1.5) < 0.01 && !model.previewRebuilding }
        check("a refused switch during a preview rebuild still shows the edit",
              !refusedMidEdit && model.activeSequenceID == "draft" && abs(shownSeconds() - 1.5) < 0.01,
              "switched \(refusedMidEdit) active \(model.activeSequenceID) shown \(shownSeconds()) s")
        model.errorMessage = nil

        _ = await model.switchSequence(to: MainSequence.id)
        rpc.sequences[2].revision += 1
        let changedBack = await model.switchSequence(to: "draft")
        let leftAgain = await model.switchSequence(to: MainSequence.id)
        try await Task.sleep(nanoseconds: 50_000_000)
        check("a queued audio rebuild never freezes the next sequence's playback",
              changedBack && leftAgain && model.activeSequenceID == MainSequence.id && !model.previewRebuilding,
              "back \(changedBack) left \(leftAgain) active \(model.activeSequenceID) rebuilding \(model.previewRebuilding)")

        try await model.loadOpenSequence(summary: AlignSummary(takes: 1, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0,
                                                               flaggedSegments: 0, seconds: 0), using: model.engine!)
        check("opening the project again forgets loaded sequences", model.sequenceSnapshots.isEmpty,
              "kept \(model.sequenceSnapshots.keys.sorted())")
        model.teardown()
        check("teardown forgets loaded sequences", model.sequenceSnapshots.isEmpty, "kept \(model.sequenceSnapshots.keys.sorted())")
    } catch {
        print("FAIL  preview audio during a switch: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        rpc.sequences[2].canUndo = true
        let (model, _) = try await openSequenceModel(rpc, root: root, name: "Building", open: nil)
        defer { model.teardown() }
        func count(_ method: String) -> Int { rpc.requests.filter { $0.method == method }.count }
        func building(_ steps: HeldFillSteps) async throws -> Task<Void, Never> {
            let run = Task { await model.shortsBuilder.run(["i1"], steps: steps) }
            try await waitForSequence("short1 building") { model.shortsBuilder.building == ["short1"] && steps.held != nil }
            return run
        }
        let held = HeldFillSteps()
        let run = try await building(held)
        let opens = count("sequences.open"), tabs = model.sequenceTabs
        let refused = await model.switchSequence(to: "short1")
        let message = model.errorMessage ?? ""
        _ = await model.openSequenceTab("short1")
        let tabsAfter = model.sequenceTabs
        let toDraft = await model.switchSequence(to: "draft")
        check("switching to a building short is refused",
              !refused && message.contains("“Short 1” is still being built") && tabsAfter == tabs
                && count("sequences.open") == opens + 1 && toDraft && model.activeSequenceID == "draft",
              "refused \(!refused) message \(message) tabs \(tabsAfter) opens \(count("sequences.open") - opens) active \(model.activeSequenceID)")
        model.errorMessage = nil
        let deletes = count("sequences.delete")
        await model.deleteSequence("short1")
        check("deleting a building short is refused",
              count("sequences.delete") == deletes && model.errorMessage?.contains("is still being built") == true,
              "deletes \(count("sequences.delete") - deletes) error \(model.errorMessage ?? "none")")
        let editable = model.canEditTimeline && model.sequenceBlocker == nil && model.engine?.runsOperation == false && model.canUndo
        let undos = count("edits.undo")
        model.undo()
        try await waitForSequence("undo sent") { count("edits.undo") > undos }
        let undo = rpc.requests.last { $0.method == "edits.undo" }
        check("editing and Undo in the active sequence during a build",
              editable && undo?.params["sequence"] as? String == "draft",
              "editable \(editable) blocker \(model.sequenceBlocker ?? "nil") undo in \(undo?.params["sequence"] ?? "none")")
        let blockers = [model.runBroll(sectionIDs: ["x"]), model.chatBlocker, model.footageMapBlocker, model.planCoverageBlocker]
        check("paid jobs wait for the build",
              blockers.allSatisfy { $0 == AppModel.buildingShortsText } && model.pendingBrollRun == nil, "\(blockers)")
        held.resume(ChatJobOutcome(ok: true, text: "Done"))
        await run.value
        let after = [model.chatBlocker, model.footageMapBlocker, model.planCoverageBlocker]
        check("paid jobs are free after the build",
              !after.contains(AppModel.buildingShortsText) && model.shortsBuilder.building.isEmpty, "\(after)")
        model.sequenceSnapshots["short1"] = model.captureSequence()
        let unfilled = await model.fillShort("short1")
        check("a finished build drops the short's loaded view",
              model.sequenceSnapshots["short1"] == nil && !unfilled.ok, "kept \(model.sequenceSnapshots.keys.sorted()) \(unfilled)")
        let closing = HeldFillSteps()
        let closingRun = try await building(closing)
        model.teardown()
        closing.resume(ChatJobOutcome(ok: false, text: "engine is not running"))
        await closingRun.value
        let builder = model.shortsBuilder
        check("closing the project during a build",
              builder.rows["i1"] == .faceOnly("engine is not running") && builder.building.isEmpty && !builder.running,
              "\(builder.rows) building \(builder.building) running \(builder.running)")
    } catch {
        print("FAIL  building shorts: \(error)")
        ok = false
    }
    do {
        let rpc = sequenceFixture()
        let (model, _) = try await openSequenceModel(rpc, root: root, name: "Transcribing", open: nil)
        defer { model.teardown() }
        func hold(_ method: String) async throws -> Task<Void, Never> {
            rpc.held = method
            let job = Task { _ = try? await model.engine?.call(method, ["media_ids": ["screen"]]) }
            try await waitForSequence("\(method) running") { rpc.pending != nil }
            return job
        }
        let transcribing = try await hold("media.prepare")
        model.brollPreparationInFlight = true
        let toShort = await model.openSequenceTab("short1")
        let onShort = model.activeSequenceID == "short1" && model.sequenceTabs.contains("short1")
        let toMain = await model.openSequenceTab(MainSequence.id)
        check("a sequence opens from the bin and back to Main while screencasts transcribe",
              toShort && onShort && toMain && model.activeSequenceID == MainSequence.id && model.errorMessage == nil,
              "short \(toShort) on short \(onShort) main \(toMain) active \(model.activeSequenceID) error \(model.errorMessage ?? "none")")
        rpc.release(.success(try JSONSerialization.data(withJSONObject: ["media": []])))
        await transcribing.value
        let rendering = try await hold("render")
        let refused = await model.openSequenceTab("short1")
        check("other engine jobs still stop a switch",
              !refused && model.activeSequenceID == MainSequence.id
                && model.errorMessage == "Could not switch sequences: The engine is busy. Wait for it to finish.",
              "switched \(refused) active \(model.activeSequenceID) error \(model.errorMessage ?? "none")")
        rpc.release(.success(Data("{}".utf8)))
        await rendering.value
        func screencast(_ readiness: String) -> [String: Any] {
            ["id": "screen", "role": "screencast", "readiness": readiness, "progress": 0, "available": true, "usage_count": 0,
             "asset": ["id": "screen", "path": root.appendingPathComponent("screen.mov").path, "filename": "screen.mov", "sha256": "x",
                       "size": 1, "mtime": 0, "duration_s": 2, "timebase": 30, "width": 160, "height": 90, "r_frame_rate": "30/1",
                       "avg_frame_rate": "30/1", "is_vfr": false, "has_audio": true, "audio_channels": 1,
                       "audio_sample_rate": 48000, "rotation": 0, "wav_path": "", "is_external": false]]
        }
        rpc.media = [screencast("pending")]
        rpc.held = "media.prepare"
        await model.refreshBroll()
        model.scheduleBrollWork()
        try await waitForSequence("scheduler media.prepare running") { rpc.pending != nil }
        model.switchingSequence = true
        model.resetBrollJobs()
        rpc.media = [screencast("ready")]
        rpc.release(.success(try JSONSerialization.data(withJSONObject: ["media": []])))
        try await Task.sleep(nanoseconds: 300_000_000)
        model.switchingSequence = false
        try? await waitForSequence("bin refreshed after the switch") { model.mediaEntries.first?.readiness == "ready" }
        check("a screencast that finishes transcribing during a switch shows as ready after it",
              model.mediaEntries.first?.readiness == "ready", "readiness \(model.mediaEntries.first?.readiness ?? "none")")
    } catch {
        print("FAIL  switching while screencasts transcribe: \(error)")
        ok = false
    }
    return ok
}

@MainActor
final class HeldFillSteps: ShortsBuildSteps {
    var held: CheckedContinuation<ChatJobOutcome, Never>?

    func shortsBlocker() async -> String? { nil }
    func createShort(_ ideaID: String, layout: ShortsLayout) async throws -> String { "short1" }
    func fillShort(_ sequenceID: String) async -> ChatJobOutcome { await withCheckedContinuation { held = $0 } }
    func stopShortFills() async { resume(ChatJobOutcome(ok: false, text: "Face only: the Fill run was cancelled.")) }

    func resume(_ outcome: ChatJobOutcome) {
        held?.resume(returning: outcome)
        held = nil
    }
}

@MainActor
func runSequenceRealSelfCheck(scratch: String, script: String, takes: [String], screencast: String) async -> Bool {
    setbuf(stdout, nil)
    var ok = true
    func check(_ name: String, _ passed: Bool, _ detail: String) {
        print("\(passed ? "PASS" : "FAIL")  \(name): \(detail)")
        if !passed { ok = false }
    }
    var factory = 0
    func makeModel() -> AppModel {
        let model = AppModel()
        model.engineFactory = { factory += 1; return EngineClient() }
        model.confirmSequenceChange = { _, _, _ in true }
        return model
    }
    func open(_ model: AppModel, _ bundle: ProjectBundle, _ meta: ProjectMeta) async throws -> Double {
        model.adopt(bundle, meta)
        model.scriptURL = bundle.scriptPath
        model.inputURLs = takes.map { URL(fileURLWithPath: $0) }
        let started = Date()
        model.run()
        try await waitForSequence("project opened", seconds: 3600) { model.runTask == nil }
        guard model.phase == .review else { throw AppError("open failed: \(model.errorMessage ?? "no error")") }
        return Date().timeIntervalSince(started)
    }
    let projectURL = URL(fileURLWithPath: scratch).appendingPathComponent("real.thegraycut")
    do {
        let (bundle, meta) = try ProjectBundle.create(at: projectURL, scriptSource: URL(fileURLWithPath: script),
                                                      inputs: takes.map { URL(fileURLWithPath: $0) })
        let model = makeModel()
        let openSeconds = try await open(model, bundle, meta)
        print("first open: \(String(format: "%.1f", openSeconds)) s, segments \(model.timeline?.segments.count ?? 0)")
        await model.createSequence(tall: true)
        let tall = model.activeSequenceID
        model.renamingSequenceID = nil
        _ = await model.switchSequence(to: MainSequence.id)
        await model.duplicateActiveSequence()
        let copy = model.activeSequenceID
        print("tall \(tall) \(model.sequences.first { $0.id == tall }.map { "\($0.width ?? 0)x\($0.height ?? 0)" } ?? "?") | copy \(copy) \(model.sequenceName(copy))")
        guard tall != MainSequence.id, copy != MainSequence.id, copy != tall else { throw AppError("create or duplicate did not switch: \(model.errorMessage ?? "")") }
        model.addProjectMedia([URL(fileURLWithPath: screencast)], role: "screencast")
        try await waitForSequence("screencast prepared", seconds: 3600) {
            model.mediaEntries.contains { $0.asset.path == screencast && $0.readiness != "pending" }
                && model.preparingBrollMediaID == nil && model.brollMutationCount == 0 && model.engine?.isIdle == true
        }
        print("screencast in \(model.sequenceName(copy)): \(model.mediaEntries.first { $0.asset.path == screencast }?.readiness ?? "missing")")
        model.progressLog = []
        let factoryBefore = factory
        var everywhere = true
        for round in 1...3 {
            for id in [MainSequence.id, copy, tall] {
                model.lastSequenceSwitch = nil
                let switched = await model.switchSequence(to: id)
                let has = model.mediaEntries.contains { $0.asset.path == screencast }
                everywhere = everywhere && switched && has
                print("round \(round) -> \(model.sequenceName(id)): switched \(switched) engine \(String(format: "%.3f", model.lastSequenceSwitch?.engine ?? -1)) s app \(String(format: "%.3f", model.lastSequenceSwitch?.app ?? -1)) s, screencast shown \(has), width \(model.timeline?.sequenceFormat.width ?? 0) error \(model.errorMessage ?? "none")")
            }
        }
        _ = await model.switchSequence(to: MainSequence.id)
        let heavy = model.progressLog.filter { $0.range(of: "transcri|whisper|asr|ingest|align", options: [.regularExpression, .caseInsensitive]) != nil }
        check("switches start no engine and prepare nothing", factory == factoryBefore && factory == 1 && heavy.isEmpty,
              "engines \(factory), progress lines \(model.progressLog.count), heavy \(heavy)")
        check("media added in one sequence shows in every sequence", everywhere, "see the rounds above")
        await model.deleteSequence(tall)
        let trash = ProcessInfo.processInfo.environment["GRAYCUT_TRASH_DIR"].map { URL(fileURLWithPath: $0) }
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".Trash")
        let trashed = (try? FileManager.default.contentsOfDirectory(atPath: trash.path))?.filter { $0.hasPrefix(tall) } ?? []
        check("delete moves the folder to the Trash", !trashed.isEmpty && !model.sequences.contains { $0.id == tall },
              "\(trashed.map { trash.appendingPathComponent($0).path }) error \(model.errorMessage ?? "none")")
        _ = await model.switchSequence(to: copy)
        let saved = try bundle.read().openSequences
        model.teardown()
        let reopened = makeModel()
        defer { reopened.teardown() }
        let (again, againMeta) = try ProjectBundle.open(projectURL)
        let reopenSeconds = try await open(reopened, again, againMeta)
        check("the project reopens on its saved tab",
              saved?.active == copy && reopened.activeSequenceID == copy && reopened.timeline?.sequence == copy
                && reopened.sequenceTabs == saved?.tabs,
              "saved \(String(describing: saved)) reopened on \(reopened.activeSequenceID) tabs \(reopened.sequenceTabs) in \(String(format: "%.1f", reopenSeconds)) s")
    } catch {
        print("FAIL  real sequence switch: \(error)")
        ok = false
    }
    return ok
}
