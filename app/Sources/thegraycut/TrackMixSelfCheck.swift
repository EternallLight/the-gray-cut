import AVFoundation
import Foundation

private final class TrackMixCheckPlayer: AVPlayer {
    var pauses = 0
    override func pause() { pauses += 1; super.pause() }
}

private func check(_ condition: Bool, _ message: String) throws {
    if !condition { throw AppError(message) }
}

private func editReply(_ timeline: Timeline, revision: Int) throws -> Data {
    try JSONSerialization.data(withJSONObject: ["revision": revision, "can_undo": true, "can_redo": false,
        "timeline": ["timebase": 30, "segments": [], "assets": timeline.assets.mapValues { asset in
            ["id": asset.id, "path": asset.path, "filename": asset.filename, "width": asset.width, "height": asset.height,
             "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": true] as [String: Any]
        }, "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "track_layout": try JSONSerialization.jsonObject(with: JSONEncoder().encode(timeline.trackLayout!))], "log": []])
}

private func refreshReply(_ method: String) throws -> Data {
    let reply: [String: Any]
    switch method {
    case "feedback.list": reply = ["notes": []]
    case "ai.constraints": reply = ["constraints": []]
    case "ai.runs": reply = ["runs": []]
    case "script.get": reply = ["spans": [], "source": "fixture"]
    case "review.get": reply = ["items": [], "counts": [:]]
    case "waveform.get": reply = ["rate": 20, "peaks": [], "regions": []]
    default: throw AppError("unexpected engine request: \(method)")
    }
    return try JSONSerialization.data(withJSONObject: reply)
}

@MainActor
private final class SoundSwitchRPC {
    var timeline: Timeline
    var prepared: [[String]] = []
    var waveforms: [String] = []
    private var revision = 0

    init(_ timeline: Timeline) { self.timeline = timeline }

    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        switch method {
        case "edits.apply":
            let op = params?["op"] as? [String: Any] ?? [:]
            if op["action"] as? String == "audio_enabled" {
                guard let enabled = op["enabled"] as? Bool,
                      let index = timeline.trackLayout?.clips.firstIndex(where: { $0.id == op["clip_id"] as? String }) else {
                    throw AppError("check sent the wrong sound edit")
                }
                timeline.trackLayout?.clips[index].suppressed = !enabled
            }
            revision += 1
            return try editReply(timeline, revision: revision)
        case "audio.prepare":
            let ids = (params?["assets"] as? [[String: Any]] ?? []).compactMap { $0["id"] as? String }
            prepared.append(ids)
            let paths = ids.map { ($0, ["source": timeline.assets[$0]!.path]) }
            return try JSONSerialization.data(withJSONObject: ["paths": Dictionary(paths) { first, _ in first }])
        case "waveform.get":
            waveforms.append(params?["asset_id"] as? String ?? "")
            return try refreshReply(method)
        default: return try refreshReply(method)
        }
    }
}

@MainActor
private func checkSwitchedOffSound(root: URL) async throws {
    var assets: [String: AssetInfo] = [:]
    for id in ["voice", "screen", "mixed"] {
        let file = root.appendingPathComponent("\(id).mp4")
        try generate(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=20", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", file.path], file)
        assets[id] = AssetInfo(id: id, path: file.path, filename: file.lastPathComponent, width: 160, height: 90,
                               fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)
    }
    func clip(_ id: String, _ asset: String, on track: String, start: Int = 0, frames: Int = 600, soundOff: Bool = false) -> TrackClip {
        TrackClip(id: id, originId: id, originKind: "placed", kind: track == "v1" ? "video" : "audio", trackId: track, assetId: asset,
                  startFrame: start, durationFrames: frames, sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: frames, den: 30),
                  speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: soundOff)
    }
    var empty = Timeline(timebase: 30, segments: [], assets: assets, sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    empty.trackLayout = TrackLayout(version: 1, tracks: ["v1", "a1", "a2", "a3"].map {
        TimelineTrack(id: $0, kind: $0 == "v1" ? "video" : "audio", name: $0, muted: false, gainDb: 0)
    }, clips: [])
    let rpc = SoundSwitchRPC(empty)
    let model = AppModel()
    defer { model.teardown() }
    let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    model.engine = engine
    model.playerFactory = { item in
        let player = AVPlayer(playerItem: item)
        player.isMuted = true
        return player
    }
    try await model.buildReview(timeline: empty, spans: [], summary: AlignSummary(takes: 0, sentences: 0, segments: 0, spansCovered: 0,
        spansUncovered: 0, flaggedSegments: 0, seconds: 0), using: engine)
    guard let player = model.player else { throw AppError("sound switch check has no player") }

    func edit(_ op: [String: Any], placing clips: [TrackClip] = [], prepares: [String]?, waveform: String?, sounds: [[String]], _ step: String) async throws {
        rpc.timeline.trackLayout?.clips += clips
        let shown = player.currentItem
        let expectedPrepares = rpc.prepared + (prepares.map { [$0] } ?? [])
        let expectedWaveforms = rpc.waveforms + (waveform.map { [$0] } ?? [])
        await model.editTracks(op)?.value
        for _ in 0..<500 where rpc.waveforms.count < expectedWaveforms.count { try await Task.sleep(nanoseconds: 10_000_000) }
        try check(rpc.prepared == expectedPrepares, "\(step): prepared sound \(rpc.prepared), expected \(expectedPrepares)")
        try check(rpc.waveforms == expectedWaveforms, "\(step): asked for waveforms \(rpc.waveforms), expected \(expectedWaveforms)")
        try check(model.errorMessage == nil && !model.previewRebuilding && player.currentItem !== shown,
                  "\(step): the preview was not rebuilt: \(model.errorMessage ?? "no error")")
        let built = (player.currentItem?.asset as? AVComposition)?.tracks.filter { $0.mediaType == .audio }.map { track in
            track.segments.filter { !$0.isEmpty }.compactMap { $0.sourceURL?.deletingPathExtension().lastPathComponent }
        }
        try check(built == sounds, "\(step): the preview plays \(built ?? []), expected \(sounds)")
    }
    try await edit(["action": "place"], placing: [clip("picture", "screen", on: "v1"), clip("sound", "screen", on: "a2", soundOff: true)],
                   prepares: nil, waveform: nil, sounds: [[]], "only a switched-off sound")
    try await edit(["action": "place"], placing: [clip("voice", "voice", on: "a1")],
                   prepares: ["voice"], waveform: "voice", sounds: [["voice"], []], "a heard sound beside a switched-off one")

    model.togglePlay()
    for _ in 0..<500 where player.currentTime().seconds <= 0 { try await Task.sleep(nanoseconds: 10_000_000) }
    let playedTo = player.currentTime().seconds
    try check(player.rate == 1 && playedTo > 0, "sound switch check did not start playing")
    try await edit(["action": "audio_enabled", "clip_id": "sound", "enabled": true],
                   prepares: ["screen", "voice"], waveform: "screen", sounds: [["voice"], ["screen"]], "sound switched on while playing")
    for _ in 0..<500 where player.currentTime().seconds <= playedTo+0.5 { try await Task.sleep(nanoseconds: 10_000_000) }
    try check(player.rate == 1 && player.currentTime().seconds > playedTo+0.5, "playback did not resume by itself after the sound was switched on")

    try await edit(["action": "place"], placing: [clip("mixed-on", "mixed", on: "a3", frames: 300),
                                                  clip("mixed-off", "mixed", on: "a3", start: 300, frames: 300, soundOff: true)],
                   prepares: ["screen", "voice", "mixed"], waveform: "mixed", sounds: [["voice"], ["screen"], ["mixed"]],
                   "one source with a heard and a switched-off clip")
    print("PASS  switched-off sound is not prepared; switching it on while playing prepares it once and playback resumes")
}

private func mixedSamples(_ asset: AVAsset, _ mix: AVAudioMix?, from start: Int = 0, frames: Int = 90, channels: Int = 1) throws -> [Float] {
    let reader = try AVAssetReader(asset: asset)
    reader.timeRange = CMTimeRange(start: CMTime(value: Int64(start), timescale: 30), duration: CMTime(value: Int64(frames), timescale: 30))
    let output = AVAssetReaderAudioMixOutput(audioTracks: (asset as SyncTrackAccess).tracks(withMediaType: .audio),
        audioSettings: [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 48000, AVNumberOfChannelsKey: channels,
                        AVLinearPCMBitDepthKey: 32, AVLinearPCMIsFloatKey: true, AVLinearPCMIsNonInterleaved: false])
    output.audioMix = mix
    try check(reader.canAdd(output), "cannot read mixed audio")
    reader.add(output)
    try check(reader.startReading(), "mixed audio reader did not start")
    var mixed: [Float] = []
    while let sample = output.copyNextSampleBuffer() {
        guard let block = CMSampleBufferGetDataBuffer(sample) else { throw AppError("mixed audio has no sample data") }
        let length = CMBlockBufferGetDataLength(block)
        var samples = [Float](repeating: 0, count: length/MemoryLayout<Float>.size)
        let status = samples.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: $0.baseAddress!) }
        try check(status == noErr, "could not copy mixed audio samples")
        mixed += samples
    }
    try check(reader.status == .completed && !mixed.isEmpty, "mixed audio reader did not finish")
    return mixed
}

