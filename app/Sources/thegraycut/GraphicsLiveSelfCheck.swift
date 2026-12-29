import AVFoundation
import AppKit
import Foundation
import WebKit

final class SelfCheckLog {
    private(set) var failed = false

    func callAsFunction(_ name: String, _ ok: Bool, _ detail: String = "") {
        print(ok ? "PASS \(name)" : "FAIL \(name): \(detail)")
        if !ok { failed = true }
    }
}

@MainActor
func runGraphicsLiveSelfCheck() async -> Bool {
    let check = SelfCheckLog()
    do {
        try await liveHideChecks(check)
        liveFrameChecks(check)
        let fixture = try LiveRulesFixture()
        defer { fixture.remove() }
        liveRuleChecks(check, fixture)
        await liveRuleStoreCheck(check)
        try await liveDriverChecks(check, fixture)
        try await liveRelinkCheck(check, fixture)
        try await liveBridgeChecks(check, fixture)
        try await liveMotionDraftChecks(check)
    } catch {
        check("graphics live self-check", false, "\(error)")
    }
    return !check.failed
}

@MainActor
private func liveHideChecks(_ check: SelfCheckLog) async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-live-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    var assets: [String: AssetInfo] = [:]
    for color in ["blue", "red"] {
        let url = root.appendingPathComponent("\(color).mp4")
        try generate(["-f", "lavfi", "-i", "color=c=\(color):s=160x90:r=60:d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p", url.path], url)
        assets[color] = AssetInfo(id: color, path: url.path, filename: url.lastPathComponent, width: 160, height: 90,
                                  fps: Rational(num: 60, den: 1), isVfr: false, hasAudio: false)
    }
    var timeline = Timeline(timebase: 60, segments: [], assets: assets, sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 60))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [
        TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0),
        TimelineTrack(id: "v2", kind: "video", name: "V2", muted: false, gainDb: 0)],
        clips: [liveCheckClip("head", track: "v1", asset: "blue", start: 0, frames: 240),
                liveCheckClip("g1", track: "v2", asset: "red", start: 60, frames: 120, policy: "motion_graphics")])
    let layout = timeline.trackLayout!
    func centre(_ built: (comp: AVComposition, video: AVVideoComposition)) throws -> String {
        let generator = AVAssetImageGenerator(asset: built.comp)
        generator.videoComposition = built.video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        let image = try generator.copyCGImage(at: CMTime(value: 2, timescale: 1), actualTime: nil)
        var pixel = [UInt8](repeating: 0, count: 4)
        guard let context = CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                                      space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
            throw AppError("Could not sample a live check frame")
        }
        context.draw(image, in: CGRect(x: -CGFloat(image.width/2), y: -CGFloat(image.height/2), width: CGFloat(image.width), height: CGFloat(image.height)))
        return pixel[2] > 150 && pixel[0] < 100 ? "blue" : pixel[0] > 150 && pixel[2] < 100 ? "red" : "\(pixel)"
    }
    let gate = LivePictureGate()
    func preview(_ hidden: String?) throws -> String {
        gate.set(hidden)
        let built = try buildTrackComposition(timeline, layout: layout, live: gate)
        return try centre((built.comp, built.video))
    }
    for (hidden, want) in [("g1", "blue"), (nil, "red"), ("other", "red")] as [(String?, String)] {
        let seen = try preview(hidden)
        check("a gate hiding \(hidden ?? "nothing") shows \(want)", seen == want, seen)
    }
    gate.set("g1")
    let export = try buildComposition(timeline)
    let exported = try centre((export.comp, export.video))
    check("the export builder never hides", exported == "red", exported)
    let plain = try buildTrackComposition(timeline, layout: layout)
    let plainSeen = try centre((plain.comp, plain.video))
    check("a build without the gate never hides", plainSeen == "red", plainSeen)
    let built = try await buildPreviewOffMain(timeline, live: gate)
    let held = (built.video.instructions.first as? InsetVideoInstruction)?.configuration.live
    check("the preview build holds the gate", held === gate)
    let moved = replacingClipMotion(in: built.video, clip: layout.clips[1], layout: layout, timebase: 60, motion: ClipMotion(scale: 0.5))
    check("a motion drag keeps the gate", (moved?.instructions.first as? InsetVideoInstruction)?.configuration.live === gate)
}

func liveCheckClip(_ id: String, track: String, asset: String, start: Int, frames: Int, policy: String = "source") -> TrackClip {
    TrackClip(id: id, originId: id, originKind: "placed", kind: "video", trackId: track, assetId: asset,
              startFrame: start, durationFrames: frames, sourceIn: Rational(num: 0, den: 60), sourceOut: Rational(num: frames, den: 60),
              speed: 1, visible: true, opacity: 1, policy: policy, talkingHead: false, suppressed: false)
}

