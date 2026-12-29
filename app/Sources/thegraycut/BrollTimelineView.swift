import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct BrollTimelineView: View {
    @EnvironmentObject var model: AppModel
    let width: Double
    let xForTime: (Double) -> Double
    let timeAtX: (Double) -> Double
    var kind = "screencast"
    @State private var dropX: Double?

    var body: some View {
        ZStack(alignment: .topLeading) {
            RoundedRectangle(cornerRadius: 5).fill(GC.track.opacity(0.6)).frame(width: width, height: 40)
                .contentShape(Rectangle())
                .onTapGesture { model.clearSelection() }
            ForEach((model.timeline?.overlays ?? []).filter { $0.kind == kind }) { clip in
                BrollClipView(clip: clip, xForTime: xForTime, timeAtX: timeAtX)
            }
            ForEach(model.brollSections) { section in
                if kind == "screencast", model.brollBusy, model.brollRunningSectionIDs.contains(section.id),
                   !["validated", "failed"].contains(model.brollProgress[section.id]?.phase ?? "") {
                    ForEach(Array(section.spokenRanges.enumerated()), id: \.offset) { _, range in
                        let rate = Double(max(model.timeline?.timebase ?? 30, 1))
                        let x = xForTime(Double(range.startFrame) / rate)
                        let end = xForTime(Double(range.endFrame) / rate)
                        Text("Planning \(section.title)…").lineLimit(1)
                            .font(.system(size: 11)).foregroundColor(GC.text2).padding(.horizontal, 8)
                            .frame(width: max(3, end - x), height: 40, alignment: .leading).clipped()
                            .background(GC.screencast.opacity(0.2))
                            .overlay(RoundedRectangle(cornerRadius: 4).stroke(GC.screencast, style: StrokeStyle(lineWidth: 1, dash: [4])))
                            .offset(x: x).allowsHitTesting(false)
                    }
                }
            }
            if model.canEditTimeline, let time = model.brollPlacementSeconds, let id = model.brollDragMediaID,
               let proposal = model.overlayPlacementProposal(mediaID: id, atSeconds: time), let entry = model.mediaEntries.first(where: { $0.id == id }), entry.role == kind {
                Text("\(entry.asset.filename)\(proposal.sectionTitle.map { " → \($0)" } ?? "") · fits \(mmss(proposal.durationSeconds))").lineLimit(1).font(.system(size: 11, weight: .semibold)).foregroundColor(GC.accent)
                    .padding(.horizontal, 8).frame(width: max(3, xForTime(proposal.endSeconds) - xForTime(proposal.startSeconds)), height: 40, alignment: .leading)
                    .background(GC.accent.opacity(0.14))
                    .overlay(RoundedRectangle(cornerRadius: 4).stroke(GC.accent, style: StrokeStyle(lineWidth: 1.5, dash: [4])))
                    .offset(x: xForTime(proposal.startSeconds)).allowsHitTesting(false)
            }
        }.frame(width: width, height: 40, alignment: .top)
            .onDrop(of: [.utf8PlainText], delegate: BrollPlacementDrop(model: model, x: $dropX, timeAtX: timeAtX, kind: kind))
    }
}

private struct BrollPlacementDrop: DropDelegate {
    let model: AppModel
    @Binding var x: Double?
    let timeAtX: (Double) -> Double
    let kind: String
    func validateDrop(info: DropInfo) -> Bool {
        model.canEditTimeline && model.mediaEntries.contains { $0.id == model.brollDragMediaID && $0.role == kind }
    }
    func dropUpdated(info: DropInfo) -> DropProposal? { x = info.location.x; model.brollPlacementSeconds = timeAtX(info.location.x); return DropProposal(operation: .copy) }
    func dropExited(info: DropInfo) { x = nil; model.brollPlacementSeconds = nil }
    func performDrop(info: DropInfo) -> Bool {
        defer { x = nil; model.brollDragMediaID = nil; model.brollPlacementSeconds = nil }
        guard validateDrop(info: info), let id = model.brollDragMediaID, model.overlayPlacementProposal(mediaID: id, atSeconds: timeAtX(info.location.x)) != nil else { return false }
        model.placeOverlay(mediaID: id, atSeconds: timeAtX(info.location.x))
        return true
    }
}

