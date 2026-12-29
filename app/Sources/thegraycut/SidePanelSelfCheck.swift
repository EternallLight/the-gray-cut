import AppKit
import QuartzCore
import SwiftUI

@MainActor
func runSidePanelStateSelfCheck() -> Bool {
    do {
        func check(_ value: Bool, _ message: String) throws {
            if !value { throw AppError(message) }
        }
        for panel in [AppModel.SidePanel.chat, .clip, .ai] {
            let layer = CALayer()
            layer.bounds = CGRect(x: 0, y: 0, width: panel.width, height: 600)
            layer.transform = CATransform3DMakeTranslation(panel.width, 0, 0)
            let bounds = layer.bounds
            SidePanelSlide.apply(to: layer, width: panel.width, visible: true, reduceMotion: false)
            guard let opening = layer.animation(forKey: "slide") as? CABasicAnimation else { throw AppError("Opening has no slide") }
            try check(opening.duration == 0.2 && (opening.fromValue as? CGFloat) == panel.width
                      && (opening.toValue as? CGFloat) == 0 && layer.bounds == bounds, "Opening changes layout or has the wrong slide")
            let marker = CABasicAnimation(keyPath: "transform.translation.x")
            marker.beginTime = 123
            layer.add(marker, forKey: "slide")
            SidePanelSlide.apply(to: layer, width: panel.width, visible: true, reduceMotion: false)
            try check(layer.animation(forKey: "slide")?.beginTime == 123, "An unrelated model update restarts the slide")
            layer.removeAllAnimations()
            SidePanelSlide.apply(to: layer, width: panel.width, visible: false, reduceMotion: false)
            guard let closing = layer.animation(forKey: "slide") as? CABasicAnimation else { throw AppError("Closing has no slide") }
            try check(closing.duration == 0.2 && (closing.fromValue as? CGFloat) == 0
                      && (closing.toValue as? CGFloat) == panel.width && layer.bounds == bounds, "Closing changes layout or has the wrong slide")
            SidePanelSlide.apply(to: layer, width: panel.width, visible: true, reduceMotion: true)
            try check(layer.animation(forKey: "slide") == nil && layer.transform.m41 == 0, "Reduce Motion still slides open")
            SidePanelSlide.apply(to: layer, width: panel.width, visible: false, reduceMotion: true)
            try check(layer.animation(forKey: "slide") == nil && layer.transform.m41 == panel.width, "Reduce Motion still slides closed")
            layer.transform = CATransform3DIdentity
            SidePanelSlide.apply(to: layer, width: 344, visible: true, reduceMotion: false)
            try check(layer.animation(forKey: "slide") == nil, "Switching panels starts a second slide")
        }
        let model = AppModel()
        defer { model.teardown() }
        model.sidePanel = nil
        model.openChat()
        guard model.sidePanel == .chat && model.chat.focusRequested else { throw AppError("Chat no longer opens with focus") }
        model.toggleSidePanel(.clip)
        guard model.sidePanel == .clip else { throw AppError("Switching panels failed") }
        model.toggleSidePanel(.clip)
        guard model.sidePanel == nil else { throw AppError("Closing a panel failed") }
        print("PASS  All side panels slide in and out for 0.2 s without changing bounds; switches and Reduce Motion do not slide")
        return true
    } catch {
        print("FAIL  \(error)")
        return false
    }
}

@MainActor
func runSidePanelSelfCheck() async -> Bool {
    _ = NSApplication.shared
    let model = AppModel()
    defer { model.teardown() }
    model.phase = .review
    model.sidePanel = nil
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0)], clips: [])
    model.timeline = timeline
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1500, height: 900),
                          styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    let reduceMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
    let host = NSHostingView(rootView: ReviewView().environmentObject(model))
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    defer { window.close() }
    func surface(_ view: NSView) -> SidePanelSlideView? {
        (view as? SidePanelSlideView) ?? view.subviews.compactMap(surface).first
    }
    func settle() async throws {
        try await Task.sleep(nanoseconds: 350_000_000)
        host.layoutSubtreeIfNeeded()
    }
    do {
        try await settle()
        for panel in [AppModel.SidePanel.chat, .clip] {
            if panel == .chat { model.openChat() } else { model.toggleSidePanel(panel) }
            try await Task.sleep(nanoseconds: 50_000_000)
            host.layoutSubtreeIfNeeded()
            guard let pane = surface(host) else { throw AppError("The requested \(panel) panel was not mounted") }
            guard pane.panel == panel, pane.frame.width == panel.width,
                  (pane.slider.layer?.animation(forKey: "slide") != nil) == !reduceMotion else { throw AppError("Wrong opening motion for \(panel)") }
            let width = pane.frame.width
            try await Task.sleep(nanoseconds: 20_000_000)
            host.layoutSubtreeIfNeeded()
            #if DEBUG
            let bodies = FlexibleTimelineView.benchBodyEvaluations
            #endif
            for _ in 0..<6 {
                try await Task.sleep(nanoseconds: 15_000_000)
                host.layoutSubtreeIfNeeded()
                guard pane.frame.width == width else { throw AppError("Panel width changes during a slide") }
                #if DEBUG
                guard FlexibleTimelineView.benchBodyEvaluations == bodies else { throw AppError("The timeline re-renders during a slide") }
                #endif
            }
            try await settle()
            let replacement: AppModel.SidePanel = panel == .clip ? .chat : .clip
            model.toggleSidePanel(replacement)
            try await Task.sleep(nanoseconds: 50_000_000)
            guard let switched = surface(host), switched.panel == replacement,
                  switched.slider.layer?.animation(forKey: "slide") == nil else { throw AppError("Switching panels plays a second slide") }
            model.sidePanel = nil
            try await Task.sleep(nanoseconds: 50_000_000)
            if reduceMotion {
                guard surface(host) == nil else { throw AppError("Reduce Motion waits for a closing slide") }
            } else {
                guard let closing = surface(host), closing.slider.layer?.animation(forKey: "slide") != nil else { throw AppError("No closing slide") }
                let closingWidth = closing.frame.width
                #if DEBUG
                let closingBodies = FlexibleTimelineView.benchBodyEvaluations
                #endif
                for _ in 0..<6 {
                    try await Task.sleep(nanoseconds: 20_000_000)
                    host.layoutSubtreeIfNeeded()
                    guard closing.frame.width == closingWidth else { throw AppError("Panel width changes during closing") }
                    #if DEBUG
                    guard FlexibleTimelineView.benchBodyEvaluations == closingBodies else { throw AppError("The timeline re-renders during closing") }
                    #endif
                }
            }
            try await settle()
            guard surface(host) == nil else { throw AppError("The closed panel still takes space") }
        }
        model.openChat()
        try await Task.sleep(nanoseconds: 50_000_000)
        model.sidePanel = nil
        try await Task.sleep(nanoseconds: 50_000_000)
        model.openChat()
        try await settle()
        guard surface(host)?.panel == .chat else { throw AppError("A cancelled close removes the reopened panel") }
        print("PASS  Real editor opens, switches and closes panels; the timeline stays still during slides; Reduce Motion=\(reduceMotion)")
        return true
    } catch {
        print("FAIL  \(error)")
        return false
    }
}
