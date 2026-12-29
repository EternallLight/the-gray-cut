import AppKit
import SwiftUI
import AVFoundation

@MainActor
private final class EditPipelineRPC {
    let result: Data
    weak var model: AppModel?
    var requests: [String] = []
    var reconciled: Bool?
    var refreshedAfterPreview: Bool?
    var supersede = false

    init(result: Data) { self.result = result }

    func call(_ method: String) throws -> Data {
        requests.append(method)
        if method == "edits.apply" { return result }
        if method == "audio.prepare", supersede, let model, let timeline = model.timeline {
            supersede = false
            Task { await model.applyInsetTimeline(timeline) }
        }
        if method == "feedback.list", refreshedAfterPreview == nil { refreshedAfterPreview = model?.previewRebuilding == false }
        if reconciled == nil, let model {
            reconciled = model.selection.isEmpty && model.selectedTrackClipID == nil && model.errorMessage != "stale error"
        }
        let replies = ["feedback.list": "{\"notes\":[]}", "ai.constraints": "{\"constraints\":[]}",
                       "ai.runs": "{\"runs\":[]}", "script.get": "{\"spans\":[],\"source\":\"fixture\"}",
                       "review.get": "{\"items\":[],\"counts\":{}}", "audio.prepare": "{\"paths\":{}}"]
        guard let reply = replies[method] else { throw AppError("Unexpected edit pipeline RPC: \(method)") }
        return Data(reply.utf8)
    }
}

@MainActor
func runEditPipelineSelfCheck() async -> Bool {
    var failures: [String] = []
    func check(_ ok: Bool, _ message: String) { if !ok { failures.append(message) } }
    let refresh = ["feedback.list", "ai.constraints", "ai.runs", "script.get"]
    do {
        try await checkManualSentenceEdits()
        try await checkWaitingEditCancellation()
        try await checkPreviewPreparationOrdering()
        try await checkCancelledRebuildRetries()
        try await checkMotionPreviewReuse()
        failures += try await checkPushedTimeline()
        failures += try await checkQueuedTimelineEdits()
        for kind in ["timeline_edit", "trim", "ai_run", "history"] {
            for audio in ["none", "missing", "superseded", "prepared", "gain-missing", "gain-prepared", "legacy-missing", "legacy-prepared"] {
                let gain = audio.hasPrefix("gain") ? 6 : 0
                var timeline: [String: Any] = ["timebase": 30, "segments": [], "assets": [:],
                                               "sequence_format": ["width": 160, "height": 90, "fps": 30]]
                let clip: [String: Any] = ["id": "sound", "origin_id": "sound", "origin_kind": "placed", "kind": "audio", "track_id": "a1",
                                           "asset_id": "take", "start_frame": 0, "duration_frames": 30, "source_in": ["num": 0, "den": 1],
                                           "source_out": ["num": 1, "den": 1], "speed": 1, "visible": true, "opacity": 1, "policy": "speech",
                                           "talking_head": false, "suppressed": false]
                if audio.hasPrefix("legacy") {
                    timeline["segments"] = [["seg_id": "kept", "kind": "speech", "asset_id": "take", "source_in": ["num": 0, "den": 1],
                                             "source_out": ["num": 1, "den": 1], "timeline_start": ["num": 0, "den": 1],
                                             "duration": ["num": 1, "den": 1], "confidence": 1, "markers": [], "reasons": [], "boundary_source": "", "alternates": []]]
                } else {
                    timeline["track_layout"] = ["version": 1, "tracks": [["id": "a1", "kind": "audio", "name": "A1", "muted": false, "gain_db": gain,
                                                                       "visible": true, "locked": false, "required": false]],
                                                "clips": audio == "none" ? [] : [clip]]
                }
                if audio.contains("prepared") || audio == "gain-missing" {
                    let key = audio == "gain-prepared" ? "speech@12.000000" : "speech"
                    timeline["audio_paths"] = ["take": [key: "/missing-fixture.wav"]]
                }
                let object: [String: Any] = ["revision": 1, "can_undo": true, "can_redo": false, "timeline": timeline,
                                             "log": [["id": 1, "kind": kind == "history" ? "timeline_edit" : kind, "status": "applied", "note": "fixture"]]]
                let result = try JSONSerialization.data(withJSONObject: object)
                let rpc = EditPipelineRPC(result: result)
                rpc.supersede = audio == "superseded"
                let engine = EngineClient(requestHandler: { method, _ in try await rpc.call(method) })
                let model = AppModel()
                model.engine = engine
                model.waveforms["take"] = Waveform(rate: 20, peaks: [], regions: [])
                model.setClipSelection(["segment:gone"])
                model.setClipSelection(["gone"])
                model.errorMessage = "stale error"
                rpc.model = model
                if kind == "history" {
                    await model.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: result))
                } else {
                    check(await model.sendEdit(["kind": kind]) != nil, "\(kind)/\(audio): edit failed")
                }
                let deadline = Date().addingTimeInterval(1)
                while !(rpc.requests.contains("review.get") && rpc.requests.contains("script.get")) && Date() < deadline { try await Task.sleep(nanoseconds: 1_000_000) }
                let requested = rpc.requests.filter(refresh.contains)
                check(requested == refresh, "\(kind)/\(audio): refresh calls \(requested)")
                check(rpc.refreshedAfterPreview == true || audio == "superseded", "\(kind)/\(audio): refresh started before the preview rebuilt")
                let needsAudio = ["missing", "superseded", "gain-missing", "legacy-missing"].contains(audio)
                check(rpc.requests.contains("audio.prepare") == needsAudio, "\(kind)/\(audio): wrong audio preparation decision")
                check(rpc.reconciled == true, "\(kind)/\(audio): state was stale at the first RPC: \(rpc.requests), reconciled=\(String(describing: rpc.reconciled))")
                model.teardown()
            }
        }
    } catch { failures.append(String(describing: error)) }
    for failure in failures { print("FAIL  \(failure)") }
    if failures.isEmpty { print("PASS  32 edit pipelines: refreshes wait for the preview and survive a superseded rebuild; selection reconciles before RPC; audio keys include gain") }
    return failures.isEmpty
}

private final class HistoryPreviewPlayer: AVPlayer {
    var pauses = 0
    override func pause() { pauses += 1; super.pause() }
}

