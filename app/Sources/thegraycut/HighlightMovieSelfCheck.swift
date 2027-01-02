import AVFoundation
import CoreImage
import Foundation

@MainActor
func runHighlightMovieSelfCheck(folder: String) async -> Bool {
    do {
        func check(_ ok: Bool, _ message: String) throws {
            guard ok else { throw AppError(message) }
            print("PASS  \(message)")
        }
        let root = URL(fileURLWithPath: folder)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let take = root.appendingPathComponent("take.mp4"), screen = root.appendingPathComponent("screen.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=3", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                      "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p", "-shortest", take.path], take)
        try generate(["-f", "lavfi", "-i", "color=c=white:s=640x360:r=30:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p", screen.path], screen)
        let transform = EffectTransform(scale: 1, centerX: 320, centerY: 180)
        let highlight = HighlightPlan(effectId: "h", status: "shown", startS: 0.2, endS: 1.8, fadeInS: 0.1, fadeOutS: 0.1,
            zoomId: nil, transform: transform, frameRect: [100, 100, 200, 80], glow: [[0.2, 1], [1.8, 1]])
        let head = TrackClip(id: "head", originId: "head", originKind: "segment", kind: "video", trackId: "v1", assetId: "take",
            startFrame: 0, durationFrames: 60, sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 60, den: 30), speed: 1,
            visible: true, opacity: 1, policy: "speech", talkingHead: false, suppressed: false)
        var overlay = head
        overlay.id = "screen"; overlay.originKind = "overlay"; overlay.trackId = "v2"; overlay.assetId = "screen"
        overlay.policy = "screencast"; overlay.talkingHead = true
        overlay.speed = 1.30435
        overlay.sourceOut = Rational(num: 260870, den: 100000)
        overlay.motion = ClipMotion(offsetX: 12, offsetY: 6, scale: 1.1)
        overlay.effectPlan = EffectPlan(conform: transform, zooms: [], highlights: [highlight])
        var sound = head
        sound.id = "sound"; sound.kind = "audio"; sound.trackId = "a1"; sound.policy = "source"
        var timeline = Timeline(timebase: 30, segments: [], assets: [
            "take": AssetInfo(id: "take", path: take.path, filename: take.lastPathComponent, width: 640, height: 360,
                              fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true),
            "screen": AssetInfo(id: "screen", path: screen.path, filename: screen.lastPathComponent, width: 640, height: 360,
                                fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)],
            sequenceFormat: SequenceFormat(width: 640, height: 360, fps: 30), audioPaths: ["take": ["source": take.path]])
        timeline.trackLayout = TrackLayout(version: 1, tracks: [
            TimelineTrack(id: "v1", kind: "video", name: "Head", muted: false, gainDb: 0),
            TimelineTrack(id: "v2", kind: "video", name: "Screen", muted: false, gainDb: 0),
            TimelineTrack(id: "a1", kind: "audio", name: "Sound", muted: false, gainDb: -6)], clips: [head, overlay, sound])
        timeline.insets = [InsetAppearance(id: "head", startFrame: 0, endFrame: 60)]
        timeline.insetCrops = ["take": InsetCrop(x: 0, y: 0, width: 1, height: 1)]
        func image(_ value: Timeline, at frame: Int) throws -> CGImage {
            let built = try buildComposition(value)
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            generator.requestedTimeToleranceBefore = .zero; generator.requestedTimeToleranceAfter = .zero
            return try generator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
        }
        func pixel(_ image: CGImage, _ x: Int, _ y: Int) -> [UInt8] {
            var bytes = [UInt8](repeating: 0, count: 4)
            let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
            context.draw(image, in: CGRect(x: -x, y: -y, width: image.width, height: image.height))
            return bytes
        }
        let sd = root.appendingPathComponent("sd.mp4")
        try generate(["-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=2", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                      "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", sd.path], sd)
        let zero = Rational(num: 0, den: 30), second = Rational(num: 30, den: 30), duration = Rational(num: 60, den: 30)
        let sourceSegment = Segment(segId: "sd", spanId: nil, kind: "external", assetId: "sd", sourceIn: zero,
            sourceOut: duration, timelineStart: zero, duration: duration, confidence: 1, markers: [], reasons: [], boundarySource: "fixture", alternates: [])
        let sdTransform = EffectTransform(scale: 1, centerX: 80, centerY: 45)
        let futureHighlight = HighlightPlan(effectId: "future", status: "shown", startS: 1.2, endS: 1.8, fadeInS: 0.1,
            fadeOutS: 0.1, zoomId: nil, transform: sdTransform, frameRect: [40, 30, 40, 20], glow: [[1.2, 0], [1.3, 1], [1.8, 0]])
        var legacyTimeline = Timeline(timebase: 30, segments: [sourceSegment], assets: ["sd": AssetInfo(id: "sd", path: sd.path,
            filename: "sd.mp4", width: 160, height: 90, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true)],
            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30), audioPaths: ["sd": ["external": sd.path]])
        legacyTimeline.overlays = [OverlayClip(clipId: "future", assetId: "sd", sourceIn: zero, sourceOut: second,
            timelineStart: second, duration: second, speed: 1, ownerSectionId: nil, runId: nil,
            effects: [OverlayEffect(id: "future", kind: "highlight", inS: 0.2, outS: 0.8, rect: [0.25, 0.3, 0.25, 0.2], enabled: true, staysIn: nil)],
            effectPlan: EffectPlan(conform: sdTransform, zooms: [], highlights: [futureHighlight]))]
        let sourceGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: sd))
        let sourcePixel = pixel(try sourceGenerator.copyCGImage(at: .zero, actualTime: nil), 80, 45)
        let legacyPixel = pixel(try image(legacyTimeline, at: 0), 80, 45)
        try check(zip(legacyPixel, sourcePixel).allSatisfy { abs(Int($0)-Int($1)) <= 15 },
                  "legacy custom preview keeps decoded source colours: \(legacyPixel) versus \(sourcePixel)")
        let legacyOutput = root.appendingPathComponent("legacy.mp4")
        try await writeNativeMovie(legacyTimeline, to: legacyOutput)
        let legacyGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: legacyOutput))
        legacyGenerator.requestedTimeToleranceBefore = .zero; legacyGenerator.requestedTimeToleranceAfter = .zero
        let legacyExported = pixel(try legacyGenerator.copyCGImage(at: .zero, actualTime: nil), 80, 45)
        try check(zip(legacyExported, sourcePixel).allSatisfy { abs(Int($0)-Int($1)) <= 15 },
                  "legacy MP4 keeps decoded source colours: \(legacyExported) versus \(sourcePixel)")
        var clean = timeline
        clean.trackLayout?.clips[1].effectPlan = nil
        let before = try image(clean, at: 30), preview = try image(timeline, at: 30)
        try check(pixel(before, 570, 70) == pixel(preview, 570, 70), "actual preview keeps inset pixels unchanged")
        try check(pixel(before, 200, 220) == pixel(preview, 200, 220), "retimed V2 with motion keeps the box interior bright")
        let output = root.appendingPathComponent("highlight.mp4")
        let model = AppModel()
        let (bundle, metadata) = try ProjectBundle.create(at: root.appendingPathComponent("QA-\(UUID().uuidString).thegraycut"),
            scriptSource: nil, inputs: [])
        model.adopt(bundle, metadata)
        let engine = EngineClient(requestHandler: { method, _ in
            if method == "render.preflight" { return Data("{}".utf8) }
            guard method == "audio.prepare" else { throw AppError("Unexpected movie request: \(method)") }
            return try JSONSerialization.data(withJSONObject: ["paths": ["take": ["source": take.path]]])
        })
        timeline.exportRefusals = ["mp4": "Use XML", "otio": "Use XML"]
        model.timeline = timeline
        model.engine = engine
        defer { model.teardown() }
        try check(model.exportRefusal(.mp4) == nil && model.exportRefusal(.otio) == "Use XML", "the app allows native MP4 for edited tracks and keeps other refusals")
        model.runExports([(.mp4, output)])
        let deadline = Date().addingTimeInterval(30)
        while model.isExporting && Date() < deadline { try await Task.sleep(nanoseconds: 10_000_000) }
        try check(model.exportResult == .finished(written: [output], notExported: [:]), "native MP4 completes through the app export flow")
        model.adopt(bundle, try bundle.read())
        model.runOutputQA()
        try check(model.exportResult == .failed("Output QA does not yet support MP4 exports made from the preview timeline.") && !model.isExporting,
                  "Output QA clearly refuses the saved native MP4 before calling the engine")
        let movie = AVURLAsset(url: output)
        let generator = AVAssetImageGenerator(asset: movie)
        generator.requestedTimeToleranceBefore = .zero; generator.requestedTimeToleranceAfter = .zero
        let exported = try generator.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil)
        for (point, label) in [((570, 70), "inset"), ((200, 220), "interior"), ((30, 220), "outside")] {
            let a = pixel(preview, point.0, point.1), b = pixel(exported, point.0, point.1)
            try check(zip(a, b).allSatisfy { abs(Int($0)-Int($1)) <= 8 }, "MP4 \(label) matches preview pixels: \(a) versus \(b)")
        }
        try check(abs(movie.duration.seconds-2) < 0.04 && movie.tracks(withMediaType: .audio).count == 1,
                  "MP4 preserves duration and mixed audio")
        let reader = try AVAssetReader(asset: movie)
        let audio = AVAssetReaderTrackOutput(track: movie.tracks(withMediaType: .audio)[0], outputSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMIsFloatKey: true, AVLinearPCMBitDepthKey: 32,
            AVLinearPCMIsNonInterleaved: false])
        reader.add(audio)
        try check(reader.startReading(), "MP4 audio reader starts")
        var energy = 0.0, samples = 0
        while let sample = audio.copyNextSampleBuffer(), let block = CMSampleBufferGetDataBuffer(sample) {
            var values = [Float](repeating: 0, count: CMBlockBufferGetDataLength(block)/4)
            let count = values.count*4
            let status = values.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: count, destination: $0.baseAddress!) }
            guard status == noErr else { throw AppError("Cannot decode MP4 audio samples") }
            energy += values.reduce(0) { $0+Double($1*$1) }; samples += values.count
        }
        try check(reader.status == .completed && samples > 0 && (0.04...0.049).contains(sqrt(energy/Double(samples))),
                  "MP4 applies the minus-six dB audio mix")
        let focus = try writeFocusMedia(timeline, folder: root.appendingPathComponent("xml-focus"))
        let matteGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: focus[0].multiply!)))
        matteGenerator.requestedTimeToleranceBefore = .zero; matteGenerator.requestedTimeToleranceAfter = .zero
        let matte = try matteGenerator.copyCGImage(at: CMTime(seconds: 0.8, preferredTimescale: 30), actualTime: nil)
        let outside = pixel(matte, 30, 220)
        print("XML multiply outside pixel: \(outside)")
        try check(pixel(matte, 200, 220).prefix(3).allSatisfy { $0 > 250 }
                  && pixel(matte, 570, 70).prefix(3).allSatisfy { $0 > 250 }
                  && outside.prefix(3).allSatisfy { abs(Int($0)-128) <= 4 },
                  "XML effect movie keeps the box and inset bright and matches preview dimming")
        func effectFrame(_ path: String?, _ frame: Int) throws -> CGImage {
            let generator = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: path!)))
            generator.requestedTimeToleranceBefore = .zero; generator.requestedTimeToleranceAfter = .zero
            return try generator.copyCGImage(at: CMTime(value: Int64(frame-focus[0].startFrame), timescale: 30), actualTime: nil)
        }
        func gap(_ a: CGImage, _ b: CGImage) -> Int {
            let bytes = [a, b].map { image in
                var data = [UInt8](repeating: 0, count: 640*360*4)
                let context = CGContext(data: &data, width: 640, height: 360, bitsPerComponent: 8, bytesPerRow: 640*4,
                    space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
                context.draw(image, in: CGRect(x: 0, y: 0, width: 640, height: 360))
                return data
            }
            return zip(bytes[0], bytes[1]).map { abs(Int($0)-Int($1)) }.max()!
        }
        let lit = try [18, 33].map { (try effectFrame(focus[0].glow, $0), try effectFrame(focus[0].multiply, $0), $0) }
        try check(gap(lit[0].0, lit[1].0) > 100 && gap(lit[0].1, lit[1].1) <= 2,
                  "XML glow movie carries the moving light and the dimming stays the same")
        for (glow, dim, frame) in lit {
            // AVFoundation labels the glow colour straight, but the movie stores it premultiplied.
            let light = CGImage(width: 640, height: 360, bitsPerComponent: glow.bitsPerComponent, bitsPerPixel: glow.bitsPerPixel,
                bytesPerRow: glow.bytesPerRow, space: glow.colorSpace!, bitmapInfo: CGBitmapInfo(rawValue: glow.bitmapInfo.rawValue
                    & ~CGBitmapInfo.alphaInfoMask.rawValue | CGImageAlphaInfo.premultipliedLast.rawValue),
                provider: glow.dataProvider!, decode: nil, shouldInterpolate: false, intent: .defaultIntent)!
            let stacked = CIImage(cgImage: light).composited(over: CIImage(cgImage: dim).applyingFilter("CIMultiplyBlendMode",
                parameters: [kCIInputBackgroundImageKey: CIImage(cgImage: try image(clean, at: frame))]))
            let worst = gap(CIContext().createCGImage(stacked, from: CGRect(x: 0, y: 0, width: 640, height: 360))!, try image(timeline, at: frame))
            try check(worst <= 8,
                      "XML multiply and glow movies stack to the preview at frame \(frame): worst channel gap \(worst)")
        }
        for pad in [nil, [14.5, 6.5]] as [[Double]?] {
            let (seen, saved) = try highlightEdges(timeline, pad: pad, folder: root.appendingPathComponent("xml-pad"))
            let sides = pad ?? [40, 20]
            let expected = [600-sides[0], 1500+sides[0], 900-sides[1], 952+sides[1]]
            try check(zip(seen, saved).allSatisfy { abs($0-$1) <= 1 } && zip(seen, expected).allSatisfy { abs($0-$1) <= 1 },
                      "4K preview and XML draw the same box with \(pad.map { "padding \($0)" } ?? "no saved padding"): \(seen) versus \(saved)")
        }
        try check(try FileManager.default.contentsOfDirectory(atPath: root.appendingPathComponent("xml-pad").path).count == 2,
                  "changed padding renders a new highlight movie")
        var faded = timeline
        faded.trackLayout?.clips[0].keyframePlan = KeyframePlan(opacity: [[0, 0.5], [2, 0.5]])
        let fadedPreview = try image(faded, at: 30)
        let fadedFocus = try writeFocusMedia(faded, folder: root.appendingPathComponent("xml-faded-inset"))
        let fadedGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: fadedFocus[0].multiply!)))
        fadedGenerator.requestedTimeToleranceBefore = .zero; fadedGenerator.requestedTimeToleranceAfter = .zero
        let fadedMatte = try fadedGenerator.copyCGImage(at: CMTime(seconds: 0.8, preferredTimescale: 30), actualTime: nil)
        let headPixel = pixel(before, 570, 70)
        let foreground = CIImage(color: CIColor(red: CGFloat(headPixel[0])/255, green: CGFloat(headPixel[1])/255,
            blue: CGFloat(headPixel[2])/255, alpha: 0.5, colorSpace: CGColorSpaceCreateDeviceRGB())!)
        let expected = foreground.composited(over: CIImage(cgImage: fadedMatte))
        let expectedImage = CIContext().createCGImage(expected, from: CGRect(x: 0, y: 0, width: 640, height: 360))!
        let fadedPixel = pixel(fadedPreview, 570, 70), expectedPixel = pixel(expectedImage, 570, 70)
        try check(zip(fadedPixel, expectedPixel).allSatisfy { abs(Int($0)-Int($1)) <= 8 },
                  "faded inset matches XML foreground order: \(fadedPixel) versus \(expectedPixel)")
        let fadedOutput = root.appendingPathComponent("faded-inset.mp4")
        try await writeNativeMovie(faded, to: fadedOutput)
        let fadedMovie = AVAssetImageGenerator(asset: AVURLAsset(url: fadedOutput))
        fadedMovie.requestedTimeToleranceBefore = .zero; fadedMovie.requestedTimeToleranceAfter = .zero
        let fadedExported = pixel(try fadedMovie.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil), 570, 70)
        try check(zip(fadedExported, expectedPixel).allSatisfy { abs(Int($0)-Int($1)) <= 8 },
                  "MP4 keeps the faded inset above the highlight: \(fadedExported) versus \(expectedPixel)")
        let original = try Data(contentsOf: take)
        for destination in [take, root.appendingPathComponent("source-link.mp4")] {
            if destination != take {
                try? FileManager.default.removeItem(at: destination)
                try FileManager.default.linkItem(at: take, to: destination)
            }
            do {
                try await writeNativeMovie(timeline, to: destination)
                throw AppError("Source overwrite was accepted")
            } catch {
                try check(String(describing: error).contains("Export path must differ"), "native MP4 refuses source paths and hard links")
            }
        }
        try check(try Data(contentsOf: take) == original, "source bytes remain unchanged")
        let retained = try Data(contentsOf: output)
        var broken = timeline
        broken.trackLayout?.clips[1].assetId = "missing"
        do { try await writeNativeMovie(broken, to: output); throw AppError("Broken timeline exported") }
        catch { try check(String(describing: error).contains("source is missing"), "missing media fails export") }
        try check(try Data(contentsOf: output) == retained, "failed export keeps the previous MP4")
        let canceled = Task { try await writeNativeMovie(timeline, to: output) }
        for _ in 0..<1000 {
            if try FileManager.default.contentsOfDirectory(atPath: root.path).contains(where: { $0.hasPrefix(".graycut-") }) { break }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        canceled.cancel()
        do { try await canceled.value; throw AppError("Canceled export succeeded") }
        catch is CancellationError { print("PASS  native MP4 cancellation stops export") }
        try check(try Data(contentsOf: output) == retained, "cancellation keeps the previous MP4")
        try check(try FileManager.default.contentsOfDirectory(atPath: root.path).allSatisfy { !$0.hasPrefix(".graycut-") },
                  "native export leaves no unfinished output")
        engine.terminate()
        let liveEngine = EngineClient()
        model.engine = liveEngine
        let fixture = root.appendingPathComponent("export-fixture.py")
        try """
        import sys
        from dataclasses import replace
        from unittest.mock import patch

        from graycut import server
        from graycut.ingest import external_asset
        from graycut.models import EditSegment, SpokenToken
        from graycut.pipeline import AlignState
        from graycut.script_norm import normalize_script
        from graycut.words import CorrectedWord

        def build(script, inputs, *args, **kwargs):
            asset = replace(external_asset(inputs[0]), is_external=False)
            spans, tokens = normalize_script("A plain narration cut.")
            span = spans[0]
            words = [CorrectedWord(t.idx, asset.id, span.span_id, t.idx / 2, t.idx / 2 + 0.4,
                                   span.text[t.char_lo:t.char_hi], t.char_lo, t.char_hi) for t in tokens]
            spoken = [SpokenToken(w.idx, asset.id, w.start, w.end, w.text, 1) for w in words]
            state = AlignState([asset], {asset.id: asset}, spans, tokens, {}, {asset.id: spoken}, {}, [], None,
                               corrected={asset.id: words})
            return state, [EditSegment(asset.id, span.span_id, 0, 2, 0, 0, 1, seg_id="plain")], {span.span_id: span}, {}, {}

        with patch("graycut.server.build_segments", build), patch("graycut.asr.model_status", return_value={"present": True}), patch(
            "graycut.qa._transcribe_chunked", return_value={"words": [], "regions": [], "duration": 2}
        ):
            sys.exit(server.serve())
        """.write(to: fixture, atomically: true, encoding: .utf8)
        try liveEngine.start(command: ["uv", "run", "--offline", "python", fixture.path])
        _ = try await liveEngine.call("project.open", ["project": bundle.dir.path, "inputs": [sd.path]])
        _ = try await liveEngine.call("align")
        model.timeline = try await liveEngine.call("timeline.get", as: Timeline.self)
        try check(model.timeline?.trackLayout != nil && model.timeline?.exportRefusals == [:],
                  "plain timeline.get includes default tracks and allows engine MP4")
        func exportMP4(to destination: URL) async throws {
            model.runExports([(.mp4, destination)])
            let deadline = Date().addingTimeInterval(20)
            while model.isExporting && Date() < deadline { try await Task.sleep(nanoseconds: 10_000_000) }
            guard !model.isExporting else { throw AppError("MP4 export timed out") }
        }
        let originalDate = Date(timeIntervalSince1970: 1_700_000_000)
        try FileManager.default.setAttributes([.modificationDate: originalDate], ofItemAtPath: screen.path)
        let imported = try await liveEngine.call("media.add", ["paths": [screen.path], "role": "screencast"], as: EditResult.self)
        guard let binScreen = imported.media.first else { throw AppError("The silent clip did not import into the bin") }
        let edited = try await liveEngine.call("edits.apply", ["kind": "timeline_edit", "action": "add_track", "track_kind": "video"],
                                               as: EditResult.self)
        model.timeline = edited.timeline
        try check(edited.timeline.exportRefusals["mp4"] != nil && edited.timeline.assets[binScreen.asset.id] == nil,
                  "native MP4 fixture has a bin-only source outside timeline assets")
        let binBytes = try Data(contentsOf: screen)
        let placed = try await liveEngine.call("edits.apply", ["kind": "timeline_edit", "action": "place",
            "asset_id": binScreen.asset.id, "track_id": "v2", "start_frame": 0], as: EditResult.self)
        model.timeline = placed.timeline
        let screenClips = placed.timeline.trackLayout?.clips.filter { $0.assetId == binScreen.asset.id }
        try check(screenClips?.map(\.kind) == ["video"], "native MP4 uses the silent source only as video")
        let screenedOutput = root.appendingPathComponent("screened.mp4")
        try await exportMP4(to: screenedOutput)
        try check(model.exportResult == .finished(written: [screenedOutput], notExported: [:]),
                  "native MP4 writes the unchanged silent source")
        let previousOutput = try Data(contentsOf: screenedOutput)
        let changedSource = AppModel.ExportResult.finished(written: [], notExported: [.mp4: "Cannot export. These files have changed: screen.mp4. Put the old files back, or delete their clips."])
        var sameSizeReplacement = binBytes
        sameSizeReplacement[sameSizeReplacement.startIndex] ^= 1
        try sameSizeReplacement.write(to: screen, options: .atomic)
        try FileManager.default.setAttributes([.modificationDate: originalDate], ofItemAtPath: screen.path)
        try await exportMP4(to: screenedOutput)
        try check(model.exportResult == changedSource && (try Data(contentsOf: screenedOutput)) == previousOutput,
                  "native MP4 refuses a replacement with the original size and modification time")
        let replacement = root.appendingPathComponent("replacement.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=green:s=640x360:r=30:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                      replacement.path], replacement)
        try Data(contentsOf: replacement).write(to: screen, options: .atomic)
        try await exportMP4(to: screenedOutput)
        try check(model.exportResult == changedSource && (try Data(contentsOf: screenedOutput)) == previousOutput,
                  "native MP4 names the replaced silent video and keeps the previous output, result: \(String(describing: model.exportResult))")
        try binBytes.write(to: screen, options: .atomic)
        let restoredOutput = root.appendingPathComponent("restored.mp4")
        try await exportMP4(to: restoredOutput)
        try check(model.exportResult == .finished(written: [restoredOutput], notExported: [:]),
                  "native MP4 accepts the restored source bytes at a new modification time")
        model.timeline = try await liveEngine.call("edits.undo", as: EditResult.self).timeline
        let symlink = root.appendingPathComponent("bin-symlink.mp4")
        let hardLink = root.appendingPathComponent("bin-hardlink.mp4")
        try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: screen)
        try FileManager.default.linkItem(at: screen, to: hardLink)
        let protectedPath = AppModel.ExportResult.finished(written: [], notExported: [.mp4: "Export path must differ from every source file"])
        for destination in [screen, symlink, hardLink] {
            try await exportMP4(to: destination)
            let unchanged = try Data(contentsOf: screen) == binBytes && Data(contentsOf: destination) == binBytes
            try check(unchanged && model.exportResult == protectedPath,
                      "native MP4 refuses \(destination.lastPathComponent) and keeps source bytes, result: \(String(describing: model.exportResult))")
        }
        let caseAlias = root.appendingPathComponent("SCREEN.MP4")
        if FileManager.default.fileExists(atPath: caseAlias.path) {
            let movedSource = root.appendingPathComponent("moved-screen.mp4")
            try FileManager.default.moveItem(at: screen, to: movedSource)
            try await exportMP4(to: caseAlias)
            try check(model.exportResult == protectedPath && !FileManager.default.fileExists(atPath: caseAlias.path)
                      && (try Data(contentsOf: movedSource)) == binBytes,
                      "native MP4 protects a vacant bin path with different capitalization")
            try FileManager.default.moveItem(at: movedSource, to: screen)
        }
        model.timeline = try await liveEngine.call("edits.undo", as: EditResult.self).timeline
        let plainOutput = root.appendingPathComponent("plain.mp4")
        try await exportMP4(to: plainOutput)
        try check(model.exportResult == .finished(written: [plainOutput], notExported: [:]),
                  "plain V1 writes an MP4, export result: \(String(describing: model.exportResult))")
        let saved = try bundle.read()
        model.adopt(bundle, saved)
        model.runOutputQA()
        let qaDeadline = Date().addingTimeInterval(5)
        while model.isExporting && Date() < qaDeadline { try await Task.sleep(nanoseconds: 10_000_000) }
        let qaReport = bundle.dir.appendingPathComponent("qa_report.json")
        try check(saved.lastMP4UsesPreview == false && !model.isExporting && model.exportResult == nil
                  && FileManager.default.fileExists(atPath: qaReport.path),
                  "plain V1 completes Output QA with the saved render stamp, result: \(String(describing: model.exportResult))")
        return true
    } catch {
        print("FAIL  highlight movie selfcheck: \(error)")
        return false
    }
}

