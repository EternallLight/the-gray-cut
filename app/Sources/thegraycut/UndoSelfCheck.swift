import AppKit
import SwiftUI

@MainActor
func runUndoMenuSelfCheck(showWindow: Bool) async -> Bool {
    let app = NSApplication.shared
    let delegate = AppDelegate()
    let model = AppModel()
    delegate.model = model
    defer { model.teardown() }
    let previous = app.mainMenu
    let menu = makeMainMenu(delegate: delegate)
    app.mainMenu = menu
    defer { app.mainMenu = previous }
    guard let edit = menu.items.compactMap(\.submenu).first(where: { $0.title == "Edit" }),
          let undo = edit.item(withTitle: "Undo"), let redo = edit.item(withTitle: "Redo") else {
        print("FAIL  Edit menu has no Undo and Redo key equivalents")
        return false
    }
    func check(_ value: Bool, _ message: String) throws {
        if !value { throw AppError(message) }
    }
    do {
        try check(undo.keyEquivalent == "z" && undo.keyEquivalentModifierMask == .command
                  && redo.keyEquivalent == "Z" && redo.keyEquivalentModifierMask == [.command, .shift], "Wrong Undo or Redo keys")
        try check(undo.target === delegate && redo.target === delegate, "History menu actions bypass the delegate")
        try check(!delegate.validateMenuItem(undo) && !delegate.validateMenuItem(redo), "History is enabled without an editor")
        guard showWindow else {
            print("PASS  Undo and Redo menu wiring and disabled state without a window")
            return true
        }
        var window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 500, height: 300),
                              styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        delegate.window = window
        app.setActivationPolicy(.regular)
        app.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        try await Task.sleep(nanoseconds: 100_000_000)
        defer { window.close() }
        model.phase = .review
        model.canUndo = true
        model.canRedo = true
        var history: [String] = []
        model.engine = EngineClient(requestHandler: { method, _ in
            history.append(method)
            throw AppError("History request recorded")
        })
        let shortcuts = ShortcutKeys.Coordinator(model: model)
        func key(_ redo: Bool = false) -> NSEvent {
            NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: redo ? [.command, .shift] : .command,
                            timestamp: 0, windowNumber: window.windowNumber, context: nil,
                            characters: redo ? "Z" : "z", charactersIgnoringModifiers: redo ? "Z" : "z",
                            isARepeat: false, keyCode: 6)!
        }
        func press(_ redo: Bool = false) throws {
            let event = key(redo)
            try check(shortcuts.handle(event, in: window) === event, "The key monitor also handled history")
            edit.update()
            try check(menu.performKeyEquivalent(with: event), "The main menu did not handle the key equivalent")
        }
        func recordEdit(_ box: NSTextView, _ action: () -> Void) {
            let manager = box.undoManager!
            let groupsByEvent = manager.groupsByEvent
            manager.groupsByEvent = false
            manager.beginUndoGrouping()
            action()
            box.breakUndoCoalescing()
            manager.endUndoGrouping()
            manager.groupsByEvent = groupsByEvent
        }
        for box in [ChatTextView(frame: .zero), NSTextView(frame: .zero)] {
            box.allowsUndo = true
            window.contentView = box
            try check(window.makeFirstResponder(box), "Text did not take focus")
            box.undoManager?.removeAllActions()
            recordEdit(box) { box.insertText("first", replacementRange: box.selectedRange()) }
            recordEdit(box) { box.insertText(" second", replacementRange: box.selectedRange()) }
            try check(app.keyWindow === window, "The text window is not key")
            try check(box.undoManager?.canUndo == true, "Typing created no text history")
            try check(delegate.validateMenuItem(undo) && !delegate.validateMenuItem(redo), "Text history has the wrong enabled state")
            try press()
            try check(box.string == "first", "One Undo did not undo exactly one typing group: \(box.string)")
            try check(delegate.validateMenuItem(redo), "Text Redo is disabled")
            try press(true)
            try check(box.string == "first second", "Text Redo failed")
            box.setSelectedRange(NSRange(location: 5, length: 7))
            recordEdit(box) { box.cut(nil) }
            try press()
            try check(box.string == "first second", "Undo did not restore cut text")
            box.breakUndoCoalescing()
            box.setSelectedRange(NSRange(location: 0, length: box.string.utf16.count))
            recordEdit(box) { box.paste(nil) }
            try press()
            try check(box.string == "first second", "Undo did not restore pasted-over text")
            try check(history.isEmpty && model.editRevision == 0, "Text history moved timeline history")
        }
        var fieldText = ""
        let host = NSHostingView(rootView: TextField("Filter", text: Binding(get: { fieldText }, set: { fieldText = $0 })))
        window.close()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 500, height: 300),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        delegate.window = window
        window.contentView = host
        window.makeKeyAndOrderFront(nil)
        try await Task.sleep(nanoseconds: 50_000_000)
        host.layoutSubtreeIfNeeded()
        func findField(_ view: NSView) -> NSTextField? {
            (view as? NSTextField) ?? view.subviews.compactMap(findField).first
        }
        guard let field = findField(host) else { throw AppError("The SwiftUI field was not mounted") }
        try check(window.makeFirstResponder(field), "The field did not take focus")
        guard let editor = field.currentEditor() as? NSTextView else { throw AppError("No field editor") }
        try check(editor.allowsUndo, "The SwiftUI field does not allow Undo")
        editor.undoManager?.removeAllActions()
        editor.insertText("x", replacementRange: editor.selectedRange())
        editor.breakUndoCoalescing()
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(editor.string == "x" && field.stringValue == "x" && fieldText == "x", "The field did not keep typing: editor=\(editor.string), field=\(field.stringValue), binding=\(fieldText)")
        try press()
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(editor.string.isEmpty && history.isEmpty, "Field Undo did not stay in its text history")
        try press(true)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(editor.string == "x", "Field Redo failed: \(editor.string)")
        try check(window.makeFirstResponder(nil) && !(window.firstResponder is NSTextView), "The field did not release focus")
        try check(delegate.validateMenuItem(undo) && delegate.validateMenuItem(redo), "Timeline history is disabled")
        try press()
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(history == ["edits.undo"] && field.stringValue == "x" && fieldText == "x", "Timeline Undo ran twice or changed text")
        try press(true)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(history == ["edits.undo", "edits.redo"] && field.stringValue == "x" && fieldText == "x", "Timeline Redo ran twice or changed text")
        model.canUndo = false
        model.canRedo = false
        try check(!delegate.validateMenuItem(undo) && !delegate.validateMenuItem(redo), "Empty timeline history stays enabled")
        model.canUndo = true
        model.aiBusy = true
        try check(!delegate.validateMenuItem(undo), "Busy timeline Undo stays enabled")
        print("PASS  Main-menu keys undo and redo chat, text, field, cut, paste and timeline history exactly once")
        return true
    } catch {
        print("FAIL  \(error)")
        return false
    }
}
