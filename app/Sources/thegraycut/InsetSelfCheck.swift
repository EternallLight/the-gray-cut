import AVFoundation
import CoreGraphics
import Foundation
import ImageIO

@MainActor
func runXMLExportSelfCheck(project: String, engineName: String) async -> Bool {
    let model = AppModel()
    let engine = EngineClient()
    defer { model.teardown() }
    do {
        let (bundle, metadata) = try ProjectBundle.open(URL(fileURLWithPath: project))
        model.adopt(bundle, metadata)
        model.engine = engine
        try engine.start()
        let _: Data = try await engine.call("initialize", ["engine": engineName])
        var parameters: [String: Any] = ["project": project, "inputs": metadata.inputs, "vocabulary": metadata.vocabulary ?? ""]
        if let script = metadata.script { parameters["script"] = bundle.dir.appendingPathComponent(script).path }
        let _: Data = try await engine.call("project.open", parameters)
        let _: Data = try await engine.call("align")
        model.timeline = try await engine.call("timeline.get", as: Timeline.self)
        model.includeTalkingHead = model.timeline?.includeTalkingHead ?? false
        func movies() throws -> [String: Date] {
            guard let directory = model.highlightAssetsDir else { throw AppError("Project asset directory is missing") }
            let paths = FileManager.default.enumerator(at: directory, includingPropertiesForKeys: [.contentModificationDateKey])?.allObjects as? [URL] ?? []
            return try Dictionary(uniqueKeysWithValues: paths.filter { $0.pathExtension == "mov" }.map {
                ($0.path, try $0.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate ?? .distantPast)
            })
        }
        var firstMovies: [String: Date] = [:]
        for name in ["first.xml", "second.xml"] {
            let output = bundle.exportsDir.appendingPathComponent(name)
            guard !FileManager.default.fileExists(atPath: output.path) else { throw AppError("Use a disposable project with no \(name) export") }
            model.runExports([(.xml, output)])
            let deadline = Date().addingTimeInterval(1200)
            var phase = ""
            while model.isExporting {
                if model.exportPhaseText != phase {
                    phase = model.exportPhaseText
                    print(phase)
                    fflush(stdout)
                }
                guard Date() < deadline else { model.cancelExport(); throw AppError("XML export timed out") }
                try await Task.sleep(nanoseconds: 100_000_000)
            }
            guard case .finished(let written, let skipped) = model.exportResult, written == [output], skipped.isEmpty else {
                throw AppError("XML export failed: \(String(describing: model.exportResult))")
            }
            let saved = try movies()
            if name == "first.xml" { firstMovies = saved }
            else if saved != firstMovies { throw AppError("Repeated XML export rewrote highlight assets") }
            print("Saved \(output.path); \(saved.count) highlight movies")
            model.dismissExportModal()
        }
        print("XML export selfcheck OK: repeated export reused every highlight movie")
        return true
    } catch {
        print("XML export selfcheck FAILED: \(error)")
        return false
    }
}

func runInsetSelfCheck() -> Bool {
    do {
        try insetSelfCheck()
        print("inset selfcheck OK")
        return true
    } catch {
        print("inset selfcheck FAILED: \(error)")
        return false
    }
}

