import AppKit
import SwiftUI

@MainActor
func runRedesignSelfCheck() -> Bool {
    var ok = true
    func check(_ label: String, _ cond: Bool) {
        print("\(cond ? "PASS" : "FAIL")  \(label)")
        if !cond { ok = false }
    }
    let defaults = UserDefaults.standard
    defaults.setVolatileDomain(defaults.volatileDomain(forName: UserDefaults.argumentDomain).merging(["aiModel": ""]) { $1 },
                               forName: UserDefaults.argumentDomain)

    check("run gate: no takes blocks Run, AI editing without a model blocks Run, otherwise ready",
          AppModel.runGate(takes: 0, aiEdit: false, modelChosen: false) == .noTakes
          && AppModel.runGate(takes: 0, aiEdit: true, modelChosen: true) == .noTakes
          && AppModel.runGate(takes: 2, aiEdit: true, modelChosen: false) == .needsModel
          && AppModel.runGate(takes: 2, aiEdit: true, modelChosen: true) == .ready
          && AppModel.runGate(takes: 1, aiEdit: false, modelChosen: false) == .ready)
    check("run gate: retold takes need a model, and a plan without takes does not",
          AppModel.runGate(takes: 2, aiEdit: false, retell: true, modelChosen: false) == .needsModel
          && AppModel.runGate(takes: 2, aiEdit: false, retell: true, modelChosen: true) == .ready
          && AppModel.runGate(takes: 0, aiEdit: false, retell: true, modelChosen: false, plannable: true) == .planOnly)
    let model = AppModel()
    let takesOnly = model.runGate
    model.inputURLs = [URL(fileURLWithPath: "/nowhere/1.mp4")]
    check("run gate: a model with takes and AI editing off is ready without reading AI settings",
          takesOnly == .noTakes && model.runGate == .ready)
    model.aiEditMode = true
    model.scriptURL = URL(fileURLWithPath: "/nowhere/script.md")
    check("run gate: a script switches AI editing off for the run, so the hidden mode cannot block or start it",
          model.runsAIEdit == false && model.runGate == .ready)
    model.capabilities = ["plan_coverage": "Add a screencast first"]
    let coverageBlocked = model.planCoverageBlocker
    model.capabilities = [:]
    check("plan coverage: the button is blocked with the engine's reason and enabled without one",
          coverageBlocked == "Add a screencast first" && model.planCoverageBlocker == nil)
    let preparing = CoverageFacts(cutBuilt: false, readyScreencasts: 0, hasModel: true, ticked: 1)
    check("plan coverage: choices wait until footage is ready",
          CoverageChoice.allCases.allSatisfy { Coverage.blocker($0, preparing) == "No switched-on screencast is ready yet." })
    check("plan coverage: the saved plan reports its passage counts",
          AppModel.coverageSummary(verdicts: ["motion_graphics": 1, "screencast": 2, "talking_head": 1], graphics: nil,
                                   record: nil, cutShort: 0)
          == ["Plan saved: 1 graphics, 2 screencast, 1 talking head"])

    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = TimeZone(identifier: "UTC")!
    func date(_ y: Int, _ mo: Int, _ d: Int, _ h: Int, _ mi: Int) -> Date {
        calendar.date(from: DateComponents(year: y, month: mo, day: d, hour: h, minute: mi))!
    }
    let now = date(2026, 9, 30, 14, 0)
    let labels = [date(2026, 9, 30, 11, 2), date(2026, 9, 30, 0, 0), date(2026, 9, 29, 23, 59),
                  date(2026, 9, 28, 9, 0), date(2026, 9, 24, 8, 0), date(2025, 12, 31, 8, 0)]
        .map { AppModel.recentLabel($0, now: now, calendar: calendar) }
    check("recent projects: relative open dates (\(labels.joined(separator: " | ")))",
          labels == ["Today, 11:02", "Today, 00:00", "Yesterday", "Sep 28", "Sep 24", "Dec 31, 2025"])

    let clocks = [668, 1104, 3723, 59.6, 0, -3].map { AppModel.clock($0) }
    check("durations: clock formatting (\(clocks.joined(separator: " | ")))",
          clocks == ["11:08", "18:24", "1:02:03", "1:00", "0:00", "0:00"])

    let meta = [AppModel.takeMetadata(width: 1920, height: 1080, fps: 29.97, channels: 2),
                AppModel.takeMetadata(width: 1280, height: 720, fps: 30, channels: 1),
                AppModel.takeMetadata(width: 3840, height: 2160, fps: 23.976, channels: 6),
                AppModel.takeMetadata(width: 640, height: 480, fps: 25.0001, channels: 0)]
    check("take metadata: size, frame rate and channel layout",
          meta == ["1920 × 1080 · 29.97 fps · stereo", "1280 × 720 · 30 fps · mono",
                   "3840 × 2160 · 23.98 fps · 6 ch", "640 × 480 · 25 fps · no audio"])

    func seg(_ id: String, _ asset: String, _ inS: Double, _ outS: Double, at: Double) -> Segment {
        func r(_ s: Double) -> Rational { Rational(num: Int((s * 1000).rounded()), den: 1000) }
        return Segment(segId: id, spanId: nil, kind: "speech", assetId: asset, sourceIn: r(inS),
                       sourceOut: r(outS), timelineStart: r(at), duration: r(outS - inS), confidence: 1,
                       markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    let segments = [seg("a", "1", 5, 15, at: 0), seg("b", "2", 10, 20, at: 10), seg("c", "1", 12, 30, at: 20)]
    let constraints = [
        KeepConstraint(id: "k1", assetId: "1", start: 10, end: 20, reason: "demo"),
        KeepConstraint(id: "k2", assetId: "1", start: 50, end: 60, reason: "unmapped"),
        KeepConstraint(id: "k3", assetId: "2", start: 15, end: 16, reason: "qualification"),
        KeepConstraint(id: "k4", assetId: "3", start: 0, end: 99, reason: "absent take"),
    ]
    let ranges = AppModel.protectedRanges(constraints, segments)
    let mapped = ranges.map { "\($0.constraintId)@\($0.segId) \($0.start)-\($0.end)" }
    check("protected footage: one timeline range per retained overlap, repeats kept, unmapped omitted, "
          + "sorted (\(mapped.joined(separator: ", ")))",
          mapped == ["k1@a 5.0-10.0", "k3@b 15.0-16.0", "k1@c 20.0-28.0"]
          && ranges.allSatisfy { $0.end > $0.start })
    check("protected footage: nothing to protect maps to nothing",
          AppModel.protectedRanges([], segments).isEmpty && AppModel.protectedRanges(constraints, []).isEmpty)

    let idle = AppModel.aiSteps([])
    let preflight = AppModel.aiSteps(["Checking the selected AI model’s text, image, and editing tools…",
                                      "Editing with claude-opus-5-5", "Inspecting: inspect_sample",
                                      "Inspecting: report_sample"])
    check("AI steps: six steps, all waiting before the editor calls a tool, preflight ignored",
          idle.map(\.title) == ["Source overview", "Read reference files", "Inspect source pages",
                                "Inspect boundaries", "Decide cuts", "Apply edit"]
          && (idle + preflight).allSatisfy { $0.state == .todo && $0.count == nil })
    var log = ["Editing with claude-opus-5-5", "Inspecting: source_overview", "Inspecting: context_files",
               "Inspecting: context_read", "Inspecting: context_read", "a model message"]
    log += Array(repeating: "Inspecting: source_page", count: 5)
    log += ["Inspecting: frames"] + Array(repeating: "Inspecting: boundary", count: 3)
    let midway = AppModel.aiSteps(log)
    check("AI steps: the latest event is current, counts are only the calls seen",
          midway.map(\.state) == [.done, .done, .done, .now, .todo, .todo]
          && midway.map(\.count) == [nil, 2, 5, 3, nil, nil]
          && midway[3].active == "Inspecting boundaries")
    let skipped = AppModel.aiSteps(["Inspecting: source_overview", "Inspecting: boundary"])
    check("AI steps: skipped steps stay pending (\(skipped.map { "\($0.state)" }))",
          skipped.map(\.state) == [.done, .todo, .todo, .now, .todo, .todo]
          && skipped.map(\.count) == [nil, nil, nil, 1, nil, nil])
    let revisited = AppModel.aiSteps(["Inspecting: draft", "Inspecting: source_page"])
    check("AI steps: a return to an earlier step makes it current (\(revisited.map { "\($0.state)" }))",
          revisited.map(\.state) == [.todo, .todo, .now, .todo, .done, .todo] && revisited[2].count == 1)
    let repeated = AppModel.aiSteps(log + ["Inspecting: draft", "Inspecting: source_page", "Inspecting: mystery",
                                           "Inspecting: source_page", "a model message"])
    check("AI steps: repeated calls keep counting, unknown events change nothing, Apply edit waits for the result",
          repeated.map(\.state) == [.done, .done, .now, .done, .done, .todo]
          && repeated.map(\.count) == [nil, 2, 7, 3, nil, nil])

    let cues = ["Okay, so this time we’re trying the Unlazy skill.", "So let’s get started.",
                "It’s, like, full of gates."]
    let found = cues.filter { AppModel.matchesFind($0, "unLAZY") }
    let restored = cues.filter { AppModel.matchesFind($0, "  ") }
    check("transcript find: case-insensitive substring, blank query restores every row",
          found == [cues[0]] && cues.filter { AppModel.matchesFind($0, "so ") }.count == 2
          && cues.filter { AppModel.matchesFind($0, "gatez") }.isEmpty && restored == cues)

    check("vocabulary chips: terms parse like the engine, deduplicated case-insensitively",
          AppModel.vocabularyTerms("Claude Code, claude  code\nUnlazy,,") == ["Claude Code", "Unlazy"])

    _ = NSApplication.shared
    check("dictionary editing and persistence", runDictionarySelfCheck())
    check("reference picker: selection, folder states, filtering and keyboard attach", referencePickerSelfCheck())
    check("reference setup: compact cards and actions stay visible", referenceSetupSelfCheck())
    check("retell: the checkbox shows before the first cut, and a run needs a model until the retold script exists", retellSelfCheck())
    check("review: a left-out sentence shows all its words, its take and its time", leftOutSelfCheck())
    check("review: an extra line shows all its words, plays from its take and can be put back", extraLineSelfCheck())
    check("welcome window: recent rows, buttons and empty state render offscreen", welcomeSelfCheck())
    check("review workspace: preview resizes above the timeline and transcript", reviewResizeSelfCheck())
    check("video folder: the media bin shows the link, Refresh and the missing-folder state", videoFolderBinSelfCheck())
    check("graphics run: the media bin shows every card state and the newer-than-timeline line", graphicsRunBinSelfCheck())
    check("screencast switch: every screencast row has a switch and an off row says Off", screencastSwitchBinSelfCheck())
    check("notices: errors name the problem and the next step in light and dark", noticeSelfCheck())
    check("footage map: the media bin shows the map states, the Map footage action and the mapping card", footageMapBinSelfCheck())
    check("record list: the toolbar line shortens with the window and the media bin shows the card in its four states", recordListLookSelfCheck())
    check("brief card: the media bin shows the card in its seven lines above the graphics rows", briefCardLookSelfCheck())
    let undone = AppModel()
    undone.aiRuns = [AIRunInfo(id: "run-one", summary: "First", active: false)]
    var host = InspectorHost(AIInspector().environmentObject(undone))
    check("AI inspector: one undone run shows Setup with AI decisions",
          host.has("AI decisions") && host.has("Allow reordering") && !host.has("Edit applied"))
    undone.aiRuns = [AIRunInfo(id: "run-two", summary: "Second", active: false),
                     AIRunInfo(id: "run-one", summary: "First", active: false)]
    host.settle()
    check("AI inspector: several undone runs keep AI decisions in Setup",
          host.has("AI decisions") && !host.has("Edit applied"))
    undone.aiRuns = []
    host.settle()
    check("AI inspector: no recorded runs means no AI decisions menu", !host.has("AI decisions"))

    let applied = AppModel()
    applied.aiPrompt = "Tighten the intro"
    applied.aiRuns = [AIRunInfo(id: "run-two", summary: "Second", active: true),
                      AIRunInfo(id: "run-one", summary: "First", active: false)]
    host = InspectorHost(AIInspector().environmentObject(applied))
    check("AI inspector: an applied edit shows Done with AI decisions and Edit setup",
          host.has("Edit applied") && host.has("AI decisions") && host.has("Edit setup")
          && !host.has("Allow reordering"))
    let pending = URL(fileURLWithPath: "/nowhere/notes.md")
    applied.aiContextURLs = [pending]
    let opened = host.press("Edit setup")
    let reorderBefore = applied.aiAllowReorder, repeatBefore = applied.aiAllowRepeat
    let toggled = host.press("Allow reordering") && host.press("Allow repeated footage")
    let removed = host.press("Remove notes.md")
    check("AI inspector: Edit setup reaches options and reference files and keeps the applied run",
          opened && host.has("Allow reordering") && host.has("Allow repeated footage") && host.has("Add files…")
          && host.has("Choose from folder…") && host.has("Re-run AI edit") && host.has("Back to applied edit")
          && toggled && applied.aiAllowReorder != reorderBefore && applied.aiAllowRepeat != repeatBefore
          && removed && applied.aiContextURLs.isEmpty && applied.aiRuns.first?.active == true)
    applied.aiBusy = true
    host.settle()
    check("AI inspector: running locks setup and exposes Cancel",
          host.has("Cancel AI edit") && !host.has("Allow reordering") && !host.has("Re-run AI edit"))
    applied.aiBusy = false
    host.settle()
    check("AI inspector: a failed or cancelled re-run returns to the edited setup",
          host.has("Allow reordering") && host.has("Back to applied edit"))
    check("AI inspector: Back to applied edit returns to Done",
          host.press("Back to applied edit") && host.has("Edit applied") && !host.has("Allow reordering"))
    _ = host.press("Edit setup")
    applied.aiRuns = [AIRunInfo(id: "run-three", summary: "Third", active: true)] + applied.aiRuns.map {
        AIRunInfo(id: $0.id, summary: $0.summary, active: false)
    }
    host.settle()
    check("AI inspector: a successful re-run shows its result",
          host.has("Edit applied") && !host.has("Allow reordering"))
    _ = host.press("Edit setup")
    host = InspectorHost(AIInspector().environmentObject(applied))
    check("AI inspector: reopening shows the applied result with Edit setup",
          host.has("Edit applied") && host.has("Edit setup"))
    host.close()
    check("feedback: the note rows say what the AI edit takes and the note sheet names its target", feedbackLookSelfCheck())
    return ok
}

@MainActor
private func referencePickerSelfCheck() -> Bool {
    NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    let files = [ContextCandidate(path: "/fixture/notes/a.md", name: "notes/a.md", supported: true, reason: "", size: 100),
                 ContextCandidate(path: "/fixture/notes/b.txt", name: "notes/b.txt", supported: true, reason: "", size: 200),
                 ContextCandidate(path: "/fixture/images/view.png", name: "images/view.png", supported: true, reason: "", size: 300),
                 ContextCandidate(path: "/fixture/video.mp4", name: "video.mp4", supported: false,
                                  reason: "Video · add as a screencast", size: 400)]
    var attached: [URL] = []
    var observed = Set<String>()
    let window = ReferencePickerTestWindow(contentRect: NSRect(x: 0, y: 0, width: 600, height: 560),
                                           styleMask: .borderless, backing: .buffered, defer: false)
    window.contentView = NSHostingView(rootView: ReferencePicker(folder: "Research", candidates: files) { attached = $0 })
    window.makeKeyAndOrderFront(nil)
    defer { window.orderOut(nil) }
    func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        window.contentView?.layoutSubtreeIfNeeded()
    }
    func elements(_ name: String) -> [AnyObject] {
        var queue: [AnyObject] = window.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var found: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            let values = [element.accessibilityLabel?(), element.accessibilityTitle?(),
                          (element as? NSObject)?.value(forKey: "accessibilityValue") as? String]
            observed.formUnion(values.compactMap { $0 })
            if values.contains(name) { found.append(element) }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return found
    }
    func press(_ name: String) -> Bool {
        let pressed = elements(name).contains { $0.accessibilityPerformPress?() == true }
        settle()
        return pressed
    }
    func key(_ code: UInt16, _ text: String) {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                    windowNumber: window.windowNumber, context: nil, characters: text,
                                    charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
        NSApp.sendEvent(event)
        settle()
    }
    settle()
    if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"] {
        do {
            let directory = URL(fileURLWithPath: path)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            for (name, appearance) in [("folder-dark", NSAppearance.Name.darkAqua), ("folder-light", .aqua)] {
                window.appearance = NSAppearance(named: appearance)
                settle()
                guard let view = window.contentView, let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return false }
                view.cacheDisplay(in: view.bounds, to: bitmap)
                guard let png = bitmap.representation(using: .png, properties: [:]) else { return false }
                try png.write(to: directory.appendingPathComponent(name + ".png"))
            }
        } catch { print("Reference picker screenshot failed: \(error)"); return false }
    }
    guard !press("video.mp4"), !elements("Video · add as a screencast").isEmpty,
          press("Select all supported"), !elements("3 selected · \(AppModel.byteSize(600))").isEmpty,
          press("Select all supported"), !elements("0 selected · \(AppModel.byteSize(0))").isEmpty,
          press("Select notes"), !elements("2 selected · \(AppModel.byteSize(300))").isEmpty,
          press("notes/a.md"), !elements("Partly selected").isEmpty else {
        print("Reference picker selection failed: \(observed.sorted())")
        return false
    }
    key(126, "\u{f700}")
    key(123, "\u{f702}")
    guard elements("notes/a.md").isEmpty else { print("Reference picker did not collapse"); return false }
    key(124, "\u{f703}")
    guard !elements("notes/a.md").isEmpty else { print("Reference picker did not expand"); return false }
    key(126, "\u{f700}")
    key(126, "\u{f700}")
    key(126, "\u{f700}")
    guard let editor = window.firstResponder as? NSTextView else { print("Reference picker filter did not receive focus"); return false }
    editor.selectAll(nil)
    editor.insertText("images", replacementRange: editor.selectedRange())
    settle()
    guard elements("notes/a.md").isEmpty, !elements("images/view.png").isEmpty else { print("Reference picker filter did not narrow files"); return false }
    key(125, "\u{f701}")
    key(49, " ")
    key(126, "\u{f700}")
    key(36, "\r")
    let valid = Set(attached.map(\.path)) == Set(["/fixture/notes/b.txt", "/fixture/images/view.png"])
    if !valid { print("Reference picker attached: \(attached)") }
    return valid
}

