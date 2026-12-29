import AppKit
import SwiftUI

struct MotionNumberField: NSViewRepresentable {
    let text: String
    let label: String
    let identifier: String
    let begin: () -> Void
    let change: (String) -> Void
    let commit: () -> Void
    let cancel: () -> Void
    let isCurrent: () -> Bool
    let cancellation: Int

    func makeNSView(context: Context) -> ScrubbableMotionField {
        let field = ScrubbableMotionField()
        field.isBordered = false
        field.isEditable = true
        field.isSelectable = true
        field.drawsBackground = false
        field.focusRingType = .none
        field.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        field.textColor = .labelColor
        field.delegate = context.coordinator
        field.setAccessibilityLabel(label)
        field.setAccessibilityIdentifier(identifier)
        field.setAccessibilityElement(true)
        return field
    }

    func updateNSView(_ field: ScrubbableMotionField, context: Context) {
        context.coordinator.control = self
        field.isEnabled = context.environment.isEnabled
        if field.stringValue != text { field.stringValue = text }
        field.begin = begin
        field.change = change
        field.commit = commit
        field.cancel = cancel
        field.isCurrent = isCurrent
        if field.cancellation != cancellation { field.cancelScrub() }
        field.cancellation = cancellation
        field.setAccessibilityLabel(label)
        field.setAccessibilityIdentifier(identifier)
        if !isCurrent() { field.cancelScrub() }
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    static func dismantleNSView(_ field: ScrubbableMotionField, coordinator: Coordinator) { field.cancelScrub() }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        var control: MotionNumberField

        init(_ control: MotionNumberField) { self.control = control }

        func controlTextDidBeginEditing(_ notification: Notification) { control.begin() }

        func controlTextDidChange(_ notification: Notification) {
            guard let field = notification.object as? NSTextField else { return }
            control.change(field.stringValue)
        }

        func controlTextDidEndEditing(_ notification: Notification) { control.commit() }

        func control(_ control: NSControl, textView: NSTextView, doCommandBy commandSelector: Selector) -> Bool {
            if commandSelector == #selector(NSResponder.cancelOperation(_:)) {
                self.control.cancel()
                control.window?.makeFirstResponder(nil)
                return true
            }
            if commandSelector == #selector(NSResponder.insertNewline(_:)) {
                self.control.commit()
                control.window?.makeFirstResponder(nil)
                return true
            }
            return false
        }
    }
}

final class ScrubbableMotionField: NSTextField {
    var begin: () -> Void = {}
    var change: (String) -> Void = { _ in }
    var commit: () -> Void = {}
    var cancel: () -> Void = {}
    var isCurrent: () -> Bool = { false }
    var cancellation = 0
    private var start: NSEvent?
    private var startValue: Double = 0
    private var dragging = false
    private var keys: Any?
    private var editingText: Bool { window?.firstResponder is NSTextView && currentEditor() === window?.firstResponder }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: editingText ? .iBeam : .resizeLeftRight)
    }

    override func becomeFirstResponder() -> Bool {
        if NSApp.currentEvent?.type == .leftMouseDown { return true }
        return super.becomeFirstResponder()
    }

    override func mouseDown(with event: NSEvent) {
        guard !editingText, let value = Double(stringValue), value.isFinite else {
            super.mouseDown(with: event)
            return
        }
        start = event
        startValue = value
        keys = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self, event.window === self.window, event.keyCode == 53 else { return event }
            self.cancelScrub()
            return nil
        }
    }

    override func mouseDragged(with event: NSEvent) {
        guard let start else { return }
        let delta = event.locationInWindow.x-start.locationInWindow.x
        guard dragging || abs(delta) >= 3 else { return }
        if !dragging { dragging = true; window?.makeFirstResponder(nil); begin() }
        guard isCurrent() else { cancelScrub(); return }
        let value = (startValue+Double(delta)*(event.modifierFlags.contains(.shift) ? 0.1 : 1)).rounded()
        stringValue = String(format: "%.0f", value)
        change(stringValue)
    }

    override func mouseUp(with event: NSEvent) {
        guard let start else { return }
        let scrubbed = dragging
        finishScrub()
        if scrubbed { commit() }
        else { NSApp.postEvent(event, atStart: true); super.mouseDown(with: start) }
    }

    override func viewWillMove(toWindow newWindow: NSWindow?) {
        if newWindow == nil { cancelScrub() }
        super.viewWillMove(toWindow: newWindow)
    }

    func cancelScrub() {
        let scrubbed = dragging
        finishScrub()
        if scrubbed { cancel() }
    }

    private func finishScrub() {
        start = nil
        dragging = false
        if let keys { NSEvent.removeMonitor(keys) }
        keys = nil
    }
}