private func insetSelfCheck() throws {
    let evidence = ProcessInfo.processInfo.environment["GRAYCUT_INSET_EVIDENCE_DIR"].map { URL(fileURLWithPath: $0) }
    let root = evidence ?? FileManager.default.temporaryDirectory.appendingPathComponent("graycut-inset-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { if evidence == nil { try? FileManager.default.removeItem(at: root) } }
    let red = root.appendingPathComponent("red.mp4")
    let blue = root.appendingPathComponent("blue.mp4")
    try generate("color=c=red:s=160x90:r=30:d=2", red)
    try generate("color=c=blue:s=160x90:r=30:d=2", blue)

    let wire: [String: Any] = [
        "timebase": 30,
        "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "assets": [
            "red": ["id": "red", "path": red.path, "filename": "red.mp4", "width": 160,
                    "height": 90, "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": false],
            "blue": ["id": "blue", "path": blue.path, "filename": "blue.mp4", "width": 160,
                     "height": 90, "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": false],
        ],
        "segments": [[
            "seg_id": "v1", "span_id": 1, "kind": "speech", "asset_id": "red",
            "source_in": ["num": 0, "den": 30], "source_out": ["num": 60, "den": 30],
            "timeline_start": ["num": 0, "den": 30], "duration": ["num": 60, "den": 30],
            "confidence": 1.0, "markers": [], "reasons": [], "boundary_source": "test",
            "alternates": [],
        ]],
        "overlays": [[
            "clip_id": "v2", "asset_id": "blue", "source_in": ["num": 0, "den": 30],
            "source_out": ["num": 60, "den": 30], "timeline_start": ["num": 15, "den": 30],
            "duration": ["num": 45, "den": 30], "speed": 1.0, "talking_head": true, "visible": true, "opacity": 1.0,
        ]],
        "insets": [["id": "inset-15-45", "start_frame": 15, "end_frame": 45]],
        "inset_crops": ["red": ["x": 0.30, "y": 0.10, "width": 0.30, "height": 0.711111]],
    ]
    let data = try JSONSerialization.data(withJSONObject: wire)
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let timeline = try decoder.decode(Timeline.self, from: data)
    guard timeline.insets.count == 1, timeline.insetCrops["red"] != nil,
          abs(timeline.totalSeconds - 2) < 0.001 else {
        throw AppError("inset wire did not decode")
    }
    let built = try buildComposition(timeline)
    guard built.video.customVideoCompositorClass == InsetVideoCompositor.self else {
        throw AppError("inset preview did not select the custom compositor")
    }
    guard built.comp.tracks(withMediaType: .video).count == 2 else {
        throw AppError("inset preview lost V1 or V2")
    }
    let generator = AVAssetImageGenerator(asset: built.comp)
    generator.videoComposition = built.video
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    let frame = try generator.copyCGImage(at: CMTime(seconds: 1, preferredTimescale: 600), actualTime: nil)
    let card = try pixel(frame, x: 140, y: 20)
    guard card[0] > 0.5, card[1] < 0.35, card[2] < 0.35 else {
        throw AppError("inset frame did not show V1 in the bottom-right card: \(card)")
    }
    for frameNumber in [14, 15, 44, 45, 59] {
        let frame = try generator.copyCGImage(at: CMTime(value: Int64(frameNumber), timescale: 30), actualTime: nil)
        let insetPixel = try pixel(frame, x: 140, y: 20)
        let screenPixel = try pixel(frame, x: 20, y: 45)
        guard (frameNumber < 45 ? insetPixel[0] : insetPixel[2]) > 0.5,
              (frameNumber < 15 ? screenPixel[0] : screenPixel[2]) > 0.5 else {
            throw AppError("inset or screencast has an extra or missing boundary frame at \(frameNumber)")
        }
    }

    let plainData = try JSONSerialization.data(withJSONObject: [
        "timebase": 30,
        "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "assets": wire["assets"]!,
        "segments": wire["segments"]!,
        "overlays": wire["overlays"]!,
    ])
    let plain = try decoder.decode(Timeline.self, from: plainData)
    let plainBuilt = try buildComposition(plain)
    guard plainBuilt.video.customVideoCompositorClass == nil else {
        throw AppError("plain preview unexpectedly uses the inset compositor")
    }
    func screenPixel(_ change: [String: Any], inset: Bool) throws -> [Double] {
        var changed = wire
        changed["overlays"] = [(wire["overlays"] as! [[String: Any]])[0].merging(change) { $1 }]
        if !inset { changed["insets"] = nil; changed["inset_crops"] = nil }
        let built = try buildComposition(try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: changed)))
        let generator = AVAssetImageGenerator(asset: built.comp)
        generator.videoComposition = built.video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        return try pixel(generator.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil), x: 20, y: 45)
    }
    for inset in [false, true] {
        let hidden = try screenPixel(["visible": false], inset: inset)
        let half = try screenPixel(["opacity": 0.5], inset: inset)
        guard hidden[0] > 0.5, hidden[2] < 0.35, half[0] > 0.3, half[2] > 0.3, abs(half[0] - half[2]) < 0.25 else {
            throw AppError("hidden or half-opacity screencast previewed wrong with inset \(inset): \(hidden) \(half)")
        }
    }

    let keys = [[1.0, 10, 20], [3, 30, 40]]
    guard keyed(keys, at: 0) == [10, 20], keyed(keys, at: 2) == [20, 30], keyed(keys, at: 4) == [30, 40] else {
        throw AppError("Keyframes did not hold or interpolate")
    }
    var keyedWindow = InsetRenderWindow(range: CMTimeRange(start: .zero, duration: CMTime(seconds: 4, preferredTimescale: 30)),
                                       transform: .identity, crop: nil, fadeInS: 1, motion: ClipMotion(offsetX: 7, offsetY: 8, scale: 0.8),
                                       keyframes: KeyframePlan(scale: [[1, 1], [3, 2]], position: [[1, 0, 0], [3, 100, 50]], opacity: [[0, 1], [2, 0]]))
    let halfway = CMTime(seconds: 2, preferredTimescale: 30)
    guard keyedWindow.motion(at: halfway) == ClipMotion(offsetX: 50, offsetY: 25, scale: 1.5),
          abs(keyedWindow.opacity(at: CMTime(seconds: 0.5, preferredTimescale: 30))-0.375) < 0.0001 else {
        throw AppError("Keyed motion or opacity did not interpolate with the fade")
    }
    keyedWindow.keyframes?.position = nil
    guard keyedWindow.motion(at: halfway) == ClipMotion(offsetX: 7, offsetY: 8, scale: 1.5) else {
        throw AppError("Scale keys changed plain position")
    }
    keyedWindow.keyframes?.position = [[1, 0, 0], [3, 100, 50]]
    keyedWindow.keyframes?.scale = nil
    guard keyedWindow.motion(at: halfway) == ClipMotion(offsetX: 50, offsetY: 25, scale: 0.8) else {
        throw AppError("Position keys changed plain scale")
    }
    keyedWindow.keyframes = nil
    guard keyedWindow.motion(at: halfway) == keyedWindow.motion else {
        throw AppError("A keyless window changed its plain motion")
    }
    let clipWire: [String: Any] = ["id": "placed:1", "origin_id": "1", "origin_kind": "placed", "kind": "video",
                                   "track_id": "v2", "asset_id": "blue", "start_frame": 30, "duration_frames": 120,
                                   "source_in": ["num": 0, "den": 30], "source_out": ["num": 120, "den": 30], "speed": 1,
                                   "visible": true, "opacity": 0.8, "policy": "screencast", "talking_head": false, "suppressed": false,
                                   "video_fade_in_frames": 30,
                                   "keyframe_plan": ["opacity": [[1.0, 1], [3, 0.4]], "scale": [[1, 1], [3, 2]]]]
    var keyedClip = try decoder.decode(TrackClip.self, from: JSONSerialization.data(withJSONObject: clipWire))
    let envelope = ClipOpacityEnvelope(clip: keyedClip, width: 240, height: 40, rate: 30)
    guard keyedClip.keyframePlan?.scale == [[1, 1], [3, 2]],
          abs(envelope.level(atX: 30)-(envelope.bottom-0.425*(envelope.bottom-envelope.top))) < 0.0001,
          envelope.part(at: CGPoint(x: 120, y: envelope.level(atX: 120))) == nil,
          envelope.part(at: envelope.handles[0]) == "opacity-in" else {
        throw AppError("Keyed opacity did not decode, draw, or keep only its fade handle")
    }
    keyedClip.keyframePlan = nil
    let plainEnvelope = ClipOpacityEnvelope(clip: keyedClip, width: 240, height: 40, rate: 30)
    guard plainEnvelope.part(at: CGPoint(x: 120, y: plainEnvelope.level)) == "opacity-level" else {
        throw AppError("Plain opacity lost its level drag")
    }
    keyedClip.keyframePlan = KeyframePlan(opacity: [[1, 1]])
    keyedClip.videoFadeInFrames = 60
    keyedClip.videoFadeOutFrames = 60
    let meeting = ClipOpacityEnvelope(clip: keyedClip, width: 240, height: 40, rate: 30)
    guard meeting.part(at: meeting.handles[1]) == "opacity-out" else {
        throw AppError("Keyed fades that meet hid the fade-out handle")
    }
    print("PASS keyed motion and opacity follow straight lines between keys")

    var rawWire = clipWire
    rawWire["start_frame"] = 150
    rawWire["source_in"] = ["num": 30, "den": 30]
    rawWire["source_out"] = ["num": 270, "den": 30]
    rawWire["speed"] = 2
    rawWire["keyframes"] = ["scale": [[2.0, 150], [5, 200]]]
    let rawClip = try decoder.decode(TrackClip.self, from: JSONSerialization.data(withJSONObject: rawWire))
    let points = [[1.0, 100], [3, 150]]
    guard keyFrame(rawClip, playheadS: 5, rate: 30) == 150,
          keyFrame(rawClip, playheadS: 9, rate: 30) == nil,
          keyFrame(rawClip, playheadS: 4, rate: 30) == nil,
          keySource(rawClip, frame: 180, rate: 30) == 3,
          keySource(rawClip, frame: 270, rate: 30) == 9,
          placingKey(points, clip: rawClip, frame: 165, rate: 30, values: [120]) == [[1, 100], [2, 120], [3, 150]],
          placingKey(points, clip: rawClip, frame: 180, rate: 30, values: [130]) == [[1, 100], [3, 130]],
          removingKey(points, clip: rawClip, frame: 150, rate: 30) == [[3, 150]],
          rawClip.keyframes?.scale == [[2, 150], [5, 200]],
          keyPlan(rawClip.keyframes!, clip: rawClip, rate: 30).scale == [[5.5, 1.5], [7, 2]],
          settingValues(rawClip, "scale", frame: 180, rate: 30) == [500.0/3],
          settingValues(rawClip, "position", frame: 180, rate: 30) == [0, 0] else {
        throw AppError("Keys at the playhead did not decode, convert, insert, replace or remove")
    }
    print("PASS keys at the playhead are added, replaced and removed")

    try checkEffectPreview(root: root, wire: wire, decoder: decoder)
    try checkTrackHighlights(root: root, decoder: decoder, evidence: evidence)

    let portrait = root.appendingPathComponent("portrait.mp4")
    let rotated = root.appendingPathComponent("rotated.mp4")
    try generate(["-f", "lavfi", "-i",
                  "color=blue:s=90x160:r=30:d=3,drawbox=x=0:y=0:w=90:h=80:color=yellow:t=fill",
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", portrait.path], portrait)
    try generate(["-display_rotation:v:0", "90", "-i", portrait.path, "-c", "copy", rotated.path],
                 rotated)
    let blueAsset = (wire["assets"] as! [String: Any])["blue"]!
    let rotatedWire: [String: Any] = [
        "timebase": 30,
        "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "assets": [
            "rot": ["id": "rot", "path": rotated.path, "filename": "rotated.mp4",
                    "width": 90, "height": 160, "fps": ["num": 30, "den": 1],
                    "is_vfr": false, "has_audio": false],
            "blue": blueAsset,
        ],
        "segments": [[
            "seg_id": "v1r", "span_id": 1, "kind": "speech", "asset_id": "rot",
            "source_in": ["num": 0, "den": 30], "source_out": ["num": 60, "den": 30],
            "timeline_start": ["num": 0, "den": 30], "duration": ["num": 60, "den": 30],
            "confidence": 1.0, "markers": [], "reasons": [], "boundary_source": "test",
            "alternates": [],
        ]],
        "overlays": [[
            "clip_id": "v2r", "asset_id": "blue", "source_in": ["num": 0, "den": 30],
            "source_out": ["num": 60, "den": 30], "timeline_start": ["num": 15, "den": 30],
            "duration": ["num": 45, "den": 30], "speed": 1.0, "talking_head": true, "visible": true, "opacity": 1.0,
        ]],
        "insets": [["id": "inset-15-45", "start_frame": 15, "end_frame": 45]],
        "inset_crops": ["rot": ["x": 0.0, "y": 0.0, "width": 0.421875, "height": 1.0]],
    ]
    let rotatedTimeline = try decoder.decode(Timeline.self,
        from: JSONSerialization.data(withJSONObject: rotatedWire))
    let rotatedBuilt = try buildComposition(rotatedTimeline)
    let rotatedGenerator = AVAssetImageGenerator(asset: rotatedBuilt.comp)
    rotatedGenerator.videoComposition = rotatedBuilt.video
    rotatedGenerator.requestedTimeToleranceBefore = .zero
    rotatedGenerator.requestedTimeToleranceAfter = .zero
    let rotatedFrame = try rotatedGenerator.copyCGImage(
        at: CMTime(seconds: 1, preferredTimescale: 600), actualTime: nil)
    let rotatedCard = try pixel(rotatedFrame, x: 140, y: 20)
    guard rotatedCard[0] > 0.5, rotatedCard[1] > 0.5, rotatedCard[2] < 0.35 else {
        throw AppError("inset card did not crop the rotated display frame: \(rotatedCard)")
    }
    print("inset rotated source: display-oriented crop matched")
    let retainedFrame = try generator.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil)
    let retainedCard = try pixel(retainedFrame, x: 140, y: 20)
    guard retainedCard[0] > 0.5, retainedCard[1] < 0.35, retainedCard[2] < 0.35 else {
        throw AppError("building another composition changed the retained preview's framing")
    }

    var largeWire = wire
    largeWire["sequence_format"] = ["width": 1920, "height": 1080, "fps": 30]
    let largeTimeline = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: largeWire))
    let largeBuilt = try buildComposition(largeTimeline)
    let largeGenerator = AVAssetImageGenerator(asset: largeBuilt.comp)
    largeGenerator.videoComposition = largeBuilt.video
    let largeFrame = try largeGenerator.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil)
    let corner = try pixel(largeFrame, x: 1567, y: 57)
    let insideCorner = try pixel(largeFrame, x: 1572, y: 62)
    let outside = try pixel(largeFrame, x: 1555, y: 55)
    let background = try pixel(largeFrame, x: 1000, y: 220)
    let edge = try pixel(largeFrame, x: 1567, y: 220)
    let picture = try pixel(largeFrame, x: 1700, y: 220)
    guard zip(outside, background).allSatisfy({ abs($0 - $1) < 0.05 }),
          [corner, insideCorner, edge].allSatisfy({ zip($0, picture).allSatisfy({ abs($0 - $1) < 0.05 }) }),
          picture[0] > 0.8, picture[1] < 0.25, picture[2] < 0.1 else {
        throw AppError("square borderless picture is incorrect: \(corner), \(insideCorner), \(edge), \(picture); outside \(outside), background \(background)")
    }
    if let evidence {
        try saveInsetFrame(largeFrame, to: evidence.appendingPathComponent("synthetic-preview.png"))
        let timelinePath = evidence.appendingPathComponent("timeline.json")
        if FileManager.default.fileExists(atPath: timelinePath.path) {
            let real = try decoder.decode(Timeline.self, from: Data(contentsOf: timelinePath))
            let built = try buildComposition(real)
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            for seconds in [0.5, 1.5, 3.5, 4.5, 6.5, 7.5] {
                let frame = try generator.copyCGImage(at: CMTime(seconds: seconds, preferredTimescale: 600), actualTime: nil)
                try saveInsetFrame(frame, to: evidence.appendingPathComponent("preview-\(seconds).png"))
            }
        }
    }

    var cancellationResult: Result<Void, Error>?
    Task { @MainActor in
        do {
            try await checkInsetPreparationCancellation()
            if let evidence {
                let samplesRoot = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent("task/samples")
                var samples: [String: [InsetSample]] = [:]
                for name in ["speaker-a", "speaker-b", "speaker-rotated", "no-face"] {
                    let path = samplesRoot.appendingPathComponent("\(name).mp4")
                    let duration = try await AVURLAsset(url: path).load(.duration).seconds
                    samples[name] = try await InsetSampler.samples(path: path.path,
                        times: [0.1, 0.3, 0.5, 0.7, 0.9].map { duration * $0 })
                }
                guard samples["speaker-a"]!.filter({ !$0.faces.isEmpty }).count >= 3,
                      samples["no-face"]!.allSatisfy({ $0.faces.isEmpty }) else {
                    throw AppError("local detection did not distinguish real speaker and no-face fixtures")
                }
                try JSONEncoder().encode(samples).write(to: evidence.appendingPathComponent("samples.json"))
            }
            cancellationResult = .success(())
        } catch {
            cancellationResult = .failure(error)
        }
    }
    while cancellationResult == nil {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.01))
    }
    try cancellationResult!.get()
    print("inset preparation: cancel stops before the analyze RPC")
}

