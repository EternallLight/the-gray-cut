import AppKit
import SwiftUI

@MainActor
func runClipIdentitySelfCheck() -> Bool {
    let model = AppModel()
    defer { model.teardown() }
    let tracks = ["base", "screen", "graphic"].map {
        TimelineTrack(id: $0, kind: "video", name: "Picture \($0)", muted: false, gainDb: 0)
    }
    var clip = TrackClip(id: "graphic-clip", originId: "graphic-clip", originKind: "overlay", kind: "video", trackId: "graphic",
                         assetId: "graphic", startFrame: 0, durationFrames: 30, sourceIn: Rational(num: 0, den: 1),
                         sourceOut: Rational(num: 1, den: 1), speed: 1, visible: true, opacity: 1, policy: "source",
                         talkingHead: false, suppressed: false)
    var overlay = clip.overlayValue(timebase: 30)
    model.timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    for (kind, origin, trackID, expected) in [
        ("motion_graphics", "overlay", "graphic", "V3"), ("screencast", "overlay", "graphic", "V3"),
        ("motion_graphics", "overlay", "base", "V1"), ("screencast", "placed", "graphic", "V3"),
        ("screencast", "overlay", "screen", "V2"), ("talking_head", "segment", "graphic", "V3"),
        ("talking_head", "segment", "screen", "V2"), ("copy", "placed", "graphic", "V3")
    ] {
        overlay.kind = kind
        clip.originKind = origin
        clip.trackId = trackID
        model.timeline?.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [clip])
        let actual = ClipInspector.identityLane(clip, model: model, overlay: origin == "overlay" ? overlay : nil)
        guard actual == expected else {
            print("FAIL clip identity: \(kind) on \(expected) shows \(actual)")
            return false
        }
        if origin == "overlay" {
            let legacy = ClipInspector.identityLane(nil, model: model, overlay: overlay)
            guard legacy == expected else {
                print("FAIL clip identity: overlay selection on \(expected) shows \(legacy)")
                return false
            }
        }
    }
    model.timeline?.trackLayout = nil
    guard ClipInspector.identityLane(nil, model: model) == "V1" else {
        print("FAIL clip identity: narration without a track layout lost its V1 badge")
        return false
    }
    print("PASS clip identity: graphics, screencasts, talking heads, placed clips, and copies use their actual track")
    return true
}

@MainActor
func runClipScaleHintSelfCheck(showWindow: Bool) -> Bool {
    let model = AppModel()
    defer { model.teardown() }
    let head = TrackClip(id: "head", originId: "head", originKind: "segment", kind: "video", trackId: "v1",
                         assetId: "head", startFrame: 0, durationFrames: 60, sourceIn: Rational(num: 0, den: 30),
                         sourceOut: Rational(num: 60, den: 30), speed: 1, visible: true, opacity: 1, policy: "speech",
                         talkingHead: false, suppressed: false)
    var copy = head
    copy.id = "copy"
    copy.originKind = "placed"
    copy.provenance = ClipProvenance(kind: "segment", originId: head.id, spanId: nil)
    var screen = head
    screen.id = "screen"
    screen.originKind = "overlay"
    screen.trackId = "v2"
    var hidden = screen
    hidden.id = "hidden"
    hidden.trackId = "v1"
    let tall = TallFacts(stacked: [[30, 60]], panelClips: [screen.id], faces: [:], headTrack: "v1")
    let tracks = ["v1", "v2"].map { TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0) }
    let face = "fills the full frame, or the face card while a screencast plays"
    let host: InspectorHost?
    if showWindow {
        _ = NSApplication.shared
        host = InspectorHost(ClipInspector().environmentObject(model), size: NSSize(width: 380, height: 900))
    } else {
        host = nil
    }
    defer { host?.close() }
    for (facts, width, height) in [(tall as TallFacts?, 1080, 1920), (nil, 1920, 1080)] {
        model.timeline = Timeline(timebase: 30, segments: [], assets: [:],
                                  sequenceFormat: SequenceFormat(width: width, height: height, fps: 30))
        model.timeline?.tall = facts
        model.timeline?.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [head, screen, copy, hidden])
        for (clip, tallHint) in [(head, face), (screen, "fills the frame height around the middle of the phone screen"), (copy, face), (hidden, "")] {
            let expected = facts != nil && clip.id == hidden.id
                ? "This clip is hidden in the tall layout."
                : "Drag values to adjust. 100% \(facts == nil ? "fits the sequence" : tallHint). The anchor stays centered."
            model.selectTrackClip(clip)
            host?.settle()
            let actual = ClipInspector.scaleHint(clip, tall: model.timeline?.tall)
            guard actual == expected, host?.has(expected) != false else {
                print("FAIL Clip panel scale for \(clip.id) at \(width)×\(height): expected \(expected), got \(actual)")
                return false
            }
        }
    }
    print("PASS Clip panel scale explains the face card, the full-frame screencast, hidden tall clips and Main")
    return true
}
