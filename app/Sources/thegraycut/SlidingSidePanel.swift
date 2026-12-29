import AppKit
import QuartzCore
import SwiftUI

extension AppModel.SidePanel {
    var width: CGFloat {
        switch self {
        case .chat, .ai: return 400
        case .clip: return 380
        }
    }
}

enum SidePanelSlide {
    static let duration = 0.2

    static func apply(to layer: CALayer, width: CGFloat, visible: Bool, reduceMotion: Bool) {
        let target = visible ? 0 : width
        guard reduceMotion || layer.transform.m41 != target else { return }
        let start = layer.presentation()?.transform.m41 ?? layer.transform.m41
        layer.removeAnimation(forKey: "slide")
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        layer.transform = CATransform3DMakeTranslation(target, 0, 0)
        CATransaction.commit()
        guard !reduceMotion, start != target else { return }
        let animation = CABasicAnimation(keyPath: "transform.translation.x")
        animation.fromValue = start
        animation.toValue = target
        animation.duration = duration
        animation.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
        layer.add(animation, forKey: "slide")
    }
}

struct SlidingSidePanel: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var presented: AppModel.SidePanel?

    private var requested: AppModel.SidePanel? {
        model.sidePanel == .ai && !model.aiEditMode ? nil : model.sidePanel
    }

    var body: some View {
        HStack(spacing: 0) {
            if let panel = presented {
                SidePanelSurface(model: model, panel: panel, visible: requested != nil, reduceMotion: reduceMotion)
                    .frame(width: panel.width)
                    .allowsHitTesting(requested != nil)
            }
        }
        .task(id: requested) {
            if let requested { presented = requested }
            else {
                if !reduceMotion {
                    do { try await Task.sleep(nanoseconds: UInt64(SidePanelSlide.duration * 1_000_000_000)) }
                    catch { return }
                }
                if !Task.isCancelled { presented = nil }
            }
        }
        .onChange(of: reduceMotion) { if $0 { presented = requested } }
    }
}

struct SidePanelContent: View {
    let model: AppModel
    let panel: AppModel.SidePanel

    var body: some View {
        Group {
            switch panel {
            case .ai: AIInspector()
            case .clip: ClipInspector()
            case .chat: ChatPanel(chat: model.chat)
            }
        }
        .environmentObject(model)
    }
}

private struct SidePanelSurface: NSViewRepresentable {
    let model: AppModel
    let panel: AppModel.SidePanel
    let visible: Bool
    let reduceMotion: Bool

    func makeNSView(context: Context) -> SidePanelSlideView {
        SidePanelSlideView(model: model, panel: panel)
    }

    func updateNSView(_ view: SidePanelSlideView, context: Context) {
        if !view.hasPresented {
            view.slider.layer?.transform = CATransform3DMakeTranslation(panel.width, 0, 0)
            view.hasPresented = true
        }
        if view.panel != panel {
            view.panel = panel
            view.host.rootView = SidePanelContent(model: model, panel: panel)
        }
        SidePanelSlide.apply(to: view.slider.layer!, width: panel.width, visible: visible, reduceMotion: reduceMotion)
    }
}

final class SidePanelSlideView: NSView {
    var hasPresented = false
    var panel: AppModel.SidePanel
    let host: NSHostingView<SidePanelContent>
    let slider = NSView()

    init(model: AppModel, panel: AppModel.SidePanel) {
        self.panel = panel
        host = NSHostingView(rootView: SidePanelContent(model: model, panel: panel))
        super.init(frame: NSRect(x: 0, y: 0, width: panel.width, height: 1))
        wantsLayer = true
        layer?.masksToBounds = true
        slider.frame = bounds
        slider.autoresizingMask = [.width, .height]
        slider.wantsLayer = true
        addSubview(slider)
        host.frame = slider.bounds
        host.autoresizingMask = [.width, .height]
        slider.addSubview(host)
    }

    required init?(coder: NSCoder) { nil }
}
