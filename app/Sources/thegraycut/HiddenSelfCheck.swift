import AppKit

enum HiddenSelfCheck {
    nonisolated(unsafe) fileprivate static var modifierFlags: NSEvent.ModifierFlags = []
    nonisolated(unsafe) fileprivate static var pressedButtons = 0
    nonisolated(unsafe) private static let clipboard: NSPasteboard = {
        atexit { clipboard.releaseGlobally() }
        return .withUniqueName()
    }()

    static func install() {
        func method(_ name: String, _ type: AnyClass = NSWindow.self) -> Method { class_getInstanceMethod(type, NSSelectorFromString(name))! }
        func replace(_ method: Method, _ block: Any) { method_setImplementation(method, imp_implementationWithBlock(block)) }

        let alpha = method("setAlphaValue:")
        let setAlpha = unsafeBitCast(method_getImplementation(alpha), to: (@convention(c) (NSWindow, Selector, CGFloat) -> Void).self)
        replace(alpha, { window, _ in setAlpha(window, method_getName(alpha), 0) } as @convention(block) (NSWindow, CGFloat) -> Void)

        // Raw pointers keep ARC away from the init's ownership rules.
        let create = method("initWithContentRect:styleMask:backing:defer:")
        typealias Create = @convention(c) (UnsafeRawPointer, Selector, NSRect, UInt, UInt, Bool) -> UnsafeRawPointer
        let created = unsafeBitCast(method_getImplementation(create), to: Create.self)
        replace(create, { raw, rect, style, backing, wait in
            let result = created(raw, method_getName(create), rect, style, backing, wait)
            let window = Unmanaged<NSWindow>.fromOpaque(result).takeUnretainedValue()
            window.alphaValue = 0
            window.ignoresMouseEvents = true
            return result
        } as @convention(block) (UnsafeRawPointer, NSRect, UInt, UInt, Bool) -> UnsafeRawPointer)

        replace(method("setActivationPolicy:", NSApplication.self), { _, _ in true } as @convention(block) (NSApplication, Int) -> Bool)
        for name in ["activate", "activateIgnoringOtherApps:"] {
            // AppKit gains key windows from this event; macOS never sees it.
            replace(method(name, NSApplication.self), { app in
                app.postEvent(NSEvent.otherEvent(with: .appKitDefined, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: 0, context: nil,
                                                 subtype: NSEvent.EventSubtype.applicationActivated.rawValue, data1: 0, data2: 0)!, atStart: false)
                while !app.isActive, let event = app.nextEvent(matching: .any, until: Date().addingTimeInterval(1), inMode: .default, dequeue: true) { app.sendEvent(event) }
            } as @convention(block) (NSApplication) -> Void)
        }

        replace(method("modifierFlags", object_getClass(NSEvent.self)!), { _ in modifierFlags.rawValue } as @convention(block) (AnyObject) -> UInt)
        replace(method("pressedMouseButtons", object_getClass(NSEvent.self)!), { _ in pressedButtons } as @convention(block) (AnyObject) -> Int)
        // SwiftUI skips hover while macOS hides the pointer during typing.
        if let hidden = class_getClassMethod(NSCursor.self, NSSelectorFromString("_isHidden")) {
            replace(hidden, { _ in false } as @convention(block) (AnyObject) -> Bool)
        }
        replace(method("generalPasteboard", object_getClass(NSPasteboard.self)!), { _ in clipboard } as @convention(block) (AnyObject) -> NSPasteboard)
    }
}

extension NSWindow {
    func sendTestMouse(_ type: NSEvent.EventType, x: Double, y: Double, flags: NSEvent.ModifierFlags = [], clicks: Int = 1, number: Int = 0) {
        HiddenSelfCheck.modifierFlags = flags
        HiddenSelfCheck.pressedButtons = type == .leftMouseDown || type == .leftMouseDragged ? 1 : 0
        let event = NSEvent.mouseEvent(with: type, location: NSPoint(x: x, y: contentView!.bounds.height-y), modifierFlags: flags,
            timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: windowNumber, context: nil, eventNumber: number,
            clickCount: clicks, pressure: Float(HiddenSelfCheck.pressedButtons))!
        // Tracking areas need a real pointer, so hover goes straight in.
        guard type == .mouseMoved else { return NSApp.sendEvent(event) }
        let view = contentView!.hitTest(event.locationInWindow)
        view?.mouseEntered(with: event)
        view?.mouseMoved(with: event)
    }

    func sendTestKey(_ code: CGKeyCode, flags: NSEvent.ModifierFlags = [], text: String? = nil) {
        HiddenSelfCheck.modifierFlags = flags
        for down in [true, false] {
            let typed = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)!
            typed.flags = CGEventFlags(rawValue: UInt64(flags.rawValue))
            let event = NSEvent(cgEvent: typed)!
            NSApp.sendEvent(NSEvent.keyEvent(with: event.type, location: .zero, modifierFlags: flags,
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: windowNumber, context: nil, characters: text ?? event.characters ?? "",
                charactersIgnoringModifiers: text ?? event.charactersIgnoringModifiers ?? "", isARepeat: false, keyCode: code)!)
        }
    }
}