private func checkEffectPreview(root: URL, wire: [String: Any], decoder: JSONDecoder) throws {
    let quadrant = root.appendingPathComponent("quadrant.mp4")
    try generate("color=c=blue:s=160x90:r=30:d=2,drawbox=x=0:y=0:w=80:h=45:color=yellow:t=fill", quadrant)
    let plan: [String: Any] = [
        "conform": ["scale": 1, "center_x": 80, "center_y": 45],
        "zooms": [["effect_id": "z", "status": "applied", "rect": [0, 0, 0.5, 0.5], "amount": 2,
                   "hold": ["scale": 2, "center_x": 160, "center_y": 90],
                   "start_s": 0.5, "in_end_s": 1.1, "out_start_s": 1.5, "end_s": 2.0]],
        "highlights": [["effect_id": "h", "status": "shown", "start_s": 0.6, "end_s": 0.9, "fade_in_s": 0,
                        "fade_out_s": 0, "zoom_id": "z", "transform": ["scale": 2, "center_x": 160, "center_y": 90],
                        "frame_rect": [140, 60, 20, 20], "glow": [[0.6, 1], [0.9, 1]]]],
    ]
    var changed = wire
    var assets = wire["assets"] as! [String: Any]
    assets["quadrant"] = ["id": "quadrant", "path": quadrant.path, "filename": "quadrant.mp4", "width": 160, "height": 90,
                          "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": false]
    changed["assets"] = assets
    changed["insets"] = nil; changed["inset_crops"] = nil
    changed["overlays"] = [(wire["overlays"] as! [[String: Any]])[0].merging([
        "asset_id": "quadrant", "effect_plan": plan,
        "effects": [["id": "z", "kind": "zoom", "in_s": 0, "out_s": 1.5, "rect": [0, 0, 0.5, 0.5], "enabled": true, "stays_in": false],
                    ["id": "h", "kind": "highlight", "in_s": 0.1, "out_s": 0.4, "rect": [0.375, 0.17, 0.09, 0.11], "enabled": true]],
    ]) { $1 }]
    let timeline = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: changed))
    let effects = timeline.overlays[0].effectPlan!
    func lands(_ seconds: Double, _ point: CGPoint, _ expected: CGPoint) -> Bool {
        let actual = point.applying(effectZoom(effects, at: seconds))
        return abs(actual.x - expected.x) < 0.001 && abs(actual.y - expected.y) < 0.001
    }
    guard lands(0.5, CGPoint(x: 40, y: 22.5), CGPoint(x: 40, y: 22.5)),
          lands(0.8, CGPoint(x: 80, y: 45), CGPoint(x: 120, y: 67.5)),
          lands(0.8, CGPoint(x: 0, y: 0), CGPoint(x: 0, y: 0)),
          lands(0.65, CGPoint(x: 80, y: 45), CGPoint(x: 85, y: 47.8125)),
          lands(1.3, CGPoint(x: 40, y: 22.5), CGPoint(x: 80, y: 45)),
          lands(1.3, CGPoint(x: 80, y: 45), CGPoint(x: 160, y: 90)),
          lands(1.75, CGPoint(x: 80, y: 45), CGPoint(x: 120, y: 67.5)),
          lands(2.0, CGPoint(x: 80, y: 45), CGPoint(x: 80, y: 45)) else {
        throw AppError("preview zoom does not follow the plan's move and hold")
    }
    let built = try buildComposition(timeline)
    guard built.video.customVideoCompositorClass == InsetVideoCompositor.self else {
        throw AppError("a clip with effects did not select the custom compositor")
    }
    let generator = AVAssetImageGenerator(asset: built.comp)
    generator.videoComposition = built.video
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    func sample(_ frame: Int, _ x: Int, _ top: Int) throws -> [Double] {
        try pixel(generator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil), x: x, y: 90 - top)
    }
    let yellow: ([Double]) -> Bool = { $0[0] > 0.7 && $0[1] > 0.7 && $0[2] < 0.35 }
    let blue: ([Double]) -> Bool = { $0[0] < 0.25 && $0[1] < 0.25 && $0[2] > 0.8 }
    let start = try sample(15, 100, 30), mid = try sample(24, 100, 30), midFar = try sample(24, 150, 40), hold = try sample(39, 150, 40)
    guard blue(start), (0.45...0.55).contains(mid[0]), (0.45...0.55).contains(mid[1]), mid[2] < 0.1,
          midFar[0] < 0.1, midFar[1] < 0.1, (0.45...0.55).contains(midFar[2]), yellow(hold) else {
        throw AppError("previewed zoom frames do not match the plan: start \(start) mid \(mid) \(midFar) hold \(hold)")
    }
    let before = try sample(16, 150, 70), during = try sample(24, 150, 70), after = try sample(27, 150, 70)
    guard blue(before), blue(after), during[2] < 0.6, during[2] > 0.25, during[0] < 0.25 else {
        throw AppError("highlight is not drawn only between its start and end: \(before) \(during) \(after)")
    }
    print("inset effects: zoom follows the plan's move and hold; highlight multiplies only while shown")
    if let path = ProcessInfo.processInfo.environment["GRAYCUT_EFFECT_FRAMES"] {
        try saveEffectFrames(URL(fileURLWithPath: path), decoder: decoder)
    }
}