private struct BrollClipView: View {
    @EnvironmentObject var model: AppModel
    let clip: OverlayClip
    let xForTime: (Double) -> Double
    let timeAtX: (Double) -> Double
    @State private var gesture: (edge: String?, dx: Double)?
    private var x: Double { xForTime(clip.timelineStart.seconds) }
    private var width: Double { max(3, xForTime(clip.endSeconds) - x) }
    private var selected: Bool { model.brollOverlaySelection.contains(clip.id) }
    private var name: String { model.overlayName(clip) }
    private var tint: Color { clip.isGraphics ? GC.graphics : GC.screencast }

    var body: some View {
        let dx = gesture?.dx ?? 0
        let edge = gesture?.edge
        let offset = edge == "out" ? 0 : dx
        let liveWidth = max(3, width + (edge == "in" ? -dx : (edge == "out" ? dx : 0)))
        RoundedRectangle(cornerRadius: 4).fill(tint.opacity(clip.visible ? 0.8 : 0.12))
            .overlay { if !clip.visible { stripes.clipShape(RoundedRectangle(cornerRadius: 4)) } }
            .overlay { if !clip.visible { RoundedRectangle(cornerRadius: 4).strokeBorder(tint.opacity(0.55), lineWidth: 1) } }
            .overlay(alignment: .topLeading) {
                HStack(spacing: 4) {
                    if !clip.visible { Image(systemName: "eye.slash") }
                    if clip.isGraphics { Text("Graphics").opacity(0.75) }
                    Text(name).strikethrough(!clip.visible, color: GC.muted.opacity(0.7))
                }.font(.system(size: 10.5, weight: .semibold)).foregroundColor(clip.visible ? .white : GC.muted).lineLimit(1)
                    .padding(.leading, selected ? 13 : 6).padding(.trailing, 6).padding(.top, 4)
            }
            .overlay(alignment: .bottomTrailing) {
                ViewThatFits(in: .horizontal) {
                    ClipBadges(clip: clip, muted: !clip.visible).padding(.leading, 4).padding(.bottom, 4).padding(.trailing, selected ? 12 : 5)
                    EffectDots(clip: clip, muted: !clip.visible).padding(.leading, 2).padding(.bottom, 5).padding(.trailing, selected ? 10 : 3)
                    Color.clear.frame(width: 0, height: 0)
                }
            }
            .overlay(RoundedRectangle(cornerRadius: 4).stroke(selected ? GC.accent : Color.clear, lineWidth: 2))
            .overlay(alignment: .leading) { Group { if selected { handle } }.allowsHitTesting(false) }
            .overlay(alignment: .trailing) { Group { if selected { handle } }.allowsHitTesting(false) }
            .frame(width: liveWidth, height: 40).offset(x: x + offset)
            .simultaneousGesture(SpatialTapGesture().onEnded { _ in model.selectOverlay(clip, extending: NSEvent.modifierFlags.contains(.command)) })
            .highPriorityGesture(TapGesture(count: 2).onEnded { model.openClipPanel(clip) })
            .gesture(DragGesture(minimumDistance: 4)
                .onChanged { value in
                    guard model.canEditTimeline else { return }
                    model.selectOverlay(clip)
                    let edge = gesture?.edge ?? (value.startLocation.x < 8 ? "in" : (value.startLocation.x > width - 8 ? "out" : nil))
                    gesture = (edge, Double(value.translation.width))
                }
                .onEnded { value in
                    let edge = gesture?.edge
                    gesture = nil
                    guard model.canEditTimeline else { return }
                    if let edge {
                        let at = edge == "in" ? clip.timelineStart.seconds : clip.endSeconds
                        model.trimOverlay(clip, edge: edge, deltaSeconds: timeAtX(xForTime(at) + value.translation.width) - at)
                    } else { model.moveOverlay(clip, to: timeAtX(x + value.translation.width)) }
                })
            .contextMenu {
                Button("Split at playhead") { model.splitOverlay(clip, at: model.playheadS) }
                Button("Merge →") { model.mergeOverlay(clip) }.disabled(!model.canMergeOverlay(clip))
                ForEach([1.0, 1.25, 1.5, 2.0], id: \.self) { speed in Button(String(format: "%g×", speed)) { model.setOverlaySpeed(clip, speed: speed) } }
                Button("Delete") { model.selectOverlay(clip); model.deleteSelected() }
                Divider()
                Button("Properties") { model.openClipPanel(clip) }
            }.disabled(!model.canEditTimeline)
            .help("\(name) · \(String(format: "%g×", clip.speed)) · Drag to move; drag an edge to trim")
    }