private func liveFrameChecks(_ check: SelfCheckLog) {
    let frames = [liveFrame(sourceInS: 0, clipStartS: 10, speed: 1, playheadS: 10.5, fps: 60),
                  liveFrame(sourceInS: 2, clipStartS: 10, speed: 2, playheadS: 11, fps: 60),
                  liveFrame(sourceInS: 0, clipStartS: 10, speed: 0.5, playheadS: 11, fps: 60),
                  liveFrame(sourceInS: 0, clipStartS: 0, speed: 1, playheadS: 0.5/60, fps: 60)]
    check("the live frame follows source in, start, speed and rounding", frames == [30, 240, 30, 1], "\(frames)")
    let ready: [String: Any] = ["type": "ready", "durationInFrames": 120, "fps": 60, "usesWebGL": false, "slug": "s", "generation": 1]
    let bad = [["durationInFrames": 0], ["durationInFrames": -5], ["fps": 0], ["fps": -30], ["fps": 100_000]]
        .filter { LiveMessage(ready.merging($0) { $1 }) != nil }
    check("a ready with no frames or an impossible frame rate is refused", LiveMessage(ready) != nil && bad.isEmpty, "\(bad)")
    let wild = [liveFrame(sourceInS: .nan, clipStartS: 0, speed: 1, playheadS: 0, fps: 60),
                liveFrame(sourceInS: .infinity, clipStartS: 0, speed: 1, playheadS: 0, fps: 60),
                liveFrame(sourceInS: 1e300, clipStartS: 0, speed: 1, playheadS: 0, fps: 60)]
    check("a frame that is not a number or out of range is outside every scene", wild == [-1, -1, -1], "\(wild)")
}

private struct LiveRulesFixture {
    let root: URL
    var timeline: Timeline
    let state: GraphicsState

    init() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-live-rules-\(UUID().uuidString)")
        let published = root.appendingPathComponent("out/demo-timeline")
        try FileManager.default.createDirectory(at: published, withIntermediateDirectories: true)
        func asset(_ id: String, _ path: URL) -> AssetInfo {
            AssetInfo(id: id, path: path.path, filename: path.lastPathComponent, width: 160, height: 90,
                      fps: Rational(num: 60, den: 1), isVfr: false, hasAudio: false)
        }
        timeline = Timeline(timebase: 60, segments: [], assets: [
            "head": asset("head", root.appendingPathComponent("head.mp4")),
            "a": asset("a", published.appendingPathComponent("006__Hook__SceneA__hint.mov")),
            "b": asset("b", published.appendingPathComponent("007__Hook__SceneB.mov")),
            "review": asset("review", root.appendingPathComponent("006__Hook__SceneA__hint.mov"))],
            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 60))
        timeline.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2", "v3"].map {
            TimelineTrack(id: $0, kind: "video", name: $0.uppercased(), muted: false, gainDb: 0)
        }, clips: [liveCheckClip("head", track: "v1", asset: "head", start: 0, frames: 1800),
                   liveCheckClip("g1", track: "v2", asset: "a", start: 600, frames: 300, policy: "motion_graphics"),
                   liveCheckClip("g2", track: "v2", asset: "a", start: 960, frames: 120, policy: "motion_graphics"),
                   liveCheckClip("g3", track: "v2", asset: "b", start: 1200, frames: 120, policy: "motion_graphics")])
        state = GraphicsState(slug: "demo-video", published: published.path, problems: [], scenes: [
            GraphicsScene(id: "Hook__SceneA", file: "006__Hook__SceneA__hint.mov", preview: "scene=Hook__SceneA", label: "Changed", usesWebgl: false),
            GraphicsScene(id: "Hook__SceneB", file: "007__Hook__SceneB.mov", preview: "scene=Hook__SceneB", label: "Changed", usesWebgl: false),
            GraphicsScene(id: "Hook__SceneC", file: nil, preview: "scene=Hook__SceneC", label: "Missing", usesWebgl: false, startS: 24, endS: 26)])
    }

    func remove() { try? FileManager.default.removeItem(at: root) }
}

