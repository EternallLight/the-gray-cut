import AppKit
import Combine
import Foundation
import SwiftUI

@MainActor
func runRoughSubtitlesSelfCheck() async -> Bool {
    do {
        let data = Data("""
        {"cues":[
          {"id":"estimated:0","seg_id":"","asset_id":"","start_ms":0,"end_ms":900,
           "source_start":0,"source_end":0,"text":"First sentence.","estimated":true},
          {"id":"estimated:1","seg_id":"","asset_id":"","start_ms":1011,"end_ms":1800,
           "source_start":0,"source_end":0,"text":"Next sentence.","estimated":true}
        ]}
        """.utf8)
        let cues = try EngineClient.decoder().decode(TranscriptCues.self, from: data).cues
        var ok = true
        func check(_ condition: Bool, _ message: String) {
            print("\(condition ? "PASS" : "FAIL")  \(message)")
            if !condition { ok = false }
        }
        check(cues.map(\.displayText) == ["≈ First sentence.", "≈ Next sentence."], "estimated lines carry the ≈ mark")
        check(cues.allSatisfy { !$0.canEdit }, "estimated lines cannot enter cue editing")
        let real = try EngineClient.decoder().decode(TranscriptCue.self, from: Data("""
        {"id":"real","seg_id":"clip","asset_id":"take","start_ms":1011,"end_ms":1800,
         "source_start":1.011,"source_end":1.8,"text":"Recorded sentence."}
        """.utf8))
        check(real.displayText == real.text && real.canEdit, "recorded lines keep their text and edit affordance")
        let model = AppModel()
        defer { model.teardown() }
        model.transcriptCues = cues
        for (seconds, expected) in [(0.0, "estimated:0"), (0.899, "estimated:0"), (0.9, nil),
                                    (1.011, "estimated:1"), (1.799, "estimated:1"), (1.8, nil), (0.4, "estimated:0")] {
            model.seek(toSeconds: seconds)
            check(model.activeTranscriptCueId == expected, "estimated highlight follows the playhead at \(seconds)s")
        }
        model.seek(toSeconds: Double(cues[1].startMs) / 1000)
        check(model.playheadS == 1.011 && model.activeTranscriptCueId == cues[1].id && model.activeWordIdx == nil,
              "jumping to an estimated line seeks without spoken words")
        check(AppModel.matchesFind(cues[1].text, "next"), "find can locate estimated script text")
        model.engine = EngineClient(requestHandler: { method, _ in throw AppError("Unexpected cue request: \(method)") })
        let saved = await model.correctCue(cues[0], text: "Changed.")
        check(!saved && model.errorMessage == nil, "estimated corrections stop before the engine")
        model.transcriptCues = [real]
        model.seek(toSeconds: 1.011)
        check(model.activeTranscriptCueId == real.id, "recorded cues replace estimates when the cut arrives")
        model.seek(toSeconds: 1.8)
        check(model.activeTranscriptCueId == nil, "recorded cue ends stay exclusive")
        return ok
    } catch {
        print("FAIL  rough subtitle self-check: \(error)")
        return false
    }
}

