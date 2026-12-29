import AppKit
import AVFoundation
import Combine

private actor ChatHandsRequests {
    private(set) var methods: [String] = []

    func reject(_ method: String) throws -> Data {
        methods.append(method)
        throw AppError("Stubbed request: \(method)")
    }
}

@MainActor
func runChatHandsSelfCheck(evidence: String) async -> Bool {
    func check(_ condition: Bool, _ message: String) throws {
        if !condition { throw AppError(message) }
    }

    func until(_ message: String, timeout: TimeInterval = 3, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            try check(Date() < deadline, message)
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }

    do {
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let file = root.appendingPathComponent("source.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=8",
                      "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8",
                      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", file.path], file)
        let asset = AssetInfo(id: "source", path: file.path, filename: file.lastPathComponent, width: 160, height: 90,
                              fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)
        let format = SequenceFormat(width: 160, height: 90, fps: 30)
        let paths = [asset.id: ["source": file.path]]
        let tracks = [TimelineTrack(id: "v1", kind: "video", name: "Picture", muted: false, gainDb: 0),
                      TimelineTrack(id: "a1", kind: "audio", name: "Sound", muted: false, gainDb: 0)]
        let clips = tracks.map { track in
            TrackClip(id: track.id, originId: "first", originKind: "placed", kind: track.kind, trackId: track.id,
                      assetId: asset.id, startFrame: 0, durationFrames: 240,
                      sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 240, den: 30), speed: 1,
                      visible: true, opacity: 1, policy: "source", talkingHead: false, linkId: "first", suppressed: false)
        }
        var layout = TrackLayout(version: 1, tracks: tracks, clips: clips)
        var timeline = Timeline(timebase: 30, segments: [], assets: [asset.id: asset], sequenceFormat: format, audioPaths: paths)
        timeline.trackLayout = layout
        let model = AppModel()
        defer { model.teardown() }
        let requests = ChatHandsRequests()
        let owner = EngineClient(requestHandler: { method, _ in try await requests.reject(method) })
        model.engine = owner
        try await model.buildReview(timeline: timeline, spans: [],
            summary: AlignSummary(takes: 1, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 8),
            using: owner)
        guard let player = model.player else { throw AppError("The check has no player") }
        player.isMuted = true
        try await until("The player did not become ready", timeout: 5) { player.currentItem?.status == .readyToPlay }
        model.waveforms[asset.id] = Waveform(rate: 20, peaks: [], regions: [])
        model.chat.turn = ChatTurn(token: "t", id: "t")

        func action(_ fields: [String: Any], turn: String = "t") throws {
            var event = fields
            event["turn_id"] = turn
            event["type"] = "action"
            model.receiveChatEvent(try JSONSerialization.data(withJSONObject: event))
        }

        func edit(_ revision: Int) throws -> EditResult {
            let encoder = JSONEncoder()
            encoder.keyEncodingStrategy = .convertToSnakeCase
            func json<T: Encodable>(_ value: T) throws -> Any {
                try JSONSerialization.jsonObject(with: encoder.encode(value))
            }
            let payload: [String: Any] = [
                "revision": revision, "can_undo": true, "can_redo": false, "log": [],
                "timeline": ["timebase": 30, "segments": [],
                             "assets": [asset.id: ["id": asset.id, "path": asset.path, "filename": asset.filename,
                                                   "width": asset.width, "height": asset.height, "fps": try json(asset.fps),
                                                   "is_vfr": asset.isVfr, "has_audio": asset.hasAudio]],
                             "sequence_format": try json(format), "audio_paths": paths, "track_layout": try json(layout)]
            ]
            return try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: payload))
        }

        func stopped(at end: Double) -> Bool {
            player.rate == 0 && !model.isPlaying && model.playEndS == nil && model.playheadS == end
                && abs(player.currentTime().seconds - end) < 0.05
        }

        model.seek(toSeconds: 4)
        try await until("The starting seek did not finish") { abs(player.currentTime().seconds - 4) < 0.05 }
        try action(["play_s": 1, "play_to_s": 2])
        try await until("The chat did not seek back and start playing at 1x") {
            player.rate == 1 && (1..<2).contains(player.currentTime().seconds)
        }
        try await until("The chat did not stop exactly at 2") { stopped(at: 2) }
        print("PASS a chat play seeks, plays at normal speed and stops at its end")

        try action(["play_s": 1])
        try await until("Unbounded playback did not start") { player.rate == 1 }
        try action(["stop": true])
        try check(player.rate == 0 && !model.isPlaying && model.playEndS == nil, "Stop did not pause playback")
        print("PASS stop stops a chat play")

        var extra = clips[0]
        extra.id = "extra"
        extra.originId = "extra"
        extra.linkId = nil
        extra.startFrame = 240
        extra.durationFrames = 30
        extra.sourceOut = Rational(num: 30, den: 30)
        layout.clips.append(extra)
        let first = try edit(model.editRevision + 1)
        var sawRebuild = false
        let observation = model.$previewRebuilding.sink { sawRebuild = sawRebuild || $0 }
        try action(["play_s": 0.5, "play_to_s": 3])
        try await until("Playback did not reach the edit point") { (1..<3).contains(player.currentTime().seconds) }
        await model.applyEditResult(first)
        try check(sawRebuild && !model.previewRebuilding && model.playEndS == 3, "The rebuild lost the stop point")
        observation.cancel()
        try await until("Playback did not resume after the edit") { player.rate == 1 }
        try await until("Playback did not stop at 3 after the edit") { stopped(at: 3) }
        print("PASS a timeline change during a chat play resumes and still stops at the end")

        let manual: [(String, () throws -> Void)] = [
            ("toggle", model.togglePlay), ("pause", model.pausePlayback),
            ("forward", model.playForward), ("reverse", model.playReverse),
            ("seek", { model.seek(toSeconds: 2) }), ("chat seek", { try action(["seek_s": 2.0]) })
        ]
        for (name, control) in manual {
            try action(["play_s": 1, "play_to_s": 6])
            try await until("Playback did not start before \(name)") { player.rate == 1 }
            try control()
            try check(model.playEndS == nil, "\(name) left the stop point set")
            model.pausePlayback()
        }
        print("PASS the creator's own play, pause, seek and the chat's seek clear the end")

        try action(["play_s": 1, "play_to_s": 6])
        try action(["play_s": 1, "play_to_s": 2])
        try check(model.playEndS == 2, "The new play did not replace the stop point")
        try await until("Playback did not stop at the replacement end") { stopped(at: 2) }
        print("PASS a new chat play replaces the end")

        layout.clips.removeLast()
        let next = try edit(model.editRevision + 1)
        let rebuild = Task { await model.applyEditResult(next) }
        let deadline = Date().addingTimeInterval(3)
        while !model.previewRebuilding && model.editRevision < next.revision && Date() < deadline { await Task.yield() }
        try check(model.previewRebuilding, "The second edit did not enter a rebuild")
        try action(["play_s": 1, "play_to_s": 2])
        model.togglePlay()
        model.playForward()
        model.playReverse()
        try check(player.rate == 0 && model.playEndS == 2, "A transport shortcut changed playback during the rebuild")
        await rebuild.value
        try await until("Playback did not start after the rebuild") { player.rate == 1 }
        try await until("Playback did not stop after the rebuild") { stopped(at: 2) }
        print("PASS a chat play that arrives during a rebuild starts after it")

        try action(["play_s": 1, "play_to_s": 2], turn: "other")
        try await Task.sleep(nanoseconds: 300_000_000)
        try check(player.rate == 0 && model.playEndS == nil && model.playheadS == 2, "Another turn moved the player")
        print("PASS an action of another turn does nothing")

        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 1000, height: 100))
        let document = NSView(frame: NSRect(x: 0, y: 0, width: 30000, height: 100))
        scroll.documentView = document
        let view = ScrollZoomCatcher.PassthroughView(frame: document.bounds)
        document.addSubview(view)
        let anchor = ScrollZoomCatcher.Coordinator()
        anchor.view = view
        let zoom = TimelineZoom()
        zoom.anchor = anchor
        zoom.fit(laneWidth: 1000, totalSeconds: 300)
        zoom.show(startS: 80, endS: 100, totalSeconds: 300)
        view.layout()
        try check(zoom.pointsPerSecond == 50 && abs(scroll.contentView.bounds.minX - 4000) < 0.5,
                  "The requested stretch did not fill the lane")
        zoom.show(startS: 100, endS: 101, totalSeconds: 300)
        view.layout()
        try check(zoom.pointsPerSecond == 140 && abs(scroll.contentView.bounds.minX - (100.5 * 140 - 500)) < 0.5,
                  "The short stretch was not centred at maximum zoom")
        print("PASS fit_view fills the lane with the stretch")

        let hidden = TimelineZoom()
        hidden.show(startS: 1, endS: 2, totalSeconds: 6)
        try check(hidden.pointsPerSecond == 25, "Fit changed the zoom without a lane")
        hidden.fit(laneWidth: 200, totalSeconds: 6)
        let initialScale = hidden.pointsPerSecond
        hidden.show(startS: 3, endS: 3, totalSeconds: 6)
        try check(hidden.pointsPerSecond == initialScale, "Fit changed the zoom for an empty stretch")
        print("PASS fit_view does nothing without a lane or with an empty stretch")

        model.timelineZoom.fit(laneWidth: 200, totalSeconds: 1)
        try action(["fit_start_s": 1, "fit_end_s": 5])
        try check(model.timelineZoom.pointsPerSecond == 50, "The fit action did not use the new timeline length")
        try check(ChatTool(name: "play", summary: "80.0 to 100.0").line == "Played 1:20 to 1:40"
                  && ChatTool(name: "play", summary: "from 80.0").line == "Played from 1:20"
                  && ChatTool(name: "stop", summary: "").line == "Stopped playback"
                  && ChatTool(name: "fit_view", summary: "80.0 to 100.0").line == "Showed 1:20 to 1:40 on the timeline",
                  "The activity lines have the wrong wording")
        print("PASS a fit_view action reaches the model's zoom and activity lines use clock times")

        let methods = await requests.methods
        let editReads = ["ai.runs", "feedback.list", "review.get", "script.get"]
        try check(methods.sorted() == (["waveform.get"] + editReads + editReads).sorted(),
                  "Engine requests differed from the initial load and edit refreshes: \(methods)")
        try check(model.editRevision == next.revision, "The chat actions changed the edit revision")
        print("PASS the three actions send nothing to the engine or change the revision")
        return true
    } catch {
        print("FAIL chat hands: \(error)")
        return false
    }
}