@MainActor
private func checkMotionPreviewReuse() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-history-motion-\(UUID())")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    let model = AppModel()
    defer { model.teardown(); try? FileManager.default.removeItem(at: root) }
    let source = root.appendingPathComponent("source.mp4")
    func generateSource(_ color: String) throws {
        try generate(["-f", "lavfi", "-i", "color=c=\(color):s=160x90:r=30:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", source.path], source)
    }
    try generateSource("white")
    let clip = TrackClip(id: "picture", originId: "picture", originKind: "placed", kind: "video", trackId: "v1", assetId: "take",
                         startFrame: 0, durationFrames: 60, sourceIn: Rational(num: 0, den: 1), sourceOut: Rational(num: 2, den: 1),
                         speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false)
    var timeline = Timeline(timebase: 30, segments: [], assets: ["take": AssetInfo(id: "take", path: source.path, filename: "source.mp4",
        width: 160, height: 90, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)],
        sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0)], clips: [clip])
    let rpc = EditPipelineRPC(result: Data())
    let owner = EngineClient(requestHandler: { method, _ in try await rpc.call(method) })
    model.engine = owner
    model.playerFactory = { HistoryPreviewPlayer(playerItem: $0) }
    try await model.buildReview(timeline: timeline, spans: [], summary: AlignSummary(takes: 1, sentences: 0, segments: 0,
        spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 2), using: owner)
    guard let player = model.player as? HistoryPreviewPlayer, let original = player.currentItem else { throw AppError("Missing motion history player") }
    let encoder = JSONEncoder()
    encoder.keyEncodingStrategy = .convertToSnakeCase
    var revision = 0
    func apply(_ value: Timeline) async throws {
        revision += 1
        let layout = try JSONSerialization.jsonObject(with: encoder.encode(value.trackLayout))
        let assets = value.assets.mapValues { asset -> [String: Any] in
            var wire: [String: Any] = ["id": asset.id, "path": asset.path, "filename": asset.filename,
                "width": asset.width, "height": asset.height, "fps": ["num": asset.fps.num, "den": asset.fps.den],
                "is_vfr": asset.isVfr, "has_audio": asset.hasAudio]
            if let duration = asset.durationS { wire["duration_s"] = duration }
            return wire
        }
        var wire: [String: Any] = ["timebase": value.timebase, "segments": [], "sequence_format": ["width": value.sequenceFormat.width,
            "height": value.sequenceFormat.height, "fps": value.sequenceFormat.fps], "track_layout": layout, "assets": assets]
        if let audio = value.audioPaths { wire["audio_paths"] = audio }
        let object: [String: Any] = ["revision": revision, "can_undo": true, "can_redo": false, "log": [],
                                     "timeline": wire]
        await model.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: object)))
    }
    let composition = original.asset
    let mix = original.audioMix
    let pauses = player.pauses
    timeline.trackLayout?.clips[0].motion = ClipMotion(offsetX: 20, offsetY: 0, scale: 0.5)
    try await apply(timeline)
    guard player.currentItem === original, original.asset === composition, original.audioMix === mix,
          player.pauses == pauses, !model.previewRebuilding, model.lastRebuildMs == nil else {
        throw AppError("Motion-only history rebuilt or paused the source composition")
    }
    let image = AVAssetImageGenerator(asset: original.asset)
    image.videoComposition = original.videoComposition
    let pixels = NSBitmapImageRep(cgImage: try image.copyCGImage(at: CMTime(value: 15, timescale: 30), actualTime: nil))
    guard (pixels.colorAt(x: 5, y: 45)?.usingColorSpace(.deviceRGB)?.greenComponent ?? 1) < 0.02,
          (pixels.colorAt(x: 80, y: 45)?.usingColorSpace(.deviceRGB)?.greenComponent ?? 0) > 0.95 else {
        throw AppError("Same-item motion did not change native rendered pixels")
    }
    player.playImmediately(atRate: 1)
    let deadline = Date().addingTimeInterval(2)
    while player.currentTime().seconds <= 0.05 {
        guard Date() < deadline else { throw AppError("Motion check playback did not start") }
        try await Task.sleep(nanoseconds: 1_000_000)
    }
    let playingPauses = player.pauses
    timeline.trackLayout?.clips[0].motion?.offsetX = 30
    try await apply(timeline)
    guard player.currentItem === original, player.rate == 1, player.pauses == playingPauses else {
        throw AppError("Motion-only history interrupted running playback")
    }
    player.pause()
    var pair = timeline
    pair.trackLayout?.tracks.append(TimelineTrack(id: "v2", kind: "video", name: "Second", muted: false, gainDb: 0))
    var other = clip
    other.id = "other"
    other.originId = "other"
    other.trackId = "v2"
    other.startFrame = 30
    other.durationFrames = 30
    other.sourceOut = Rational(num: 1, den: 1)
    pair.trackLayout?.clips.append(other)
    try await apply(pair)
    model.selectTrackClip(pair.trackLayout!.clips[0])
    guard let draft = ClipMotionPreview(model: model, clip: pair.trackLayout!.clips[0]) else { throw AppError("Missing clip-owned preview") }
    draft.update(ClipMotion(offsetX: 80, offsetY: 0, scale: 0.5))
    pair.trackLayout?.clips[1].motion = ClipMotion(offsetX: 10, offsetY: 0, scale: 1)
    try await apply(pair)
    draft.cancel()
    let accepted = (player.currentItem?.videoComposition?.instructions.first as? InsetVideoInstruction)?.configuration.layers?.first?.windows.first?.motion
    guard accepted == pair.trackLayout?.clips[0].motion else {
        throw AppError("Uncommitted clip A motion survived accepted clip B history: actual X=\(accepted?.offsetX ?? -1), expected X=30")
    }
    let acceptedImage = AVAssetImageGenerator(asset: player.currentItem!.asset)
    acceptedImage.videoComposition = player.currentItem!.videoComposition
    let acceptedPixels = NSBitmapImageRep(cgImage: try acceptedImage.copyCGImage(at: CMTime(value: 15, timescale: 30), actualTime: nil))
    guard (acceptedPixels.colorAt(x: 80, y: 45)?.usingColorSpace(.deviceRGB)?.greenComponent ?? 0) > 0.95 else {
        throw AppError("Discarded clip A draft still changed accepted native pixels")
    }
    guard let repainted = ClipMotionPreview(model: model, clip: pair.trackLayout!.clips[0]) else { throw AppError("Missing repaint preview") }
    repainted.update(ClipMotion(offsetX: 80, offsetY: 0, scale: 0.5))
    model.repaintPausedFrame()
    let current = repainted.isCurrent
    repainted.cancel()
    let kept = (player.currentItem?.videoComposition?.instructions.first as? InsetVideoInstruction)?.configuration.layers?.first?.windows.first?.motion
    guard current, kept == pair.trackLayout?.clips[0].motion else {
        throw AppError("A paused repaint broke the motion draft: current=\(current), X=\(kept?.offsetX ?? -1), expected X=30")
    }
    try await apply(timeline)
    timeline.trackLayout?.clips[0].opacity = 0.5
    try await apply(timeline)
    guard let changed = player.currentItem, changed !== original else { throw AppError("Opacity change incorrectly used motion-only reuse") }
    let built = try buildTrackComposition(timeline, layout: timeline.trackLayout!)
    guard let actualSource = built.sources.first else { throw AppError("Build omitted its source witnesses") }
    try generateSource("blue")
    guard PreviewAssetCache.shared.asset(source.path) !== actualSource else { throw AppError("A changed source kept its old build identity") }
    timeline.trackLayout?.clips[0].motion?.offsetX = 40
    try await apply(timeline)
    guard let refreshed = player.currentItem, refreshed !== changed else { throw AppError("Changed source did not force a rebuild") }
    model.engine = EngineClient(requestHandler: { method, _ in try await rpc.call(method) })
    timeline.trackLayout?.clips[0].motion?.offsetX = 50
    try await apply(timeline)
    guard let replacement = player.currentItem, replacement !== refreshed else { throw AppError("Replacement engine reused a retired preview") }
    let rawAudio = root.appendingPathComponent("original.wav")
    let preparedAudio = root.appendingPathComponent("prepared.wav")
    try generate(["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2", "-c:a", "pcm_s16le", rawAudio.path], rawAudio)
    try FileManager.default.copyItem(at: rawAudio, to: preparedAudio)
    var audioAssets = timeline.assets
    audioAssets["sound"] = AssetInfo(id: "sound", path: rawAudio.path, filename: "original.wav", width: 0, height: 0,
        fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)
    var audioTimeline = Timeline(timebase: timeline.timebase, segments: timeline.segments, assets: audioAssets,
        sequenceFormat: timeline.sequenceFormat, audioPaths: ["sound": ["source": preparedAudio.path]])
    audioTimeline.trackLayout = timeline.trackLayout
    audioTimeline.trackLayout?.tracks.append(TimelineTrack(id: "a1", kind: "audio", name: "Audio", muted: false, gainDb: 0))
    var sound = clip
    sound.id = "sound"
    sound.kind = "audio"
    sound.assetId = "sound"
    sound.trackId = "a1"
    audioTimeline.trackLayout?.clips.append(sound)
    try await apply(audioTimeline)
    for changedSource in [rawAudio, preparedAudio] {
        guard let before = player.currentItem else { throw AppError("Missing audio freshness item") }
        try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: 5)], ofItemAtPath: changedSource.path)
        audioTimeline.trackLayout?.clips[0].motion?.offsetX += 10
        try await apply(audioTimeline)
        guard let after = player.currentItem, after !== before else {
            throw AppError("Changed original or prepared audio reused its old composition")
        }
    }
    var racing = timeline
    racing.trackLayout?.clips = (0..<1000).map { index in
        var value = clip
        value.id = "race-\(index)"
        value.startFrame = index*60
        return value
    }
    let earlier = PreviewAssetCache.shared.asset(source.path)
    let nextSource = root.appendingPathComponent("next.mp4")
    try generate(["-f", "lavfi", "-i", "color=c=green:s=160x90:r=30:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", nextSource.path], nextSource)
    try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: 5)], ofItemAtPath: nextSource.path)
    let building = Task.detached { try buildTrackComposition(racing, layout: racing.trackLayout!) }
    let replacing = Task.detached {
        try await Task.sleep(nanoseconds: 10_000_000)
        _ = try FileManager.default.replaceItemAt(source, withItemAt: nextSource, backupItemName: nil, options: .usingNewMetadataOnly)
    }
    let raced: BuiltPreview
    do { raced = try await building.value }
    catch { _ = try? await replacing.value; throw error }
    try await replacing.value
    let latest = PreviewAssetCache.shared.asset(source.path)
    guard earlier !== latest, raced.sources.contains(where: { $0 === earlier }), raced.sources.contains(where: { $0 === latest }) else {
        throw AppError("Build did not retain both actual sources across the file replacement")
    }
    try FileManager.default.removeItem(at: source)
    audioTimeline.trackLayout?.clips[0].motion?.offsetX += 10
    let shown = player.currentItem
    try await apply(audioTimeline)
    guard shown != nil, player.currentItem === shown, model.errorMessage?.contains("preview rebuild failed") == true else {
        throw AppError("A failed rebuild after a missing source dropped the picture or hid the error")
    }
    print("PASS motion history retains item/audio/composition and running playback; pixels change; opacity, changed sources and retired owners rebuild; a missing source keeps the last picture and shows the error")
}