@MainActor
func runAIUISelfCheck() -> Bool {
    let model = AppModel()
    model.transcriptCues = [
        TranscriptCue(id: "a", segId: "clip", assetId: "take", startMs: 0, endMs: 900,
                      sourceStart: 0, sourceEnd: 0.9, text: "First words"),
        TranscriptCue(id: "b", segId: "clip", assetId: "take", startMs: 1200, endMs: 1800,
                      sourceStart: 1.2, sourceEnd: 1.8, text: "Next words")
    ]
    model.adopt(words: [
        OutputWord(startMs: 0, endMs: 100, text: "First", spanId: nil,
                   scriptIdx: 0, charLo: 0, charHi: 5, segId: "clip"),
        OutputWord(startMs: 700, endMs: 900, text: "words", spanId: nil,
                   scriptIdx: 1, charLo: 6, charHi: 11, segId: "clip")
    ])
    for ms in [0, 50, 100, 400, 699, 700, 899] {
        model.seek(toSeconds: Double(ms) / 1000)
        guard model.activeTranscriptCueId == "a" else { return false }
    }
    model.seek(toSeconds: 0.4)
    guard model.activeWordIdx == nil, model.activeTranscriptCueId == "a" else { return false }
    var publishedCues: [String?] = []
    let observation = model.$activeTranscriptCueId.dropFirst().sink { publishedCues.append($0) }
    defer { observation.cancel() }
    model.seek(toSeconds: 0.5)
    guard publishedCues.isEmpty else { return false }
    model.seek(toSeconds: 1)
    guard model.activeTranscriptCueId == nil else { return false }
    model.seek(toSeconds: 1.3)
    guard model.activeWordIdx == nil, model.activeTranscriptCueId == "b",
          publishedCues == [nil, "b"] else { return false }
    model.seek(toSeconds: 0.05)
    guard model.activeTranscriptCueId == "a", model.activeWordIdx == 0 else { return false }
    model.transcriptCues = []
    guard model.activeTranscriptCueId == nil, publishedCues == [nil, "b", "a", nil] else { return false }
    print("PASS  cue highlight publishes changes across pauses, scrubbing, and cue replacement")

    let playback = AppModel()
    playback.transcriptCues = [
        TranscriptCue(id: "all", segId: "clip", assetId: "take", startMs: 0, endMs: 10_500,
                      sourceStart: 0, sourceEnd: 10, text: "Many words")
    ]
    playback.adopt(words: (0..<40).map {
        OutputWord(startMs: $0 * 250, endMs: $0 * 250 + 200, text: "w\($0)", spanId: nil,
                   scriptIdx: $0, charLo: 0, charHi: 1, segId: "clip")
    })
    var modelChanges = 0, highlightChanges = 0
    let modelWatch = playback.objectWillChange.sink { modelChanges += 1 }
    let highlightWatch = playback.highlight.objectWillChange.sink { highlightChanges += 1 }
    defer { modelWatch.cancel(); highlightWatch.cancel() }
    for tick in 1...100 { playback.seek(toSeconds: Double(tick) / 10) }
    print("playback 10s: AppModel invalidations \(modelChanges), highlight \(highlightChanges)")
    guard modelChanges == 0, highlightChanges > 0 else { return false }
    print("PASS  word highlight during playback leaves AppModel quiet")

    let suite = "graycut-ai-effort-selfcheck-\(UUID().uuidString)"
    guard let defaults = UserDefaults(suiteName: suite) else { return false }
    defer { defaults.removePersistentDomain(forName: suite) }
    let settings = AppSettings(defaults: defaults)
    settings.aiProvider = "claude"; settings.aiModel = "opus"; settings.aiEffort = "max"
    settings.aiProvider = "codex"; settings.aiModel = "chosen"
    guard settings.aiEffort.isEmpty else { return false }
    settings.aiEffort = "ultra"
    let reopened = AppSettings(defaults: defaults)
    guard reopened.aiEffort == "ultra" else { return false }
    reopened.aiProvider = "claude"; reopened.aiModel = "opus"
    guard reopened.aiEffort == "max" else { return false }
    print("PASS  effort selection persists independently for each provider and model")

    let offered = [AIModel(id: "opus", name: "Opus", efforts: ["low", "max"], defaultEffort: nil)]
    let savedChoices: [(state: String, label: String?, wanted: String?)] = [
        ("model, list not loaded", savedChoiceLabel("opus", in: nil), "opus"),
        ("model missing from the list", savedChoiceLabel("gone", in: ["opus"]), "gone (unavailable)"),
        ("model in the list", savedChoiceLabel("opus", in: ["opus"]), nil),
        ("no model saved, list not loaded", savedChoiceLabel("", in: nil), nil),
        ("effort, list not loaded", savedEffortLabel("max", for: "opus", in: nil), "Max"),
        ("effort the model lacks", savedEffortLabel("ultra", for: "opus", in: offered), "Ultra (unavailable)"),
        ("effort of a missing model", savedEffortLabel("max", for: "gone", in: offered), "Max (unavailable)"),
        ("effort the model has", savedEffortLabel("max", for: "opus", in: offered), nil),
    ]
    let wrongChoices = savedChoices.filter { $0.label != $0.wanted }
    for wrong in wrongChoices {
        print("FAIL  \(wrong.state): \(wrong.label ?? "no extra row"), wanted \(wrong.wanted ?? "no extra row")")
    }
    guard wrongChoices.isEmpty else { return false }
    print("PASS  a saved model or effort reads as unavailable only after a list without it has loaded")

    let subtitles = AppSettings(defaults: defaults)
    guard subtitles.subtitleParams == ["max_chars": 42, "lines": 1, "min_ms": 1000, "gap_frames": 0] else { return false }
    subtitles.subtitleMaxChars = 32; subtitles.subtitleLines = 2
    subtitles.subtitleMinSeconds = 1.5; subtitles.subtitleGapFrames = 2
    guard AppSettings(defaults: defaults).subtitleParams
            == ["max_chars": 32, "lines": 2, "min_ms": 1500, "gap_frames": 2] else { return false }
    defaults.set(500, forKey: "subtitleMaxChars"); defaults.set(-1.0, forKey: "subtitleMinSeconds")
    let clamped = AppSettings(defaults: defaults)
    guard clamped.subtitleMaxChars == 200, clamped.subtitleMinSeconds == 0 else { return false }
    print("PASS  subtitle piece settings persist app-wide and reach the engine in its units")

    guard clamped.mediaListParams as? [String: String] == ["focusee_folder": ""] else { return false }
    clamped.focuseeFolder = "/made-up/FocuSee"
    guard AppSettings(defaults: defaults).mediaListParams as? [String: String] == ["focusee_folder": "/made-up/FocuSee"] else { return false }
    print("PASS  the FocuSee folder persists app-wide and reaches the engine")

    guard runFeedbackPromptSelfCheck(), runFeedbackTargetSelfCheck(), runFeedbackClipSelfCheck(),
          runAIDirectionSelfCheck() else { return false }

    _ = NSApplication.shared
    guard runTimelineSelfCheck() else { return false }
    let window = AIShortcutTestWindow(contentRect: NSRect(x: 0, y: 0, width: 320, height: 200),
                                      styleMask: .borderless, backing: .buffered, defer: false)
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    guard window.windowNumber > 0 else {
        print("FAIL  native keyboard verification requires a WindowServer connection")
        return false
    }
    let editor = NSTextView(frame: window.contentView!.bounds)
    window.contentView?.addSubview(editor)
    guard window.makeFirstResponder(editor) else {
        print("FAIL  could not focus the test text editor")
        return false
    }
    let coordinator = ShortcutKeys.Coordinator(model: model)
    let keys = [" ", "j", "k", "l", "c", "d", "\u{7f}", "\u{f702}", "\u{f703}"].map { ($0, NSEvent.ModifierFlags()) }
        + [("z", .command), ("Z", [.command, .shift])]
    for (text, flags) in keys {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                                    windowNumber: window.windowNumber, context: nil, characters: text,
                                    charactersIgnoringModifiers: text, isARepeat: false, keyCode: 49)!
        guard coordinator.handle(event, in: window) === event else {
            print("FAIL  a timeline shortcut consumed text input")
            return false
        }
    }
    let space = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                windowNumber: window.windowNumber, context: nil, characters: " ",
                                charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49)!
    editor.keyDown(with: space)
    guard editor.string == " " else {
        print("FAIL  Space did not insert a space in the text editor")
        return false
    }
    guard window.makeFirstResponder(window), coordinator.handle(space, in: window) == nil else {
        print("FAIL  Space was not handled as playback outside the text editor")
        return false
    }
    let undo = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: 0,
                               windowNumber: window.windowNumber, context: nil, characters: "z",
                               charactersIgnoringModifiers: "z", isARepeat: false, keyCode: 6)!
    guard coordinator.handle(undo, in: window) === undo else {
        print("FAIL  Cmd-Z was consumed before reaching the Edit menu")
        return false
    }
    print("PASS  typing bypasses playback shortcuts")
    return true
}