private let heldPlan = #"{"conform": {"scale": 1.0, "center_x": 960.0, "center_y": 540.0}, "zooms": [{"effect_id": "z", "status": "applied", "rect": [0.25, 0.25, 0.5, 0.5], "amount": 2.0, "hold": {"scale": 2.0, "center_x": 960.0, "center_y": 540.0}, "start_s": 2.0, "in_end_s": 2.5, "out_start_s": 4.5, "end_s": 5.0}], "highlights": [{"effect_id": "h", "status": "shown", "start_s": 1.0, "end_s": 7.0, "fade_in_s": 0.2, "fade_out_s": 0.2, "zoom_id": "z", "transform": {"scale": 2.0, "center_x": 960.0, "center_y": 540.0}, "frame_rect": [192.0, 108.0, 768.0, 216.0], "glow": [[1.0, 0.0], [1.2, 1.0], [1.9, 0.45], [2.6, 1.0], [3.3, 0.45], [4.0, 1.0], [4.7, 0.45], [5.4, 1.0], [6.1, 0.45], [6.8, 1.0], [7.0, 0.0]]}]}"#
private let movedPlan = #"{"conform": {"scale": 1.0, "center_x": 960.0, "center_y": 540.0}, "zooms": [{"effect_id": "z", "status": "applied", "rect": [0.25, 0.25, 0.5, 0.5], "amount": 2.0, "hold": {"scale": 2.0, "center_x": 960.0, "center_y": 540.0}, "start_s": 2.5, "in_end_s": 3.0, "out_start_s": 5.0, "end_s": 5.5}], "highlights": [{"effect_id": "h", "status": "shown", "start_s": 2.0, "end_s": 7.5, "fade_in_s": 0.0, "fade_out_s": 0.2, "zoom_id": "z", "transform": {"scale": 2.0, "center_x": 960.0, "center_y": 540.0}, "frame_rect": [192.0, 108.0, 768.0, 216.0], "glow": [[2.0, 0.764285714], [2.4, 0.45], [3.1, 1.0], [3.8, 0.45], [4.5, 1.0], [5.2, 0.45], [5.9, 1.0], [6.6, 0.45], [7.3, 1.0], [7.5, 0.0]]}]}"#
private let offsetPlan = #"{"conform": {"scale": 1.0, "center_x": 960.0, "center_y": 540.0}, "zooms": [{"effect_id": "z", "status": "applied", "rect": [0.4, 0.3, 0.5, 0.5], "amount": 2.0, "hold": {"scale": 2.0, "center_x": 384.0, "center_y": 432.0}, "start_s": 2.0, "in_end_s": 2.5, "out_start_s": 4.5, "end_s": 5.0}], "highlights": [{"effect_id": "h", "status": "shown", "start_s": 1.0, "end_s": 7.0, "fade_in_s": 0.2, "fade_out_s": 0.2, "zoom_id": "z", "transform": {"scale": 2.0, "center_x": 384.0, "center_y": 432.0}, "frame_rect": [384.0, 432.0, 768.0, 216.0], "glow": [[1.0, 0.0], [1.2, 1.0], [1.9, 0.45], [2.6, 1.0], [3.3, 0.45], [4.0, 1.0], [4.7, 0.45], [5.4, 1.0], [6.1, 0.45], [6.8, 1.0], [7.0, 0.0]]}]}"#