private func level(_ samples: [Float]) -> Double {
    sqrt(samples.reduce(0) { $0+Double($1)*Double($1) }/Double(samples.count))
}

private func soundTimeline(_ tracks: [TimelineTrack], _ clips: [TrackClip], source: URL, boosted: URL) -> Timeline {
    let sound = AssetInfo(id: "sound", path: source.path, filename: source.lastPathComponent, width: 0, height: 0,
                          fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)
    var timeline = Timeline(timebase: 30, segments: [], assets: ["sound": sound],
                            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30),
                            audioPaths: ["sound": ["source": source.path, "source@12.000000": boosted.path]])
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: clips)
    return timeline
}

private func soundClip(on track: String, start: Int = 0, frames: Int, from: Int = 0, fadeIn: Int = 0, fadeOut: Int = 0) -> TrackClip {
    TrackClip(id: "\(track)-\(start)", originId: "\(track)-\(start)", originKind: "placed", kind: "audio", trackId: track,
              assetId: "sound", startFrame: start, durationFrames: frames, sourceIn: Rational(num: from, den: 30), sourceOut: Rational(num: from+frames, den: 30),
              speed: 1, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false,
              audioFadeInFrames: fadeIn, audioFadeOutFrames: fadeOut)
}

private func gained(_ source: URL, _ gain: Double) throws -> URL {
    let file = source.deletingPathExtension().appendingPathExtension("\(gain).wav")
    try generate(["-i", source.path, "-af", "volume=\(gain)dB", "-c:a", "pcm_f32le", file.path], file)
    return file
}