@MainActor
private final class PreviewPreparationGate {
    let refresh = EditPipelineRPC(result: Data())
    var pending: [CheckedContinuation<Data, Error>] = []
    var requests = 0
    var active = 0
    var maximum = 0

    func call(_ method: String) async throws -> Data {
        guard method == "audio.prepare" else { return try refresh.call(method) }
        requests += 1
        active += 1
        maximum = max(maximum, active)
        defer { active -= 1 }
        return try await withCheckedThrowingContinuation { pending.append($0) }
    }

    func release(failing: Bool) {
        let held = pending
        pending = []
        for request in held {
            if failing { request.resume(throwing: AppError("Held audio failed")) }
            else { request.resume(returning: Data("{\"paths\":{}}".utf8)) }
        }
    }
}

@MainActor
private func checkPreviewPreparationOrdering() async throws {
    func wait(_ label: String, _ ready: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(2)
        while !ready() {
            guard Date() < deadline else { throw AppError("Timed out waiting for \(label)") }
            await Task.yield()
        }
    }
    var missing = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    let sound = TrackClip(id: "held", originId: "sound", originKind: "placed", kind: "audio", trackId: "a1", assetId: "take",
                          startFrame: 0, durationFrames: 30, sourceIn: Rational(num: 0, den: 1), sourceOut: Rational(num: 1, den: 1),
                          speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false)
    missing.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "a1", kind: "audio", name: "Sound", muted: false, gainDb: 0)], clips: [sound])
    var queued = missing
    queued.trackLayout?.clips[0].id = "queued"
    let empty = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    for outcome in ["success", "failure", "switch"] {
        let model = AppModel()
        defer { model.teardown() }
        let old = PreviewPreparationGate()
        model.engine = EngineClient(requestHandler: { method, _ in try await old.call(method) })
        let first = Task { await model.applyInsetTimeline(missing) }
        try await wait("held preparation") { old.pending.count == 1 }
        let second = Task { await model.applyInsetTimeline(queued) }
        try await wait("queued generation") { model.timeline?.trackLayout?.clips.first?.id == "queued" }
        let replacement = PreviewPreparationGate()
        var current: Task<Void, Never>?
        if outcome == "switch" {
            model.resetToSetup()
            model.engine = EngineClient(requestHandler: { method, _ in try await replacement.call(method) })
            current = Task { await model.applyInsetTimeline(missing) }
            try await wait("replacement preparation") { replacement.pending.count == 1 }
        }
        await model.applyInsetTimeline(empty)
        old.release(failing: outcome != "success")
        replacement.release(failing: false)
        await first.value
        await second.value
        await current?.value
        guard old.requests == 1, old.maximum == 1, replacement.maximum <= 1,
              model.timeline?.trackLayout == nil, !model.previewRebuilding, model.errorMessage == nil else {
            throw AppError("Overlapping, stale or retired audio preparation changed the latest preview: \(outcome)")
        }
    }
    print("PASS audio preparation serializes per engine; stale success/failure and retired owners cannot replace the latest preview")
}

