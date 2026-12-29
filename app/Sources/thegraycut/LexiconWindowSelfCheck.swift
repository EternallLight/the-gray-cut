import AppKit
import SwiftUI

@MainActor
func runLexiconWindowSelfCheck(evidence: String) async -> Bool {
    _ = NSApplication.shared
    let output = URL(fileURLWithPath: evidence)
    let model = AppModel()
    let data = Data(#"{"lexicon":{"Claude Code":["cloud code","clod code"],"RTK":["are tee kay"],"ElevenLabs":["eleven labs"]},"vocabulary":["Claude Code","Orca","Codex"],"transcription":{"engine":"elevenlabs","talking_head":1,"screencasts":13,"saved_talking_head":0}}"#.utf8)
    model.engine = EngineClient(requestHandler: { _, _ in data })
    model.phase = .review
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 680, height: 600),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    window.title = "Lexicon check — throwaway data"
    window.isReleasedWhenClosed = false
    window.contentView = NSHostingView(rootView: LexiconEditor().environmentObject(model))
    window.center()
    window.makeKeyAndOrderFront(nil)
    NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    defer { window.orderOut(nil); model.teardown() }
    do {
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        try await Task.sleep(nanoseconds: 500_000_000)
        func elements() -> [AnyObject] {
            var queue: [AnyObject] = window.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            var result: [AnyObject] = []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                result.append(element)
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return result
        }
        func press(_ title: String) -> Bool {
            elements().first { [ $0.accessibilityLabel?(), $0.accessibilityTitle?() ].contains(title) }?.accessibilityPerformPress?() == true
        }
        func type(_ label: String, _ text: String) throws {
            var queue = [window.contentView!]
            while !queue.isEmpty {
                let view = queue.removeFirst()
                if let field = view as? NSTextField, field.accessibilityLabel() == label {
                    guard window.makeFirstResponder(field), let editor = window.firstResponder as? NSTextView else { break }
                    editor.selectAll(nil)
                    editor.insertText(text, replacementRange: editor.selectedRange())
                    return
                }
                queue += view.subviews
            }
            throw AppError("Could not type into \(label)")
        }
        func snapshot(_ name: String) throws {
            guard let view = window.contentView else { throw AppError("Lexicon window is missing") }
            view.layoutSubtreeIfNeeded()
            guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { throw AppError("Lexicon snapshot is unavailable") }
            view.cacheDisplay(in: view.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("Lexicon PNG is unavailable") }
            try png.write(to: output.appendingPathComponent(name + ".png"))
        }
        for dark in [false, true] {
            window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            try snapshot(dark ? "lexicon-dark" : "lexicon-light")
        }
        let reprocess = elements().first { $0.accessibilityLabel?() == "Transcribe 14 files · Paid" }
        guard reprocess?.isAccessibilityEnabled?() == true,
              !elements().contains(where: { $0.accessibilityLabel?()?.hasPrefix("Save and") == true }) else {
            throw AppError("With no changes the primary button must offer to transcribe again without saving")
        }
        try type("Add a lexicon word", "Grok Bot, Cursor; orca")
        try await Task.sleep(nanoseconds: 1_500_000_000)
        let pastedLabels = elements().compactMap { $0.accessibilityLabel?() }
        guard pastedLabels.contains("Lexicon word Grok Bot"), pastedLabels.contains("Lexicon word Cursor"),
              pastedLabels.filter({ $0 == "Lexicon word Orca" }).count == 1,
              !pastedLabels.contains(where: { $0.hasPrefix("Add spoken form for") }),
              elements().contains(where: { let value: (() -> Any?)? = $0.accessibilityValue; return value?() as? String == "Added 2 · 1 already in the list" }) else {
            throw AppError("A pasted list must add one row per new word, report the skipped one, and keep focus in the add field: \(pastedLabels)")
        }
        try snapshot("lexicon-pasted-list")
        guard press("Edit word Orca") else { throw AppError("The dictionary word cannot be opened for editing") }
        try await Task.sleep(nanoseconds: 200_000_000)
        try type("Add spoken form for Orca", "orka,")
        try await Task.sleep(nanoseconds: 200_000_000)
        try snapshot("lexicon-spoken-form")
        guard press("Done") else { throw AppError("Done is missing") }
        try type("Add a lexicon word", "Ponytail")
        try await Task.sleep(nanoseconds: 200_000_000)
        guard press("Add") else { throw AppError("Add is missing") }
        try await Task.sleep(nanoseconds: 300_000_000)
        try snapshot("lexicon-dictionary-change")
        let labels = elements().compactMap { $0.accessibilityLabel?() }
        guard labels.contains("Save only"), labels.contains("Save and transcribe 14 files · Paid") else {
            throw AppError("The two save paths are missing")
        }
        print("PASS lexicon window: dictionary rows, pasted lists, reprocess with no changes, spoken forms, light and dark layouts, and paid save buttons; pictures: \(evidence)")
        return true
    } catch { print("FAIL lexicon window: \(error)"); return false }
}