private func liveRuleChecks(_ check: SelfCheckLog, _ fixture: LiveRulesFixture) {
    let base = fixture.timeline, state = fixture.state
    let verdict = liveVerdict(base, playheadS: 10.5, state: state)
    check("a changed scene's clip goes live through its hint file name",
          verdict == .live(clipID: "g1", sceneID: "Hook__SceneA", preview: "scene=Hook__SceneA", frame: 30), "\(verdict)")
    func changed(_ edit: (inout Timeline) -> Void) -> Timeline {
        var timeline = base
        edit(&timeline)
        return timeline
    }
    func clip(_ edit: @escaping (inout TrackClip) -> Void) -> Timeline {
        changed { timeline in
            if let i = timeline.trackLayout?.clips.firstIndex(where: { $0.id == "g1" }) { edit(&timeline.trackLayout!.clips[i]) }
        }
    }
    func with(_ edit: (GraphicsState) -> GraphicsState) -> GraphicsState { edit(state) }
    let above = changed { $0.trackLayout!.clips.append(liveCheckClip("cover", track: "v3", asset: "head", start: 600, frames: 60)) }
    let zoom = ZoomPlan(effectId: "zoom", status: "applied", rect: [0, 0, 1, 1], amount: 2,
                        hold: EffectTransform(scale: 2, centerX: 80, centerY: 45), startS: 0, inEndS: 1, outStartS: 2, endS: 3)
    let offCases: [(String, Timeline, GraphicsState, String)] = [
        ("hidden track", changed { timeline in
            timeline.trackLayout!.tracks[1] = { var track = $0; track.visible = false; return track }(timeline.trackLayout!.tracks[1])
        }, state, "Live preview off: the clip is hidden"),
        ("hidden clip", clip { $0.visible = false }, state, "Live preview off: the clip is hidden"),
        ("suppressed clip", clip { $0.suppressed = true }, state, "Live preview off: the clip is hidden"),
        ("opacity", clip { $0.opacity = 0.5 }, state, "Live preview off: the clip has opacity or a fade"),
        ("fade in", clip { $0.videoFadeInFrames = 10 }, state, "Live preview off: the clip has opacity or a fade"),
        ("opacity keyframes", clip { $0.keyframePlan = KeyframePlan(opacity: [[0, 1], [1, 0.5]]) }, state,
         "Live preview off: the clip has opacity or a fade"),
        ("scale", clip { $0.motion = ClipMotion(scale: 1.1) }, state, "Live preview off: the clip is moved, scaled or keyframed"),
        ("position keyframes", clip { $0.keyframePlan = KeyframePlan(position: [[0, 0, 0], [1, 10, 0]]) }, state,
         "Live preview off: the clip is moved, scaled or keyframed"),
        ("applied zoom", clip { $0.effectPlan = EffectPlan(conform: EffectTransform(scale: 1, centerX: 80, centerY: 45), zooms: [zoom], highlights: []) },
         state, "Live preview off: the clip has a zoom or highlight"),
        ("covered from above", above, state, "Live preview off: a clip on a track above covers it"),
        ("covered by a clear clip that fades in by keyframes", changed {
            var cover = liveCheckClip("cover", track: "v3", asset: "head", start: 600, frames: 60)
            cover.opacity = 0
            cover.keyframePlan = KeyframePlan(opacity: [[0, 0], [1, 1]])
            $0.trackLayout!.clips.append(cover)
        }, state, "Live preview off: a clip on a track above covers it"),
        ("webgl", base, with { GraphicsState(slug: $0.slug, published: $0.published, problems: [], scenes: $0.scenes.map {
            GraphicsScene(id: $0.id, file: $0.file, preview: $0.preview, label: $0.label, usesWebgl: true) }) },
         "Live preview off: this scene uses WebGL"),
        ("old manifest", base, with { GraphicsState(slug: $0.slug, published: $0.published,
            problems: [GraphicsProblem(kind: "old-manifest", message: "Run the migration.", blocking: false)], scenes: $0.scenes) },
         "Live preview off: Run the migration."),
    ]
    for (name, timeline, state, text) in offCases {
        let seen = liveVerdict(timeline, playheadS: 10.5, state: state)
        check("off: \(name)", seen == .off(text), "\(seen)")
    }
    let look = CaptionLook(id: "look", name: "Look", font: "Helvetica", weight: 700, size: 0.05, fill: "#FFFFFF", spokenColor: "#FFD400",
                           spokenScale: 1, capitals: false, lineLength: 30, lineCount: 2, lowerY: 0.8)
    func captioned(_ spans: [(Int, Int)]) -> Timeline {
        changed { $0.captions = CaptionsWire(style: "default", look: look, cues: spans.map { startMs, endMs in
            CaptionCue(startMs: startMs, endMs: endMs, words: [CaptionWord(text: "Hello", startMs: startMs, endMs: endMs, line: 0)]) }) }
    }
    let inClip = liveVerdict(captioned([(13_000, 14_000)]), playheadS: 10.5, state: state)
    check("off: a caption anywhere inside the clip", inClip == .off("Live preview off: captions are drawn over this scene"), "\(inClip)")
    let outsideClip = liveVerdict(captioned([(8_000, 10_000), (15_000, 16_000)]), playheadS: 10.5, state: state)
    check("captions only outside the clip leave the scene live", outsideClip == verdict, "\(outsideClip)")
    let noneCases: [(String, Timeline, Double, GraphicsState?)] = [
        ("outside every graphics clip", base, 5, state),
        ("a rendered scene", base, 10.5, with { GraphicsState(slug: $0.slug, published: $0.published, problems: [], scenes: $0.scenes.map {
            GraphicsScene(id: $0.id, file: $0.file, preview: $0.preview, label: "Rendered", usesWebgl: false) }) }),
        ("a draft scene", base, 10.5, with { GraphicsState(slug: $0.slug, published: $0.published, problems: [], scenes: $0.scenes.map {
            GraphicsScene(id: $0.id, file: $0.file, preview: $0.preview, label: "Draft", usesWebgl: false) }) }),
        ("an asset in another folder", clip { $0.assetId = "review" }, 10.5, state),
        ("no published folder", base, 10.5, with { GraphicsState(slug: $0.slug, published: nil, problems: [], scenes: $0.scenes) }),
        ("no track layout", changed { $0.trackLayout = nil }, 10.5, state),
        ("a hidden clip above", changed {
            var cover = liveCheckClip("cover", track: "v3", asset: "head", start: 600, frames: 60)
            cover.visible = false
            $0.trackLayout!.clips.append(cover)
        }, 10.5, state),
    ]
    let hiddenAbove = changed {
        var hidden = liveCheckClip("g4", track: "v3", asset: "a", start: 600, frames: 60, policy: "motion_graphics")
        hidden.visible = false
        $0.trackLayout!.clips.append(hidden)
    }
    let underHidden = liveVerdict(hiddenAbove, playheadS: 10.5, state: state)
    check("a hidden graphics clip above leaves the visible one live", underHidden == verdict, "\(underHidden)")
    for (name, timeline, playhead, state) in noneCases {
        let seen = liveVerdict(timeline, playheadS: playhead, state: state)
        if name == "a hidden clip above" {
            check("not covered: \(name)", seen == verdict, "\(seen)")
        } else {
            check("none: \(name)", seen == .none, "\(seen)")
        }
    }
    func standIn(_ edit: (inout GraphicsScene) -> Void) -> GraphicsState {
        GraphicsState(slug: state.slug, published: state.published, problems: state.problems, scenes: state.scenes.map {
            var scene = $0
            if scene.id == "Hook__SceneC" { edit(&scene) }
            return scene
        })
    }
    let standInLive = LiveVerdict.live(clipID: "standin:Hook__SceneC", sceneID: "Hook__SceneC", preview: "scene=Hook__SceneC", frame: 30)
    let standInCases: [(String, Timeline, Double, GraphicsState, LiveVerdict)] = [
        ("an unrendered scene goes live as a stand-in", base, 24.5, state, standInLive),
        ("a stand-in starts at its scene start", base, 24, state, .live(clipID: "standin:Hook__SceneC", sceneID: "Hook__SceneC",
                                                                       preview: "scene=Hook__SceneC", frame: 0)),
        ("no stand-in before its span", base, 23.9, state, .none),
        ("no stand-in at its span end", base, 26, state, .none),
        ("no stand-in for a scene not built", base, 24.5, standIn { $0 = GraphicsScene(id: $0.id, file: nil, preview: $0.preview, label: "Not built",
                                                                                         usesWebgl: false, startS: 24, endS: 26) }, .none),
        ("no stand-in for a blocked scene", base, 24.5, standIn { $0 = GraphicsScene(id: $0.id, file: nil, preview: $0.preview, label: "Blocked",
                                                                                       usesWebgl: false, startS: 24, endS: 26) }, .none),
        ("no stand-in for a rendered scene", base, 24.5, standIn { $0 = GraphicsScene(id: $0.id, file: nil, preview: $0.preview, label: "Rendered",
                                                                                        usesWebgl: false, startS: 24, endS: 26) }, .none),
        ("a stand-in under a caption is off", captioned([(25_000, 25_500)]), 24.5, state,
         .off("Live preview off: captions are drawn over this scene")),
        ("captions outside the stand-in leave it live", captioned([(13_000, 14_000), (26_000, 27_000)]), 24.5, state, standInLive),
        ("a stand-in with WebGL is off", base, 24.5, standIn { $0 = GraphicsScene(id: $0.id, file: nil, preview: $0.preview, label: "Missing",
                                                                                    usesWebgl: true, startS: 24, endS: 26) }, .off(liveWebGLText)),
        ("a stand-in with an old manifest is off", base, 24.5, GraphicsState(slug: state.slug, published: state.published,
            problems: [GraphicsProblem(kind: "old-manifest", message: "Run the migration.", blocking: false)], scenes: state.scenes),
         .off("Live preview off: Run the migration.")),
        ("a graphics clip wins over a stand-in", base, 10.5, standIn { $0.startS = 10; $0.endS = 12 }, verdict),
        ("a covering graphics clip that cannot go live still blocks a stand-in", base, 10.5,
         GraphicsState(slug: state.slug, published: state.published, problems: [], scenes: state.scenes.map {
            GraphicsScene(id: $0.id, file: $0.file, preview: $0.preview, label: $0.id == "Hook__SceneC" ? "Missing" : "Rendered",
                          usesWebgl: false, startS: 10, endS: 12) }), .none),
    ]
    for (name, timeline, playhead, state, want) in standInCases {
        let seen = liveVerdict(timeline, playheadS: playhead, state: state)
        check(name, seen == want, "\(seen)")
    }
    let otherSequence = liveVerdict(base, playheadS: 24.5, state: state, mainSequence: false)
    check("no stand-in outside the first sequence", otherSequence == .none, "\(otherSequence)")
}