private final class SentPrompts {
    var prompts: [String] = []
    var feedbackOnly: [Bool] = []
}

@MainActor
private func runFeedbackPromptSelfCheck() -> Bool {
    let savedModel = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    let sent = SentPrompts()
    let model = AppModel()
    defer { model.teardown() }
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "ai.run" {
            sent.prompts.append(params?["prompt"] as? String ?? "")
            sent.feedbackOnly.append(params?["feedback_only"] as? Bool ?? false)
        }
        throw AppError("fixture engine refuses \(method)")
    })
    model.aiEditMode = true
    model.feedbackNotes = [FeedbackNote(id: "note", text: "Check this cut", kind: "point", timelineStart: 1,
                                        timelineEnd: 1, unresolved: nil, outcome: nil)]
    model.aiPrompt = "Keep the jokes"
    for run in [{ model.runFeedback() }, { model.runAI() }] {
        model.errorMessage = nil
        run()
        let deadline = Date().addingTimeInterval(5)
        while model.errorMessage == nil || model.aiBusy, Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
    }
    guard model.aiPrompt == "Keep the jokes", sent.prompts.count == 2, sent.feedbackOnly == [true, false],
          sent.prompts[0].hasPrefix("Keep the jokes\n\n"),
          sent.prompts[0].contains("Apply the pending timeline feedback"),
          sent.prompts[1] == "Keep the jokes" else {
        print("FAIL  feedback run changed the user's AI direction: \(model.aiPrompt) sent \(sent.prompts)")
        return false
    }
    print("PASS  feedback run adds its instruction without replacing the user's AI direction")
    return true
}