private func checkTrackHighlights(root: URL, decoder: JSONDecoder, evidence: URL?) throws {
    for (name, boxes) in [("marked", "drawbox=x=576:y=324:w=384:h=108:color=white:t=fill,drawbox=x=1500:y=800:w=200:h=150:color=0xBB2E2D:t=fill"),
                          ("offset", "drawbox=x=960:y=540:w=384:h=108:color=white:t=fill"), ("head", "drawbox=x=700:y=200:w=500:h=700:color=0x35702F:t=fill")] {
        try generate("color=c=0x808080:s=1920x1080:r=30:d=10,\(boxes)", root.appendingPathComponent("\(name).mp4"))
    }
    for (name, box) in [("cover", "w=386:h=110:color=red"), ("left", "w=193:h=110:color=red"), ("veil", "w=386:h=110:color=red@0.5")] {
        let url = root.appendingPathComponent("\(name).mov")
        try generate(["-f", "lavfi", "-i", "color=c=black@0:s=1920x1080:r=30:d=1,format=yuva444p10le,drawbox=x=575:y=323:\(box):t=fill:replace=1",
                      "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", url.path], url)
    }
    var assets: [String: Any] = [:]
    for file in ["marked.mp4", "offset.mp4", "head.mp4", "cover.mov", "left.mov", "veil.mov"] {
        let id = String(file.prefix { $0 != "." })
        assets[id] = ["id": id, "path": root.appendingPathComponent(file).path, "filename": file, "width": 1920, "height": 1080,
                      "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": false]
    }
    let empty = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: [
        "timebase": 30, "sequence_format": ["width": 1920, "height": 1080, "fps": 30], "segments": [], "assets": assets]))
    func clip(_ asset: String, track: String, start: Int, frames: Int, sourceIn: Int = 0, plan: String? = nil) throws -> TrackClip {
        var wire: [String: Any] = ["id": "\(track):\(asset)", "origin_id": asset, "origin_kind": "overlay", "kind": "video",
                                   "track_id": track, "asset_id": asset, "start_frame": start, "duration_frames": frames,
                                   "source_in": ["num": sourceIn, "den": 30], "source_out": ["num": sourceIn + frames, "den": 30], "speed": 1,
                                   "visible": true, "opacity": 1, "policy": "screencast", "talking_head": false, "suppressed": false]
        if let plan { wire["effect_plan"] = try JSONSerialization.jsonObject(with: Data(plan.utf8)) }
        return try decoder.decode(TrackClip.self, from: JSONSerialization.data(withJSONObject: wire))
    }
    func timeline(_ clips: [TrackClip]) -> Timeline {
        var value = empty
        value.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2"].map {
            TimelineTrack(id: $0, kind: "video", name: $0.uppercased(), muted: false, gainDb: 0)
        }, clips: clips)
        return value
    }
    func with(_ clip: TrackClip, _ highlights: [HighlightPlan]) -> TrackClip {
        var clip = clip
        clip.effectPlan = clip.effectPlan.map { EffectPlan(conform: $0.conform, zooms: $0.zooms, highlights: highlights) }
        return clip
    }
    func save(_ image: CGImage, _ name: String) throws {
        if let evidence { try saveInsetFrame(image, to: evidence.appendingPathComponent("\(name).png")) }
    }
    func frames(_ label: String, _ value: Timeline, _ numbers: [Int]) throws -> [CGImage] {
        let built = try buildComposition(value)
        let generator = AVAssetImageGenerator(asset: built.comp)
        generator.videoComposition = built.video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        return try numbers.map { number in
            let image = try generator.copyCGImage(at: CMTime(value: Int64(number), timescale: 30), actualTime: nil)
            try save(image, "track-\(label)-\(number)")
            return image
        }
    }
    func rgb(_ image: CGImage, _ point: (Double, Double)) throws -> [Double] {
        try pixel(image, x: Int(point.0), y: image.height - 1 - Int(point.1))
    }
    func near(_ a: [Double], _ b: [Double], _ tolerance: Double = 0.006) -> Bool {
        zip(a, b).allSatisfy { abs($0 - $1) <= tolerance }
    }
    func same(_ a: CGImage, _ b: CGImage, _ points: [(Double, Double)]) throws -> Bool {
        try points.allSatisfy { near(try rgb(a, $0), try rgb(b, $0)) }
    }
    func lies(_ image: CGImage, _ r: [Double], inside: ([Double]) -> Bool, outside: ([Double]) -> Bool) throws -> Bool {
        let content = [(r[0] + r[2] / 2, r[1] + r[3] / 2), (r[0] + 4, r[1] + 4), (r[0] + r[2] - 4, r[1] + 4),
                       (r[0] + 4, r[1] + r[3] - 4), (r[0] + r[2] - 4, r[1] + r[3] - 4)]
        let around = [(r[0] - 60, r[1] + r[3] / 2), (r[0] + r[2] + 60, r[1] + r[3] / 2),
                      (r[0] + r[2] / 2, r[1] - 40), (r[0] + r[2] / 2, r[1] + r[3] + 40)]
        return try content.allSatisfy { inside(try rgb(image, $0)) } && around.allSatisfy { outside(try rgb(image, $0)) }
    }
    var failures: [String] = []
    func expect(_ ok: Bool, _ message: String) { if !ok { failures.append(message) } }
    let screen = try clip("marked", track: "v1", start: 0, frames: 300, plan: heldPlan)
    let plain = with(screen, [])
    let clean = try frames("clean", timeline([plain]), [45, 90, 15, 225])
    let surround = try rgb(clean[0], (100, 100)).map { $0 * 0.5 }
    let marked: ([Double]) -> Bool = { $0.allSatisfy { $0 > 0.9 } }
    let dimmed: ([Double]) -> Bool = { near($0, surround, 0.02) }
    let unzoomed = [576.0, 324, 384, 108], entering = [477.696, 268.704, 482.304, 135.648], held = [192.0, 108, 768, 216]
    let geometry: [(String, TrackClip, [(Int, [Double])])] = [
        ("zoom", screen, [(45, unzoomed), (66, entering), (90, held), (141, [290.304, 163.296, 669.696, 188.352]), (180, unzoomed)]),
        ("moved-trimmed", try clip("marked", track: "v1", start: 60, frames: 255, sourceIn: 45, plan: movedPlan),
         [(69, unzoomed), (81, entering), (120, held), (180, unzoomed)]),
        ("offset-zoom", try clip("offset", track: "v1", start: 0, frames: 300, plan: offsetPlan),
         [(45, [960, 540, 384, 108]), (66, [812.544, 512.352, 482.304, 135.648]), (90, [384, 432, 768, 216]), (141, [531.456, 459.648, 669.696, 188.352])]),
    ]
    for (label, value, expected) in geometry {
        for (image, (number, rect)) in zip(try frames(label, timeline([value]), expected.map(\.0)), expected) {
            expect(try lies(image, rect, inside: marked, outside: dimmed), "\(label) frame \(number) highlight is not on the picture at \(rect)")
        }
    }

    let highlight = screen.effectPlan!.highlights[0]
    func copy(_ id: String, status: String, rect: [Double]) -> HighlightPlan {
        HighlightPlan(effectId: id, status: status, startS: highlight.startS, endS: highlight.endS, fadeInS: highlight.fadeInS,
                      fadeOutS: highlight.fadeOutS, zoomId: highlight.zoomId, transform: highlight.transform, frameRect: rect, glow: highlight.glow)
    }
    let probes = [(100.0, 100.0), (566, 378), (768, 318), (540, 378), (768, 378), (1100, 900), (576, 216), (1600, 875)]
    let shown = try frames("shown", timeline([screen]), [45, 90, 45, 15, 225])
    expect(try same(shown[0], shown[2], probes), "seeking back to a highlight frame changed it")
    expect(try same(shown[3], clean[2], probes) && same(shown[4], clean[3], probes), "a highlight changed frames where it is not active")
    let disabled = try frames("disabled", timeline([with(screen, [copy("h", status: "disabled", rect: highlight.frameRect)])]), [90, 45])
    var hiddenClip = screen
    hiddenClip.id = "v2:marked"
    hiddenClip.trackId = "v2"
    hiddenClip.visible = false
    let hidden = try frames("hidden", timeline([plain, hiddenClip]), [90, 45])
    expect(try same(disabled[0], clean[1], probes) && same(disabled[1], clean[0], probes), "a disabled highlight still dimmed the picture")
    expect(try same(hidden[0], clean[1], probes) && same(hidden[1], clean[0], probes), "a hidden clip's highlight still dimmed the picture")

    func covered(_ name: String) throws -> (CGImage, CGImage) {
        let cover = try clip(name, track: "v2", start: 30, frames: 30)
        return (try frames(name, timeline([screen, cover]), [45])[0], try frames("\(name)-clean", timeline([plain, cover]), [45])[0])
    }
    let (cover, coverClean) = try covered("cover")
    expect(try same(cover, coverClean, probes), "exposed padding kept a covered highlight alive")
    let (left, leftClean) = try covered("left")
    let dimmedFrom: (CGImage, (Double, Double)) throws -> [Double] = { try rgb($0, $1).map { $0 * 0.5 } }
    expect(try near(rgb(left, (900, 378)), rgb(shown[0], (900, 378))) && marked(rgb(left, (900, 378))),
           "a transparent foreground area did not reveal the highlight below it")
    expect(try near(rgb(left, (650, 378)), dimmedFrom(leftClean, (650, 378)), 0.03) && near(rgb(left, (100, 100)), dimmedFrom(leftClean, (100, 100)), 0.02),
           "a partly covered highlight did not dim around its visible content")
    let (veil, veilClean) = try covered("veil")
    func linear(_ value: Double) -> Double {
        value <= 0.04045 ? value/12.92 : pow((value+0.055)/1.055, 2.4)
    }
    let veiledTint = try zip(rgb(veil, (768, 378)), rgb(veilClean, (768, 378))).map { linear($0)/linear($1) }
    let expectedTint = [1.0, 1.0, 1.0]
    expect(try near(rgb(veil, (100, 100)), rgb(veilClean, (100, 100)).map { $0 * 0.75 }, 0.02) && near(veiledTint, expectedTint, 0.02),
           "a half-transparent foreground hid the highlight below it")
    let two = try frames("two", timeline([with(screen, [highlight, copy("h2", status: "shown", rect: [1344, 972, 768, 216])])]), [45])[0]
    let second = try rgb(two, (1344, 810))
    expect(try same(two, shown[0], [(100, 100), (768, 378), (566, 378)]) && near(second, try rgb(clean[0], (1344, 810)), 0.02),
           "two highlights did not share one dimming pass with readable regions")

    var exportTimeline = timeline([screen, try clip("cover", track: "v2", start: 39, frames: 12)])
    exportTimeline.insets = [InsetAppearance(id: "inset", startFrame: 0, endFrame: 240)]
    var audio = screen
    audio.kind = "audio"
    audio.trackId = "a1"
    exportTimeline.trackLayout?.tracks.append(TimelineTrack(id: "a1", kind: "audio", name: "Audio", muted: false, gainDb: 0))
    exportTimeline.trackLayout?.clips.append(audio)
    var progress: [Double] = []
    let media = try writeFocusMedia(exportTimeline, folder: root.appendingPathComponent("focus")) { _, fraction in progress.append(fraction) }
    guard media.count == 1, media[0].startFrame == 30, media[0].endFrame == 210,
          let multiply = media[0].multiply, let glow = media[0].glow else {
        throw AppError("track highlight export wrote \(media)")
    }
    expect(progress.first == 0 && progress.last == 1 && progress.contains { 0 < $0 && $0 < 1 }
           && zip(progress, progress.dropFirst()).allSatisfy { $0 <= $1 }, "effect export did not report progress from zero to completion")
    func exported(_ path: String, _ label: String, _ numbers: [Int], start: Int = 30) throws -> [CGImage] {
        let generator = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: path)))
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        return try numbers.map { number in
            let image = try generator.copyCGImage(at: CMTime(value: Int64(number - start), timescale: 30), actualTime: nil)
            try save(image, "export-\(label)-\(number)")
            return image
        }
    }
    let filled: ([Double]) -> Bool = { $0.allSatisfy { $0 > 0.99 } }
    let matte: ([Double]) -> Bool = { near($0, [0.5, 0.5, 0.5], 0.03) }
    let multiplied = try exported(multiply, "multiply", [37, 45, 66, 90])
    for (index, number, rect) in [(0, 37, unzoomed), (2, 66, entering), (3, 90, held)] {
        expect(try lies(multiplied[index], rect, inside: filled, outside: matte), "exported highlight at frame \(number) is not on the picture at \(rect)")
    }
    expect(try [(100.0, 100.0), (566, 378), (768, 318), (540, 378)].allSatisfy { try rgb(multiplied[1], $0).allSatisfy { $0 > 0.99 } },
           "exported padding kept a covered highlight alive")
    let glows = try exported(glow, "glow", [37, 45])
    expect(try rgb(glows[0], (555, 378))[0] > 0.02 && rgb(glows[1], (555, 378))[0] < 0.002,
           "exported glow did not follow the highlight's visibility")
    progress = []
    exportTimeline.trackLayout?.tracks[2] = TimelineTrack(id: "a1", kind: "audio", name: "Audio", muted: false, gainDb: 6)
    let saved = try writeFocusMedia(exportTimeline, folder: root.appendingPathComponent("focus")) { _, fraction in progress.append(fraction) }
    expect(saved.first?.multiply == multiply && saved.first?.glow == glow && progress == [1], "unchanged export did not reuse highlights")
    var insetOnly = timeline([plain])
    insetOnly.insets = exportTimeline.insets
    let emptyFolder = root.appendingPathComponent("inset-only")
    expect(try writeFocusMedia(insetOnly, folder: emptyFolder).isEmpty && !FileManager.default.fileExists(atPath: emptyFolder.path),
           "an inset-only export rendered media")
    let shortHighlight = HighlightPlan(effectId: "short", status: "shown", startS: 1, endS: 1.1,
        fadeInS: 0, fadeOutS: 0, zoomId: nil, transform: highlight.transform, frameRect: highlight.frameRect, glow: [])
    var short = timeline([with(screen, [shortHighlight])])
    let shortFolder = root.appendingPathComponent("short-focus")
    let original = try writeFocusMedia(short, folder: shortFolder)
    short.trackLayout?.clips[0].opacity = 0.5
    let changed = try writeFocusMedia(short, folder: shortFolder)
    expect(original.first?.multiply != changed.first?.multiply, "changed picture reused stale highlights")
    let retained = try Data(contentsOf: URL(fileURLWithPath: changed[0].multiply!))
    let truncated = try FileHandle(forWritingTo: URL(fileURLWithPath: changed[0].glow!))
    try truncated.truncate(atOffset: 1024)
    try truncated.close()
    let repaired = try writeFocusMedia(short, folder: shortFolder)
    let preserved = try Data(contentsOf: URL(fileURLWithPath: changed[0].multiply!))
    expect(repaired[0].multiply != changed[0].multiply && retained == preserved,
           "repairing broken highlights overwrote previously exported assets")
    let source = short.assets[screen.assetId]!.path
    let modified = try FileManager.default.attributesOfItem(atPath: source)[.modificationDate] as! Date
    defer { try? FileManager.default.setAttributes([.modificationDate: modified], ofItemAtPath: source) }
    try FileManager.default.setAttributes([.modificationDate: modified.addingTimeInterval(5)], ofItemAtPath: source)
    let touched = try writeFocusMedia(short, folder: shortFolder)
    expect(touched[0].multiply != repaired[0].multiply, "changed source metadata reused stale highlights")
    let cancelledFolder = root.appendingPathComponent("cancelled-focus")
    let cancelled = DispatchSemaphore(value: 0)
    Task.detached {
        defer { cancelled.signal() }
        do {
            _ = try writeFocusMedia(short, folder: cancelledFolder) { _, fraction in
                if fraction > 0 { withUnsafeCurrentTask { $0?.cancel() } }
            }
        } catch {}
    }
    expect(cancelled.wait(timeout: .now()+30) == .success, "highlight cancellation did not finish")
    let remnants = FileManager.default.enumerator(at: cancelledFolder, includingPropertiesForKeys: nil)?.allObjects as? [URL] ?? []
    expect(!remnants.contains { $0.pathExtension == "mov" || $0.lastPathComponent == "manifest.json" || $0.lastPathComponent.hasPrefix(".render-") },
           "cancelled highlight export left partial media")
    var fast = try clip("marked", track: "v1", start: 0, frames: 60, plan: heldPlan)
    fast.sourceOut = Rational(num: 90, den: 30)
    fast.speed = 1.5
    let lateHighlight = HighlightPlan(effectId: "late", status: "shown", startS: 2.0/30, endS: 0.5,
        fadeInS: 0, fadeOutS: 0, zoomId: nil, transform: highlight.transform, frameRect: highlight.frameRect, glow: [])
    let retimed = timeline([with(fast, [lateHighlight])])
    let retimedFolder = root.appendingPathComponent("retimed-focus")
    let retimedDone = DispatchSemaphore(value: 0)
    nonisolated(unsafe) var retimedMedia: Result<[FocusExportMedia], Error>?
    Task.detached {
        defer { retimedDone.signal() }
        retimedMedia = Result { try writeFocusMedia(retimed, folder: retimedFolder) }
    }
    if retimedDone.wait(timeout: .now()+60) == .success {
        let media = try retimedMedia!.get()
        guard media.count == 1, media[0].startFrame == 2, media[0].endFrame == 15, let movie = media[0].multiply else {
            throw AppError("sped-up highlight export wrote \(media)")
        }
        expect(try lies(exported(movie, "retimed", [2], start: 2)[0], unzoomed, inside: filled, outside: matte),
               "a sped-up clip's highlight movie does not start on the highlight")
    } else {
        expect(false, "a highlight starting inside a sped-up clip stalled the export")
    }
    func brief(_ start: Int, _ end: Int, rect: [Double] = highlight.frameRect, glow: Double = 1, pad: [Double]? = nil) -> HighlightPlan {
        HighlightPlan(effectId: "brief", status: "shown", startS: Double(start)/30, endS: Double(end)/30, fadeInS: 0, fadeOutS: 0, zoomId: "z",
                      transform: highlight.transform, frameRect: rect, glow: [[Double(start)/30, glow], [Double(end)/30, glow]], pad: pad)
    }
    let zoom = ZoomPlan(effectId: "z", status: "applied", rect: [0.25, 0.25, 0.5, 0.5], amount: 2, hold: highlight.transform,
                        startS: 0, inEndS: 0.5, outStartS: 0.8, endS: 1)
    func plan(_ highlights: [HighlightPlan], zooms: [ZoomPlan] = [zoom]) -> EffectPlan {
        EffectPlan(conform: screen.effectPlan!.conform, zooms: zooms, highlights: highlights)
    }
    func track(_ id: String, visible: Bool = true) -> TimelineTrack {
        TimelineTrack(id: id, kind: "video", name: id.uppercased(), muted: false, gainDb: 0, visible: visible)
    }
    func talking(_ start: Int, _ id: String) throws -> TrackClip {
        var value = try clip("head", track: "v1", start: start, frames: 30)
        value.id = id
        value.originKind = "segment"
        return value
    }
    var near = try clip("marked", track: "v2", start: 0, frames: 30)
    near.effectPlan = plan([brief(6, 9)])
    var distant = try clip("offset", track: "v2", start: 200, frames: 30)
    distant.effectPlan = plan([brief(220, 223)], zooms: [])
    let (neighbourAt, nearAt, coverAt, apartAt) = (1, 2, 4, 5)
    var base = timeline([try talking(0, "head"), try talking(60, "neighbour"), near, distant,
                         try clip("left", track: "v3", start: 0, frames: 30), try clip("veil", track: "v3", start: 100, frames: 30)])
    base.trackLayout?.tracks = ["v1", "v2", "v3"].map { track($0) }
    base.insets = [InsetAppearance(id: "near", startFrame: 0, endFrame: 15), InsetAppearance(id: "neighbour", startFrame: 60, endFrame: 80)]
    base.insetCrops = ["head": InsetCrop(x: 0.4, y: 0.2, width: 0.2, height: 0.5)]
    let reuseFolder = root.appendingPathComponent("reuse-focus")
    func export(_ value: Timeline, to folder: URL = reuseFolder) throws -> (media: [FocusExportMedia], progress: [Double]) {
        var progress: [Double] = []
        let media = try writeFocusMedia(value, folder: folder) { _, fraction in progress.append(fraction) }
        return (media, progress)
    }
    func paths(_ media: [FocusExportMedia]) -> [String] { media.flatMap { [$0.multiply ?? "", $0.glow ?? ""] } }
    func touch(_ asset: String, _ seconds: Double) throws {
        try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: 1_700_000_000+seconds)], ofItemAtPath: base.assets[asset]!.path)
    }
    try touch("marked", 0)
    try touch("offset", 0)
    let first = paths(try export(base).media)
    let elsewhere: [(String, (inout Timeline) throws -> Void)] = [
        ("a far clip's opacity", { $0.trackLayout!.clips[apartAt].opacity = 0.5 }),
        ("a far clip on a new track", {
            $0.trackLayout!.tracks.append(track("v4"))
            $0.trackLayout!.clips.append(try clip("cover", track: "v4", start: 150, frames: 30))
        }),
        ("the talking head's far neighbour", {
            $0.trackLayout!.clips[neighbourAt].sourceIn = Rational(num: 30, den: 30)
            $0.trackLayout!.clips[neighbourAt].sourceOut = Rational(num: 60, den: 30)
            $0.insets[1] = InsetAppearance(id: "neighbour", startFrame: 65, endFrame: 85)
        }),
    ]
    for (name, change) in elsewhere {
        var value = base
        try change(&value)
        let (media, progress) = try export(value)
        expect(paths(media) == first && progress == [1], "changing \(name) rendered highlights again: \(progress)")
    }
    let underneath: [(String, (inout TrackClip) -> Void)] = [
        ("source trim", { $0.sourceIn = Rational(num: 3, den: 30); $0.sourceOut = Rational(num: 33, den: 30) }),
        ("speed", { $0.speed = 2; $0.sourceOut = Rational(num: 60, den: 30) }),
        ("start", { $0.startFrame = 3 }),
        ("length", { $0.durationFrames = 40; $0.sourceOut = Rational(num: 40, den: 30) }),
        ("opacity", { $0.opacity = 0.5 }),
        ("fade", { $0.videoFadeInFrames = 15 }),
        ("motion", { $0.motion = ClipMotion(offsetX: 40) }),
        ("keyframes", { $0.keyframePlan = KeyframePlan(scale: [[0, 1], [1, 2]]) }),
        ("zoom keys", { $0.effectPlan = plan([brief(6, 9)], zooms: []) }),
        ("highlight box", { $0.effectPlan = plan([brief(6, 9, rect: [192, 108, 700, 216])]) }),
        ("highlight padding", { $0.effectPlan = plan([brief(6, 9, pad: [14.5, 6.5])]) }),
        ("highlight glow", { $0.effectPlan = plan([brief(6, 9, glow: 0.5)]) }),
        ("highlight end", { $0.effectPlan = plan([brief(6, 10)]) }),
    ]
    let around: [(String, (inout Timeline) throws -> Void)] = [
        ("inset crop", { $0.insetCrops["head"] = InsetCrop(x: 0.3, y: 0.2, width: 0.2, height: 0.5) }),
        ("inset range", { $0.insets[0] = InsetAppearance(id: "near", startFrame: 0, endFrame: 8) }),
        ("removed cover", { $0.trackLayout!.clips.remove(at: coverAt) }),
        ("hidden cover", { $0.trackLayout!.clips[coverAt].visible = false }),
        ("track order", { $0.trackLayout!.tracks.swapAt(0, 2) }),
        ("hidden track", { $0.trackLayout!.tracks[2] = track("v3", visible: false) }),
        ("source file date", { _ in try touch("marked", 5) }),
    ]
    var seen = Set(first)
    var renewed: [String: FocusExportMedia] = [:]
    for (name, change) in underneath.map({ row in (row.0, { row.1(&$0.trackLayout!.clips[nearAt]) }) }) + around {
        var value = base
        try change(&value)
        let media = try export(value).media
        expect(media.count == 2 && seen.isDisjoint(with: paths(media).prefix(2)), "a new \(name) reused stale highlights")
        expect(paths(media).suffix(2) == first.suffix(2), "a new \(name) rendered a far highlight again")
        seen.formUnion(paths(media))
        renewed[name] = media[0]
    }
    try touch("marked", 0)
    func rebuilt(timebase: Int = 30, width: Int = 1920, height: Int = 1080) -> Timeline {
        var value = Timeline(timebase: timebase, segments: [], assets: base.assets, sequenceFormat: SequenceFormat(width: width, height: height, fps: 30),
                             insets: base.insets, insetCrops: base.insetCrops)
        value.trackLayout = base.trackLayout
        return value
    }
    func look(_ background: String, intensity: Double = 70) -> GreenScreenConfiguration {
        GreenScreenConfiguration(background: root.appendingPathComponent(background).path, settings: GreenScreenSettings(intensity: intensity))
    }
    let everywhere: [(String, (inout Timeline) -> Void)] = [
        ("sequence size", { $0 = rebuilt(width: 1280, height: 720) }),
        ("timebase", { $0 = rebuilt(timebase: 31) }),
        ("green screen", { $0.greenScreen = look("wall.png") }),
        ("green screen background", { $0.greenScreen = look("window.png") }),
        ("green screen intensity", { $0.greenScreen = look("wall.png", intensity: 40) }),
        ("shorts layout", { $0.tall = TallFacts(stacked: [], panelClips: [], faces: [:], headTrack: "v1") }),
    ]
    for (name, change) in everywhere {
        var value = base
        change(&value)
        let media = try export(value).media
        expect(media.count == 2 && seen.isDisjoint(with: paths(media)), "a new \(name) reused stale highlights")
        seen.formUnion(paths(media))
    }
    let restored = try export(base)
    expect(paths(restored.media) == first && restored.progress == [1], "undoing every change rendered highlights again: \(restored.progress)")

    var pair = base
    pair.trackLayout!.clips[nearAt].effectPlan = plan([brief(6, 9), brief(11, 14)])
    let paired = try export(pair).media
    let pairedAgain = try export(pair)
    expect(paired.map(\.startFrame) == [6, 11, 220] && Set(paths(paired)).count == 6 && paths(paired).suffix(2) == first.suffix(2)
           && paths(pairedAgain.media) == paths(paired) && pairedAgain.progress == [1], "two highlights on one clip were not saved on their own")

    func pictures(_ media: FocusExportMedia) throws -> [Data] {
        try [(media.multiply!, "multiply"), (media.glow!, "glow")].flatMap { path, kind in
            try exported(path, "reuse-\(kind)", Array(media.startFrame..<media.endFrame), start: media.startFrame).map { $0.dataProvider!.data! as Data }
        }
    }
    var moved = base
    moved.trackLayout!.clips[nearAt].motion = ClipMotion(offsetX: 60, offsetY: 30, scale: 0.9)
    let mixed = try export(moved)
    let freshFolder = root.appendingPathComponent("fresh-focus")
    let fresh = try export(moved, to: freshFolder).media
    expect(try mixed.media.count == 2 && fresh.count == 2 && zip(mixed.media, fresh).allSatisfy { try pictures($0) == pictures($1) }
           && pictures(mixed.media[0]) != pictures(restored.media[0]), "reused and new highlights do not match a fresh export")
    expect(paths(mixed.media).suffix(2) == first.suffix(2) && Set(paths(mixed.media).map { URL(fileURLWithPath: $0).lastPathComponent }).count == 4,
           "an export with reused and new highlights repeats a movie name: \(paths(mixed.media))")
    expect(mixed.progress.first == 0 && mixed.progress.last == 1 && zip(mixed.progress, mixed.progress.dropFirst()).allSatisfy { $0 <= $1 },
           "rendering one of two highlights did not report progress from zero to completion: \(mixed.progress)")
    expect(try pictures(renewed["hidden cover"]!) == pictures(renewed["removed cover"]!), "a track with only a hidden clip changed a highlight")

    func contents() -> [String: Data] {
        let files = FileManager.default.enumerator(at: freshFolder, includingPropertiesForKeys: nil)?.allObjects as? [URL] ?? []
        return Dictionary(uniqueKeysWithValues: files.map { ($0.path, (try? Data(contentsOf: $0)) ?? Data()) })
    }
    let kept = contents()
    let stopped = DispatchSemaphore(value: 0)
    Task.detached { [base] in
        defer { stopped.signal() }
        _ = try? writeFocusMedia(base, folder: freshFolder) { _, fraction in
            if fraction > 0.5 { withUnsafeCurrentTask { $0?.cancel() } }
        }
    }
    expect(stopped.wait(timeout: .now()+30) == .success && contents() == kept, "a cancelled export changed saved highlights or left partial media")
    do {
        _ = try writeFocusMedia(base, folder: freshFolder) { _, _ in try? touch("offset", 5) }
        expect(false, "a reused highlight's source changed during the export without an error")
    } catch {
        expect(String(describing: error).contains("Source media changed during highlight export"), "a changed source failed the export with \(error)")
    }
    expect(contents() == kept, "a refused export changed saved highlights or left partial media")
    guard failures.isEmpty else { throw AppError("track highlights: " + failures.joined(separator: "; ")) }
    print("track highlights: preview and exported effects follow the current zoom and ignore covered content")
}