@MainActor
private final class FakeLivePage: LivePage {
    var loads: [URL] = []
    var seeks: [(frame: Int, generation: Int)] = []

    func load(_ url: URL) { loads.append(url) }
    func seek(frame: Int, generation: Int) { seeks.append((frame, generation)) }
}

@MainActor
private func settle(_ seconds: Double = 0.05) async {
    try? await Task.sleep(nanoseconds: UInt64(seconds * 1e9))
}

@MainActor
private func liveDriverChecks(_ check: SelfCheckLog, _ fixture: LiveRulesFixture) async throws {
    let model = AppModel()
    defer { model.teardown() }
    var starts = 0
    var refuse = false
    model.engine = EngineClient(requestHandler: { method, _ in
        try await MainActor.run {
            guard method == "graphics.preview.start" else { throw AppError("unexpected \(method)") }
            starts += 1
            if refuse { throw RpcError(code: -32602, message: "no preview here") }
            return try JSONSerialization.data(withJSONObject: ["url": "http://127.0.0.1:4555/", "hosts": []])
        }
    })
    model.timeline = fixture.timeline
    let live = model.liveGraphics
    let page = FakeLivePage()
    live.page = page
    live.readyTimeout = 0.2
    live.seekTimeout = 0.1
    live.adopt(state: fixture.state)
    func ready(_ generation: Int, slug: String = "demo-video", webgl: Bool = false, scene: String = "Hook__SceneA") {
        live.receive(["type": "ready", "scene": scene, "durationInFrames": 120, "fps": 60, "usesWebGL": webgl,
                      "slug": slug, "generation": generation])
    }
    func painted(_ generation: Int, _ frame: Int, webgl: Bool = false) {
        live.receive(["type": "painted", "generation": generation, "frame": frame, "usesWebGL": webgl])
    }
    let sceneA = URL(string: "http://127.0.0.1:4555/?scene=Hook__SceneA")!
    live.tick(playheadS: 10.5)
    await settle()
    live.tick(playheadS: 10.5)
    check("entering the clip starts the server once and loads its scene", starts == 1 && page.loads == [sceneA], "\(starts) \(page.loads)")
    ready(7)
    check("ready seeks once with its generation and no label before the first picture",
          page.seeks.map(\.generation) == [7] && page.seeks.map(\.frame) == [30] && live.badge == nil, "\(page.seeks) \(live.badge ?? "nil")")
    painted(7, 30)
    check("a painted seek shows the live picture, its label and hides the clip",
          live.showsLive && live.gate.hides("g1") && live.badge == "Live preview", live.label ?? "nil")
    for playhead in [10.6, 10.7, 10.8] { live.tick(playheadS: playhead) }
    check("ticks during a seek wait for it", page.seeks.count == 2, "\(page.seeks)")
    painted(7, 36)
    check("after the painted only the newest frame is sought", page.seeks.count == 3 && page.seeks.last?.frame == 48, "\(page.seeks)")
    painted(7, 48)
    live.tick(playheadS: 10.9)
    painted(6, 54)
    check("a painted from an old generation changes nothing", live.showsLive && live.gate.hides("g1") && page.seeks.count == 4)
    live.tick(playheadS: 16.5)
    check("a clip change leaves live at once", !live.showsLive && !live.gate.hides("g1") && !live.gate.hides("g2"))
    painted(7, 54)
    check("a painted for the previous clip shows nothing", !live.showsLive && !live.gate.hides("g1") && !live.gate.hides("g2")
          && page.seeks.last?.frame == 30, "\(page.seeks)")
    painted(7, 30)
    check("the new clip goes live", live.showsLive && live.gate.hides("g2"))
    live.tick(playheadS: 16.6)
    await settle(0.2)
    check("a seek with no answer fails and leaves live",
          live.label == "Live preview failed: the preview page did not answer a seek in 0.1 s" && !live.showsLive && !live.gate.hides("g2"),
          live.label ?? "nil")
    painted(7, page.seeks.last?.frame ?? -1)
    check("a paused seek that got no answer is asked again until the page answers",
          live.showsLive && live.gate.hides("g2") && live.badge == "Live preview", live.label ?? "nil")
    live.tick(playheadS: 20.5)
    await settle(0.3)
    check("a page that never gets ready fails", page.loads.last?.query == "scene=Hook__SceneB"
          && live.label == "Live preview failed: the preview page did not get ready in 0.2 s", live.label ?? "nil")
    live.receive(["type": "error", "message": "boom"])
    check("a page error shows its message", live.label == "Live preview failed: boom", live.label ?? "nil")
    live.tick(playheadS: 10.5)
    ready(100)
    painted(100, 30)
    live.tick(playheadS: 10.6)
    live.receive(["type": "error", "message": "broken"])
    let brokenSeeks = page.seeks.count
    live.tick(playheadS: 10.7)
    await settle(0.2)
    check("a broken page gets no seeks and keeps its error until it reloads",
          live.label == "Live preview failed: broken" && page.seeks.count == brokenSeeks && !live.showsLive,
          "\(live.label ?? "nil") \(page.seeks.count - brokenSeeks)")
    live.receive(["type": "reloaded", "generation": 101])
    check("a reload leaves live and seeks the new generation", !live.showsLive && !live.gate.hides("g1") && page.seeks.last?.generation == 101,
          "\(page.seeks.suffix(2))")
    live.tick(playheadS: 20.5)
    ready(5, slug: "other-video", scene: "Hook__SceneB")
    painted(5, 30)
    check("a page for another video never goes live",
          live.label == "Live preview failed: the preview page shows other-video, not demo-video" && !live.showsLive, live.label ?? "nil")
    live.tick(playheadS: 10.5)
    ready(8, webgl: true)
    check("a WebGL page stays off", live.badge == "Live preview off: this scene uses WebGL" && !live.showsLive, live.badge ?? "nil")
    ready(9)
    painted(9, 30)
    let wasLive = live.showsLive
    ready(20, webgl: true)
    let webglLeft = !live.showsLive && !live.gate.hides("g1") && live.label == liveWebGLText
    ready(21)
    painted(21, 30)
    ready(22, slug: "other-video")
    check("a live page whose next ready is WebGL or another video leaves live",
          wasLive && webglLeft && !live.showsLive && !live.gate.hides("g1"), "\(wasLive) \(webglLeft) \(live.label ?? "nil")")
    ready(23)
    painted(23, 30)
    live.tick(playheadS: 10.6)
    painted(23, 36, webgl: true)
    live.tick(playheadS: 10.5)
    check("a page that starts WebGL after its first frame leaves live",
          !live.showsLive && !live.gate.hides("g1") && live.label == liveWebGLText, live.label ?? "nil")
    live.previewNotification(["stopped": true, "reason": "x"])
    await settle()
    check("a stopped server fails and does not restart by itself", live.label == "Live preview failed: x" && !live.showsLive && starts == 1,
          "\(live.label ?? "nil") \(starts)")
    live.adopt(state: fixture.state)
    await settle()
    check("the next state starts the server again", starts == 2, "\(starts)")
    let seeks = page.seeks.count
    ready(10)
    painted(10, 30)
    live.tick(playheadS: 5)
    check("leaving the clip leaves live with no seek", !live.showsLive && !live.gate.hides("g1") && page.seeks.count == seeks + 1 && live.label == nil)
    live.tick(playheadS: 10.5)
    live.tick(playheadS: 10.6)
    await settle(0.2)
    painted(10, 30)
    check("a late painted for an older seek does not count for the newer one", !live.showsLive && !live.gate.hides("g1"),
          "\(page.seeks.suffix(2))")
    painted(10, 36)
    check("the painted for the seek in flight goes live", live.showsLive && live.gate.hides("g1"))
    let loads = page.loads.count, sought = page.seeks.count
    live.tick(playheadS: 20.5)
    ready(11)
    check("a ready from the previous scene's page is ignored", page.loads.count == loads + 1 && page.seeks.count == sought,
          "\(page.seeks.suffix(2))")
    live.receive(["type": "ready", "durationInFrames": 120, "fps": 60, "usesWebGL": false, "slug": "demo-video", "generation": 11])
    check("a ready with no scene for a loaded scene is ignored", page.seeks.count == sought, "\(page.seeks.suffix(2))")
    ready(11, scene: "Hook__SceneB")
    check("the loaded scene's ready seeks", page.seeks.count == sought + 1, "\(page.seeks.suffix(2))")
    painted(11, 30)
    let reloads = page.loads.count
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    check("a stopped page process leaves live, says so and loads the page again",
          live.showsLive == false && !live.gate.hides("g3") && live.label == "Live preview failed: the preview page stopped"
          && page.loads.count == reloads + 1, "\(live.label ?? "nil") \(page.loads.count - reloads)")
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    live.tick(playheadS: 20.6)
    check("a page that stops again before it gets ready is not loaded again",
          !live.showsLive && live.label == "Live preview failed: the preview page stopped" && page.loads.count == reloads + 1,
          "\(live.label ?? "nil") \(page.loads.count - reloads)")
    live.tick(playheadS: 5)
    live.tick(playheadS: 20.5)
    check("entering the clip again loads the stopped page once more", page.loads.count == reloads + 2, "\(page.loads.count - reloads)")
    ready(12, scene: "Hook__SceneB")
    painted(12, 30)
    check("the reloaded page goes live again", live.showsLive && live.gate.hides("g3") && live.badge == "Live preview", live.label ?? "nil")
    let crashes = page.loads.count
    live.tick(playheadS: 20.6)
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    ready(13, scene: "Hook__SceneB")
    let resought = page.seeks.last?.generation == 13
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    live.tick(playheadS: 20.7)
    check("a page that stops again on the frame it seeks after a reload is not loaded again",
          resought && !live.showsLive && live.label == "Live preview failed: the preview page stopped" && page.loads.count == crashes + 1,
          "\(resought) \(live.label ?? "nil") \(page.loads.count - crashes)")
    live.tick(playheadS: 5)
    live.tick(playheadS: 20.5)
    let painting = page.loads.count
    ready(14, scene: "Hook__SceneB")
    painted(14, 30)
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    ready(15, scene: "Hook__SceneB")
    painted(15, 30)
    let reshown = live.showsLive
    (live as WKNavigationDelegate).webViewWebContentProcessDidTerminate?(live.webView)
    live.tick(playheadS: 20.6)
    check("a page that paints and then stops twice is loaded again only once",
          reshown && !live.showsLive && live.label == "Live preview failed: the preview page stopped" && page.loads.count == painting + 1,
          "\(reshown) \(live.label ?? "nil") \(page.loads.count - painting)")
    live.reset()
    live.page = page
    refuse = true
    live.adopt(state: fixture.state)
    live.tick(playheadS: 10.5)
    await settle()
    live.tick(playheadS: 10.6)
    await settle()
    check("a refused start shows its message and is not retried", live.label == "Live preview failed: no preview here" && starts == 3,
          "\(live.label ?? "nil") \(starts)")
    live.adopt(state: fixture.state)
    await settle()
    check("the next state asks again", starts == 4, "\(starts)")
}