private func checkGainSamples(root: URL) throws {
    let source = root.appendingPathComponent("loud.wav")
    try generate(["-f", "lavfi", "-i", "aevalsrc=0.98*sin(2*PI*330*t):s=48000:d=3", "-c:a", "pcm_s16le", source.path], source)
    let gains: [Double?] = [-60, -6, 0, 0.1, 3, 6, 11, 12, nil]
    let files = try Dictionary(uniqueKeysWithValues: gains.compactMap { $0 }.map { ($0, AVURLAsset(url: try gained(source, $0))) })
    // AVFoundation renders a fade-out into a full-volume clip differently each run.
    let clips = [soundClip(on: "a1", frames: 30, fadeOut: 5), soundClip(on: "a1", start: 30, frames: 30, from: 45, fadeIn: 8),
                 soundClip(on: "a1", start: 60, frames: 30, from: 10, fadeOut: 6), soundClip(on: "a2", start: 15, frames: 35, from: 20, fadeIn: 6),
                 soundClip(on: "a2", start: 50, frames: 40)]
    var worst: Float = 0, loudest: Float = 0
    for (index, gain) in gains.enumerated() {
        let pair = ["a1": gain, "a2": gains[(index+4)%gains.count]]
        let tracks = pair.keys.sorted().map { TimelineTrack(id: $0, kind: "audio", name: $0, muted: pair[$0]! == nil, gainDb: pair[$0]! ?? 6) }
        let timeline = soundTimeline(tracks, clips, source: source, boosted: files[12]!.url)
        let built = try buildTrackComposition(timeline, layout: timeline.trackLayout!)
        let rendered = try mixedSamples(built.comp, built.audio)

        let reference = AVMutableComposition(), mix = AVMutableAudioMix()
        for (id, gain) in pair.sorted(by: { $0.key < $1.key }) {
            let track = reference.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)!
            let parameter = AVMutableAudioMixInputParameters()
            parameter.trackID = track.trackID
            parameter.setVolume(1, at: .zero)
            func range(_ start: Int, _ frames: Int) -> CMTimeRange {
                CMTimeRange(start: CMTime(value: Int64(start), timescale: 30), duration: CMTime(value: Int64(frames), timescale: 30))
            }
            for clip in clips where clip.trackId == id && gain != nil {
                let start = clip.startFrame, frames = clip.durationFrames, fadeIn = clip.audioFadeInFrames!, fadeOut = clip.audioFadeOutFrames!
                try track.insertTimeRange(range(clip.sourceIn.num, frames), of: (files[gain!]! as SyncTrackAccess).tracks(withMediaType: .audio)[0], at: range(start, 0).start)
                parameter.setVolume(1, at: range(start, 0).start)
                if fadeIn > 0 { parameter.setVolumeRamp(fromStartVolume: 0, toEndVolume: 1, timeRange: range(start, fadeIn)) }
                if fadeOut > 0 { parameter.setVolumeRamp(fromStartVolume: 1, toEndVolume: 0, timeRange: range(start+frames-fadeOut, fadeOut)) }
            }
            mix.inputParameters.append(parameter)
        }
        let expected = try mixedSamples(reference, mix)
        let names = pair.sorted { $0.key < $1.key }.map { $0.value.map { "\($0) dB" } ?? "mute" }.joined(separator: " and ")
        try check(rendered.count == expected.count, "\(names): rendered \(rendered.count) samples, expected \(expected.count)")
        let peak = rendered.prefix(24000).map(abs).max()!, wanted = gain.map { Float(0.98*pow(10, $0/20)) } ?? 0
        try check(abs(peak-wanted) <= wanted*0.001, "\(names): the first track peaks at \(peak), expected \(wanted)")
        for (at, (got, want)) in zip(rendered, expected).enumerated() where abs(got-want) > 1e-5+1e-5*abs(want) {
            throw AppError("\(names): sample \(at) is \(got), expected \(want)")
        }
        worst = max(worst, zip(rendered, expected).map { abs($0-$1) }.max()!)
        loudest = max(loudest, peak)
    }
    print("AUDIO  \(gains.count) gain pairs match files made at the exact gain; largest sample difference \(worst); loudest single track \(loudest)")
}