private func highlightEdges(_ timeline: Timeline, pad: [Double]?, folder: URL) throws -> ([Double], [Double]) {
    let transform = EffectTransform(scale: 6, centerX: 1920, centerY: 1080)
    var large = Timeline(timebase: 30, segments: [], assets: timeline.assets,
                         sequenceFormat: SequenceFormat(width: 3840, height: 2160, fps: 30), audioPaths: timeline.audioPaths)
    large.trackLayout = timeline.trackLayout
    large.trackLayout?.clips[1].motion = nil
    large.trackLayout?.clips[1].effectPlan = EffectPlan(conform: transform, zooms: [], highlights: [
        HighlightPlan(effectId: "h", status: "shown", startS: 0, endS: 0.8, fadeInS: 0, fadeOutS: 0, zoomId: nil,
                      transform: transform, frameRect: [600, 900, 900, 52], glow: [[0, 1], [0.8, 1]], pad: pad)])
    let built = try buildComposition(large)
    let preview = AVAssetImageGenerator(asset: built.comp)
    preview.videoComposition = built.video
    let movie = try writeFocusMedia(large, folder: folder)[0]
    let exported = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: movie.glow!)))
    func edges(_ generator: AVAssetImageGenerator) throws -> [Double] {
        generator.requestedTimeToleranceBefore = .zero; generator.requestedTimeToleranceAfter = .zero
        let image = try generator.copyCGImage(at: CMTime(value: 22, timescale: 30), actualTime: nil)
        var bytes = [UInt8](repeating: 0, count: 3840*2160*4)
        CGContext(data: &bytes, width: 3840, height: 2160, bitsPerComponent: 8, bytesPerRow: 3840*4,
                  space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
            .draw(image, in: CGRect(x: 0, y: 0, width: 3840, height: 2160))
        func center(_ points: [(Int, Int)], _ value: ((Int, Int)) -> Int) -> Double {
            let gold = points.filter { bytes[($0.1*3840+$0.0)*4] > 200 && bytes[($0.1*3840+$0.0)*4+2] < 140 }.map(value)
            return gold.isEmpty ? -1 : Double(gold.reduce(0, +))/Double(gold.count) + 0.5
        }
        return [center((400..<700).map { ($0, 926) }, { $0.0 }), center((1400..<1700).map { ($0, 926) }, { $0.0 }),
                center((800..<926).map { (1050, $0) }, { $0.1 }), center((926..<1050).map { (1050, $0) }, { $0.1 })]
    }
    return (try edges(preview), try edges(exported))
}