private final class ReferencePickerTestWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    override var isKeyWindow: Bool { true }
}

@MainActor
private func referenceSetupSelfCheck() -> Bool {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-reference-layout-\(UUID())")
    defer { try? FileManager.default.removeItem(at: directory) }
    do {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let model = AppModel()
        let script = directory.appendingPathComponent("narration.md")
        try "# Demo\nExplain the reference files.".write(to: script, atomically: true, encoding: .utf8)
        model.newProjectMedia.script = script
        model.newProjectMedia.talkingHead = (1...9).map { directory.appendingPathComponent("\($0).mp4") }
        model.newProjectMedia.screencasts = [directory.appendingPathComponent("Walkthrough.mp4")]
        model.newProjectMedia.intro = directory.appendingPathComponent("intro.mp4")
        for url in model.newProjectMedia.allURLs where url != script {
            try Data().write(to: url)
            model.newProjectInfo[url] = TakeInfo(duration: 120, width: 1920, height: 1080, fps: 30, channels: 2)
        }
        model.synchronizeNewProjectMedia()
        model.linkVideoFolder(directory)
        model.vocabularyText = (1...24).map { "Reference term \($0)" }.joined(separator: ", ")
        let references = ["Research notes.markdown", "Technical background.txt", "Examples.json", "Captions.srt"]
        for name in references {
            let url = directory.appendingPathComponent(name)
            try "Reference research".write(to: url, atomically: true, encoding: .utf8)
            model.addAIContext([url])
        }
        let window = ReferencePickerTestWindow(contentRect: NSRect(x: 0, y: 0, width: 960, height: 640),
                                               styleMask: .borderless, backing: .buffered, defer: false)
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil); model.teardown() }
        func settle() {
            RunLoop.main.run(until: Date().addingTimeInterval(0.3))
            window.contentView?.layoutSubtreeIfNeeded()
        }
        func find(_ name: String) -> [AnyObject] {
            var queue: [AnyObject] = window.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            var found: [AnyObject] = []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                let values = [element.accessibilityLabel?(), element.accessibilityTitle?(),
                              (element as? NSObject)?.value(forKey: "accessibilityValue") as? String]
                if values.compactMap({ $0 }).contains(where: { $0.hasPrefix(name) }) {
                    found.append(element)
                }
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return found
        }
        func scrollToEdge(_ bottom: Bool) -> NSRect? {
            var views = window.contentView.map { [$0] } ?? []
            var scrolls: [NSScrollView] = []
            while !views.isEmpty {
                let view = views.removeFirst()
                if let scroll = view as? NSScrollView { scrolls.append(scroll) }
                views += view.subviews
            }
            guard let scroll = scrolls.max(by: { $0.frame.width < $1.frame.width }), let document = scroll.documentView else { return nil }
            let end = max(0, document.bounds.height - scroll.contentView.bounds.height)
            let offset = bottom == document.isFlipped ? end : 0
            scroll.contentView.scroll(to: NSPoint(x: 0, y: offset))
            scroll.reflectScrolledClipView(scroll.contentView)
            settle()
            return window.convertToScreen(scroll.contentView.convert(scroll.contentView.bounds, to: nil))
        }
        for (width, height) in [(900, 600), (960, 640)] {
            for dark in [false, true] {
                window.setContentSize(NSSize(width: width, height: height))
                window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                window.contentView = NSHostingView(rootView: NewProjectView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light))
                settle()
                for expanded in [false, true] {
                    if expanded {
                        guard find("Show all 24").contains(where: { $0.accessibilityPerformPress?() == true }) else { return false }
                        settle()
                    }
                    guard let view = window.contentView else { return false }
                    let bounds = window.convertToScreen(view.convert(view.bounds, to: nil))
                    if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"] {
                        let output = URL(fileURLWithPath: path)
                        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
                        guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return false }
                        view.cacheDisplay(in: view.bounds, to: bitmap)
                        guard let png = bitmap.representation(using: .png, properties: [:]) else { return false }
                        try png.write(to: output.appendingPathComponent("setup-\(width)-\(dark ? "dark" : "light")-\(expanded ? "expanded" : "collapsed").png"))
                    }
                    for name in ["Create project", "Video folder", "Change…", "I retold the script in my own words", "Talking head", "Screencasts", "Intro", "Add files…", "Choose from folder…", "Script-free setup", "Selected content may be sent", "Saved with this project. Used for talking head"] {
                        var reachable = false
                        for bottom in [false, true] {
                            guard let viewport = scrollToEdge(bottom) else { continue }
                            let visible = ["Create project", "Script-free setup", "Video folder", "Change…"].contains(name) ? bounds : viewport
                            if let element = find(name).first, let frame = element.accessibilityFrame?(), !frame.isEmpty,
                               visible.insetBy(dx: -1, dy: -1).contains(frame) {
                                reachable = true
                                break
                            }
                        }
                        guard reachable else {
                            print("Reference setup unreachable at \(width)×\(height), expanded \(expanded): \(name), bounds \(bounds)")
                            for element in find(name) { print("Reference setup candidate: \(String(describing: element.accessibilityRole?())), \(String(describing: element.accessibilityFrame?()))") }
                            return false
                        }
                    }
                    if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"],
                       let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) {
                        view.cacheDisplay(in: view.bounds, to: bitmap)
                        guard let png = bitmap.representation(using: .png, properties: [:]) else { return false }
                        try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("setup-\(width)-\(dark ? "dark" : "light")-\(expanded ? "expanded" : "collapsed")-reachable.png"))
                    }
                }
            }
        }
        return true
    } catch { print("Reference setup layout failed: \(error)"); return false }
}