private func checkExportedGain(root: URL) async throws {
    let source = root.appendingPathComponent("quiet.wav"), movie = root.appendingPathComponent("gain.mp4")
    try generate(["-f", "lavfi", "-i", "aevalsrc=0.3*sin(2*PI*330*t):s=48000:d=2", "-c:a", "pcm_s16le", source.path], source)
    let timeline = soundTimeline([TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: 3)],
                                 [soundClip(on: "a1", frames: 60)], source: source, boosted: try gained(source, 12))
    let preview = try buildTrackComposition(timeline, layout: timeline.trackLayout!)
    try await writeNativeMovie(timeline, to: movie)
    let shown = try level(mixedSamples(preview.comp, preview.audio, from: 6, frames: 48))
    let exported = try level(mixedSamples(AVURLAsset(url: movie), nil, from: 6, frames: 48))
    let difference = 20*log10(exported/shown)
    print("AUDIO  +3 dB level in the preview \(shown); in the exported movie \(exported); difference \(difference) dB")
    try check(abs(difference) < 0.1, "the exported movie is \(difference) dB away from the preview")
}

private func checkClipSound(root: URL) async throws {
    let source = root.appendingPathComponent("clip-sound.wav")
    try generate(["-f", "lavfi", "-i", "aevalsrc=0.2*sin(2*PI*1000*t):s=48000:d=9", "-c:a", "pcm_s16le", source.path], source)
    func sound(_ track: String, _ start: Int, _ frames: Int, _ gainDb: Double? = nil, in fadeIn: Int? = nil, out fadeOut: Int? = nil,
               from: Int = 0, automatic: Int = 0, speed: Double = 1) -> TrackClip {
        var clip = soundClip(on: track, start: start, frames: frames, from: from, fadeIn: automatic, fadeOut: automatic)
        clip.gainDb = gainDb
        clip.soundFadeInFrames = fadeIn
        clip.soundFadeOutFrames = fadeOut
        clip.speed = speed
        clip.sourceOut = Rational(num: from+Int(Double(frames)*speed), den: 30)
        return clip
    }
    let gains = ["a1": 0.0, "a2": 0, "a3": 6, "a4": 0, "a5": 0]
    let parts: [(name: String, clips: [TrackClip])] = [
        ("touching clips at 0 and -12 dB", [sound("a1", 0, 60, 0), sound("a1", 60, 50, -12), sound("a1", 740, 40, 0, in: 20), sound("a1", 780, 40, -12, from: 40)]),
        ("own 1 s fade-in and 3 s fade-out", [sound("a2", 120, 180, in: 30, out: 90, automatic: 3)]),
        ("track +6 dB with clips at 0, +9 and -20 dB", [sound("a3", 300, 60), sound("a3", 360, 60, 9), sound("a3", 420, 60, -20)]),
        ("sped-up clip at -6 dB with fades", [sound("a4", 480, 120, -6, in: 30, out: 30, speed: 1.5)]),
        ("only the tiny automatic fade", [sound("a5", 600, 60, 0, in: 0, out: 0, automatic: 3)]),
        ("own fade-out beside the automatic fade-in", [sound("a5", 660, 60, out: 30, automatic: 3)]),
        ("clip at +4 dB on a 0 dB track", [sound("a5", 820, 40, 4)]),
    ]
    let clips = parts.flatMap(\.clips)
    let timeline = soundTimeline(gains.keys.sorted().map { TimelineTrack(id: $0, kind: "audio", name: $0, muted: false, gainDb: gains[$0]!) },
                                 clips, source: source, boosted: try gained(source, 12))
    let built = try buildTrackComposition(timeline, layout: timeline.trackLayout!)
    let frames = clips.map { $0.startFrame+$0.durationFrames }.max()!
    let window = 960, full = try level(mixedSamples(AVURLAsset(url: source), nil, channels: 2))
    func decibels(_ samples: [Float]) -> [Double] {
        stride(from: 0, to: samples.count-window+1, by: window).map { 20*log10(max(1e-6, level(Array(samples[$0..<$0+window]))/full)) }
    }
    // AVFoundation plays stretched sound about 4 ms late.
    let stretchLag = 0.12
    func wanted(_ clip: TrackClip, _ frame: Double) -> Double {
        let (fadeIn, fadeOut) = clip.soundFades, at = frame-Double(clip.startFrame)-(clip.speed == 1 ? 0 : stretchLag)
        func share(_ position: Double, _ fade: Int) -> Double {
            fade > 0 && position < Double(fade) ? (pow(position/Double(fade), 2)+pow(0.3/Double(fade), 2)/12).squareRoot() : 1
        }
        let share = min(share(at, fadeIn), share(Double(clip.durationFrames)-at, fadeOut))
        return min(12, gains[clip.trackId]!+(clip.gainDb ?? 0))+20*log10(max(share, 1e-6))
    }
    let settleFrames = 0.022*30
    func errors(_ got: [Double]) -> [Double] {
        parts.map { part in
            part.clips.flatMap { clip in
                got.indices.compactMap { index -> Double? in
                    let frame = (Double(index)+0.5)*0.3, loud = gains[clip.trackId]!+(clip.gainDb ?? 0)
                    guard frame-0.15 > Double(clip.startFrame)+settleFrames, frame+0.149 < Double(clip.startFrame+clip.durationFrames),
                          wanted(clip, frame) > min(12, loud)-26 else { return nil }
                    return abs(got[index]-wanted(clip, frame))
                }
            }.max() ?? .infinity
        }
    }
    // Time stretching comes out louder in about one run of twenty.
    func measure(_ render: (Int) async throws -> [Float]) async throws -> (levels: [Double], misses: [Double]) {
        var levels: [Double] = []
        for attempt in 0..<3 {
            levels = decibels(try await render(attempt))
            if errors(levels)[3] < 0.1 { break }
        }
        return (levels, errors(levels))
    }
    let (played, misses) = try await measure { _ in try mixedSamples(built.comp, built.audio, frames: frames, channels: 2) }
    let (exported, movieMisses) = try await measure { attempt in
        let movie = root.appendingPathComponent("clip-sound-\(attempt).mp4")
        try await writeNativeMovie(timeline, to: movie)
        return try mixedSamples(AVURLAsset(url: movie), nil, frames: frames, channels: 2)
    }
    for (index, part) in parts.enumerated() {
        print(String(format: "AUDIO  %@: largest error %.3f dB in the player, %.3f dB in the movie", part.name, misses[index], movieMisses[index]))
    }
    let burst = [played, exported].map { $0[1000..<1600].max()! > 12.1 }
    print(String(format: "AUDIO  loudest 10 ms on the +6 dB track: %.2f dB in the player, %.2f dB in the movie", played[1000..<1600].max()!, exported[1000..<1600].max()!))
    print(String(format: "AUDIO  tiny fade: %.1f dB in the first 10 ms, %.2f dB after 100 ms", played[2000], played[2011]))
    try check(misses.allSatisfy { $0 < 0.1 }, "a clip volume or fade is wrong in the player")
    try check(movieMisses.allSatisfy { $0 < 0.1 }, "a clip volume or fade is wrong in the movie")
    try check(burst == [false, false], "a cut between clips of different volume bursts above +12 dB")
    try check(played[2000] < -20, "a clip without its own fade lost the tiny automatic fade")
}