@MainActor
private func liveRelinkCheck(_ check: SelfCheckLog, _ fixture: LiveRulesFixture) async throws {
    let script = fixture.root.appendingPathComponent("relink.md")
    try "# Demo\n\n### Hook\n\nFirst sentence.\n".write(to: script, atomically: true, encoding: .utf8)
    let (bundle, meta) = try ProjectBundle.create(at: fixture.root.appendingPathComponent("Relink.thegraycut"), scriptSource: script, inputs: [])
    let model = AppModel()
    defer { model.teardown() }
    model.adopt(bundle, meta)
    var starts = 0
    model.engine = EngineClient(requestHandler: { method, _ in
        try await MainActor.run {
            guard method == "graphics.preview.start" else { throw AppError("unexpected \(method)") }
            starts += 1
            return try JSONSerialization.data(withJSONObject: ["url": "http://127.0.0.1:4555/", "hosts": []])
        }
    })
    model.timeline = fixture.timeline
    model.videoFolder = fixture.root
    let live = model.liveGraphics
    live.page = FakeLivePage()
    live.adopt(state: fixture.state)
    live.tick(playheadS: 10.5)
    await settle()
    model.linkVideoFolder(fixture.root.appendingPathComponent("out"))
    model.engine?.handleLine(try JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "graphics.preview",
        "params": ["url": "http://127.0.0.1:4555/", "hosts": []]]))
    await settle()
    live.adopt(state: fixture.state)
    live.tick(playheadS: 10.5)
    await settle()
    check("a relink starts the preview server of the new folder", starts == 2, "\(starts)")
}

