import AppKit
import Foundation

struct ClipSelection: Equatable {
    let ids: Set<String>
    let primary: String?

    init(ids: Set<String> = [], primary: String? = nil) {
        self.ids = ids
        self.primary = primary.flatMap { ids.contains($0) ? $0 : nil } ?? ids.sorted().first
    }
}

enum TimelineSelection: Equatable {
    case clips(ClipSelection)
    case gap(TrackGap)
}

extension TrackLayout {
    func linkedClipIDs(_ ids: Set<String>) -> Set<String> {
        let links = Set(clips.filter { ids.contains($0.id) }.compactMap(\.linkId))
        return Set(clips.filter { ids.contains($0.id) || $0.linkId.map(links.contains) == true }.map(\.id))
    }
}

extension AppModel {
    var clipSelection: ClipSelection {
        if case .clips(let selection) = timelineSelection { return selection }
        return ClipSelection()
    }

    var selectedClipIDs: Set<String> { clipSelection.ids }
    var selectedTrackClipID: String? { clipSelection.primary }
    var selectedTrackGap: TrackGap? {
        if case .gap(let gap) = timelineSelection { return gap }
        return nil
    }
    var selectedTrackClips: [TrackClip] {
        guard let layout = timeline?.trackLayout else { return [] }
        let ids = layout.linkedClipIDs(selectedClipIDs)
        return layout.clips.filter { ids.contains($0.id) }
    }
    var inspectedTrackClip: TrackClip? {
        let clips = selectedTrackClips
        guard let first = clips.first, clips.allSatisfy({ $0.id == first.id || first.linkId != nil && $0.linkId == first.linkId }) else { return nil }
        return selectedTrackClip ?? clips.first { $0.kind == "video" }
    }
    var selectedClipCount: Int {
        if timeline?.trackLayout == nil { return selectedClipIDs.count }
        var groups = Set<String>()
        for clip in selectedTrackClips { groups.insert(clip.linkId.map { "link:\($0)" } ?? "clip:\(clip.id)") }
        return groups.count
    }
    var selection: Set<String> { semanticSelection("segment") }
    var brollOverlaySelection: Set<String> { semanticSelection("overlay") }

    private func semanticSelection(_ kind: String) -> Set<String> {
        if timeline?.trackLayout != nil {
            return Set(selectedTrackClips.filter { $0.kind == "video" && $0.originKind == kind }.map(\.originId))
        }
        let prefix = kind+":"
        return Set(selectedClipIDs.filter { $0.hasPrefix(prefix) }.map { String($0.dropFirst(prefix.count)) })
    }

    func setClipSelection(_ ids: Set<String>, primary: String? = nil) {
        let value = TimelineSelection.clips(ClipSelection(ids: ids, primary: primary))
        if timelineSelection != value { cancelTimelineGesture(); timelineSelection = value }
    }

    func pruneClipSelection(in updated: Timeline? = nil) {
        let current = updated ?? timeline
        let valid = Set(current?.trackLayout?.clips.map(\.id)
            ?? ((current?.segments.map { "segment:"+$0.segId } ?? []) + (current?.overlays.map { "overlay:"+$0.id } ?? [])))
        setClipSelection(selectedClipIDs.intersection(valid), primary: selectedTrackClipID)
    }

    func cancelTimelineGesture() { timelineGestureGeneration += 1 }

    func prepareClipDrag(_ clip: TrackClip) {
        let selected = timeline?.trackLayout?.linkedClipIDs(selectedClipIDs) ?? selectedClipIDs
        if !selected.contains(clip.id) { selectTrackClip(clip, revealInspector: false) }
    }
}

struct ClipMoveDraft {
    let selection: ClipSelection
    let primary: TrackClip
    let layout: TrackLayout
    let revision: Int
    let owner: EngineClient?
    let generation: Int
    let modifiers: NSEvent.ModifierFlags
    let pointsPerSecond: Double
    let timebase: Double
    let tool: TimelineTool
    let snapping: TrackSnapIndex
    var cloning: Bool { modifiers.contains(.option) }
    var inserting: Bool { modifiers.contains(.command) }

    var clips: [TrackClip] {
        let ids = layout.linkedClipIDs(selection.ids)
        return layout.clips.filter { ids.contains($0.id) }
    }
}

func insertPreview(_ clips: [TrackClip], at start: Int, span: Int, timebase: Double) -> [TrackClip] {
    clips.flatMap { original -> [TrackClip] in
        var clip = original
        if clip.startFrame >= start {
            clip.startFrame += span
            return [clip]
        }
        var right = clip
        let leftCount = start-clip.startFrame
        clip.durationFrames = leftCount
        clip.sourceOut = Rational(num: Int(((clip.sourceIn.seconds+Double(leftCount)*clip.speed/timebase)*1_000_000).rounded()), den: 1_000_000)
        right.id += ":insert-preview"
        right.startFrame = start+span
        right.durationFrames -= leftCount
        right.sourceIn = clip.sourceOut
        if clip.kind == "video" { clip.videoFadeOutFrames = 0; right.videoFadeInFrames = 0 }
        return [clip, right]
    }
}

func marqueeClipIDs(in rectangle: CGRect, clips: [TrackClip], rows: [String: CGRect], pointsPerFrame: Double) -> Set<String> {
    Set(clips.compactMap { clip in
        guard let row = rows[clip.trackId] else { return nil }
        let bounds = CGRect(x: Double(clip.startFrame)*pointsPerFrame, y: row.minY+3,
                            width: max(1, Double(clip.durationFrames)*pointsPerFrame-2), height: row.height-6)
        return rectangle.intersects(bounds) ? clip.id : nil
    })
}