private func saveEffectFrames(_ url: URL, decoder: JSONDecoder) throws {
    let timeline = try decoder.decode(Timeline.self, from: Data(contentsOf: url))
    let built = try buildComposition(timeline)
    let generator = AVAssetImageGenerator(asset: built.comp)
    generator.videoComposition = built.video
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    for clip in timeline.overlays {
        let zooms = clip.effectPlan?.zooms.map { ($0.effectId, ($0.inEndS + $0.outStartS) / 2) } ?? []
        let highlights = clip.effectPlan?.highlights.map { ($0.effectId, ($0.startS + $0.endS) / 2) } ?? []
        for (id, seconds) in zooms + highlights {
            let frame = try generator.copyCGImage(at: CMTime(seconds: seconds, preferredTimescale: 600), actualTime: nil)
            try saveInsetFrame(frame, to: url.deletingLastPathComponent().appendingPathComponent("\(clip.clipId)-\(id).png"))
        }
    }
    print("effect frames: \(url.deletingLastPathComponent().path)")
}

private func saveInsetFrame(_ image: CGImage, to url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil) else {
        throw AppError("Could not save inset evidence")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { throw AppError("Could not finish inset evidence") }
}

private actor InsetCallCounter {
    private var analyzeCalls = 0
    func recordAnalyze() { analyzeCalls += 1 }
    func calls() -> Int { analyzeCalls }
}

