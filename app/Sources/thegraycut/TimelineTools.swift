import AppKit
import SwiftUI

enum TrackSelectionDirection: Equatable {
    case forward, backward
}

enum TimelineTool: Equatable {
    case selection, trackSelect(TrackSelectionDirection), rateStretch, razor

    var key: String {
        switch self {
        case .selection: "V"
        case .trackSelect: "A"
        case .rateStretch: "R"
        case .razor: "C"
        }
    }

    var name: String {
        switch self {
        case .selection: "Selection"
        case .trackSelect(.forward): "Track Select Forward"
        case .trackSelect(.backward): "Track Select Backward"
        case .rateStretch: "Rate Stretch"
        case .razor: "Razor"
        }
    }

    var hint: String {
        switch self {
        case .selection: "Click to select · Shift-click to add · drag edges to trim"
        case .trackSelect: "A forward · Shift-A backward · all unlocked tracks · Shift-click one track · drag to slide"
        case .rateStretch: "Drag the right edge to change speed, keeping the same source content"
        case .razor: "Click to split · Shift-click splits every unlocked track · Command-K at playhead"
        }
    }

    var cursor: NSCursor {
        switch self {
        case .selection: .arrow
        case .trackSelect: .pointingHand
        case .rateStretch: .resizeLeftRight
        case .razor: .crosshair
        }
    }
}

extension TrackLayout {
    func slideLimits(for group: [TrackClip]) -> ClosedRange<Int> {
        let ids = Set(group.map(\.id))
        var lower = -(group.map(\.startFrame).min() ?? 0), upper = Int.max
        for clip in group {
            let end = clip.startFrame+clip.durationFrames
            for fixed in clips where !ids.contains(fixed.id) && fixed.trackId == clip.trackId {
                if fixed.startFrame >= end { upper = min(upper, fixed.startFrame-end) }
                else if fixed.startFrame+fixed.durationFrames <= clip.startFrame {
                    lower = max(lower, fixed.startFrame+fixed.durationFrames-clip.startFrame)
                }
            }
        }
        return lower...upper
    }
}

extension AppModel {
    func chooseTimelineTool(_ tool: TimelineTool) {
        cancelTimelineGesture()
        timelineTool = tool
        NSCursor.arrow.set()
    }

    @discardableResult
    func selectTrackGroup(on track: String, at frame: Int, direction: TrackSelectionDirection, allTracks: Bool) -> Bool {
        guard let layout = timeline?.trackLayout else { return false }
        let unlocked = Set(layout.tracks.filter { !$0.locked }.map(\.id))
        let ids = Set(layout.clips.filter {
            unlocked.contains($0.trackId) && (allTracks || $0.trackId == track)
                && (direction == .forward ? $0.startFrame+$0.durationFrames > frame : $0.startFrame < frame)
        }.map(\.id))
        let closure = layout.linkedClipIDs(ids)
        let locked = layout.tracks.first { lane in lane.locked && layout.clips.contains { closure.contains($0.id) && $0.trackId == lane.id } }
        if let locked {
            toast = Toast(kind: .error, title: "Can't slide a locked linked component", detail: lockMessage(locked))
            return false
        }
        setClipSelection(ids)
        return !ids.isEmpty
    }

    func razor(_ clip: TrackClip, at frame: Int, allTracks: Bool) {
        guard canEditTimeline, let layout = timeline?.trackLayout else { return }
        let candidates = allTracks ? layout.clips : layout.clips.filter { layout.linkedClipIDs([clip.id]).contains($0.id) }
        let locked = Set(layout.tracks.filter(\.locked).map(\.id))
        let blocked = Set(layout.clips.filter { locked.contains($0.trackId) }.flatMap { layout.linkedClipIDs([$0.id]) })
        let ids = candidates.filter { !blocked.contains($0.id) && $0.startFrame < frame && frame < $0.startFrame+$0.durationFrames }.map(\.id).sorted()
        guard !ids.isEmpty else {
            if !allTracks, blocked.contains(clip.id) { toast = Toast(kind: .error, title: "Can't split this linked group", detail: "Unlock every linked component before splitting.") }
            return
        }
        editTracks(["action": "split_clips", "clip_ids": ids, "at_frame": frame], expectedRevision: editRevision)
    }
}

struct RateStretchDraft {
    let clip: TrackClip
    let group: [TrackClip]
    let revision: Int
    let owner: EngineClient?
    let generation: Int
    let maximum: Int

    @MainActor init?(_ clip: TrackClip, model: AppModel) {
        guard let layout = model.timeline?.trackLayout else { return nil }
        let ids = layout.linkedClipIDs([clip.id])
        let group = layout.clips.filter { ids.contains($0.id) }
        if let lock = layout.tracks.first(where: { lane in lane.locked && group.contains { $0.trackId == lane.id } }) {
            model.toast = Toast(kind: .error, title: "Can't stretch this clip", detail: model.lockMessage(lock))
            return nil
        }
        guard group.allSatisfy({ $0.startFrame == clip.startFrame && $0.durationFrames == clip.durationFrames
            && $0.sourceIn == clip.sourceIn && $0.sourceOut == clip.sourceOut && $0.speed == clip.speed }) else {
            model.toast = Toast(kind: .error, title: "Can't stretch this clip", detail: "Linked components have different timing. Align them before rate stretching.")
            return nil
        }
        self.clip = clip
        self.group = group
        revision = model.editRevision
        owner = model.engine
        generation = model.timelineGestureGeneration
        maximum = layout.clips.filter { other in !ids.contains(other.id) && other.startFrame >= clip.startFrame+clip.durationFrames
            && group.contains { $0.trackId == other.trackId } }.map { $0.startFrame-clip.startFrame }.min() ?? Int.max
    }