@MainActor
private func retellSelfCheck() -> Bool {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-retell-\(UUID())")
    defer { try? FileManager.default.removeItem(at: root) }
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let script = root.appendingPathComponent("source.md")
        try "# Hook\nFirst sentence.".write(to: script, atomically: true, encoding: .utf8)
        let take = root.appendingPathComponent("1.mp4")
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Retold.thegraycut"), scriptSource: script, inputs: [])
        let model = AppModel()
        model.adopt(bundle, meta)
        model.scriptURL = bundle.scriptPath
        model.inputURLs = [take]
        guard AppSettings.shared.aiModel.isEmpty, model.runGate == .ready else { throw AppError("an unmarked project asked for a model") }
        model.setRetell(true)
        guard model.runGate == .needsModel, !model.run(), model.engine == nil,
              model.errorMessage?.contains("Choose an AI model") == true, model.errorStep == .chooseModel
        else { throw AppError("a marked project ran without a model") }
        func shown(_ name: String, _ view: some View, _ size: NSSize) throws -> Bool {
            let host = InspectorHost(view.environmentObject(model), size: size)
            defer { host.close() }
            if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"] {
                try host.snapshot(URL(fileURLWithPath: path).appendingPathComponent("retell-\(name).png"))
            }
            return host.has("I retold the script in my own words", enabled: true)
        }
        guard try shown("setup", SetupView(), NSSize(width: 960, height: 640)) else { throw AppError("the setup screen has no checkbox") }
        let setup = InspectorHost(SetupView().environmentObject(model), size: NSSize(width: 960, height: 640))
        defer { setup.close() }
        guard setup.has("Open Settings", enabled: true) else { throw AppError("the missing model error has no way to Settings") }
        model.setRetell(false)
        setup.settle()
        guard model.runGate == .ready, !setup.has("Ready · 1 take") else { throw AppError("the setup screen says Ready next to an error") }
        model.settingFixed(.aiEditing)
        setup.settle()
        guard setup.has("Ready · 1 take"), !setup.has("Open Settings") else { throw AppError("a fixed error stayed on the setup screen") }
        model.setRetell(true)
        model.phase = .review
        guard try shown("media-bin", MediaBinView(), NSSize(width: 268, height: 420)) else { throw AppError("the media bin has no checkbox") }
        try "# Hook\nWhat I said.".write(to: bundle.retoldScriptPath, atomically: true, encoding: .utf8)
        guard model.runGate == .ready else { throw AppError("a retold project still asked for a model") }
        var cut = meta
        cut.inputs = [take.path]
        cut.lastRun = LastRun(date: "", segments: 1, sentences: 1, spansCovered: 1, flaggedSegments: 0, seconds: 1)
        model.adopt(bundle, cut)
        guard try !shown("media-bin-cut", MediaBinView(), NSSize(width: 268, height: 420)) else { throw AppError("the checkbox stayed after the first cut") }
        model.phase = .setup
        guard !model.canSetRetell else { throw AppError("a failed reopen offered the checkbox for a finished cut") }
        return true
    } catch { print("Retell check failed: \(error)"); return false }
}

