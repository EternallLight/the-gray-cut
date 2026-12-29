import AppKit
import SwiftUI
import UniformTypeIdentifiers

@MainActor
func runDictionarySelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-dictionary-\(UUID())")
    let recents = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer {
        try? fm.removeItem(at: root)
        UserDefaults.standard.set(recents, forKey: "recentProjects")
        UserDefaults.standard.set(dates, forKey: "recentProjectDates")
    }
    do {
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        let source = root.appendingPathComponent("script.md")
        try "Claude Code.".write(to: source, atomically: true, encoding: .utf8)
        let take = root.appendingPathComponent("1.mp4")
        try Data().write(to: take)
        guard AppModel.vocabularyTerms("  - \"Claude Code\"; • OpenSpec\t1. TypeScript\n2) MCP, claude code, “Gray Cut” ")
                == ["Claude Code", "OpenSpec", "TypeScript", "MCP", "Gray Cut"],
              AppModel.vocabularyTerms("---, - , 3. , \"\", ;\t\r\n") == ["---"] else {
            throw AppError("dictionary parser differs from engine fixtures")
        }
        let roundTrips = ["1. 2. Claude", "- -", "\"- Claude\"", "1. '2. Claude'", "-''", "• • OpenSpec", "1. \"\"", "---", "5) - MCP"]
        let expected = [["Claude"], [], ["Claude"], ["Claude"], [], ["OpenSpec"], [], ["---"], ["MCP"]]
        for (raw, wanted) in zip(roundTrips, expected) {
            let terms = AppModel.vocabularyTerms(raw)
            guard terms == wanted, AppModel.vocabularyTerms(terms.joined(separator: ", ")) == terms else {
                throw AppError("dictionary normalization changed a saved term")
            }
            let draft = AppModel()
            draft.addVocabulary(raw)
            let before = draft.vocabularyText
            draft.commitVocabularyDraft()
            guard draft.vocabularyText == before else { throw AppError("empty draft commit changed saved terms") }
        }
        for scripted in [false, true] {
            let model = AppModel()
            model.inputURLs = [take]
            model.scriptURL = scripted ? source : nil
            model.vocabularyText = "Claude Code"
            model.vocabularyDraft = "OpenSpec"
            let dir = root.appendingPathComponent("\(scripted).thegraycut")
            model.newProject(at: dir)
            let (bundle, meta) = try ProjectBundle.open(dir)
            guard meta.vocabulary == "Claude Code, OpenSpec", model.vocabularyDraft.isEmpty else {
                throw AppError("Create lost an uncommitted dictionary term")
            }
            let reopened = AppModel()
            reopened.adopt(bundle, meta)
            guard reopened.vocabularyText == "Claude Code, OpenSpec" else { throw AppError("reopen lost dictionary") }
            reopened.vocabularyText = "Changed"
            try reopened.rememberVocabulary(reopened.vocabularyHints)
            guard try bundle.read().vocabulary == "Changed" else { throw AppError("setup edit did not persist") }
            let capture = DictionaryOpenCapture()
            let opened = AppModel()
            opened.engineFactory = { EngineClient(requestHandler: { method, params in try await capture.call(method, params) }) }
            opened.openProject(at: dir)
            let deadline = Date().addingTimeInterval(3)
            while capture.params == nil, Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            guard capture.params?["vocabulary"] as? String == "Changed",
                  (capture.params?["script"] != nil) == scripted else { throw AppError("reopen did not send the dictionary and script mode") }
            opened.teardown()
            try fm.removeItem(at: bundle.metaPath)
            try fm.createDirectory(at: bundle.metaPath, withIntermediateDirectories: true)
            reopened.inputURLs = [take]
            reopened.vocabularyDraft = "Final"
            reopened.run()
            guard reopened.phase == .setup, reopened.engine == nil,
                  reopened.errorMessage?.contains("Could not save the dictionary") == true else {
                throw AppError("dictionary persistence failure started a run")
            }
        }
        let long = AppModel()
        let list = (0..<5000).map { "Term \($0)" }.joined(separator: ";")
        let result = long.addVocabulary(list + ";term 1;TERM 2")
        guard result.added == 5000, result.duplicates == 2, long.vocabularyCount == 5000 else {
            throw AppError("large dictionary import lost terms or duplicate feedback")
        }
        let dictionary = root.appendingPathComponent("dictionary.txt")
        try "- Claude Code\n• OpenSpec".write(to: dictionary, atomically: true, encoding: .utf8)
        guard try AppModel.vocabularyTerms(AppModel.readVocabularyFile(dictionary)) == ["Claude Code", "OpenSpec"] else {
            throw AppError("dictionary text import differs from pasted terms")
        }
        try Data(repeating: 65, count: 2 * 1024 * 1024 + 1).write(to: dictionary)
        do {
            _ = try AppModel.readVocabularyFile(dictionary)
            throw AppError("oversized dictionary was accepted")
        } catch let error as AppError where error.message.contains("under 2 MB") {}
        try checkDictionaryImports(root: root, take: take)
        let model = AppModel()
        model.newProjectMedia.add([take, source], destination: nil)
        model.newProjectMedia.selection = [take]
        model.synchronizeNewProjectMedia()
        model.vocabularyText = "Claude Code, OpenSpec"
        let host = DictionaryHost(model)
        defer { host.close() }
        guard host.focusInput() else { throw AppError("dictionary input cannot receive focus") }
        guard NSApp.isActive, host.window.isKeyWindow else {
            print("dictionary native UI checks skipped: this session cannot focus the test window")
            return true
        }
        host.key(51, "\u{7f}")
        host.key(51, "\u{7f}")
        guard model.vocabularyHints == "Claude Code", model.newProjectMedia.talkingHead == [take],
              model.newProjectMedia.selection == [take] else { throw AppError("dictionary Backspace removed media or failed to remove the chip") }
        host.key(36, "\r")
        guard model.vocabularyText.isEmpty, model.vocabularyDraft == "Claude Code" else {
            throw AppError("Return did not return the chip to the draft")
        }
        guard host.paste("Claude Code;OpenSpec\nMCP, claude code") else { throw AppError("dictionary input cannot paste") }
        guard model.vocabularyHints == "Claude Code, OpenSpec, MCP", model.vocabularyDraft.isEmpty else {
            throw AppError("pasted dictionary list did not commit")
        }
        guard host.press("Dictionary term OpenSpec") else { throw AppError("dictionary chip cannot receive focus") }
        host.key(123, "")
        host.key(117, "")
        guard model.vocabularyHints == "OpenSpec, MCP" else { throw AppError("left arrow or forward Delete failed") }
        host.key(124, "")
        host.key(36, "\r")
        guard model.vocabularyHints == "OpenSpec", model.vocabularyDraft == "MCP" else { throw AppError("right arrow or chip Return failed") }
        guard host.press("Clear dictionary"), model.vocabularyHints.isEmpty else { throw AppError("Clear did not empty dictionary") }
        model.vocabularyText = (0..<24).map { "Term \($0)" }.joined(separator: ", ")
        host.settle()
        guard host.press("Show all 24"), host.press("Clear dictionary"), model.vocabularyHints.isEmpty,
              host.press("Show less") else { throw AppError("expanded dictionary cannot collapse after Clear") }
        if let path = ProcessInfo.processInfo.environment["GRAYCUT_DICTIONARY_SCREENSHOTS"] {
            try host.snapshots(at: URL(fileURLWithPath: path))
        }
        print("dictionary passed: shared parsing, final draft, scripted/script-free save/reopen, failed save, bounded import, native keyboard/media safety, Clear, long lists")
        return true
    } catch {
        print("FAIL dictionary: \(error)")
        return false
    }
}