@MainActor
private func liveBridgeChecks(_ check: SelfCheckLog, _ fixture: LiveRulesFixture) async throws {
    let allowed = liveMessageAllowed(protocol: "http", host: "127.0.0.1", port: 4555, isMainFrame: true, serverPort: 4555)
    let refused = [liveMessageAllowed(protocol: "http", host: "127.0.0.1", port: 4556, isMainFrame: true, serverPort: 4555),
                   liveMessageAllowed(protocol: "https", host: "127.0.0.1", port: 4555, isMainFrame: true, serverPort: 4555),
                   liveMessageAllowed(protocol: "http", host: "localhost", port: 4555, isMainFrame: true, serverPort: 4555),
                   liveMessageAllowed(protocol: "http", host: "127.0.0.1", port: 4555, isMainFrame: false, serverPort: 4555)]
    check("the bridge takes messages only from the server's main frame", allowed && !refused.contains(true), "\(refused)")
    let fixtures = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent("tests/fixtures/fake-preview")
    var servers: [Process] = []
    defer { servers.forEach { $0.terminate() } }
    func serve() throws -> Int {
        let server = Process()
        let output = Pipe()
        server.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        server.arguments = ["-u", "-m", "http.server", "0", "--bind", "127.0.0.1", "--directory", fixtures.path]
        server.standardOutput = output
        server.standardError = FileHandle.nullDevice
        try server.run()
        servers.append(server)
        for _ in 0..<50 {
            let line = String(decoding: output.fileHandleForReading.availableData, as: UTF8.self)
            if let port = line.range(of: #"port (\d+)"#, options: .regularExpression).flatMap({ Int(line[$0].dropFirst(5)) }) { return port }
        }
        throw AppError("The fake preview server did not start")
    }
    let port = try serve(), other = try serve()
    try await liveLoadOrderCheck(check, port: port, other: other)
    let model = AppModel()
    defer { model.teardown() }
    model.timeline = fixture.timeline
    let live = model.liveGraphics
    live.readyTimeout = 30
    live.adopt(state: fixture.state)
    live.tick(playheadS: 10.5)
    live.previewNotification(["url": "http://127.0.0.1:\(port)/", "hosts": []])
    let blank = URL(string: "http://127.0.0.1:\(port)/?slug=demo-video")!
    func waitForLabel() async -> Bool {
        for _ in 0..<150 {
            if live.label == "Live preview failed: unknown scene " { return true }
            await settle(0.1)
        }
        return false
    }
    await settle(0.5)
    live.webView.load(blank)
    var window: NSWindow?
    defer { window?.close() }
    var delivered = await waitForLabel()
    if !delivered {
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 320, height: 180), styleMask: [.borderless], backing: .buffered, defer: false)
        window?.isReleasedWhenClosed = false
        window?.contentView = live.webView
        live.webView.load(blank)
        delivered = await waitForLabel()
        print("NOTE the bridge needed a window that is never shown")
    }
    check("a page error reaches the label through the bridge", delivered, live.label ?? "nil")
    guard delivered else { return }
    _ = try? await live.webView.evaluateJavaScript("window.webkit.messageHandlers.graycut.postMessage({type: 'painted', generation: 'x'}); 1")
    await settle(0.3)
    check("a message of the wrong shape changes nothing", live.label == "Live preview failed: unknown scene " && !live.showsLive, live.label ?? "nil")
    _ = try? await live.webView.evaluateJavaScript("location.href = 'http://127.0.0.1:\(other)/?slug=demo-video'; 1")
    await settle(0.5)
    check("navigation away from the server is cancelled", live.webView.url?.port == port, live.webView.url?.absoluteString ?? "nil")
}