@MainActor
private func leftOutSelfCheck() -> Bool {
    let words = (1...12).map { "This is spoken sentence number \($0) of one long run." }.joined(separator: " ")
    let model = AppModel()
    func shown(_ kind: String) throws -> (all: Bool, height: CGFloat) {
        let item = ReviewItem(key: "\(kind):1:4.000", kind: kind, spanId: nil, atS: nil, text: words, detail: "take 1 · 4.0–40.0s", reviewed: false)
        model.reviewItems = [item]
        let host = InspectorHost(ReviewPanel().environmentObject(model), size: NSSize(width: 360, height: 640))
        defer { host.close() }
        if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"] {
            try host.snapshot(URL(fileURLWithPath: path).appendingPathComponent("review-\(kind).png"))
        }
        return ([reviewKindLabel(kind), words, item.detail].allSatisfy { host.listHeight($0) > 0 }, host.listHeight(words))
    }
    do {
        let leftOut = try shown("left-out"), short = try shown("ad-lib")
        guard leftOut.all, leftOut.height > short.height * 2 else { throw AppError("shown \(leftOut), an ad-lib shows \(short)") }
        return true
    } catch { print("Left-out check failed: \(error)"); return false }
}

@MainActor
private func extraLineSelfCheck() -> Bool {
    let words = (1...12).map { "This is extra line number \($0) of one long run." }.joined(separator: " ")
    let detail = "Take 1, 0:39 to 0:43. Not in the script, so it was left out."
    let take = URL(fileURLWithPath: "/tmp/1.mp4"), model = AppModel()
    var edits: [[String: Any]] = []
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "edits.apply", let op = params?["op"] as? [String: Any] { await MainActor.run { edits.append(op) } }
        throw AppError("Extra line check captured the request")
    })
    model.inputURLs = [URL(fileURLWithPath: "/tmp/2.mp4"), take]
    defer { model.teardown() }
    func shown(canPutBack: Bool) throws -> InspectorHost {
        let json: [String: Any] = ["key": "extra-line:abc:39.000", "kind": "extra-line", "span_id": NSNull(), "at_s": NSNull(), "text": words,
                                   "detail": detail, "reviewed": !canPutBack, "asset_id": "1", "source_s": 39.5, "can_put_back": canPutBack]
        model.reviewItems = [try EngineClient.decoder().decode(ReviewItem.self, from: JSONSerialization.data(withJSONObject: json))]
        let host = InspectorHost(ReviewPanel().environmentObject(model), size: NSSize(width: 360, height: 640))
        if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"] {
            try host.snapshot(URL(fileURLWithPath: path).appendingPathComponent("review-extra-line-\(canPutBack).png"))
        }
        return host
    }
    func plays() -> Bool {
        defer { model.sourcePreview = nil }
        return model.sourcePreview?.url == take && model.sourcePreview?.at == 39.5 && model.sourcePreview?.text == words
            && model.sourcePreview?.plays == true
    }
    do {
        let host = try shown(canPutBack: true)
        defer { host.close() }
        guard ["Left out: not in the script", words, detail, "Hear", "Put back"].allSatisfy({ host.listHeight($0) > 0 }),
              host.listHeight(words) > host.listHeight(detail) * 4 else { throw AppError("the row hides its words, its place or a button") }
        guard model.timeline == nil, host.press("Hear", inList: true), plays() else { throw AppError("Hear did not open the take at the line") }
        model.seek(to: model.reviewItems[0])
        guard plays() else { throw AppError("a click on the row did not open the take at the line") }
        guard host.press("Put back", inList: true), edits.count == 1,
              edits[0] as? [String: String] == ["kind": "put_back", "key": "extra-line:abc:39.000"] else { throw AppError("Put back sent \(edits)") }
        let stuck = try shown(canPutBack: false)
        defer { stuck.close() }
        guard stuck.listHeight("Hear") > 0, stuck.listHeight("Put back") == 0 else { throw AppError("a line with no clip left offers Put back") }
        return true
    } catch { print("Extra line check failed: \(error)"); return false }
}

@MainActor
private func videoFolderBinSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-bin-folder-\(UUID())")
    let linked = root.appendingPathComponent("demo-video")
    defer { try? fm.removeItem(at: root) }
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    do {
        try fm.createDirectory(at: linked, withIntermediateDirectories: true)
        if let output { try fm.createDirectory(at: output, withIntermediateDirectories: true) }
        for (state, folder) in [("none", nil), ("linked", linked), ("missing", root.appendingPathComponent("gone-video"))] as [(String, URL?)] {
            for dark in [true, false] {
                let model = AppModel()
                model.videoFolder = folder
                let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: 268, height: 360), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                let shown = switch state {
                case "none": host.has("Choose video folder…") && !host.has("Refresh from video folder")
                case "linked": host.has("Refresh from video folder") && host.has("Change video folder…") && host.has("demo-video")
                    && host.has((root.path as NSString).abbreviatingWithTildeInPath)
                default: host.has("Folder not found")
                }
                guard shown else {
                    print("Video folder bin state \(state) is missing a control or text")
                    return false
                }
                try output.map { try host.snapshot($0.appendingPathComponent("media-bin-video-folder-\(state)-\(dark ? "dark" : "light").png")) }
            }
        }
        return true
    } catch { print("Video folder bin check failed: \(error)"); return false }
}