@MainActor
private final class ScriptedPreparation {
    let refresh = EditPipelineRPC(result: Data())
    let answers: [Error?]
    var requests = 0

    init(_ answers: [Error?]) { self.answers = answers }

    func call(_ method: String) async throws -> Data {
        guard method == "audio.prepare" else { return try refresh.call(method) }
        requests += 1
        if requests <= answers.count, let error = answers[requests - 1] { throw error }
        return Data("{\"paths\":{}}".utf8)
    }
}

@MainActor
private func checkCancelledRebuildRetries() async throws {
    var missing = Timeline(timebase: 30, segments: [], assets: ["take": AssetInfo(id: "take", path: "/missing/take.mp4", filename: "take.mp4",
        width: 160, height: 90, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)],
        sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    let sound = TrackClip(id: "held", originId: "sound", originKind: "placed", kind: "audio", trackId: "a1", assetId: "take",
                          startFrame: 0, durationFrames: 30, sourceIn: Rational(num: 0, den: 1), sourceOut: Rational(num: 1, den: 1),
                          speed: 1, visible: false, opacity: 1, policy: "source", talkingHead: false, suppressed: false)
    missing.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "a1", kind: "audio", name: "Sound", muted: false, gainDb: 0)], clips: [sound])
    let empty = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    let cancelled = RpcError(code: -32004, message: "cancelled")
    for (outcome, answers) in [("retry", [cancelled, nil]), ("cancelled-twice", [cancelled, cancelled]),
                               ("failure", [AppError("Held audio failed")])] as [(String, [Error?])] {
        let model = AppModel()
        defer { model.teardown() }
        let preparation = ScriptedPreparation(answers)
        let engine = EngineClient(requestHandler: { method, _ in try await preparation.call(method) })
        model.engine = engine
        try await model.buildReview(timeline: empty, spans: [], summary: AlignSummary(takes: 1, sentences: 0, segments: 0,
            spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 1), using: engine)
        guard let shown = model.player?.currentItem else { throw AppError("No preview before the cancelled rebuild: \(outcome)") }
        await model.applyInsetTimeline(missing)
        let failed = outcome == "failure"
        guard preparation.requests == answers.count, !model.previewRebuilding,
              failed ? model.errorMessage?.contains("preview rebuild failed") == true : model.errorMessage == nil,
              outcome == "retry" ? model.player?.currentItem != nil : model.player?.currentItem === shown else {
            throw AppError("A cancelled or failed rebuild lost the picture or retried wrongly: \(outcome), \(preparation.requests) requests, \(model.errorMessage ?? "no error")")
        }
    }
    print("PASS a rebuild stopped by Cancel runs once more without an error; a second Cancel or a failure keeps the last picture")
}

@MainActor
private func checkWaitingEditCancellation() async throws {
    for action in ["cancel", "switch", "cancel-and-switch"] {
        let rpc = EditPipelineRPC(result: Data())
        let engine = EngineClient(requestHandler: { method, _ in try await rpc.call(method) })
        let model = AppModel()
        model.engine = engine
        model.brollPreparationInFlight = true
        let edit = Task { await model.sendEdit(["kind": "timeline_edit"], on: engine) }
        let deadline = Date().addingTimeInterval(1)
        while model.brollMutationCount == 0 {
            guard Date() < deadline else { throw AppError("Edit did not wait for preparation") }
            await Task.yield()
        }
        if action.contains("cancel") { edit.cancel() }
        if action.contains("switch") {
            model.resetToSetup()
            model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Stale edit reached the replacement engine") })
        }
        model.brollPreparationInFlight = false
        let result = await edit.value
        guard result == nil, rpc.requests.isEmpty, model.brollMutationCount == 0, model.errorMessage == nil else {
            throw AppError("A cancelled or retired edit wrote after waiting: \(action)")
        }
        model.teardown()
    }
    print("PASS cancelled and retired edits cannot send after preparation or change the replacement owner")
}

@MainActor
private final class PushedTimelineRPC {
    let refresh = EditPipelineRPC(result: Data())
    var edits: [Int?] = []
    var replies: [Data] = []

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        guard method == "edits.apply" else { return try refresh.call(method) }
        edits.append(params?["expected_revision"] as? Int)
        guard !replies.isEmpty else { throw RpcError(code: -32010, message: "The timeline changed. Start the edit again.") }
        return replies.removeFirst()
    }
}

@MainActor
private func checkPushedTimeline() async throws -> [String] {
    var failures: [String] = []
    let unreadable = "The timeline changed but could not be shown. Open the project again."
    func edit(_ revision: Int, _ ids: [String]) throws -> Data {
        let clips = ids.enumerated().map { index, id -> [String: Any] in
            ["id": id, "origin_id": id, "origin_kind": "placed", "kind": "audio", "track_id": "a1", "asset_id": "take",
             "start_frame": index*30, "duration_frames": 30, "source_in": ["num": 0, "den": 1], "source_out": ["num": 1, "den": 1],
             "speed": 1, "visible": true, "opacity": 1, "policy": "speech", "talking_head": false, "suppressed": false]
        }
        let timeline: [String: Any] = ["timebase": 30, "segments": [], "assets": [:], "audio_paths": ["take": ["speech": "/missing-fixture.wav"]],
            "sequence_format": ["width": 160, "height": 90, "fps": 30],
            "track_layout": ["version": 1, "clips": clips, "tracks": [["id": "a1", "kind": "audio", "name": "A1", "muted": false, "gain_db": 0,
                                                                       "visible": true, "locked": false, "required": false]]]]
        return try JSONSerialization.data(withJSONObject: ["revision": revision, "can_undo": revision > 1, "can_redo": false, "log": [], "timeline": timeline])
    }
    func push(_ engine: EngineClient, _ result: Data?) throws {
        var line: [String: Any] = ["jsonrpc": "2.0", "method": "timeline.changed"]
        if let result { line["params"] = ["result": try JSONSerialization.jsonObject(with: result)] }
        engine.handleLine(try JSONSerialization.data(withJSONObject: line))
    }
    func settled(_ ready: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(1)
        while !ready(), Date() < deadline { try? await Task.sleep(nanoseconds: 1_000_000) }
        try? await Task.sleep(nanoseconds: 20_000_000)
        return ready()
    }
    func quiet() async { try? await Task.sleep(nanoseconds: 50_000_000) }
    let stub = PushedTimelineRPC()
    let engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
    let model = AppModel()
    defer { model.teardown() }
    model.engine = engine
    model.waveforms["take"] = Waveform(rate: 20, peaks: [], regions: [])
    func place(_ revision: Int, _ ids: [String]) async throws {
        await model.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: edit(revision, ids)))
    }

    try await place(1, ["keep", "gone"])
    model.setClipSelection(["keep", "gone"])
    model.playheadS = 0.5
    try push(engine, edit(2, ["keep"]))
    let replaced = await settled { model.editRevision == 2 }
    if !replaced || model.timeline?.trackLayout?.clips.map(\.id) != ["keep"]
        || model.selectedClipIDs != ["keep"] || model.playheadS != 0.5 || !model.canUndo {
        failures.append("pushed timeline: a newer one did not replace the timeline, prune the selection, keep the playhead and enable Undo")
    }

    try await place(2, ["keep"])
    try push(engine, edit(1, ["keep", "gone"]))
    await quiet()
    if model.timeline?.trackLayout?.clips.count != 1 || model.editRevision != 2 {
        failures.append("pushed timeline: an older one replaced a newer timeline")
    }

    model.errorMessage = nil
    try push(engine, Data("{\"revision\":\"broken\"}".utf8))
    let brokenShown = await settled { model.errorMessage == unreadable }
    model.errorMessage = nil
    try push(engine, nil)
    let emptyShown = await settled { model.errorMessage == unreadable }
    if !brokenShown || !emptyShown || model.editRevision != 2 {
        failures.append("pushed timeline: one that cannot be read did not show the toast")
    }

    try await place(9, ["keep"])
    model.engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
    try push(engine, edit(10, ["keep", "gone"]))
    await quiet()
    if model.editRevision != 9 {
        failures.append("pushed timeline: a retired engine changed the timeline")
    }
    if let current = model.engine { try push(current, edit(10, ["keep", "gone"])) }
    let adopted = await settled { model.editRevision == 10 }
    if !adopted {
        failures.append("pushed timeline: a replacement engine's push was not applied")
    }
    if failures.isEmpty {
        print("PASS pushed timelines apply in order for the model's own engine; unreadable ones show a toast")
    }
    return failures
}