@MainActor
private func checkInsetPreparationCancellation() async throws {
    let wire: [String: Any] = [
        "timebase": 30,
        "sequence_format": ["width": 160, "height": 90, "fps": 30],
        "assets": ["take": ["id": "take", "path": "/tmp/inset-cancel.mp4",
                            "filename": "inset-cancel.mp4", "width": 160, "height": 90,
                            "fps": ["num": 30, "den": 1], "is_vfr": false,
                            "has_audio": false]],
        "segments": [[
            "seg_id": "v1", "span_id": 1, "kind": "speech", "asset_id": "take",
            "source_in": ["num": 0, "den": 30], "source_out": ["num": 60, "den": 30],
            "timeline_start": ["num": 0, "den": 30], "duration": ["num": 60, "den": 30],
            "confidence": 1.0, "markers": [], "reasons": [], "boundary_source": "test",
            "alternates": [],
        ]],
        "overlays": [[
            "clip_id": "v2", "asset_id": "take", "source_in": ["num": 0, "den": 30],
            "source_out": ["num": 60, "den": 30], "timeline_start": ["num": 15, "den": 30],
            "duration": ["num": 45, "den": 30], "speed": 1.0, "talking_head": true, "visible": true, "opacity": 1.0,
        ]],
    ]
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let timeline = try decoder.decode(Timeline.self,
        from: JSONSerialization.data(withJSONObject: wire))
    let counter = InsetCallCounter()
    let engine = EngineClient(requestHandler: { method, _ in
        if method == "inset.sources" {
            try await Task.sleep(nanoseconds: 200_000_000)
            return try JSONSerialization.data(withJSONObject: [
                "sources": [[
                    "asset_id": "take", "filename": "inset-cancel.mp4",
                    "path": "/tmp/inset-cancel.mp4",
                    "sha256": String(repeating: "a", count: 64),
                    "duration_s": 2.0, "display_width": 160, "display_height": 90,
                    "sample_times": [0.5], "status": "unprepared",
                ]],
                "warnings": [],
            ])
        }
        if method == "inset.analyze" {
            await counter.recordAnalyze()
            return Data("{}".utf8)
        }
        throw AppError("unexpected inset RPC \(method)")
    })
    let model = AppModel()
    model.phase = .review
    model.timeline = timeline
    model.engine = engine
    let preparation = Task { await model.prepareUnpreparedInsets() }
    while !model.insetPreparing {
        await Task.yield()
    }
    model.cancelInsetPreparation()
    await preparation.value
    guard await counter.calls() == 0, !model.insetPreparing, model.insetAnalyzing.isEmpty else {
        throw AppError("cancelled inset preparation still reached the analyze RPC")
    }
    model.engine = nil
}