@MainActor
private func liveRuleStoreCheck(_ check: SelfCheckLog) async {
    let store = WKContentRuleListStore.default()!
    _ = try? await store.compileContentRuleList(forIdentifier: "graycut-live-1",
                                                encodedContentRuleList: #"[{"trigger":{"url-filter":".*"},"action":{"type":"block"}}]"#)
    let view = LiveWebView(frame: .zero, configuration: WKWebViewConfiguration())
    for port in [9, 10] {
        view.load(URL(string: "http://127.0.0.1:\(port)/")!)
        await settle(1)
    }
    let lists = await withCheckedContinuation { done in
        store.getAvailableContentRuleListIdentifiers { done.resume(returning: ($0 ?? []).filter { $0.hasPrefix("graycut-live") }.sorted()) }
    }
    check("two preview servers leave one rule list on disk and no old ones", lists == ["graycut-live"], "\(lists)")
}

@MainActor
private func liveLoadOrderCheck(_ check: SelfCheckLog, port: Int, other: Int) async throws {
    let view = LiveWebView(frame: .zero, configuration: WKWebViewConfiguration())
    func loaded(_ url: URL) async -> Bool {
        for _ in 0..<100 {
            if view.url == url && !view.isLoading { return true }
            await settle(0.05)
        }
        return false
    }
    let first = URL(string: "http://127.0.0.1:\(port)/?scene=first")!
    view.load(first)
    guard await loaded(first) else { throw AppError("The load-order page never loaded") }
    let stale = URL(string: "http://127.0.0.1:\(other)/?scene=stale")!, newest = URL(string: "http://127.0.0.1:\(port)/?scene=newest")!
    view.load(stale)
    view.load(newest)
    _ = await loaded(stale)
    await settle(0.5)
    check("a page whose rules compile late never replaces a newer load", view.url == newest, view.url?.absoluteString ?? "nil")
}

@MainActor
private func liveMotionDraftChecks(_ check: SelfCheckLog) async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-live-draft-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let file = root.appendingPathComponent("scene.mp4")
    try generate(["-f", "lavfi", "-i", "color=c=red:s=160x90:r=60:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", file.path], file)
    var timeline = Timeline(timebase: 60, segments: [], assets: ["scene": AssetInfo(id: "scene", path: file.path, filename: "scene.mp4",
        width: 160, height: 90, fps: Rational(num: 60, den: 1), isVfr: false, hasAudio: false)],
        sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 60))
    let graphic = liveCheckClip("g1", track: "v1", asset: "scene", start: 0, frames: 120, policy: "motion_graphics")
    timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0)],
                                       clips: [graphic])
    let state = GraphicsState(slug: "demo-video", published: root.path, problems: [], scenes: [
        GraphicsScene(id: "Hook__Scene", file: "scene.mp4", preview: "scene=Hook__Scene", label: "Changed", usesWebgl: false)])
    let model = AppModel()
    defer { model.teardown() }
    var holdEdit = false
    func editReply(_ params: [String: Any]?) throws -> Data {
        var clip = graphic
        if let motion = (params?["op"] as? [String: Any])?["motion"] as? [String: Double] {
            clip.motion = ClipMotion(offsetX: motion["offset_x"]!, offsetY: motion["offset_y"]!, scale: motion["scale"]!)
        }
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let layout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0)], clips: [clip])
        return try JSONSerialization.data(withJSONObject: [
            "revision": (params?["expected_revision"] as? Int ?? 0) + 1, "can_undo": true, "can_redo": false, "log": [],
            "timeline": ["timebase": 60, "segments": [], "track_layout": try JSONSerialization.jsonObject(with: encoder.encode(layout)),
                         "assets": ["scene": ["id": "scene", "path": file.path, "filename": "scene.mp4", "width": 160, "height": 90,
                                              "fps": ["num": 60, "den": 1], "is_vfr": false, "has_audio": false]],
                         "sequence_format": ["width": 160, "height": 90, "fps": 60]]])
    }
    let engine = EngineClient(requestHandler: { method, params in
        if method == "edits.apply" {
            while await MainActor.run(body: { holdEdit }) { try await Task.sleep(nanoseconds: 10_000_000) }
            return try await MainActor.run { try editReply(params) }
        }
        guard method == "graphics.preview.start" else { throw AppError("unexpected \(method)") }
        return try JSONSerialization.data(withJSONObject: ["url": "http://127.0.0.1:4555/", "hosts": []])
    })
    model.engine = engine
    func until(_ condition: () -> Bool) async -> Bool {
        for _ in 0..<100 where !condition() { await settle(0.02) }
        return condition()
    }
    let live = model.liveGraphics
    let page = FakeLivePage()
    live.page = page
    try await model.buildReview(timeline: timeline, spans: [], summary: AlignSummary(takes: 1, sentences: 0, segments: 0,
        spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 2), using: engine)
    live.adopt(state: state)
    await settle()
    live.receive(["type": "ready", "scene": "Hook__Scene", "durationInFrames": 120, "fps": 60, "usesWebGL": false,
                  "slug": "demo-video", "generation": 1])
    live.receive(["type": "painted", "generation": 1, "frame": 0, "usesWebGL": false])
    check("the motion draft fixture goes live", live.showsLive && live.gate.hides("g1"), live.label ?? "nil")
    model.selectTrackClip(graphic, revealInspector: false)
    guard let draft = ClipMotionPreview(model: model, clip: graphic) else { throw AppError("Missing the live clip's motion draft") }
    draft.update(ClipMotion(scale: 0.5))
    check("a motion draft on the live clip shows the moved file picture",
          !live.showsLive && !live.gate.hides("g1") && live.label == "Live preview off: the clip is moved, scaled or keyframed" && draft.isCurrent,
          "\(live.showsLive) \(live.label ?? "nil") \(draft.isCurrent)")
    let seeks = page.seeks.count
    draft.cancel()
    live.receive(["type": "painted", "generation": 1, "frame": 0, "usesWebGL": false])
    check("a cancelled motion draft brings the live picture back",
          page.seeks.count == seeks + 1 && live.showsLive && live.gate.hides("g1") && live.badge == "Live preview", "\(page.seeks.count - seeks)")
    let fields = ClipMotionDraft(model: model, clip: graphic, size: CGSize(width: 160, height: 90))
    fields.begin()
    fields.change("90", at: 2)
    check("dragging the live clip's scale shows the moved file picture", !live.showsLive && live.label == liveMovedText, live.label ?? "nil")
    fields.change("100", at: 2)
    fields.commit()
    live.receive(["type": "painted", "generation": 1, "frame": 0, "usesWebGL": false])
    check("a drag that ends with no change brings the live picture back",
          model.clipMotionPreview?.drafts("g1") != true && live.showsLive && live.gate.hides("g1") && live.badge == "Live preview", live.label ?? "nil")
    fields.begin()
    fields.change("90", at: 2)
    fields.commit()
    let scaled = await until { model.timeline?.trackLayout?.clips.first?.motion?.scale == 0.9 }
    holdEdit = true
    fields.begin()
    fields.change("100", at: 2)
    fields.commit()
    await settle()
    fields.begin()
    fields.change("95", at: 2)
    fields.change("100", at: 2)
    fields.commit()
    holdEdit = false
    let unscaled = await until { model.timeline?.trackLayout?.clips.first?.motion == ClipMotion() }
    await settle(0.1)
    live.receive(["type": "painted", "generation": 1, "frame": 0, "usesWebGL": false])
    check("a drag with no change during a save brings the live picture back when the save lands",
          scaled && unscaled && model.clipMotionPreview?.drafts("g1") != true && live.showsLive && live.badge == "Live preview",
          "\(scaled) \(unscaled) \(model.clipMotionPreview?.drafts("g1") == true) \(live.label ?? "nil")")
}