@MainActor
private func checkDictionaryImports(root: URL, take: URL) throws {
    let file = root.appendingPathComponent("dropped-dictionary.md")
    try "- Claude Code\n• OpenSpec".write(to: file, atomically: true, encoding: .utf8)
    let model = AppModel()
    let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Imported.thegraycut"), scriptSource: nil, inputs: [take])
    model.adopt(bundle, meta)
    model.inputURLs = [take]
    model.vocabularyDraft = "Pending term"
    var results = 0, failures = 0
    func receive(_ result: Result<(added: Int, duplicates: Int, duplicate: String?), Error>) {
        switch result {
        case .success: results += 1
        case .failure: failures += 1
        }
    }
    func until(_ condition: () -> Bool) throws {
        let deadline = Date().addingTimeInterval(3)
        while !condition() {
            guard Date() < deadline else { throw AppError("dictionary provider timed out") }
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
    }
    let provider = NSItemProvider(item: file as NSURL, typeIdentifier: UTType.fileURL.identifier)
    model.importDictionaryFiles([provider], receive: receive)
    guard model.dictionaryImports == 1 else { throw AppError("dictionary drop did not claim ownership synchronously") }
    let blocked = root.appendingPathComponent("Blocked.thegraycut")
    model.newProject(at: blocked)
    model.run()
    guard model.engine == nil, model.phase == .setup, !FileManager.default.fileExists(atPath: blocked.path) else {
        throw AppError("Create or Run started while dictionary import was pending")
    }
    try until { model.dictionaryImports == 0 }
    guard results == 1, failures == 0, model.vocabularyHints == "Pending term, Claude Code, OpenSpec",
          model.vocabularyDraft.isEmpty else { throw AppError("actual file provider lost dictionary terms or the typed draft") }
    let first = DictionaryProviderGate(), second = DictionaryProviderGate()
    model.importDictionaryFiles([first.provider], receive: receive)
    model.importDictionaryFiles([second.provider], receive: receive)
    guard model.dictionaryImports == 2 else { throw AppError("overlapping dictionary imports were not both claimed") }
    try until { first.completion != nil && second.completion != nil }
    first.finish(file)
    try until { model.dictionaryImports == 1 }
    second.completion?(nil, AppError("fixture provider failure"))
    try until { model.dictionaryImports == 0 }
    guard results == 2, failures == 1 else { throw AppError("dictionary import did not release after failure") }
    let old = DictionaryProviderGate()
    let oldTask = model.importDictionaryFiles([old.provider], receive: receive)
    try until { old.completion != nil }
    model.resetToSetup()
    guard model.dictionaryImports == 0 else { throw AppError("project reset kept old dictionary import ownership") }
    let current = DictionaryProviderGate()
    model.importDictionaryFiles([current.provider], receive: receive)
    try until { current.completion != nil }
    var oldFinished = false
    Task { await oldTask.value; oldFinished = true }
    old.finish(file)
    try until { oldFinished }
    guard model.dictionaryImports == 1, model.vocabularyHints.isEmpty, results == 2 else {
        throw AppError("old dictionary import mutated the new project or released its import")
    }
    current.finish(file)
    try until { model.dictionaryImports == 0 }
    guard model.vocabularyHints == "Claude Code, OpenSpec", results == 3 else { throw AppError("new project dictionary import was lost") }
    let cancelled = DictionaryProviderGate()
    let cancelledTask = model.importDictionaryFiles([cancelled.provider], receive: receive)
    try until { cancelled.completion != nil }
    cancelledTask.cancel()
    cancelled.finish(file)
    try until { model.dictionaryImports == 0 }
    guard results == 3, failures == 1 else { throw AppError("cancelled dictionary import published terms") }
}

@MainActor
private final class DictionaryProviderGate {
    let provider = NSItemProvider()
    var completion: ((Data?, Error?) -> Void)?
    init() {
        provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
            Task { @MainActor in self.completion = completion }
            return nil
        }
    }
    func finish(_ url: URL) {
        completion?(url.dataRepresentation, nil)
        completion = nil
    }
}