@MainActor
private final class QueuedEditEngine {
    struct State: Equatable { var outs = ["one": 60, "two": 60]; var muted = false }
    let refresh = EditPipelineRPC(result: Data())
    var revision = 0
    var state = State()
    var past: [State] = []
    var future: [State] = []
    var sent: [String] = []
    var holdNext = false
    var held: CheckedContinuation<Void, Never>?
    var failNext = false

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        let refused = RpcError(code: -32005, message: "The timeline changed. Start the edit again.")
        switch method {
        case "edits.apply":
            let op = params?["op"] as? [String: Any] ?? [:]
            let expected = params?["expected_revision"] as? Int
            sent.append("\(op["action"] as? String ?? "?") \(op["clip_id"] as? String ?? op["track_id"] as? String ?? "?")@\(expected.map(String.init) ?? "none")")
            if holdNext { holdNext = false; await withCheckedContinuation { held = $0 } }
            if failNext { failNext = false; throw refused }
            guard expected == revision else { throw refused }
            past.append(state); future = []
            if op["action"] as? String == "trim", let id = op["clip_id"] as? String, let out = op["source_out_s"] as? Double {
                state.outs[id] = Int((out*30).rounded())
            }
            if op["action"] as? String == "track_settings", let muted = op["muted"] as? Bool { state.muted = muted }
        case "edits.undo", "edits.redo":
            let expected = params?["expected_revision"] as? Int
            sent.append("\(method)@\(expected.map(String.init) ?? "none")")
            guard expected == nil || expected == revision else { throw refused }
            let undo = method == "edits.undo"
            guard let next = undo ? past.popLast() : future.popLast() else { throw refused }
            if undo { future.append(state) } else { past.append(state) }
            state = next
        default:
            return try refresh.call(method)
        }
        revision += 1
        return try reply()
    }

    func reply() throws -> Data {
        let clips = ["one", "two"].enumerated().map { index, id -> [String: Any] in
            ["id": id, "origin_id": id, "origin_kind": "placed", "kind": "audio", "track_id": "a1", "asset_id": "take",
             "start_frame": index*90, "duration_frames": state.outs[id]!, "source_in": ["num": 0, "den": 30], "source_out": ["num": state.outs[id]!, "den": 30],
             "speed": 1, "visible": true, "opacity": 1, "policy": "speech", "talking_head": false, "suppressed": false]
        }
        let timeline: [String: Any] = ["timebase": 30, "segments": [], "assets": [:], "audio_paths": ["take": ["speech": "/missing-fixture.wav"]],
            "sequence_format": ["width": 160, "height": 90, "fps": 30],
            "track_layout": ["version": 1, "clips": clips, "tracks": [["id": "a1", "kind": "audio", "name": "A1", "muted": state.muted, "gain_db": 0,
                                                                       "visible": true, "locked": false, "required": false]]]]
        return try JSONSerialization.data(withJSONObject: ["revision": revision, "can_undo": !past.isEmpty, "can_redo": !future.isEmpty,
                                                           "log": [], "timeline": timeline])
    }
}