@MainActor
private func runAIDirectionSelfCheck() -> Bool {
    let defaults = UserDefaults.standard
    let recent = defaults.object(forKey: "recentProjects"), dates = defaults.object(forKey: "recentProjectDates")
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-ai-direction-\(UUID())")
    let model = AppModel(), fresh = AppModel()
    defer {
        model.teardown()
        try? FileManager.default.removeItem(at: root)
        defaults.set(recent, forKey: "recentProjects")
        defaults.set(dates, forKey: "recentProjectDates")
    }
    func setup(_ model: AppModel) -> [AnyHashable] { [model.aiPrompt, model.aiAllowReorder, model.aiAllowRepeat] }
    model.inputURLs = [root.appendingPathComponent("take.mp4")]
    model.aiPrompt = "Keep the jokes"
    model.aiAllowReorder = true
    model.aiAllowRepeat = true
    model.newProject(at: root.appendingPathComponent("A.thegraycut"))
    guard model.hasProject, setup(model) == ["Keep the jokes", true, true] else {
        print("FAIL  a new project lost the AI direction typed on its setup screen: \(setup(model)) \(model.errorMessage ?? "")")
        return false
    }
    model.resetToSetup()
    guard setup(model) == setup(fresh) else {
        print("FAIL  the next project kept the last AI direction: \(setup(model))")
        return false
    }
    print("PASS  the AI direction and its switches stay with a new project and reset for the next one")
    return true
}

private final class SentFeedback {
    var saves: [[String: Any]] = []
    var runs = 0
    var refusal: String?
    var reply = #"{"notes":[]}"#
    var saved: Bool?
}