private func generate(_ source: String, _ output: URL) throws {
    try generate(["-f", "lavfi", "-i", source,
                  "-c:v", "libx264", "-pix_fmt", "yuv420p", output.path], output)
}

func generate(_ arguments: [String], _ output: URL) throws {
    let process = Process()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
    process.arguments = ["ffmpeg", "-nostdin", "-y", "-v", "error"] + arguments
    try process.run()
    process.waitUntilExit()
    guard process.terminationStatus == 0 else { throw AppError("could not generate fixture media") }
}

private func pixel(_ image: CGImage, x: Int, y: Int) throws -> [Double] {
    var bytes = [UInt8](repeating: 0, count: 4)
    guard let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8,
                                  bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
        throw AppError("pixel context failed")
    }
    context.draw(image, in: CGRect(x: -x, y: -y, width: image.width, height: image.height))
    return bytes.prefix(3).map { Double($0) / 255 }
}

func runInsetOpacitySelfCheck() -> Bool {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-inset-opacity-\(UUID())")
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let red = root.appendingPathComponent("red.mp4")
        let blue = root.appendingPathComponent("blue.mp4")
        try generate("color=c=red:s=160x90:r=30:d=3,drawbox=x=0:y=0:w=80:h=90:color=green:t=fill", red)
        try generate("color=c=blue:s=160x90:r=30:d=3", blue)
        let assets = Dictionary(uniqueKeysWithValues: [red, blue].map { url in
            (url.deletingPathExtension().lastPathComponent,
             AssetInfo(id: url.deletingPathExtension().lastPathComponent, path: url.path, filename: url.lastPathComponent,
                       width: 160, height: 90, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false))
        })
        let crop = InsetCrop(x: 0.5, y: 0, width: 0.5, height: 1)
        for speed in [1.0, 2.0] {
            var copied = TrackClip(id: "placed:copy", originId: "copy", originKind: "placed", kind: "video", trackId: "v1",
                                   assetId: "red", startFrame: 15, durationFrames: 30,
                                   sourceIn: Rational(num: 12, den: 30), sourceOut: Rational(num: 12+Int(30*speed), den: 30),
                                   speed: speed, visible: true, opacity: 0.2, policy: "speech", talkingHead: false, suppressed: false)
            copied.provenance = ClipProvenance(kind: "segment", originId: "original", spanId: 1)
            copied.videoFadeInFrames = 6
            copied.videoFadeOutFrames = 6
            copied.keyframePlan = KeyframePlan(scale: [[0.5, 2], [1.5, 3]], position: [[0.5, 100, 50]], opacity: [[0.5, 0], [1.5, 1]])
            var cover = copied
            cover.id = "screen"; cover.originKind = "overlay"; cover.provenance = nil
            cover.trackId = "v2"; cover.assetId = "blue"; cover.opacity = 1
            cover.videoFadeInFrames = nil; cover.videoFadeOutFrames = nil; cover.keyframePlan = nil
            var timeline = Timeline(timebase: 30, segments: [], assets: assets,
                                    sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30),
                                    insets: [InsetAppearance(id: "active", startFrame: 15, endFrame: 45)], insetCrops: ["red": crop])
            timeline.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2"].map {
                TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0)
            }, clips: [copied, cover])
            let built = try buildTrackComposition(timeline, layout: timeline.trackLayout!)
            let instruction = built.video.instructions[0] as! InsetVideoInstruction
            let window = instruction.configuration.layers!.flatMap(\.windows).first { $0.crop != nil }!
            guard window.crop == crop, window.keyframes?.scale == nil, window.keyframes?.position == nil else {
                throw AppError("Inset opacity keys changed the inset framing")
            }
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            for frame in [15, 18, 30, 39, 44] {
                let elapsed = Double(frame-15)
                let expected = elapsed/30*min(1, elapsed/6, (30-elapsed)/6)
                let image = try generator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
                let color = try pixel(image, x: 140, y: 20)
                var reference = copied
                reference.keyframePlan = nil
                reference.opacity = expected
                reference.videoFadeInFrames = nil; reference.videoFadeOutFrames = nil
                var referenceTimeline = timeline
                referenceTimeline.trackLayout!.clips = [reference, cover]
                let referenceBuilt = try buildTrackComposition(referenceTimeline, layout: referenceTimeline.trackLayout!)
                let referenceGenerator = AVAssetImageGenerator(asset: referenceBuilt.comp)
                referenceGenerator.videoComposition = referenceBuilt.video
                referenceGenerator.requestedTimeToleranceBefore = .zero
                referenceGenerator.requestedTimeToleranceAfter = .zero
                let referenceImage = try referenceGenerator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
                let referenceColor = try pixel(referenceImage, x: 140, y: 20)
                guard zip(color, referenceColor).allSatisfy({ abs($0-$1) < 0.025 }) else {
                    throw AppError("Copied inset opacity at frame \(frame), speed \(speed): \(color), expected static opacity \(expected): \(referenceColor)")
                }
            }
        }
        print("PASS copied talking-head inset follows opacity keys and fades at both speeds, keeping its crop and position")
        return true
    } catch {
        print("FAIL copied talking-head inset opacity: \(error)")
        return false
    }
}