@MainActor
private final class DictionaryOpenCapture {
    var params: [String: Any]?
    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        if method == "initialize" {
            return try JSONSerialization.data(withJSONObject: [
                "engine": ["selected": "local", "available": ["local"], "ready": true,
                           "missing": [], "message": "", "requires_model": false, "requires_api_key": false],
                "tools": ["ffmpeg": "fixture", "ffprobe": "fixture"]])
        }
        if method == "project.open" { self.params = params }
        throw AppError("Dictionary reopen capture complete")
    }
}

@MainActor
private final class DictionaryHost {
    let model: AppModel
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 820),
                          styleMask: [.titled, .resizable], backing: .buffered, defer: false)
    init(_ model: AppModel) {
        self.model = model
        window.contentView = NSHostingView(rootView: NewProjectView().environmentObject(model))
        window.makeKeyAndOrderFront(nil)
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        settle()
    }
    func close() { window.orderOut(nil) }
    func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.15))
        window.contentView?.layoutSubtreeIfNeeded()
    }
    func focusInput() -> Bool {
        var queue = [window.contentView!]
        while !queue.isEmpty {
            let view = queue.removeFirst()
            if let field = view as? NSTextField, (field.accessibilityLabel() == "Add dictionary term" || field.placeholderString == "Add a term…" || field.placeholderString == "Type a term, or paste a list…") {
                let focused = window.makeFirstResponder(field)
                field.selectText(nil)
                settle()
                return focused
            }
            queue += view.subviews
        }
        return false
    }
    func paste(_ text: String) -> Bool {
        guard focusInput(), let editor = window.firstResponder as? NSTextView else { return false }
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        pasteboard.setString(text, forType: .string)
        editor.selectAll(nil)
        editor.paste(nil)
        settle()
        return true
    }
    func key(_ code: UInt16, _ characters: String) {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                    windowNumber: window.windowNumber, context: nil, characters: characters,
                                    charactersIgnoringModifiers: characters, isARepeat: false, keyCode: code)!
        NSApp.postEvent(event, atStart: false)
        while let next = NSApp.nextEvent(matching: .keyDown, until: Date().addingTimeInterval(0.02), inMode: .default, dequeue: true) {
            NSApp.sendEvent(next)
        }
        settle()
    }
    func press(_ name: String) -> Bool {
        var queue: [AnyObject] = window.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            if [element.accessibilityLabel?(), element.accessibilityTitle?()].contains(name), element.accessibilityPerformPress?() == true {
                settle()
                return true
            }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return false
    }
    func snapshots(at output: URL) throws {
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        model.vocabularyText = "Claude, Claude Code, OpenSpec, Spec Kit, MCP, TypeScript"
        for dark in [false, true] {
            for compact in [false, true] {
                window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                window.setContentSize(NSSize(width: compact ? 960 : 1360, height: compact ? 640 : 820))
                window.contentView = NSHostingView(rootView: NewProjectView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light))
                settle()
                guard let view = window.contentView, let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
                    throw AppError("dictionary native snapshot unavailable")
                }
                view.cacheDisplay(in: view.bounds, to: bitmap)
                guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("dictionary PNG unavailable") }
                try png.write(to: output.appendingPathComponent("dictionary-\(compact ? "compact" : "normal")-\(dark ? "dark" : "light").png"))
            }
        }
    }
}