@MainActor
private func runFeedbackTargetSelfCheck() -> Bool {
    let sent = SentFeedback()
    let model = AppModel()
    defer { model.teardown() }
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "ai.run" { sent.runs += 1 }
        guard method == "feedback.save" else { throw AppError("fixture engine refuses \(method)") }
        sent.saves.append((params ?? [:]).filter { $0.key != "sequence" })
        if let refusal = sent.refusal { throw RpcError(code: -32005, message: refusal) }
        return Data(sent.reply.utf8)
    })
    func settle(_ done: () -> Bool) {
        let deadline = Date().addingTimeInterval(5)
        while !done(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
    }
    func save(_ draft: FeedbackDraft, _ text: String) -> Bool {
        sent.saved = nil
        Task { sent.saved = await model.saveFeedback(draft, text: text) }
        settle { sent.saved != nil }
        return sent.saved == true
    }
    func last(_ keys: Set<String>) -> [String: Any]? {
        guard let params = sent.saves.last, Set(params.keys) == keys else { return nil }
        return params
    }
    func fail(_ what: String) -> Bool {
        print("FAIL  feedback targets: \(what); sent \(sent.saves), error \(model.errorMessage ?? "nil")")
        return false
    }
    let segments = [44, 100].enumerated().map { index, duration in
        Segment(segId: "clip-\(index)", spanId: nil, kind: "speech", assetId: "take",
                sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: duration * 30, den: 30),
                timelineStart: Rational(num: index == 0 ? 0 : 44 * 30, den: 30),
                duration: Rational(num: duration * 30, den: 30), confidence: 1,
                markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    model.timeline = Timeline(timebase: 30, segments: segments, assets: [:],
                              sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    model.aiEditMode = true
    model.playheadS = 12.5
    let revision = model.editRevision
    let point: NSDictionary = ["kind": "point", "at": 12.5]

    model.beginFeedback("point")
    guard let atPlayhead = model.feedbackDraft, atPlayhead.target == .point(at: 12.5, clipId: nil),
          atPlayhead.revision == revision, save(atPlayhead, "At the playhead"),
          let first = last(["text", "target", "expected_revision"]), first["text"] as? String == "At the playhead",
          first["target"] as? NSDictionary == point, first["expected_revision"] as? Int == revision else {
        return fail("the playhead note did not send its point and revision")
    }
    let opened = FeedbackDraft(noteId: nil, target: atPlayhead.target, revision: revision + 7, text: "")
    guard save(opened, "Typed later"), last(["text", "target", "expected_revision"])?["expected_revision"] as? Int == revision + 7 else {
        return fail("a note did not send the revision it was started on")
    }

    model.feedbackDraft = nil
    model.setClipSelection([])
    model.beginFeedback("range")
    guard model.feedbackDraft == nil, model.errorMessage != nil else { return fail("a range note started with no selected clip") }
    model.setClipSelection(["segment:clip-1", "segment:clip-0", "overlay:screen"])
    model.beginFeedback("range")
    guard model.errorMessage == nil else { return fail("a valid selected-clips note kept an earlier error") }
    let clips: NSDictionary = ["kind": "range", "clip_ids": ["overlay:screen", "segment:clip-0", "segment:clip-1"]]
    guard let range = model.feedbackDraft, range.target == .range(["overlay:screen", "segment:clip-0", "segment:clip-1"]),
          save(range, "These clips"), last(["text", "target", "expected_revision"])?["target"] as? NSDictionary == clips else {
        return fail("the selected-clips note did not send every selected clip")
    }
    let strip: [(String, Double, ReferenceTarget)] = [
        ("point", 0.5, .point(at: 94, clipId: "segment:clip-1")), ("clip", 0, .clip("segment:clip-1")),
        ("before", 0, .cut(clipId: "segment:clip-1", edge: "in")), ("after", 0, .cut(clipId: "segment:clip-1", edge: "out"))]
    for (kind, fraction, target) in strip {
        guard model.referenceTarget(kind, segment: segments[1], fraction: fraction) == target else {
            return fail("the old strip's \(kind) target is wrong")
        }
    }

    let note = FeedbackNote(id: "note", text: "Check this cut", kind: "point", timelineStart: 3, timelineEnd: 3,
                            unresolved: nil, outcome: nil)
    let count = sent.saves.count
    model.retargetFeedback(note)
    settle { sent.saves.count > count }
    guard let retarget = last(["id", "text", "target", "expected_revision"]), retarget["id"] as? String == "note",
          retarget["target"] as? NSDictionary == point, retarget["expected_revision"] as? Int == revision else {
        return fail("Move to playhead did not send its point and the current revision")
    }
    guard save(note.editDraft, "New words"), let edit = last(["id", "text"]), edit["id"] as? String == "note",
          edit["text"] as? String == "New words" else {
        return fail("Edit and Return to pending must send the id and the text alone")
    }

    sent.reply = #"{"notes":[{"id":"cast","text":"On the screencast","kind":"clip","timeline_start":2,"timeline_end":8,"ai_edit":false},{"id":"old","text":"From an older engine","kind":"point"}]}"#
    guard save(note.editDraft, "Refresh"), model.feedbackNotes.map(\.takenByAIEdit) == [false, true],
          model.feedbackNotes.map(\.pendingLabel) == ["Not part of the AI edit", "Pending next batch"],
          model.pendingFeedbackCount == 1 else {
        return fail("ai_edit was not read into the row text and the count")
    }
    model.feedbackNotes.removeLast()
    model.runFeedback()
    RunLoop.main.run(until: Date().addingTimeInterval(0.2))
    guard model.pendingFeedbackCount == 0, sent.runs == 0, !model.aiBusy else {
        return fail("Run feedback started a run with no note for the AI edit")
    }

    sent.refusal = "The timeline changed. Close this note and start it again at the right place."
    model.feedbackDraft = atPlayhead
    guard !save(atPlayhead, "Typed during a run"), model.feedbackDraft != nil,
          model.errorMessage == "Could not save feedback: The timeline changed. Close this note and start it again at the right place." else {
        return fail("a refused stale save did not keep the sheet and say why")
    }
    print("PASS  feedback notes send references with their revision, and a note the AI edit cannot take is labelled and not counted")
    return true
}

@MainActor
private func runFeedbackClipSelfCheck() -> Bool {
    let sent = SentFeedback()
    let model = AppModel()
    defer { model.teardown() }
    model.engine = EngineClient(requestHandler: { method, params in
        guard method == "feedback.save" else { throw AppError("fixture engine refuses \(method)") }
        sent.saves.append((params ?? [:]).filter { $0.key != "sequence" })
        return Data(sent.reply.utf8)
    })
    func fail(_ what: String) -> Bool {
        print("FAIL  feedback from any clip: \(what); target \(String(describing: model.feedbackDraft?.target)), "
              + "title \(model.feedbackDraft.map(model.feedbackTitle) ?? "nil"), error \(model.errorMessage ?? "nil")")
        return false
    }
    func clip(_ id: String, _ origin: String, _ track: String, _ start: Int, _ duration: Int) -> TrackClip {
        TrackClip(id: id, originId: id, originKind: origin, kind: track.hasPrefix("v") ? "video" : "audio", trackId: track,
                  assetId: "take", startFrame: start, durationFrames: duration, sourceIn: Rational(num: 0, den: 30),
                  sourceOut: Rational(num: duration, den: 30), speed: 1, visible: true, opacity: 1, policy: "source",
                  talkingHead: false, linkId: nil, suppressed: false)
    }
    let first = clip("segment:a", "segment", "v1", 0, 300), second = clip("segment:b", "segment", "v1", 300, 300)
    let voice = clip("audio:segment:a", "segment", "a1", 0, 300), screen = clip("overlay:screen", "overlay", "v2", 1800, 270)
    let tracks = [("v1", "video", "Talking head"), ("v2", "video", "Screencasts"), ("a1", "audio", "Narration")].map {
        TimelineTrack(id: $0.0, kind: $0.1, name: $0.2, muted: false, gainDb: 0)
    }
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [first, second, voice, screen])
    model.timeline = timeline
    let words = ["Feedback on this clip…", "Feedback at playhead on this clip…", "Feedback on cut before…", "Feedback on cut after…"]
    guard model.clipFeedbackItems(screen).isEmpty else { return fail("the clip menu offers notes outside AI edit mode") }
    model.beginFeedback("clip", on: screen)
    guard model.feedbackDraft == nil else { return fail("a clip note started outside AI edit mode") }
    model.aiEditMode = true
    for (clip, cuts) in [(first, [false, true]), (second, [true, false]), (voice, [false, false]), (screen, [false, false])] {
        let items = model.clipFeedbackItems(clip)
        guard items.map(\.title) == words, items.map(\.kind) == ["clip", "playhead", "before", "after"],
              items.map(\.enabled) == [true, true] + cuts else {
            return fail("the menu items of \(clip.id) are \(items)")
        }
    }
    let revision = model.editRevision
    model.playheadS = 62
    let cases: [(String, TrackClip, ReferenceTarget, NSDictionary, String, Bool)] = [
        ("clip", screen, .clip("overlay:screen"), ["kind": "clip", "clip_id": "overlay:screen"],
         "Feedback · clip on V2 Screencasts at 1:00", false),
        ("playhead", screen, .point(at: 62, clipId: "overlay:screen"), ["kind": "point", "at": 62.0, "clip_id": "overlay:screen"],
         "Feedback · 1:02 on V2 Screencasts", false),
        ("before", second, .cut(clipId: "segment:b", edge: "in"), ["kind": "cut", "clip_id": "segment:b", "edge": "in"],
         "Feedback · cut on V1 Talking head at 0:10", true),
        ("after", first, .cut(clipId: "segment:a", edge: "out"), ["kind": "cut", "clip_id": "segment:a", "edge": "out"],
         "Feedback · cut on V1 Talking head at 0:10", true),
        ("clip", voice, .clip("audio:segment:a"), ["kind": "clip", "clip_id": "audio:segment:a"],
         "Feedback · clip on A1 Narration at 0:00", false),
        ("clip", first, .clip("segment:a"), ["kind": "clip", "clip_id": "segment:a"],
         "Feedback · clip on V1 Talking head at 0:00", true),
    ]
    for (kind, clip, target, wire, title, forAI) in cases {
        model.feedbackDraft = nil
        model.beginFeedback(kind, on: clip)
        guard let draft = model.feedbackDraft, draft.target == target, draft.revision == revision,
              model.feedbackTitle(draft) == title, model.feedbackTaken(draft) == forAI else {
            return fail("\(kind) on \(clip.id) did not open the sheet for \(title)")
        }
        sent.saved = nil
        Task { sent.saved = await model.saveFeedback(draft, text: "A note") }
        let deadline = Date().addingTimeInterval(5)
        while sent.saved == nil, Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
        guard sent.saved == true, let params = sent.saves.last, Set(params.keys) == ["text", "target", "expected_revision"],
              params["target"] as? NSDictionary == wire, params["expected_revision"] as? Int == revision else {
            return fail("\(kind) on \(clip.id) did not send \(wire)")
        }
    }
    model.feedbackDraft = nil
    model.playheadS = 12
    model.beginFeedback("playhead", on: screen)
    guard model.feedbackDraft == nil, model.errorMessage == "The playhead is not on this clip." else {
        return fail("a playhead note started with the playhead off the clip")
    }
    model.beginFeedback("clip", on: voice)
    guard model.feedbackDraft?.target == .clip(voice.id), model.errorMessage == nil else {
        return fail("a valid clip note kept the off-clip playhead error")
    }
    model.feedbackDraft = nil
    model.beginFeedback("playhead", on: screen)
    model.setClipSelection(["overlay:screen", "audio:segment:a"])
    model.beginFeedback("range")
    guard let apart = model.feedbackDraft, apart.target == .range(["audio:segment:a", "overlay:screen"]),
          model.feedbackTitle(apart) == "Feedback · 2 clips from 0:00 to 1:09", !model.feedbackTaken(apart) else {
        return fail("the selected clips of two tracks did not become one note")
    }
    model.setClipSelection(["segment:b"])
    model.beginFeedback("range")
    guard let one = model.feedbackDraft, one.target == .range(["segment:b"]),
          model.feedbackTitle(one) == "Feedback · 1 clip from 0:10 to 0:20", model.feedbackTaken(one) else {
        return fail("one selected talking-head clip did not become a note for the AI edit")
    }
    model.beginFeedback("point")
    guard let bare = model.feedbackDraft, model.feedbackTitle(bare) == "Feedback · 0:12", model.feedbackTaken(bare) else {
        return fail("a note at the playhead over the talking head has the wrong title or text")
    }
    model.playheadS = 62
    model.beginFeedback("point")
    guard let over = model.feedbackDraft, model.feedbackTitle(over) == "Feedback · 1:02", !model.feedbackTaken(over) else {
        return fail("a note at the playhead with no talking head under it has the wrong title or text")
    }
    let old = FeedbackNote(id: "old", text: "Old", kind: "point", timelineStart: 62, timelineEnd: 62, unresolved: nil, outcome: nil, aiEdit: false)
    let gone = FeedbackNote(id: "gone", text: "Gone", kind: "point", timelineStart: nil, timelineEnd: nil, unresolved: "Gone", outcome: nil)
    model.feedbackNotes = [old, gone]
    model.errorMessage = "Select one or more clips first."
    model.feedbackDraft = old.editDraft
    guard model.errorMessage == nil else { return fail("editing a note kept an earlier error") }
    guard model.feedbackTitle(old.editDraft) == "Feedback · 1:02", !model.feedbackTaken(old.editDraft),
          model.feedbackTitle(gone.editDraft) == "Feedback", model.feedbackTaken(gone.editDraft) else {
        return fail("editing a note shows the wrong title or text")
    }
    for (start, duration) in [(123, 30), (0, 31)] {
        var edge = screen
        edge.startFrame = start; edge.durationFrames = duration
        var edgeTimeline = timeline
        edgeTimeline.trackLayout?.clips = [edge]
        model.timeline = edgeTimeline
        for frame in [start, start+duration] {
            model.playheadS = Double(frame)/30
            model.feedbackDraft = nil
            model.beginFeedback("playhead", on: edge)
            guard model.feedbackDraft?.target == .point(at: model.playheadS, clipId: edge.id), model.errorMessage == nil else {
                return fail("a playhead note refused the exact clip edge at frame \(frame)")
            }
            model.beginFeedback("point")
            guard let draft = model.feedbackDraft, !model.feedbackTaken(draft) else {
                return fail("a point on the screencast edge at frame \(frame) has the wrong small text")
            }
        }
    }
    print("PASS  feedback from any clip: the clip menu items and the selected clips send their targets, and the sheet names the target")
    return true
}

private final class AIShortcutTestWindow: NSWindow {
    override var isKeyWindow: Bool { true }
}

@MainActor
private func runTimelineSelfCheck() -> Bool {
    let model = AppModel()
    let segments = [44, 100].enumerated().map { index, duration in
        Segment(segId: "clip-\(index)", spanId: nil, kind: "speech", assetId: "take",
                sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: duration * 30, den: 30),
                timelineStart: Rational(num: index == 0 ? 0 : 44 * 30, den: 30),
                duration: Rational(num: duration * 30, den: 30), confidence: 1,
                markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    model.timeline = Timeline(timebase: 30, segments: segments, assets: [:],
                              sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 800, height: 204),
                          styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    let host = NSHostingView(rootView: TimelineStrip().environmentObject(model))
    window.contentView = host
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    for count in [0, 1, 2] {
        model.aiEditMode = count > 0
        model.keepConstraints = count == 2 ? [
            KeepConstraint(id: "keep", assetId: "take", start: 5, end: 100, reason: "Keep the demonstration")
        ] : []
        model.feedbackNotes = (0..<count).map { index in
            FeedbackNote(id: "note-\(index)", text: "Check this cut", kind: "point", timelineStart: 120,
                         timelineEnd: nil, unresolved: nil, outcome: nil)
        }
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        host.layoutSubtreeIfNeeded()
        var views: [NSView] = [host]
        var scroll: NSScrollView?
        while let view = views.popLast() {
            if let found = view as? NSScrollView { scroll = found; break }
            views += view.subviews
        }
        guard let scroll else { print("FAIL  timeline scroll view is missing"); return false }
        scroll.contentView.scroll(to: NSPoint(x: count == 1 ? 60 : 0, y: 0))
        scroll.reflectScrolledClipView(scroll.contentView)
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        for (type, x, y) in [(NSEvent.EventType.leftMouseDown, 274.0, 4.0), (.leftMouseDragged, 370.0, 4.0),
                             (.leftMouseDragged, 430.0, 4.0), (.leftMouseUp, 430.0, 4.0),
                             (.leftMouseDown, 200.0, 184.0), (.leftMouseDragged, 350.0, 184.0),
                             (.leftMouseUp, 350.0, 184.0)] {
            let event = NSEvent.mouseEvent(with: type, location: NSPoint(x: x, y: host.bounds.height - y),
                                          modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                                          windowNumber: window.windowNumber, context: nil, eventNumber: 0,
                                          clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)!
            window.sendEvent(event)
            RunLoop.main.run(until: Date().addingTimeInterval(0.1))
            host.layoutSubtreeIfNeeded()
            guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return false }
            host.cacheDisplay(in: host.bounds, to: bitmap)
            let row = Int(40 * Double(bitmap.pixelsHigh) / host.bounds.height)
            let red = (0..<bitmap.pixelsWide).filter { x in
                guard let color = bitmap.colorAt(x: x, y: row)?.usingColorSpace(.deviceRGB) else { return false }
                return color.redComponent > 0.8 && color.greenComponent < 0.4 && color.blueComponent < 0.4
            }
            let actualX = red.isEmpty ? -1 : Double(red.reduce(0, +)) / Double(red.count)
                * host.bounds.width / Double(bitmap.pixelsWide)
            guard abs(actualX - x) <= 1 else {
                print("FAIL  timeline \(type): x=\(actualX), expected \(x), feedback=\(count), seconds=\(model.playheadS)")
                return false
            }
        }
    }
    print("PASS  timeline clicks and drags align the playhead with and without AI decorations")
    return true
}