@MainActor
private func checkQueuedTimelineEdits() async throws -> [String] {
    var failures: [String] = []
    func settled(_ ready: () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(3)
        while !ready(), Date() < deadline { try? await Task.sleep(nanoseconds: 1_000_000) }
        try? await Task.sleep(nanoseconds: 50_000_000)
        return ready()
    }
    func open(undoable: Bool = false) async throws -> (QueuedEditEngine, AppModel) {
        let stub = QueuedEditEngine()
        if undoable { stub.past = [stub.state] }
        let model = AppModel()
        model.engine = EngineClient(requestHandler: { method, params in try await stub.call(method, params) })
        model.waveforms["take"] = Waveform(rate: 20, peaks: [], regions: [])
        await model.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: stub.reply()))
        return (stub, model)
    }
    func clip(_ model: AppModel, _ id: String) -> TrackClip? { model.timeline?.trackLayout?.clips.first { $0.id == id } }
    func trim(_ id: String, to frames: Int) -> [String: Any] {
        ["action": "trim", "clip_id": id, "source_in_s": 0.0, "source_out_s": Double(frames)/30]
    }

    do {
        let (stub, model) = try await open()
        defer { model.teardown() }
        if let one = clip(model, "one") { model.selectTrackClip(one) }
        stub.holdNext = true
        for _ in 0..<5 { model.nudgeSelectedEdge(frames: -1) }
        _ = await settled { stub.held != nil }
        stub.holdNext = true
        stub.held?.resume()
        stub.held = nil
        _ = await settled { stub.held != nil }
        let shown = model.landingClips.first { $0.id == "one" }?.durationFrames
        if clip(model, "one")?.durationFrames != 59 || shown != 55 {
            failures.append("queued edits: the first reply left the preview at \(shown ?? -1) frames instead of the last nudge's 55")
        }
        stub.held?.resume()
        stub.held = nil
        _ = await settled { stub.sent.count >= 5 && model.brollMutationCount == 0 && model.landingClips.isEmpty }
        let expected = (0..<5).map { "trim one@\($0)" }
        if stub.sent != expected || clip(model, "one")?.durationFrames != 55 || model.editRevision != 5
            || !model.landingClips.isEmpty || model.errorMessage?.contains("Edit not applied") == true {
            failures.append("queued edits: five quick nudges sent \(stub.sent), left \(clip(model, "one")?.durationFrames ?? -1) frames at revision "
                + "\(model.editRevision) with \(model.landingClips.count) previews and error \(model.errorMessage ?? "none")")
        }
    }

    do {
        let (stub, model) = try await open(undoable: true)
        defer { model.teardown() }
        guard let one = clip(model, "one"), let two = clip(model, "two"), let a1 = model.timeline?.trackLayout?.tracks.first, model.canUndo else {
            throw AppError("Queued edit fixture is missing its clips, track or Undo")
        }
        model.brollPreparationInFlight = true
        model.trimTrackClip(one, edge: "out", deltaSeconds: -1.0/30)
        model.trimTrackClip(two, edge: "out", deltaSeconds: -1.0/30)
        model.setTrack(a1, "muted", true)
        model.undo()
        _ = await settled { model.brollMutationCount > 0 }
        model.brollPreparationInFlight = false
        _ = await settled { stub.sent.count >= 4 && model.brollMutationCount == 0 && model.landingClips.isEmpty }
        let order = ["trim one@0", "trim two@1", "track_settings a1@2", "edits.undo@3"]
        let muted = { model.timeline?.trackLayout?.tracks.first?.muted }
        if stub.sent != order || clip(model, "one")?.durationFrames != 59 || clip(model, "two")?.durationFrames != 59 || muted() != false {
            failures.append("queued edits: edits waiting for media sent \(stub.sent), left clips \(clip(model, "one")?.durationFrames ?? -1) "
                + "and \(clip(model, "two")?.durationFrames ?? -1) frames, A1 muted \(String(describing: muted()))")
        }
        model.redo()
        if await !settled({ muted() == true && model.brollMutationCount == 0 }) || stub.sent.last != "edits.redo@4" {
            failures.append("queued edits: Redo after queued Undo did not mute A1 again: \(stub.sent)")
        }
    }

    do {
        let (stub, model) = try await open(undoable: true)
        defer { model.teardown() }
        if let one = clip(model, "one") { model.selectTrackClip(one) }
        stub.holdNext = true
        model.nudgeSelectedEdge(frames: -1)
        model.undo()
        model.nudgeSelectedEdge(frames: -1)
        _ = await settled { stub.held != nil }
        stub.held?.resume()
        stub.held = nil
        _ = await settled { stub.sent.count >= 3 && model.brollMutationCount == 0 && model.landingClips.isEmpty }
        if stub.sent != ["trim one@0", "edits.undo@1", "trim one@0"] || clip(model, "one")?.durationFrames != 60 {
            failures.append("queued edits: a nudge built before a queued Undo was sent as \(stub.sent), leaving \(clip(model, "one")?.durationFrames ?? -1) frames")
        }
    }

    do {
        let (stub, model) = try await open(undoable: true)
        defer { model.teardown() }
        stub.past.append(stub.state)
        model.undo()
        model.undo()
        _ = await settled { stub.sent.count >= 2 && model.brollMutationCount == 0 }
        if stub.sent != ["edits.undo@0", "edits.undo@1"] || model.editRevision != 2 {
            failures.append("queued edits: two quick Undo presses sent \(stub.sent) and reached revision \(model.editRevision)")
        }
    }

    do {
        let (stub, model) = try await open()
        defer { model.teardown() }
        stub.holdNext = true
        let fadeIn = model.editTracks(["action": "clip_opacity", "clip_id": "one", "video_fade_in_frames": 12, "video_fade_out_frames": 0])
        let fadeOut = model.editTracks(["action": "clip_opacity", "clip_id": "one", "video_fade_in_frames": 0, "video_fade_out_frames": 9])
        _ = await settled { stub.held != nil }
        stub.held?.resume()
        stub.held = nil
        await fadeIn?.value
        await fadeOut?.value
        if stub.sent != ["clip_opacity one@0", "clip_opacity one@0"] || model.editRevision != 1 {
            failures.append("queued edits: an edit built from the saved timeline overwrote the edit before it: \(stub.sent)")
        }
    }

    do {
        let (stub, model) = try await open()
        defer { model.teardown() }
        stub.failNext = true
        let failed = model.editTracks(trim("one", to: 59))
        let dependent = model.editTracks(trim("one", to: 58))
        await failed?.value
        await dependent?.value
        let afterFailure = stub.sent
        model.errorMessage = nil
        await model.editTracks(trim("one", to: 58))?.value
        if afterFailure != ["trim one@0"] || stub.sent != ["trim one@0", "trim one@0"] || clip(model, "one")?.durationFrames != 58 {
            failures.append("queued edits: after a failed trim the engine saw \(stub.sent); a dependent edit must not send and a fresh one must")
        }
    }

    do {
        let (stub, model) = try await open()
        defer { model.teardown() }
        model.brollPreparationInFlight = true
        let first = model.editTracks(trim("one", to: 59))
        let dependent = model.editTracks(trim("one", to: 58))
        _ = await settled { model.brollMutationCount > 0 }
        model.resetToSetup()
        let replacement = EditPipelineRPC(result: Data())
        model.engine = EngineClient(requestHandler: { method, _ in try await replacement.call(method) })
        model.brollPreparationInFlight = false
        await first?.value
        await dependent?.value
        if !stub.sent.isEmpty || !replacement.requests.isEmpty {
            failures.append("queued edits: a project switch still sent \(stub.sent) to the old engine and \(replacement.requests) to the new one")
        }
    }

    if failures.isEmpty {
        print("PASS queued trims, track settings and Undo apply in input order on the latest revision; stale edits are still refused; a failure or project switch stops the rest")
    }
    return failures
}