@MainActor
func runTrackMixSelfCheck(evidence: String) async -> Bool {
    do {
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        var assets: [String: AssetInfo] = [:]
        var paths: [String: [String: String]] = [:]
        for i in 0..<10 {
            let file = root.appendingPathComponent("source-\(i).mp4")
            try generate(["-f", "lavfi", "-i", "color=c=blue:s=160x90:r=30:d=2",
                          "-f", "lavfi", "-i", "sine=frequency=\(440+i*20):sample_rate=48000:duration=2",
                          "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", file.path], file)
            let id = "source-\(i)"
            assets[id] = AssetInfo(id: id, path: file.path, filename: file.lastPathComponent, width: 160, height: 90,
                                   fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)
            paths[id] = ["source": file.path]
        }
        for (sourceCount, count) in [(60, 62), (60, 63), (60, 64), (20, 21)] {
            var graphic = OverlayClip(clipId: "graphic", assetId: "source-0", sourceIn: Rational(num: 0, den: 30),
                                      sourceOut: Rational(num: sourceCount, den: 30), timelineStart: Rational(num: 0, den: 30),
                                      duration: Rational(num: count, den: 30), speed: Double(sourceCount) / Double(count),
                                      ownerSectionId: nil, runId: nil)
            graphic.kind = "motion_graphics"
            var fixture = Timeline(timebase: 30, segments: [], assets: assets,
                                   sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
            fixture.overlays = [graphic]
            let built = try buildComposition(fixture)
            let sounds = built.comp.tracks(withMediaType: .audio).filter { track in track.segments.contains { !$0.isEmpty } }
            try check(sounds.count == (count == 62 ? 1 : 0), "graphics audio lost the strict five-percent boundary")
            if let sound = sounds.first {
                try check(abs(sound.timeRange.duration.seconds - Double(count) / 30) < 0.001,
                          "graphics sound did not follow its stretched picture")
            }
        }
        print("PASS graphics sound survives a stretch under five percent and matches picture duration")
        let tracks = [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0),
                      TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: 0),
                      TimelineTrack(id: "a2", kind: "audio", name: "Music", muted: false, gainDb: 0)]
        let clips = (0..<50).flatMap { i in
            tracks.map { track in
                TrackClip(id: "\(track.id)-\(i)", originId: "\(i)", originKind: "placed", kind: track.kind, trackId: track.id,
                          assetId: "source-\(i%10)", startFrame: i*30, durationFrames: 30,
                          sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 30, den: 30), speed: 1,
                          visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false,
                          audioFadeInFrames: 3, audioFadeOutFrames: 3)
            }
        }
        var timeline = Timeline(timebase: 30, segments: [], assets: assets,
                                sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30), audioPaths: paths)
        timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: clips)
        var tail = timeline
        var tailClip = clips[0]
        tailClip.durationFrames = 246
        tailClip.speed = 30.0 / 246
        let tailLayout = TrackLayout(version: 1, tracks: [tracks[0]], clips: [tailClip])
        tail.trackLayout = tailLayout
        let tailComposition = try buildTrackComposition(tail, layout: tailLayout)
        try check(tailComposition.video.instructions.first?.timeRange.end == CMTime(value: 246, timescale: 30),
                  "track composition lost the final frame at 8.2 seconds")
        func measured(_ cache: PreviewAssetCache) throws -> (ms: Double, comp: AVMutableComposition) {
            let start = DispatchTime.now().uptimeNanoseconds
            let built = try buildTrackComposition(timeline, layout: timeline.trackLayout!, cache: cache)
            let elapsed = Double(DispatchTime.now().uptimeNanoseconds-start)/1e6
            try check(built.comp.tracks.count == 3 && built.audio.inputParameters.count == 2 && abs(built.comp.duration.seconds-50) < 0.001,
                      "benchmark skipped composition work")
            return (elapsed, built.comp)
        }
        var cold: [Double] = [], warm: [Double] = []
        for _ in 0..<5 {
            let cache = PreviewAssetCache()
            let live = try measured(cache)
            cold.append(live.ms)
            warm.append(try measured(cache).ms)
            withExtendedLifetime(live.comp) {}
        }
        let before = cold.sorted()[2], after = warm.sorted()[2]
        print("PERF  150 clips, 10 generated files; uncached median of 5 \(before) ms [\(cold.min()!)...\(cold.max()!)]; cached median of 5 \(after) ms [\(warm.min()!)...\(warm.max()!)]; reduction \((1-after/before)*100)%")
        print("PERF  first build \(cold[0]) ms; second build \(warm[0]) ms; reduction \((1-warm[0]/cold[0])*100)%")
        try check(after <= before*0.7 && warm[0] <= cold[0]*0.7, "asset cache did not reduce rebuild time by 30 percent")
        let cache = PreviewAssetCache.shared
        try check(cache.asset(assets["source-0"]!.path) === cache.asset(assets["source-0"]!.path), "asset cache changed object identity")
        let probe = PreviewAssetCache()
        weak var released: AVURLAsset?
        autoreleasepool { released = probe.asset(assets["source-1"]!.path) }
        try check(released == nil, "asset cache kept an unused asset alive")

        try checkGainSamples(root: root)
        try await checkExportedGain(root: root)
        try await checkClipSound(root: root)

        let model = AppModel()
        defer { model.teardown() }
        let owner = EngineClient(requestHandler: { _, _ in throw AppError("unexpected engine request") })
        model.engine = owner
        model.playerFactory = { TrackMixCheckPlayer(playerItem: $0) }
        try await model.buildReview(timeline: timeline, spans: [], summary: AlignSummary(takes: 10, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 50), using: owner)
        model.engine = nil
        guard let player = model.player as? TrackMixCheckPlayer, var item = player.currentItem, let initialMix = item.audioMix else {
            throw AppError("check has no player or audio mix")
        }
        for _ in 0..<500 where item.status == .unknown { try await Task.sleep(nanoseconds: 10_000_000) }
        try check(item.status == .readyToPlay, "check player did not become ready")
        player.isMuted = true
        player.playImmediately(atRate: 1)
        for _ in 0..<500 where player.currentTime().seconds <= 0 { try await Task.sleep(nanoseconds: 10_000_000) }
        print("PLAYER  rate \(player.rate), time \(player.currentTime().seconds), status \(item.status.rawValue), error \(String(describing: item.error))")
        try check(player.rate == 1 && player.currentTime().seconds > 0, "check player did not start playing")
        var composition = item.asset
        var pauses = player.pauses
        let ids = initialMix.inputParameters.map(\.trackID)
        func volumes(_ time: Double) throws -> [Float] {
            try (item.audioMix?.inputParameters ?? []).map { parameter in
                var start: Float = -1, end: Float = -1, range = CMTimeRange.zero
                try check(parameter.getVolumeRamp(for: CMTime(seconds: time, preferredTimescale: 600), startVolume: &start, endVolume: &end, timeRange: &range), "mix has no volume at \(time)")
                return start
            }
        }
        func unchanged(_ previous: AVAudioMix) throws {
            try check(player.currentItem === item && item.asset === composition, "mix update rebuilt the composition")
            try check(item.audioMix !== previous && item.audioMix?.inputParameters.map(\.trackID) == ids, "mix update lost the audio track IDs")
            try check(player.pauses == pauses && player.rate == 1 && !model.previewRebuilding, "mix update paused playback")
        }
        func audioLevel(_ mix: AVAudioMix? = nil) throws -> Double {
            level(try mixedSamples(composition, mix ?? item.audioMix, from: 6, frames: 12))
        }
        let baselineLevel = try audioLevel()
        try check(baselineLevel > 0.01, "generated audio is silent")
        model.toggleSolo(tracks[1])
        for _ in 0..<100 where item.audioMix === initialMix { await Task.yield() }
        try unchanged(initialMix)
        try check(try volumes(0.5) == [1, 0], "solo did not silence the other audio track")
        try check(abs(try audioLevel()/baselineLevel-0.5) < 0.001, "solo rendered the wrong audio level")
        let soloMix = item.audioMix!
        model.toggleSolo(tracks[1])
        for _ in 0..<100 where item.audioMix === soloMix { await Task.yield() }
        try unchanged(soloMix)
        try check(try volumes(0.5) == [1, 1], "unsolo did not restore both tracks")
        func edit(_ tracks: [TimelineTrack], revision: Int, setting: String, value: Any) async throws {
            timeline.trackLayout?.tracks = tracks
            let data = try editReply(timeline, revision: revision)
            model.engine = EngineClient(requestHandler: { method, params in
                if method == "edits.apply" {
                    guard let op = params?["op"] as? [String: Any], op["action"] as? String == "track_settings",
                          op["track_id"] as? String == "a1" else { throw AppError("check sent the wrong track edit") }
                    return data
                }
                return try refreshReply(method)
            })
            model.setTrack(model.timeline!.trackLayout!.tracks[1], setting, value)
            for _ in 0..<500 where model.editRevision < revision || model.brollMutationCount > 0 { try await Task.sleep(nanoseconds: 10_000_000) }
            try check(model.editRevision == revision && model.brollMutationCount == 0 && model.errorMessage == nil, "track setting did not complete: \(model.errorMessage ?? "no reply")")
            model.engine = nil
        }
        var changed = tracks
        changed[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: true, gainDb: 0)
        let beforeMute = item.audioMix!
        try await edit(changed, revision: 1, setting: "muted", value: true)
        try unchanged(beforeMute)
        try check(try volumes(0.5) == [0, 1], "mute did not silence the selected audio track")
        try check(abs(try audioLevel()/baselineLevel-0.5) < 0.001, "mute rendered the wrong audio level")
        changed[1] = tracks[1]
        let beforeUnmute = item.audioMix!
        try await edit(changed, revision: 2, setting: "muted", value: false)
        try unchanged(beforeUnmute)
        try check(try volumes(0.5) == [1, 1], "unmute did not restore the audio track")
        changed[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: -6)
        let beforeGain = item.audioMix!
        try await edit(changed, revision: 3, setting: "gain_db", value: -6)
        try unchanged(beforeGain)
        try check(abs(try volumes(0.5)[0]-Float(pow(10, -6.0/20))) < 0.0001, "negative gain was not applied")
        let referenceMix = AVMutableAudioMix()
        referenceMix.inputParameters = zip(ids, [Float(pow(10, -6.0/20)), 1]).map { id, volume in
            let parameter = AVMutableAudioMixInputParameters()
            parameter.trackID = id
            parameter.setVolume(volume, at: .zero)
            parameter.setVolumeRamp(fromStartVolume: 0, toEndVolume: volume,
                                    timeRange: CMTimeRange(start: .zero, duration: CMTime(value: 3, timescale: 30)))
            parameter.setVolumeRamp(fromStartVolume: volume, toEndVolume: 0,
                                    timeRange: CMTimeRange(start: CMTime(value: 27, timescale: 30), duration: CMTime(value: 3, timescale: 30)))
            return parameter
        }
        let gainLevel = try audioLevel(), referenceLevel = try audioLevel(referenceMix)
        print("AUDIO  negative gain level \(gainLevel); reference \(referenceLevel)")
        try check(abs(gainLevel/referenceLevel-1) < 0.001, "negative gain rendered the wrong audio level")
        var start: Float = -1, end: Float = -1, ramp = CMTimeRange.zero
        try check(item.audioMix!.inputParameters[0].getVolumeRamp(for: CMTime(value: 1, timescale: 30), startVolume: &start, endVolume: &end, timeRange: &ramp)
                  && start == 0 && abs(end-Float(pow(10, -6.0/20))) < 0.0001 && ramp.duration == CMTime(value: 3, timescale: 30), "mix swap lost the clip fade")
        let sources = paths
        let preparing = EngineClient(requestHandler: { method, params in
            guard method == "audio.prepare" else { throw AppError("unexpected engine request: \(method)") }
            var prepared = sources
            for asset in params?["assets"] as? [[String: Any]] ?? [] {
                guard let id = asset["id"] as? String, let gain = asset["gain_db"] as? Double, gain > 0 else { continue }
                prepared[id]?[String(format: "source@%.6f", gain)] = sources[id]?["source"]
            }
            return try JSONSerialization.data(withJSONObject: ["paths": prepared])
        })
        model.engine = preparing
        changed[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: 6)
        timeline.trackLayout?.tracks = changed
        await model.applyInsetTimeline(timeline)
        try check(player.currentItem?.asset !== composition && model.errorMessage == nil, "positive gain did not rebuild prepared audio: \(model.errorMessage ?? "no error")")
        item = player.currentItem!
        composition = item.asset
        pauses = player.pauses
        for _ in 0..<500 where player.timeControlStatus != .playing { try await Task.sleep(nanoseconds: 10_000_000) }
        for (revision, gain) in [(4, 3), (5, 12), (6, 0.1)] {
            changed[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: gain)
            let previous = item.audioMix!
            try await edit(changed, revision: revision, setting: "gain_db", value: gain)
            try unchanged(previous)
            try check(player.timeControlStatus == .playing, "gain \(gain) dB interrupted playback")
            try check(abs(try volumes(0.5)[0]-Float(pow(10, (gain-12)/20))) < 0.0001, "gain \(gain) dB was not applied")
        }
        model.engine = preparing
        model.prepareShownAudio()
        for _ in 0..<20 { await Task.yield() }
        try check(player.pauses == pauses && !model.previewRebuilding, "a gain change forgot the prepared audio")
        changed[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: 0)
        timeline.trackLayout?.tracks = changed
        let beforeZero = item.audioMix!
        await model.applyInsetTimeline(timeline)
        try unchanged(beforeZero)
        try check(abs(try volumes(0.5)[0]-Float(pow(10, -12.0/20))) < 0.0001, "0 dB was not applied to the louder copies")
        func editClip(_ id: String, _ settings: [String: Any], revision: Int, change: (inout TrackClip) -> Void) async throws {
            change(&timeline.trackLayout!.clips[clips.firstIndex { $0.id == id }!])
            let data = try editReply(timeline, revision: revision)
            model.engine = EngineClient(requestHandler: { method, params in
                switch method {
                case "edits.apply": return data
                case "audio.prepare": return try await preparing.call(method, params)
                default: return try refreshReply(method)
                }
            })
            await model.editTracks(settings.merging(["action": "clip_sound", "clip_id": id]) { a, _ in a })?.value
            try check(model.editRevision == revision && model.errorMessage == nil, "clip sound edit failed: \(model.errorMessage ?? "no reply")")
        }
        for (revision, id, gain) in [(7, "a1-0", -6.0), (8, "a1-0", 4), (9, "a2-0", -6)] {
            let previous = item.audioMix!
            try await editClip(id, ["gain_db": gain], revision: revision) { $0.gainDb = gain }
            try unchanged(previous)
            let volume = try volumes(0.5)[id == "a1-0" ? 0 : 1]
            try check(abs(volume-Float(pow(10, (gain-(id == "a1-0" ? 12 : 0))/20))) < 0.0001, "clip gain \(gain) dB was not applied")
        }
        let beforeFade = item.audioMix!
        try await editClip("a2-0", ["sound_fade_in_frames": 20], revision: 10) { $0.soundFadeInFrames = 20 }
        try unchanged(beforeFade)
        try check(item.audioMix!.inputParameters[1].getVolumeRamp(for: CMTime(value: 1, timescale: 30), startVolume: &start, endVolume: &end, timeRange: &ramp)
                  && start == 0 && ramp.duration == CMTime(value: 20, timescale: 30), "the clip fade did not reach the player")
        try await editClip("a2-0", ["gain_db": 5], revision: 11) { $0.gainDb = 5 }
        try check(player.currentItem !== item, "a clip above 0 dB did not get louder copies")
        item = player.currentItem!
        composition = item.asset
        pauses = player.pauses
        for _ in 0..<500 where player.timeControlStatus != .playing { try await Task.sleep(nanoseconds: 10_000_000) }
        let beforeQuiet = item.audioMix!
        try await editClip("a2-0", ["gain_db": -3], revision: 12) { $0.gainDb = -3 }
        try check(player.currentItem === item && item.audioMix !== beforeQuiet && abs(try volumes(0.8)[1]-Float(pow(10, -15.0/20))) < 0.0001,
                  "a clip back below 0 dB rebuilt the player or got the wrong level")
        model.engine = preparing
        model.prepareShownAudio()
        for _ in 0..<20 { await Task.yield() }
        try check(!model.previewRebuilding, "a quieter clip forgot the louder copies")
        print("PASS  playing solo, mute, and gain keep the composition; rendered audio levels and fades match; the player is rebuilt only when louder copies are made")
        try await checkSwitchedOffSound(root: root)
        return true
    } catch {
        print("FAIL  track mix selfcheck: \(error)")
        return false
    }
}