    func duration(delta: Int) -> Int { min(maximum, max(1, clip.durationFrames+delta)) }

    func live(duration: Int, timebase: Double) -> [TrackClip] {
        group.map {
            var clip = $0
            clip.durationFrames = duration
            clip.speed = (clip.sourceOut.seconds-clip.sourceIn.seconds)*timebase/Double(duration)
            let total = (clip.videoFadeInFrames ?? 0)+(clip.videoFadeOutFrames ?? 0)
            if clip.kind == "video", total > duration {
                clip.videoFadeInFrames = Int((Double(clip.videoFadeInFrames ?? 0)*Double(duration)/Double(total)).rounded())
                clip.videoFadeOutFrames = duration-(clip.videoFadeInFrames ?? 0)
            }
            return clip
        }
    }
}

struct TimelineToolbox: View {
    @EnvironmentObject var model: AppModel
    @State private var hovered: TimelineTool?
    private var tools: [TimelineTool] {
        let track: TimelineTool
        if case .trackSelect = model.timelineTool { track = model.timelineTool } else { track = .trackSelect(.forward) }
        return [.selection, track, .rateStretch, .razor]
    }

    var body: some View {
        HStack(spacing: 12) {
            HStack(spacing: 2) {
                ForEach(tools.indices, id: \.self) { index in toolButton(tools[index]) }
            }.padding(2).background(RoundedRectangle(cornerRadius: 8).fill(GC.lane))
            Text(model.timelineTool.name).font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text)
            Text(model.timelineTool.hint).font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1)
            Spacer(minLength: 0)
        }.padding(.horizontal, 16).frame(height: 38)
    }

    private func toolButton(_ tool: TimelineTool) -> some View {
        let active = model.timelineTool == tool
        return Button { model.chooseTimelineTool(tool) } label: {
            ZStack(alignment: .bottomTrailing) {
                ToolIcon(tool: tool).frame(width: 32, height: 28)
                Text(tool.key).font(.system(size: 8.5, weight: .semibold)).padding(2)
            }
            .foregroundColor(active ? GC.onAccent : GC.muted)
            .background(RoundedRectangle(cornerRadius: 6).fill(active ? GC.accent : hovered == tool ? GC.hoverRow : Color.clear))
        }
        .buttonStyle(.plain)
        .help(tool.name+" ("+tool.key+") · "+tool.hint)
        .accessibilityLabel(tool.name+" ("+tool.key+")")
        .accessibilityValue(active ? "Selected" : "")
        .onHover { hovered = $0 ? tool : nil }
    }
}

private struct ToolIcon: View {
    let tool: TimelineTool
    private var path: Path {
        var p = Path()
        func line(_ points: [CGPoint]) {
            guard let first = points.first else { return }
            p.move(to: first)
            for point in points.dropFirst() { p.addLine(to: point) }
        }
        switch tool {
        case .selection:
            line([CGPoint(x: 4, y: 1.8), CGPoint(x: 4, y: 13.2), CGPoint(x: 6.9, y: 10.5), CGPoint(x: 8.9, y: 14.9), CGPoint(x: 10.8, y: 14), CGPoint(x: 8.8, y: 9.7), CGPoint(x: 12.8, y: 9.7)])
            p.closeSubpath()
        case .trackSelect:
            line([CGPoint(x: 7.8, y: 8), CGPoint(x: 14.2, y: 8)])
            line([CGPoint(x: 11.6, y: 5.4), CGPoint(x: 14.2, y: 8), CGPoint(x: 11.6, y: 10.6)])
        case .rateStretch:
            line([CGPoint(x: 2, y: 2.8), CGPoint(x: 2, y: 13.2)])
            line([CGPoint(x: 14, y: 2.8), CGPoint(x: 14, y: 13.2)])
            line([CGPoint(x: 4.6, y: 8), CGPoint(x: 11.4, y: 8)])
            line([CGPoint(x: 6.6, y: 6), CGPoint(x: 4.6, y: 8), CGPoint(x: 6.6, y: 10)])
            line([CGPoint(x: 9.4, y: 6), CGPoint(x: 11.4, y: 8), CGPoint(x: 9.4, y: 10)])
        case .razor:
            line([CGPoint(x: 2.2, y: 10.6), CGPoint(x: 9.8, y: 3), CGPoint(x: 13, y: 6.2), CGPoint(x: 5.4, y: 13.8)])
            p.closeSubpath()
            line([CGPoint(x: 6.4, y: 8.4), CGPoint(x: 8, y: 10)])
            line([CGPoint(x: 8.6, y: 6.2), CGPoint(x: 9.8, y: 7.4)])
        }
        return p
    }

    var body: some View {
        ZStack {
            if tool == .selection { path.fill() } else { path.stroke(style: StrokeStyle(lineWidth: 1.5, lineCap: .round, lineJoin: .round)) }
            if case .trackSelect = tool {
                RoundedRectangle(cornerRadius: 0.8).stroke(style: StrokeStyle(lineWidth: 1.5, dash: [1.7, 1.4]))
                    .frame(width: 6, height: 8).position(x: 4.8, y: 8)
            }
        }.frame(width: 16, height: 16).scaleEffect(x: tool == .trackSelect(.backward) ? -1 : 1, y: 1)
    }
}