    private var stripes: some View {
        Canvas { context, size in
            var x = -size.height
            while x < size.width {
                var path = Path()
                path.move(to: CGPoint(x: x, y: size.height))
                path.addLine(to: CGPoint(x: x + size.height, y: 0))
                context.stroke(path, with: .color(tint.opacity(0.14)), lineWidth: 3.5)
                x += 10
            }
        }
    }

    private var handle: some View {
        RoundedRectangle(cornerRadius: 2).fill(GC.accent).frame(width: 8)
            .overlay(HStack(spacing: 2) { Rectangle().fill(Color.white.opacity(0.8)).frame(width: 1, height: 14); Rectangle().fill(Color.white.opacity(0.8)).frame(width: 1, height: 14) })
    }
}

struct BrollPlayerSource: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject var transport: Transport

    var body: some View {
        if let source {
            HStack(spacing: 6) {
                RoundedRectangle(cornerRadius: 2).fill(source.type.color).frame(width: 7, height: 7)
                Text("\(source.code) · \(source.name)")
                    + Text(" · \(String(format: "%g×", source.speed))").fontWeight(.regular).foregroundColor(.white.opacity(0.75))
            }
            .font(.system(size: 11, weight: .semibold)).foregroundColor(.white).lineLimit(1)
            .padding(.vertical, 3).padding(.horizontal, 7)
            .background(RoundedRectangle(cornerRadius: 4).fill(Color.black.opacity(0.62)))
        }
    }

    private var source: (code: String, name: String, speed: Double, type: ClipType)? {
        if let clip = model.playingTrackClip, clip.originKind != "segment" {
            let role = model.mediaEntries.first { $0.asset.id == clip.assetId }?.role
            return (model.trackCode(clip.trackId), model.timeline?.assets[clip.assetId]?.filename ?? clip.assetId, clip.speed,
                    ClipType(clip, segment: nil, mediaRole: role))
        }
        let active = model.timeline?.overlays.filter { $0.visible && transport.playheadS >= $0.timelineStart.seconds && transport.playheadS < $0.endSeconds } ?? []
        guard model.timeline?.trackLayout == nil, let clip = active.first(where: \.isGraphics) ?? active.first else { return nil }
        return (model.trackCode(for: clip), model.overlayName(clip), clip.speed, clip.isGraphics ? .graphics : .screencast)
    }
}

extension AppModel {
    func trackCode(_ trackId: String) -> String {
        guard let tracks = timeline?.trackLayout?.tracks, let track = tracks.first(where: { $0.id == trackId }) else { return "" }
        let index = tracks.filter { $0.kind == track.kind }.firstIndex { $0.id == trackId } ?? 0
        return "\(track.kind == "audio" ? "A" : "V")\(index + 1)"
    }

    func trackCode(for overlay: OverlayClip) -> String {
        timeline?.trackLayout?.clips.first { $0.originKind == "overlay" && $0.originId == overlay.id }.map { trackCode($0.trackId) }
            ?? (overlay.isGraphics ? "V3" : "V2")
    }
}