@MainActor
func runEditLatencySelfCheck(project: String) async -> Bool {
    setbuf(stdout, nil)
    let model = AppModel()
    let engine = EngineClient()
    var window: NSWindow?
    defer { model.teardown(); engine.terminate(); window?.orderOut(nil) }
    do {
        try engine.start()
        let engineName = ProcessInfo.processInfo.environment["GRAYCUT_HISTORY_ENGINE"] ?? "local"
        let _: Data = try await engine.call("initialize", ["engine": engineName])
        let (bundle, metadata) = try ProjectBundle.open(URL(fileURLWithPath: project))
        model.adopt(bundle, metadata)
        model.inputURLs = metadata.inputs.map { URL(fileURLWithPath: $0) }
        model.engine = engine
        var params: [String: Any] = ["project": project, "inputs": metadata.inputs]
        if metadata.script != nil { params["script"] = bundle.scriptPath.path }
        if let vocabulary = metadata.vocabulary { params["vocabulary"] = vocabulary }
        let _: Data = try await engine.call("project.open", params)
        let summary = try await engine.call("align", as: AlignSummary.self)
        let baseline = try await engine.call("timeline.get", as: Timeline.self)
        let prepared = try await engine.prepareAudio(baseline)
        let script = try await engine.call("script.get", as: ScriptResult.self)
        let history = ProcessInfo.processInfo.environment["GRAYCUT_HISTORY_LATENCY"] == "1"
        let owner = history ? EngineClient(requestHandler: { method, params in
            let start = DispatchTime.now().uptimeNanoseconds
            let result = try await engine.call(method, params)
            print("history-rpc \(method) \(Double(DispatchTime.now().uptimeNanoseconds-start)/1e6) ms bytes=\(result.count)")
            return result
        }) : engine
        model.engine = owner
        try await model.buildReview(timeline: prepared, spans: script.spans, summary: summary, using: owner)
        model.phase = .review
        if history {
            return try await measureHistoryLatency(model, engine: engine, proxy: owner, projectParams: params)
        }
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
        let native = NSWindow(contentRect: NSRect(x: -6000, y: -6000, width: 1500, height: 650), styleMask: .borderless, backing: .buffered, defer: false)
        native.isReleasedWhenClosed = false
        native.contentView = host
        native.orderFront(nil)
        window = native
        guard let clip = baseline.trackLayout?.clips.first(where: { clip in
            clip.kind == "video" && clip.durationFrames > 10 && baseline.trackLayout?.tracks.first(where: { $0.id == clip.trackId })?.locked == false
        }) else { throw AppError("No unlocked video clip to trim") }
        model.selectTrackClip(clip)
        model.selectedEdge = "out"
        let waveformIDs = Set(baseline.trackLayout?.enabledAudioClips.map { $0.assetId } ?? [])
        let deadline = Date().addingTimeInterval(60)
        while !waveformIDs.isSubset(of: Set(model.waveforms.keys)) || !engine.isIdle {
            guard Date() < deadline else { throw AppError("Initial waveform requests did not finish") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        host.layoutSubtreeIfNeeded()
        print("fixture clips=\(baseline.trackLayout?.clips.count ?? 0) tracks=\(baseline.trackLayout?.tracks.count ?? 0)")
        for index in 1...5 {
            guard let before = model.selectedTrackClip else { throw AppError("Trim selection disappeared") }
            let revision = model.editRevision
            print("nudge \(index) commit")
            let started = DispatchTime.now().uptimeNanoseconds
            model.nudgeSelectedEdge(frames: -1)
            let deadline = Date().addingTimeInterval(60)
            while model.editRevision <= revision || model.previewRebuilding {
                if let error = model.errorMessage { throw AppError(error) }
                guard Date() < deadline else { throw AppError("Nudge \(index) did not finish") }
                try await Task.sleep(nanoseconds: 1_000_000)
            }
            let elapsed = Double(DispatchTime.now().uptimeNanoseconds - started) / 1e6
            if let error = model.errorMessage { throw AppError(error) }
            guard let after = model.selectedTrackClip, after.durationFrames == before.durationFrames-1,
                  after.sourceOut.seconds < before.sourceOut.seconds else { throw AppError("Nudge \(index) did not trim one frame") }
            print("nudge \(index) commit-to-preview \(String(format: "%.1f", elapsed)) ms revision=\(model.editRevision)")
        }
        print("PASS  five engine-backed arrow nudges rebuilt the preview")
        return true
    } catch {
        print("FAIL  edit latency: \(error)")
        return false
    }
}

@MainActor
private func measureHistoryLatency(_ model: AppModel, engine: EngineClient, proxy: EngineClient, projectParams: [String: Any]) async throws -> Bool {
    guard let player = model.player else { throw AppError("Missing history player") }
    let history = try await engine.call("edits.list", as: EditLog.self)
    model.editLog = history.log
    model.canUndo = history.canUndo
    model.canRedo = history.canRedo
    model.adopt(words: try await engine.call("words.get", as: WordsResult.self).words)
    model.transcriptCues = try await engine.call("transcript.get", as: TranscriptCues.self).cues
    await model.refreshBroll()
    for id in Set(model.timeline?.trackLayout?.enabledAudioClips.map(\.assetId) ?? []) {
        model.waveforms[id] = try await engine.call("waveform.get", ["asset_id": id], as: Waveform.self)
    }
    let window = NSWindow(contentRect: NSRect(x: 80, y: 80, width: 1280, height: 800),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    let host = NSHostingView(rootView: ReviewView().environmentObject(model))
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    NSApplication.shared.activate(ignoringOtherApps: true)
    defer { window.close() }
    func playerLayer(_ view: NSView) -> AVPlayerLayer? {
        if let layer = view.layer as? AVPlayerLayer { return layer }
        return view.subviews.lazy.compactMap { playerLayer($0) }.first
    }
    func waitUntil(_ label: String, _ ready: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(30)
        while !ready() {
            if let error = model.errorMessage { throw AppError(error) }
            guard Date() < deadline else { throw AppError("Timed out waiting for \(label)") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    try await waitUntil("warmup") { engine.isIdle && !model.previewRebuilding }
    guard let target = model.timeline?.trackLayout?.clips.first(where: { $0.kind == "video" && $0.visible && !$0.suppressed }),
          let timebase = model.timeline?.timebase else { throw AppError("History fixture has no visible video") }
    let seekTime = Double(target.startFrame)/Double(timebase)+min(0.5, Double(target.durationFrames)/Double(timebase)/2)
    model.selectTrackClip(target)
    host.layoutSubtreeIfNeeded()
    guard let initialItem = player.currentItem else { throw AppError("Missing initial history item") }
    let initialOutput = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
    initialItem.add(initialOutput)
    model.seek(toSeconds: seekTime)
    try await waitUntil("initial displayed frame") {
        initialOutput.copyPixelBuffer(forItemTime: CMTime(seconds: seekTime, preferredTimescale: 600), itemTimeForDisplay: nil) != nil
            && playerLayer(host)?.isReadyForDisplay == true
    }
    initialItem.remove(initialOutput)
    print("history-fixture clips=\(model.timeline?.trackLayout?.clips.count ?? 0) records=\(model.editLog.count)")
    var shades: [Int] = []
    var signatures: [UInt64] = []
    func frameShade(_ pixel: CVPixelBuffer) -> Int {
        CVPixelBufferLockBaseAddress(pixel, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixel, .readOnly) }
        let base = CVPixelBufferGetBaseAddress(pixel)!.assumingMemoryBound(to: UInt8.self)
        let offset = CVPixelBufferGetBytesPerRow(pixel)*CVPixelBufferGetHeight(pixel)/2+20*4
        return Int(base[offset])+Int(base[offset+1])+Int(base[offset+2])
    }
    for index in 0..<10 {
        try await waitUntil("previous refresh") { engine.isIdle && proxy.isIdle && !model.previewRebuilding }
        let revision = model.editRevision
        let previousItem = player.currentItem
        let started = DispatchTime.now().uptimeNanoseconds
        let undo = index.isMultiple(of: 2)
        if undo { model.undo() } else { model.redo() }
        try await waitUntil("history publication") { model.editRevision > revision }
        let publication = Double(DispatchTime.now().uptimeNanoseconds-started)/1e6
        try await waitUntil("history composition") { !model.previewRebuilding }
        let rebuilt = Double(DispatchTime.now().uptimeNanoseconds-started)/1e6
        guard let item = player.currentItem else { throw AppError("History lost the preview item") }
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
        item.add(output)
        model.seek(toSeconds: seekTime)
        var pixel: CVPixelBuffer?
        try await waitUntil("changed frame") {
            pixel = output.copyPixelBuffer(forItemTime: CMTime(seconds: seekTime, preferredTimescale: 600), itemTimeForDisplay: nil)
            guard let pixel, playerLayer(host)?.isReadyForDisplay == true else { return false }
            return undo ? frameShade(pixel) > 30 : frameShade(pixel) < 10
        }
        let visible = Double(DispatchTime.now().uptimeNanoseconds-started)/1e6
        guard let pixel else { throw AppError("History frame was missing") }
        CVPixelBufferLockBaseAddress(pixel, .readOnly)
        let base = CVPixelBufferGetBaseAddress(pixel)!.assumingMemoryBound(to: UInt8.self)
        let offset = CVPixelBufferGetBytesPerRow(pixel)*CVPixelBufferGetHeight(pixel)/2+20*4
        let shade = Int(base[offset])+Int(base[offset+1])+Int(base[offset+2])
        var signature: UInt64 = 14695981039346656037
        for offset in stride(from: 0, to: CVPixelBufferGetDataSize(pixel), by: 64) {
            signature = (signature ^ UInt64(base[offset])) &* 1099511628211
        }
        CVPixelBufferUnlockBaseAddress(pixel, .readOnly)
        shades.append(shade)
        signatures.append(signature)
        item.remove(output)
        guard model.canUndo && model.canRedo == undo, player.rate == 0 else { throw AppError("History buttons or paused playback were wrong") }
        let expectedX: Double = undo ? 0 : 100
        guard model.timeline?.trackLayout?.clips.first(where: { $0.id == target.id })?.motion?.offsetX == expectedX else {
            throw AppError("History published the wrong motion state")
        }
        print("history-sample \(index+1) \(undo ? "undo" : "redo") publication=\(publication) rebuilt=\(rebuilt) visible=\(visible) ms rebuild=\(model.lastRebuildMs ?? -1) shade=\(shade) revision=\(model.editRevision) item_reused=\(item === previousItem)")
        window.contentView?.layoutSubtreeIfNeeded()
    }
    guard stride(from: 0, to: signatures.count, by: 2).allSatisfy({ signatures[$0] != signatures[$0+1] }) else {
        throw AppError("Undo/Redo did not alternate the actual motion pixels: \(signatures)")
    }
    if ProcessInfo.processInfo.environment["GRAYCUT_HISTORY_VERIFY"] == "1" {
        let expected = model.timeline?.trackLayout?.clips
        player.isMuted = true
        player.playImmediately(atRate: 1)
        try await waitUntil("running playback") { player.currentTime().seconds > seekTime+0.05 }
        for undo in [true, false] {
            let revision = model.editRevision
            if undo { model.undo() } else { model.redo() }
            try await waitUntil("running history") { model.editRevision > revision && !model.previewRebuilding && player.rate == 1 }
        }
        player.pause()
        try await waitUntil("running refresh") { engine.isIdle && proxy.isIdle }
        let count = model.editLog.count
        for _ in 0..<3 { model.undo() }
        try await waitUntil("queued undos") { model.editLog.count == count-3 && !model.previewRebuilding && engine.isIdle && proxy.isIdle }
        for _ in 0..<3 { model.redo() }
        try await waitUntil("queued redos") { model.editLog.count == count && !model.previewRebuilding && engine.isIdle && proxy.isIdle }
        guard model.timeline?.trackLayout?.clips == expected, !model.canRedo else { throw AppError("Queued history returned the wrong state") }
        let _: Data = try await engine.call("project.open", projectParams)
        let _: AlignSummary = try await engine.call("align", as: AlignSummary.self)
        let reopened = try await engine.call("timeline.get", as: Timeline.self)
        guard reopened.trackLayout?.clips == expected else { throw AppError("Reopen lost the final history state") }
        print("PASS running history resumes playback; three queued Undo/Redo actions retain order and reopen preserves the final state")
    }
    print("PASS ten alternating saved history actions published changed native frames and valid history buttons")
    return true
}

@MainActor
private func checkManualSentenceEdits() async throws {
    let segment = Segment(segId: "0", spanId: 0, kind: "speech", assetId: "take",
                          sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 60, den: 30),
                          timelineStart: Rational(num: 0, den: 30), duration: Rational(num: 60, den: 30),
                          confidence: 1, markers: [], reasons: [], boundarySource: "fixture", alternates: [])
    for hasLayout in [false, true] {
        for kind in ["restore_pause", "merge", "alternate"] {
            let model = AppModel()
            defer { model.teardown() }
            var timeline = Timeline(timebase: 30, segments: [segment], assets: [:],
                                    sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
            if hasLayout { timeline.trackLayout = TrackLayout(version: 1, tracks: [], clips: []) }
            model.timeline = timeline
            var captured: [String: Any]?
            model.engine = EngineClient(requestHandler: { method, params in
                guard method == "edits.apply" else { throw AppError("Unexpected manual edit RPC: \(method)") }
                captured = params?["op"] as? [String: Any]
                throw AppError("Captured manual edit")
            })
            switch kind {
            case "restore_pause": model.restorePause("0", edge: "out")
            case "merge": model.mergeActiveWithNext()
            default: model.chooseAlternate(spanId: 0, Alternate(assetId: "other", spokenLo: 1, spokenHi: 3, score: 1))
            }
            let deadline = Date().addingTimeInterval(2)
            while captured == nil && Date() < deadline { try await Task.sleep(nanoseconds: 1_000_000) }
            guard captured?["kind"] as? String == "group", captured?["footprint"] as? Bool == true,
                  let ops = captured?["ops"] as? [[String: Any]], ops.count == 1, ops[0]["kind"] as? String == kind else {
                throw AppError("Manual \(kind) did not move tracks with layout=\(hasLayout): \(String(describing: captured))")
            }
        }
    }
    print("PASS  manual pause, merge and read edits use track-moving groups with or without a saved layout")
}