@MainActor
private func graphicsRunBinSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    let scene = "002__Hook__SceneH1ThreeMajorReleases.mov"
    let states: [(String, GraphicsRunState?, [String])] = [
        ("idle", nil, ["Generate Motion Graphics", "Motion graphics actions", "Open motion-graphics brief"]),
        ("looks", nil, ["Generate Motion Graphics", "Look", graphicsLookNote]),
        ("setup", nil, ["No Remotion project yet", "Set Up Motion Graphics", "Downloading…", "The packages could not be installed.", "Remotion license"]),
        ("preparing", .preparing("Timing scenes…"), ["Timing scenes…", "Cancel"]),
        ("rendering", .rendering(finished: 2, toRender: 7, reused: 47, segments: 54, lastFile: scene), ["Rendering 3 of 7", "Cancel"]),
        ("everything", .rendering(finished: 2, toRender: 54, reused: 0, segments: 54, lastFile: scene), ["Rendering 3 of 54 (everything)"]),
        ("waiting", .waiting, ["Waiting for the editor to be free…", "Cancel"]),
        ("ready", .ready, ["Graphics are ready", "Place on Timeline", "Discard"]),
        ("could-not-place", .couldNotPlace("V3 Graphics is locked. Unlock it before importing graphics."),
         ["Could not place the graphics", "Try Again", "Discard"]),
        ("failed", .failed(message: "The scene timing failed.",
                           detail: ["voiceover not found after token 738: version one brings rules for rtk's newer features"], showLog: true),
         ["The scene timing failed.", "Show Log", "Dismiss"]),
        ("refused", .failed(message: "The Remotion project is set up for “ponytail-caveman-rtk-codex”, but this project is linked to “other-video”. Nothing was changed.",
                            detail: [], showLog: false), ["Dismiss"]),
        ("not-in-plan", .failed(message: "The scene timing failed.",
                                detail: ["plan: motion-graphics-brief.json",
                                         "not in the plan: RTKReachesVersion1/SceneExtra; graphics are built only for the scenes in motion-graphics-brief.json"],
                                showLog: true),
         ["The scene timing failed.", "Show Log", "Dismiss"]),
        ("no-graphics", .failed(message: "This plan has no motion graphics. Nothing to align.", detail: [], showLog: false), ["Dismiss"]),
        ("behind", nil, ["Graphics on disk are newer than this timeline."]),
    ]
    do {
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for (name, state, expected) in states {
            for dark in [true, false] {
                let model = AppModel()
                if name == "idle" {
                    model.briefInfo = BriefInfo(url: URL(fileURLWithPath: "/tmp/motion-graphics-brief.md"), sceneCount: 46, place: .oldFlow)
                }
                if name == "setup" {
                    model.adopt(ProjectBundle(dir: URL(fileURLWithPath: "/tmp/setup.thegraycut")), ProjectMeta(name: "Setup", inputs: [], script: nil, lastRun: nil))
                    model.graphicsOperation = GraphicsOperation(kind: "setup", line: "Downloading…")
                    model.graphicsSetupError = "The packages could not be installed."
                }
                if name == "looks" {
                    model.liveGraphics.adopt(state: GraphicsState(slug: "demo", published: nil, problems: [], scenes: [], looks: ["my-look", "night"], look: "my-look"))
                }
                if name == "behind" {
                    model.timeline = try EngineClient.decoder().decode(Timeline.self, from: Data(#"""
                        {"timebase": 30, "segments": [], "assets": {}, "sequence_format": {"width": 160, "height": 90, "fps": 30},
                         "track_layout": {"version": 1, "tracks": [], "clips": []}, "graphics_behind": true}
                        """#.utf8))
                }
                model.graphicsRun = state.map { GraphicsRun(state: $0, startedAt: Date().addingTimeInterval(-252), log: URL(fileURLWithPath: "/tmp/render.log")) }
                let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: 268, height: ["setup", "looks"].contains(name) ? 640 : 420), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                let missing = expected.filter { !host.has($0) }
                guard missing.isEmpty, !["refused", "no-graphics"].contains(name) || !host.has("Show Log"), name == "looks" || !host.has(graphicsLookNote) else {
                    print("Graphics card state \(name) is missing \(missing), or shows Show Log or a look")
                    return false
                }
                try output.map { try host.snapshot($0.appendingPathComponent("media-bin-graphics-\(name)-\(dark ? "dark" : "light").png")) }
                if name == "rendering", !(host.press("Cancel") && model.graphicsRun == nil) {
                    print("Cancel on the rendering card did not end the run")
                    return false
                }
                if name == "ready", !(host.press("Motion graphics") && host.has("Place on Timeline")) {
                    print("The ready card is hidden in a collapsed Motion graphics group")
                    return false
                }
            }
        }
        return true
    } catch { print("Graphics card check failed: \(error)"); return false }
}

@MainActor
private func screencastSwitchBinSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    do {
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for dark in [true, false] {
            let model = AppModel()
            model.mediaEntries = [sampleScreencast("ready", "ready", usage: 2), sampleScreencast("silent", "no_audio", audio: false),
                                  sampleScreencast("off", "ready", enabled: false, usage: 1), sampleScreencast("waiting", "pending")]
            let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                     size: NSSize(width: 268, height: 420), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
            defer { host.close() }
            let shown = ["AI uses ready.mp4", "AI uses silent.mp4", "AI uses off.mp4", "AI uses waiting.mp4",
                         "Used 2×", "No audio · Not used", "Off · Used 1×", "Waiting to transcribe · Not used"].filter { !host.has($0) }
            guard shown.isEmpty else {
                print("Screencast switch rows are missing: \(shown)")
                return false
            }
            try output.map { try host.snapshot($0.appendingPathComponent("media-bin-switch-\(dark ? "dark" : "light").png")) }
        }
        return true
    } catch { print("Screencast switch bin check failed: \(error)"); return false }
}

@MainActor
private func noticeSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    let suite = "graycut-notice-\(UUID())"
    let settings = AppSettings.shared
    guard let defaults = UserDefaults(suiteName: suite) else { return false }
    AppSettings.shared = AppSettings(defaults: defaults)
    AppSettings.shared.transcriptionEngine = .elevenlabs
    defer { AppSettings.shared = settings; defaults.removePersistentDomain(forName: suite) }
    func keychain(_ status: OSStatus) -> APIKeyStore { APIKeyStore(service: suite, keychain: StubKeychain(status: status)) }
    func pane(_ content: some View) -> some View {
        VStack(alignment: .leading, spacing: 18) { content }.padding(24)
            .frame(width: 580, height: 420, alignment: .topLeading)
            .background(GC.surface).buttonStyle(GCButtonStyle(variant: .sm))
    }
    let raw = "no API key for elevenlabs: pass initialize params.apiKeys['elevenlabs']"
    func missingKey(_ model: AppModel) { model.applyRunFailure(RpcError(code: -32006, message: raw), engine: .elevenlabs) }
    let keyError = "ElevenLabs needs an API key and none is stored"
    func expect(_ condition: Bool, _ message: String) throws { if !condition { throw AppError(message) } }
    do {
        for (text, title, help) in [
            ("Could not save cue: disk full", "Could not save cue", "disk full"),
            ("The editing engine stopped.", "The editing engine stopped", ""),
            ("couldn't save settings: the drive is gone", "Couldn't save settings", "the drive is gone"),
            ("demo.mp4 is 2.5 GB too big. Free some space.", "demo.mp4 is 2.5 GB too big", "Free some space."),
            ("macOS denied access. (OSStatus -25308)", "macOS denied access", "(OSStatus -25308)"),
            ("Two lines:\nfirst: one\nsecond: two", "Two lines", "first: one\nsecond: two"),
        ] {
            let parts = noticeParts(text)
            try expect(parts == (title, help), "“\(text)” became \(parts)")
        }
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for dark in [false, true] {
            func host(_ view: some View, _ model: AppModel, _ width: CGFloat, _ height: CGFloat) -> InspectorHost {
                InspectorHost(view.environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                              size: NSSize(width: width, height: height), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
            }
            func save(_ host: InspectorHost, _ name: String) throws {
                try output.map { try host.snapshot($0.appendingPathComponent("notice-\(name)-\(dark ? "dark" : "light").png")) }
            }
            let model = AppModel()
            model.inputURLs = [URL(fileURLWithPath: "/nowhere/1.mp4")]
            missingKey(model)
            let setup = host(SetupView(), model, 960, 640)
            defer { setup.close() }
            try save(setup, "setup")
            try expect(setup.has(keyError) && setup.has("Open Settings", enabled: true) && !setup.mentions("apiKeys"), "the setup screen hides the key error or its next step")
            try expect(setup.press("Open Settings") && model.showTuning && model.requestedSettingsPane == .apiKey, "Open Settings does not lead to the API key")
            let run = host(RunView().background(GC.winBg), model, 720, 420)
            defer { run.close() }
            try save(run, "run")

            let project = AppModel()
            project.errorMessage = "Could not inspect every file in this drop. Nothing was added."
            let create = host(NewProjectView(), project, 1100, 720)
            defer { create.close() }
            try save(create, "new-project")

            let bin = AppModel()
            bin.engine = EngineClient(requestHandler: { _, _ in Data("{}".utf8) })
            bin.phase = .review
            defer { bin.teardown() }
            bin.mediaEntries = [
                ("missing", "missing_key", raw),
                ("rejected", "auth_rejected", "ElevenLabs rejected the API key. Check the key is correct and still active."),
                ("a-long-screencast-name-for-the-demo", nil, "ElevenLabs is rate limiting this key or the account has no credit left. Wait a few minutes, then try again, or check the quota on the account page. (HTTP 429: too_many_concurrent_requests)"),
            ].map { id, kind, error in
                var entry = sampleScreencast(id, "failed")
                entry.errorKind = kind
                entry.error = error
                return entry
            }
            var changed = sampleScreencast("silent", "failed", audio: false)
            changed.error = "Source has changed; import it again"
            bin.mediaEntries.append(changed)
            let rows = host(MediaBinView(), bin, 268, 900)
            defer { rows.close() }
            try save(rows, "media-rows")
            try expect(rows.has("Not transcribed") && rows.has("ElevenLabs needs an API key.") && rows.has("Replace API key", enabled: true)
                       && rows.has("Not used") && !rows.mentions("apiKeys"), "a failed media row hides its error or its next step")
            try expect(rows.press("Add API key") && bin.showTuning && bin.requestedSettingsPane == .apiKey, "Add API key does not lead to the API key")
            let retry = "Retry \(bin.mediaEntries[2].asset.filename)"
            try expect(rows.has(retry, enabled: true), "another failure has no Retry")
            try expect(rows.has("Source has changed; import it again · Not used") && !rows.has("Retry silent.mp4"), "a silent changed file hides its reason")
            bin.brollRetryMediaIDs = Set(bin.mediaEntries.map(\.id))
            rows.settle()
            try save(rows, "media-rows-queued")
            try expect(rows.has("Waiting to transcribe · Not used") && !rows.has("Not transcribed") && !rows.has(retry), "a queued retry still shows the error")

            func typed() -> APIKeyEntry {
                let entry = APIKeyEntry()
                entry.draft = "fixture"
                return entry
            }
            let keyPane = host(pane(APIKeyPane(store: keychain(errSecInteractionNotAllowed), entry: typed())), model, 580, 420)
            defer { keyPane.close() }
            let denied = noticeParts(APIKeyStoreError.denied(errSecInteractionNotAllowed).description).title
            try expect(!keyPane.has(denied) && keyPane.press("Save key") && keyPane.has(denied) && model.errorMessage != nil, "a failed save shows no notice or clears the key error")
            try save(keyPane, "api-key-failed")
            let working = host(pane(APIKeyPane(store: keychain(errSecSuccess), entry: typed())), model, 580, 420)
            defer { working.close() }
            try expect(working.press("Save key") && model.errorMessage == nil, "a saved key leaves the key error")
            try save(working, "api-key-saved")
            setup.settle()
            try expect(!setup.has(keyError), "a saved key leaves the key error on the setup screen")
            try save(setup, "setup-fixed")

            var asked = 0
            let transcription = host(pane(TranscriptionPane(store: keychain(errSecItemNotFound)) { asked += 1 }), model, 580, 420)
            defer { transcription.close() }
            try save(transcription, "transcription-no-key")
            try expect(transcription.has("ElevenLabs is selected but not ready to run") && transcription.press("Add API key") && asked == 1, "the Transcription pane has no way to add the key")
            let unknown = host(pane(TranscriptionPane(store: keychain(errSecNotAvailable)) {}), model, 580, 420)
            defer { unknown.close() }
            try expect(unknown.has("ElevenLabs is selected, but macOS can’t confirm the API key") && !unknown.has("Add API key"), "an unreadable Keychain asks for a new key")

            model.applyRunFailure(AppError("The editing engine stopped.", details: "Exit status 1"), engine: .elevenlabs)
            run.settle()
            try save(run, "run-engine-stopped")
            try expect(model.errorStep == .copyDetails("Exit status 1") && run.has("The editing engine stopped") && run.has("Copy details", enabled: true) && !run.has("Open Settings"), "a stopped engine offers no details")

            let export = AppModel()
            export.exportResult = .failed("The editing engine stopped.")
            let failed = host(ExportModal(), export, 460, 240)
            defer { failed.close() }
            try save(failed, "export-failed")
            export.exportResult = .finished(written: [], notExported: [.xml: "The disk is full. Free some space and export again."])
            failed.settle()
            try save(failed, "export-missing")

            missingKey(model)
            let recovery = host(RecoverySheet().background(GC.winBg), model, 660, 460)
            defer { recovery.close() }
            try save(recovery, "recovery")
            try expect(recovery.has(keyError) && !recovery.has("Open Settings"), "a sheet offers Settings it cannot open")
            try expect(recovery.press("Dismiss") && model.errorMessage == nil && !recovery.has(keyError), "Dismiss keeps the error")
        }
        return true
    } catch { print("Notice check failed: \(error)"); return false }
}

@MainActor
private func footageMapBinSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    let running = FootageRun(mediaIDs: ["partly", "silent", "unmapped"], total: 24, done: 12, costUsd: 0.19, startedAt: Date().addingTimeInterval(-134))
    let states: [(String, FootageRun?, [String])] = [
        ("idle", nil, ["Map footage", "Add screencasts", "Mapped · Used 2×", "No audio · Mapped · Not used", "Partly mapped · Not used",
                       "Not mapped · Not used", "Off · Used 1×"]),
        ("waiting", FootageRun(mediaIDs: ["partly", "silent", "unmapped"], total: 24), ["Waiting for the editor to be free…", "Cancel"]),
        ("running", running, ["Mapping footage: 12 of 24 parts", "Cancel", "Partly mapped · Not used"]),
    ]
    do {
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for (name, run, expected) in states {
            for dark in [true, false] {
                let model = AppModel()
                var requests: [String] = []
                model.engine = EngineClient(requestHandler: { method, _ in
                    await MainActor.run { requests.append(method) }
                    return Data("{}".utf8)
                })
                model.phase = .review
                model.mediaEntries = [mappedScreencast("mapped", "mapped", done: 60, usage: 2),
                                      mappedScreencast("silent", name == "idle" ? "mapped" : "none", done: name == "idle" ? 60 : 0, readiness: "no_audio", audio: false),
                                      mappedScreencast("partly", "partial", done: 24), mappedScreencast("unmapped", "none"),
                                      mappedScreencast("off", nil, enabled: false, usage: 1)]
                model.footageRun = run
                let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: 268, height: 560), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                let missing = expected.filter { !host.has($0) }
                guard missing.isEmpty, (run == nil) != host.has("Cancel") else {
                    print("Footage map bin state \(name) is missing \(missing) or shows the wrong card")
                    return false
                }
                try output.map { try host.snapshot($0.appendingPathComponent("media-bin-map-\(name)-\(dark ? "dark" : "light").png")) }
                if name == "idle" {
                    guard host.press("Map footage"), requests == ["footage.estimate"] else {
                        print("Map footage did not ask for the estimate: \(requests)")
                        return false
                    }
                }
                if name == "running" {
                    guard host.press("Screencasts"), host.has("Mapping footage: 12 of 24 parts"), !host.has("Not mapped · Not used") else {
                        print("The mapping card is hidden in a collapsed Screencasts group")
                        return false
                    }
                    guard host.press("Cancel"), requests == ["cancel"] else {
                        print("Cancel on the mapping card did not send cancel: \(requests)")
                        return false
                    }
                }
                model.footageRun = nil
            }
        }
        return true
    } catch { print("Footage map bin check failed: \(error)"); return false }
}

@MainActor
private func recordListLookSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-record-look-\(UUID())")
    let folder = root.appendingPathComponent("videos/ponytail-caveman-rtk-codex")
    defer { try? fm.removeItem(at: root) }
    let lines = AppModel.coverageSummary(verdicts: ["motion_graphics": 12, "screencast": 62, "talking_head": 36, "weak": 34],
                                         graphics: PlanGraphics(seconds: 57.9, narrationS: 543.8, cap: 0.3),
                                         record: PlanRecord(path: "/tmp/record-this.md", items: 18, seconds: 75), cutShort: 1)
    let file = URL(fileURLWithPath: "/tmp/record-this.md")
    let cards: [(String, RecordListInfo, String)] = [
        ("folder", RecordListInfo(url: file, items: 18, seconds: 75, place: .videoFolder), "18 to record · in folder"),
        ("nothing", RecordListInfo(url: file, items: 0, seconds: 0, place: .videoFolder), "Nothing to record"),
        ("kept", RecordListInfo(url: file, items: 18, seconds: 75, place: .keptOlder), "18 to record · older kept"),
        ("project", RecordListInfo(url: file, items: 18, seconds: 75, place: .projectOnly), "18 to record · in project"),
    ]
    func planned() -> AppModel {
        let model = AppModel()
        model.phase = .review
        model.projectName = "paid0"
        model.capabilities = ["fill_screencasts": "Add talking-head takes first"]
        model.coverageStatus = lines[0]
        model.coverageStatusShorter = Array(lines.dropFirst())
        model.mediaEntries = [sampleScreencast("orca-first", "ready", usage: 7), sampleScreencast("graycut", "ready", usage: 12)]
        model.videoFolder = folder
        model.briefInfo = BriefInfo(url: URL(fileURLWithPath: "/tmp/motion-graphics-brief.md"), sceneCount: 14, place: .videoFolder)
        return model
    }
    do {
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        if let output { try fm.createDirectory(at: output, withIntermediateDirectories: true) }
        for dark in [true, false] {
            let theme = dark ? "dark" : "light"
            for (width, shown) in [(1800, lines[0]), (1440, lines[1]), (1140, lines[2]), (900, lines[3])] {
                let model = planned()
                model.recordInfo = cards[0].1
                let host = InspectorHost(ReviewView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: width, height: 640), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                try output.map { try host.snapshot($0.appendingPathComponent("plan-toolbar-\(width)-\(theme).png")) }
                guard host.has(shown), host.has("Plan Coverage"), host.has("Export") else {
                    print("The plan line at \(width) points does not read \(shown), or a toolbar button is gone")
                    return false
                }
            }
            for (name, info, line) in cards {
                let model = planned()
                model.recordInfo = info
                let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: 268, height: 420), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                try output.map { try host.snapshot($0.appendingPathComponent("media-bin-record-\(name)-\(theme).png")) }
                guard host.has("Record list"), host.has(line), host.has("Open record list"),
                      host.has("Open motion-graphics brief") else {
                    print("Record list card state \(name) is missing its title, its line \(line) or Open")
                    return false
                }
                guard host.press("Screencasts"), !host.has("Record list") else {
                    print("The record list card stays in a collapsed Screencasts group")
                    return false
                }
            }
            let none = planned()
            let host = InspectorHost(MediaBinView().environmentObject(none).environment(\.colorScheme, dark ? .dark : .light),
                                     size: NSSize(width: 268, height: 420), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
            defer { host.close() }
            guard !host.has("Record list") else { print("A record list card shows without a list"); return false }
        }
        return true
    } catch { print("Record list look check failed: \(error)"); return false }
}

@MainActor
private func briefCardLookSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    let file = URL(fileURLWithPath: "/tmp/motion-graphics-brief.md")
    let cards: [(String, BriefInfo, String, String)] = [
        ("folder", BriefInfo(url: file, sceneCount: 13, place: .videoFolder), "13 scenes · in folder",
         "13 scenes · brief and scene list in the video folder"),
        ("kept", BriefInfo(url: file, sceneCount: 13, place: .keptOlder), "13 scenes · older kept",
         "13 scenes · kept the older brief in the video folder"),
        ("project", BriefInfo(url: file, sceneCount: 13, place: .projectOnly), "13 scenes · in project",
         "13 scenes · in the project only"),
        ("old-flow", BriefInfo(url: file, sceneCount: 13, place: .oldFlow), "13 scenes · old flow",
         "13 scenes · in the project only: the video folder holds visual-plan.md, so this video stays on the old flow"),
        ("not-found", BriefInfo(url: file, sceneCount: 12, notFound: 1, recorded: true, place: .videoFolder), "12 scenes · 1 not found",
         "12 scenes · 1 planned sentence was not found in the cut · brief and scene list in the video folder"),
        ("plan-first", BriefInfo(url: file, sceneCount: 0, planned: false, place: .videoFolder), "No scenes · plan first",
         "No scenes: the coverage plan is missing or out of date. Run Plan Coverage first."),
        ("plan-terminal", BriefInfo(url: file, sceneCount: 0, planned: false, recorded: true, place: .videoFolder), "No scenes · open Plan Coverage",
         "No scenes: the coverage plan is missing or out of date. Open Plan Coverage, choose Start over and tick Plan the graphics again too."),
    ]
    let rows = ["004__RTKReachesVersion1__SceneInClaudeCodeThoseRules", "005__RTKReachesVersion1__SceneItRunsInTheBackground"].map {
        MediaEntry(id: $0, role: "motion_graphics", asset: sampleScreencast($0, "ready").asset, readiness: "ready", progress: 0,
                   available: true, usageCount: 1)
    }
    do {
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for (name, info, line, detail) in cards {
            guard info.line == line, info.detail == detail else {
                print("Brief card state \(name) reads \(info.line) / \(info.detail)")
                return false
            }
            for dark in [true, false] {
                let model = AppModel()
                model.mediaEntries = rows
                model.briefInfo = info
                let host = InspectorHost(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                         size: NSSize(width: 268, height: 420), appearance: NSAppearance(named: dark ? .darkAqua : .aqua))
                defer { host.close() }
                try output.map { try host.snapshot($0.appendingPathComponent("media-bin-brief-\(name)-\(dark ? "dark" : "light").png")) }
                guard host.has("Motion-graphics brief"), host.has(line), host.has("Open motion-graphics brief"),
                      host.has("InClaudeCodeThoseRules"), host.has("ItRunsInTheBackground") else {
                    print("Brief card state \(name) is missing its title, its line \(line), Open or a graphics row")
                    return false
                }
                guard host.press("Motion graphics"), !host.has("Motion-graphics brief") else {
                    print("The brief card stays in a collapsed Motion graphics group")
                    return false
                }
            }
        }
        return true
    } catch { print("Brief card look check failed: \(error)"); return false }
}

@MainActor
private func welcomeSelfCheck() -> Bool {
    let defaults = UserDefaults.standard
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-welcome-\(UUID())")
    let arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
    defer {
        defaults.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain)
        try? FileManager.default.removeItem(at: directory)
    }
    let projects = ["Launch Video.thegraycut", "Interview Cut.thegraycut"].map { directory.appendingPathComponent($0).path }
    for path in projects { try? FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true) }
    let missing = directory.appendingPathComponent("Deleted Project.thegraycut").path
    func seed(_ recents: [String]) {
        defaults.setVolatileDomain(arguments.merging([
            "recentProjects": recents,
            "recentProjectDates": [projects[0]: Date().timeIntervalSince1970, projects[1]: Date().timeIntervalSince1970 - 86_400],
        ]) { $1 }, forName: UserDefaults.argumentDomain)
    }
    seed([projects[0], missing, projects[1]])
    var pressed: [String] = []
    func render(_ name: String, dark: Bool = false) -> NSHostingView<WelcomeView> {
        let view = NSHostingView(rootView: WelcomeView(newProject: { pressed.append("new") },
                                                       open: { pressed.append("open") },
                                                       openRecent: { pressed.append($0) }))
        view.frame = NSRect(x: 0, y: 0, width: 700, height: 440)
        view.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        view.layoutSubtreeIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
        if let path = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"],
           let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) {
            view.cacheDisplay(in: view.bounds, to: bitmap)
            try? FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
            try? bitmap.representation(using: .png, properties: [:])?
                .write(to: URL(fileURLWithPath: path).appendingPathComponent("\(name).png"))
        }
        return view
    }
    func elements(_ view: NSView, _ name: String) -> [AnyObject] {
        var queue: [AnyObject] = view.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var found: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            let texts = [element.accessibilityLabel?(), element.accessibilityTitle?(),
                         (element as? NSObject)?.value(forKey: "accessibilityValue") as? String]
            if texts.contains(where: { $0?.hasPrefix(name) == true }) { found.append(element) }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return found
    }
    func press(_ view: NSView, _ name: String) -> Bool {
        elements(view, name).contains { $0.accessibilityPerformPress?() == true }
    }
    _ = render("welcome-snapshot-dark", dark: true)
    let full = render("welcome-snapshot")
    let shown = press(full, "New Project") && press(full, "Open…") && press(full, "Launch Video.thegraycut")
        && press(full, "Interview Cut.thegraycut") && elements(full, "Deleted Project.thegraycut").isEmpty
        && elements(full, "No recent projects").isEmpty
    seed([])
    let empty = render("welcome-empty")
    let emptyShown = !elements(empty, "No recent projects").isEmpty && !elements(empty, "New Project").isEmpty
        && elements(empty, "Launch Video.thegraycut").isEmpty
    let ok = shown && emptyShown && pressed == ["new", "open"] + projects
    if !ok { print("Welcome window pressed: \(pressed)") }
    return ok
}

@MainActor
private func feedbackLookSelfCheck() -> Bool {
    let output = ProcessInfo.processInfo.environment["GRAYCUT_REFERENCE_SCREENSHOTS"].map { URL(fileURLWithPath: $0) }
    func clip(_ id: String, _ origin: String, _ track: String, _ start: Int, _ end: Int) -> TrackClip {
        TrackClip(id: id, originId: id, originKind: origin, kind: "video", trackId: track, assetId: "take", startFrame: start,
                  durationFrames: end-start, sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: end-start, den: 30),
                  speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, linkId: nil, suppressed: false)
    }
    let model = AppModel()
    model.aiPrompt = "Tighten the intro"
    model.aiEditMode = true
    model.aiRuns = [AIRunInfo(id: "run-two", summary: "Removed two false starts and a long pause.", active: true)]
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [("v1", "Talking head"), ("v2", "Screencasts"), ("v3", "Graphics")].map {
        TimelineTrack(id: $0.0, kind: "video", name: $0.1, muted: false, gainDb: 0)
    }, clips: [clip("segment:a", "segment", "v1", 0, 300), clip("segment:b", "segment", "v1", 300, 2400),
               clip("overlay:one", "overlay", "v2", 60, 240), clip("overlay:two", "overlay", "v2", 240, 420),
               clip("overlay:mg", "overlay", "v3", 420, 600), clip("overlay:screen", "overlay", "v2", 1860, 2130)])
    model.timeline = timeline
    model.playheadS = 62
    let gone = "This moment is no longer on the timeline. It was at 1:02."
    let twice = "This footage is on the timeline more than once. It was at 1:02."
    model.feedbackNotes = [
        FeedbackNote(id: "a", text: "Cut the pause before this sentence", kind: "point", timelineStart: 62, timelineEnd: 62,
                     unresolved: nil, outcome: nil, aiEdit: true),
        FeedbackNote(id: "b", text: "This recording shows the wrong tab", kind: "clip", timelineStart: 62, timelineEnd: 71,
                     unresolved: nil, outcome: nil, aiEdit: false),
        FeedbackNote(id: "c", text: "Too slow here", kind: "point", timelineStart: nil, timelineEnd: nil, unresolved: gone,
                     outcome: nil, aiEdit: true),
        FeedbackNote(id: "d", text: "Keep only one of these", kind: "point", timelineStart: nil, timelineEnd: nil, unresolved: twice,
                     outcome: nil, aiEdit: true),
        FeedbackNote(id: "e", text: "Remove the repeated sentence", kind: "cut", timelineStart: 10, timelineEnd: 10, unresolved: nil,
                     outcome: FeedbackOutcome(status: "applied", reason: "Removed the second take of the sentence.", runId: "run-two"),
                     aiEdit: true),
    ]
    let taken = "Saved for the next AI batch. The note stays attached to this source footage after ripple edits."
    let kept = "Kept with this footage. The AI edit only changes the talking head, so it will not act on this note."
    let sheets: [(String, ReferenceTarget, String, String)] = [
        ("point", .point(at: 62, clipId: nil), "Feedback · 1:02", taken),
        ("clip", .clip("overlay:screen"), "Feedback · clip on V2 Screencasts at 1:02", kept),
        ("cut", .cut(clipId: "segment:b", edge: "in"), "Feedback · cut on V1 Talking head at 0:10", taken),
        ("clips", .range(["overlay:mg", "overlay:one", "overlay:two"]), "Feedback · 3 clips from 0:02 to 0:20", kept),
    ]
    do {
        if let output { try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true) }
        for dark in [true, false] {
            let theme = dark ? "dark" : "light", look = NSAppearance(named: dark ? .darkAqua : .aqua)
            let rows = InspectorHost(AIInspector().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light),
                                     size: NSSize(width: 400, height: 700), appearance: look)
            defer { rows.close() }
            try output.map { try rows.snapshot($0.appendingPathComponent("feedback-rows-\(theme).png")) }
            guard rows.has("3 pending"), rows.has("Run feedback (3)"), rows.has("Pending next batch"), rows.has("Not part of the AI edit"),
                  rows.has("Unresolved: " + gone), rows.has("Unresolved: " + twice),
                  rows.has("applied: Removed the second take of the sentence."), rows.has("View changes"), rows.has("Return to pending"),
                  rows.has("Go to"), rows.has("Edit"), rows.has("Move to playhead"), rows.has("Dismiss") else {
                print("The feedback rows are missing a label, a count or an action")
                return false
            }
            for (name, target, title, line) in sheets {
                let draft = FeedbackDraft(noteId: nil, target: target, revision: 0, text: "This recording shows the wrong tab")
                let sheet = InspectorHost(FeedbackSheet(draft: draft).environmentObject(model)
                                            .environment(\.colorScheme, dark ? .dark : .light).background(GC.mainBg),
                                          size: NSSize(width: 600, height: 300), appearance: look)
                defer { sheet.close() }
                try output.map { try sheet.snapshot($0.appendingPathComponent("feedback-sheet-\(name)-\(theme).png")) }
                guard sheet.has(title), sheet.has(line), sheet.has("Cancel"), sheet.has("Save note") else {
                    print("The note sheet for \(name) does not show \(title) with its small text")
                    return false
                }
            }
        }
        return true
    } catch { print("Feedback look check failed: \(error)"); return false }
}

@MainActor
private func reviewResizeSelfCheck() -> Bool {
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1440, height: 1000),
                          styleMask: .borderless, backing: .buffered, defer: false)
    window.contentView = NSHostingView(rootView: ReviewView().environmentObject(AppModel()))
    window.orderFront(nil)
    defer { window.orderOut(nil) }
    func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        window.contentView?.layoutSubtreeIfNeeded()
    }
    settle()
    var views = [window.contentView!]
    var splits: [NSSplitView] = []
    while !views.isEmpty {
        let view = views.removeFirst()
        if let split = view as? NSSplitView { splits.append(split) }
        views += view.subviews
    }
    guard splits.count == 2, splits.allSatisfy({ !$0.isVertical && $0.arrangedSubviews.count == 2 }) else {
        return false
    }
    let preview = splits[0], editor = splits[1]
    preview.setPosition(450, ofDividerAt: 0)
    settle()
    let enlarged = preview.arrangedSubviews[0].frame.height
    guard enlarged > 400, editor.bounds.height > 300 else { return false }
    preview.setPosition(200, ofDividerAt: 0)
    settle()
    guard preview.arrangedSubviews[0].frame.height < enlarged - 100 else { return false }
    preview.setPosition(0, ofDividerAt: 0)
    settle()
    guard preview.arrangedSubviews[0].frame.height >= 140 else { return false }
    preview.setPosition(preview.bounds.height, ofDividerAt: 0)
    settle()
    guard editor.arrangedSubviews.allSatisfy({ $0.frame.height > 0 }) else { return false }
    window.setContentSize(NSSize(width: 900, height: 600))
    settle()
    return preview.arrangedSubviews[0].frame.height >= 140
        && editor.arrangedSubviews.allSatisfy { $0.frame.height > 0 }
        && preview.frame.maxY <= window.contentView!.bounds.maxY + 1
}

@MainActor
final class InspectorHost {
    private let window: NSWindow

    init(window: NSWindow) { self.window = window }

    init(_ view: some View, size: NSSize? = nil, appearance: NSAppearance? = nil) {
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 2400), styleMask: .borderless, backing: .buffered, defer: false)
        if let size { window.setContentSize(size) }
        window.appearance = appearance
        window.contentView = NSHostingView(rootView: view)
        window.orderFront(nil)
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        settle()
    }

    func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        window.contentView?.layoutSubtreeIfNeeded()
    }

    func close() { window.orderOut(nil) }

    func snapshot(_ url: URL) throws {
        guard let view = window.contentView, let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
            throw AppError("Could not capture \(url.lastPathComponent)")
        }
        view.cacheDisplay(in: view.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("Could not encode \(url.lastPathComponent)") }
        try png.write(to: url)
    }

    func has(_ name: String, enabled: Bool? = nil) -> Bool {
        find { $0 == name }.contains { enabled == nil || $0.isAccessibilityEnabled?() == enabled }
    }

    func mentions(_ part: String) -> Bool { !find { $0.contains(part) }.isEmpty }

    func listHeight(_ name: String) -> CGFloat {
        find({ $0 == name }, in: listRoots()).map { $0.accessibilityFrame?().height ?? 0 }.max() ?? 0
    }

    private func listRoots() -> [AnyObject] {
        // A List hides its rows from the window's accessibility tree.
        var views = [window.contentView].compactMap { $0 }, roots: [AnyObject] = []
        while let view = views.popLast() {
            views += view.subviews
            roots += (view.accessibilityChildren() ?? []).map { $0 as AnyObject }
        }
        return roots
    }

    func press(_ name: String, inList: Bool = false) -> Bool {
        guard find({ $0 == name }, in: inList ? listRoots() : nil).contains(where: { $0.accessibilityPerformPress?() == true }) else { return false }
        settle()
        return true
    }

    private func find(_ matches: (String) -> Bool, in roots: [AnyObject]? = nil) -> [AnyObject] {
        var queue: [AnyObject] = roots ?? ([window] + window.sheets).flatMap { $0.contentView?.accessibilityChildren() ?? [] }.map { $0 as AnyObject }
        var found: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            let texts = ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].map {
                let object = element as? NSObject
                let value = object?.responds(to: Selector($0)) == true ? object?.value(forKey: $0) : nil
                return value as? String ?? (value as? NSAttributedString)?.string
            }
            if texts.contains(where: { $0.map(matches) == true }) { found.append(element) }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return found
    }
}
