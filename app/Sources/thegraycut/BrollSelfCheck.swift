import AVFoundation
import AppKit
import SwiftUI
import UniformTypeIdentifiers
import Vision

@MainActor
func runBrollSelfCheck() -> Bool {
    do {
        try checkNewProjectMedia()
        guard BrollQueueAction.next(fillPending: true, preparationInFlight: false, engineIdle: true,
                                   editorBusy: false, pendingMediaIDs: ["next"]) == .fill else {
            throw AppError("pending fill did not yield preparation queue")
        }
        guard BrollQueueAction.next(fillPending: true, preparationInFlight: true, engineIdle: false,
                                   editorBusy: false, pendingMediaIDs: ["next"]) == .wait else {
            throw AppError("fill raced in-flight preparation")
        }
        guard BrollQueueAction.next(fillPending: false, preparationInFlight: false, engineIdle: true,
                                   editorBusy: false, pendingMediaIDs: ["first", "second"]) == .prepare("first") else {
            throw AppError("idle queue did not preserve source order")
        }
        guard BrollQueueAction.next(fillPending: false, preparationInFlight: false, engineIdle: false,
                                   editorBusy: false, pendingMediaIDs: ["next"]) == .wait,
              BrollQueueAction.next(fillPending: true, preparationInFlight: false, engineIdle: true,
                                   editorBusy: true, pendingMediaIDs: ["next"]) == .wait else {
            throw AppError("queue raced editor work")
        }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-broll-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        func generate(_ arguments: [String]) throws {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            process.arguments = ["ffmpeg", "-v", "error", "-y"] + arguments
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.standardError
            try process.run()
            process.waitUntilExit()
            guard process.terminationStatus == 0 else { throw AppError("fixture generation failed") }
        }
        let main = root.appendingPathComponent("main.mp4")
        let screen = root.appendingPathComponent("screen.mp4")
        try generate(["-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=2", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", main.path])
        try generate(["-f", "lavfi", "-i", "color=green:s=160x90:r=30:d=1", "-f", "lavfi", "-i", "color=yellow:s=160x90:r=30:d=1", "-f", "lavfi", "-i", "color=blue:s=160x90:r=30:d=1", "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", screen.path])
        let segment: [String: Any] = ["seg_id": "main", "kind": "external", "asset_id": "main", "source_in": rational(0), "source_out": rational(60), "timeline_start": rational(0), "duration": rational(60), "confidence": 1, "markers": [], "reasons": [], "boundary_source": "fixture", "alternates": []]
        var wire: [String: Any] = ["timebase": 30, "segments": [segment], "assets": ["main": info("main", main.path, true), "screen": info("screen", screen.path, false)], "sequence_format": ["width": 160, "height": 90, "fps": 30]]
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        func decode() throws -> Timeline { try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: wire)) }
        let old = try decode()
        guard old.overlays.isEmpty else { throw AppError("legacy V2 was not empty") }
        guard old.totalSeconds == 2 else { throw AppError("legacy duration changed") }
        func overlay(_ id: String, _ start: Int) -> [String: Any] {
            ["clip_id": id, "asset_id": "screen", "source_in": rational(30), "source_out": rational(90), "timeline_start": rational(start), "duration": rational(30), "speed": 2, "talking_head": true, "visible": true, "opacity": 1.0]
        }
        var response: [String: Any] = ["revision": 0, "can_undo": false, "can_redo": false,
                                       "timeline": wire, "log": []]
        func decodeResponse() throws -> EditResult {
            try decoder.decode(EditResult.self, from: JSONSerialization.data(withJSONObject: response))
        }
        let legacyResponse = try decodeResponse()
        guard legacyResponse.media.isEmpty, legacyResponse.sections.isEmpty,
              legacyResponse.broll == nil else { throw AppError("legacy response b-roll defaults missing") }
        let transform: [String: Any] = ["scale": 2, "center_x": 80, "center_y": 45]
        let effects: [String: Any] = [
            "effects": [["id": "z", "kind": "zoom", "in_s": 1, "out_s": 2, "rect": [0.25, 0.25, 0.5, 0.5], "enabled": true, "stays_in": true],
                        ["id": "h", "kind": "highlight", "in_s": 1.2, "out_s": 1.8, "rect": [0.3, 0.3, 0.2, 0.1], "enabled": true]],
            "effect_plan": ["conform": ["scale": 1, "center_x": 80, "center_y": 45],
                            "zooms": [["effect_id": "z", "status": "applied", "rect": [0.25, 0.25, 0.5, 0.5], "amount": 2, "hold": transform,
                                       "start_s": 2.5, "in_end_s": 2.75, "out_start_s": 3.5, "end_s": 3.5]],
                            "highlights": [["effect_id": "h", "status": "shown", "start_s": 2.6, "end_s": 2.9, "fade_in_s": 0.1, "fade_out_s": 0.1,
                                            "zoom_id": "z", "transform": transform, "frame_rect": [16, 9, 64, 18],
                                            "glow": [[2.6, 0], [2.7, 1], [2.8, 1], [2.9, 0]]]]]]
        wire["overlays"] = [overlay("early", 15), overlay("tail", 75).merging(effects) { $1 }]
        var timeline = try decode()
        guard timeline.overlays[0].effects.isEmpty, timeline.overlays[0].effectPlan == nil,
              timeline.overlays[1].effects.map(\.staysIn) == [true, nil],
              timeline.overlays[1].effectPlan?.zooms.first?.inEndS == 2.75,
              timeline.overlays[1].effectPlan?.highlights.first?.transform.centerX == 80,
              timeline.overlays[1].effectPlan?.highlights.first?.frameRect == [16, 9, 64, 18] else {
            throw AppError("overlay effects or their plan did not decode")
        }
        let model = AppModel()
        guard model.engine == nil, model.phase == .setup else { throw AppError("selfcheck unexpectedly opened a project") }
        let metadata: [String: Any] = ["id": "screen", "path": screen.path, "filename": "screen.mp4",
            "sha256": String(repeating: "a", count: 64), "size": 100, "mtime": 0, "duration_s": 3,
            "timebase": 30, "width": 160, "height": 90, "r_frame_rate": "30/1", "avg_frame_rate": "30/1",
            "is_vfr": false, "has_audio": false, "audio_channels": 0, "audio_sample_rate": 0,
            "rotation": 0, "wav_path": "", "is_external": true]
        response["timeline"] = wire
        response["media"] = [["id": "media-screen", "role": "screencast", "asset": metadata,
                              "readiness": "no_audio", "progress": 1, "available": true, "usage_count": 2]]
        response["sections"] = [["id": "a", "title": "First", "heading_index": 1, "span_ids": [0],
                                 "spoken_ranges": [["start_frame": 0, "end_frame": 60]],
                                 "slots": [["section_id": "a", "start_frame": 0, "end_frame": 60, "text": "Fixture narration"]]],
                                ["id": "b", "title": "Second", "heading_index": 4, "span_ids": [], "spoken_ranges": [], "slots": []]]
        func replacement(_ id: Int, _ run: String, _ sections: [String], _ results: [[String: Any]]) -> [String: Any] {
            ["id": id, "kind": "broll_replace", "status": "applied", "note": "",
             "run_id": run, "section_ids": sections, "results": results]
        }
        let first = replacement(1, "first", ["a", "b"], [
            ["section_id": "a", "draft": ["reason": "first"], "clips": [["clip_id": "first-a"]]],
            ["section_id": "b", "draft": ["reason": "kept"], "clips": [["clip_id": "first-b"]],
             "emphasis_warning": "TimeoutError: budget", "dropped_effects": 2]])
        let second = replacement(2, "second", ["a"], [["section_id": "a", "draft": ["reason": "no match"], "clips": []]])
        response["log"] = [first, second]
        response["revision"] = 2
        response["section_script_name"] = "replacement.md"
        model.brollSelection = ["a", "gone"]
        model.setClipSelection(["overlay:early", "overlay:gone"])
        model.adoptBroll(try decodeResponse())
        guard model.sectionScriptName == "replacement.md" else { throw AppError("replacement script name was not adopted") }
        guard model.brollSections.map({ model.brollSectionNumber($0) }) == [1, 2],
              model.brollSections.map(\.headingIndex) == [1, 4],
              model.brollSections.map(\.id) == ["a", "b"] else {
            throw AppError("spoken section numbering counted decorative headings")
        }
        guard model.mediaEntries.count == 1, model.screencastURLs == [screen], model.introURL == nil,
              model.brollSelection == ["a"], model.brollOverlaySelection == ["early"],
              model.brollResult?.runId == "second", model.brollResult?.results.count == 2,
              model.brollResult?.results.first(where: { $0.sectionId == "a" })?.clips.isEmpty == true,
              model.brollResult?.results.first(where: { $0.sectionId == "b" })?.clips.count == 1 else {
            throw AppError("partial redo did not adopt active results, membership and selection")
        }
        guard let kept = model.brollResult?.results.first(where: { $0.sectionId == "b" }),
              kept.emphasisWarning == "TimeoutError: budget", kept.droppedEffects == 2,
              model.brollResult?.results.first(where: { $0.sectionId == "a" })?.emphasisWarning == nil else {
            throw AppError("emphasis warning and dropped count did not decode with the section result")
        }
        let limit = "ProviderError: You've hit your 5-hour limit"
        let partial = replacement(3, "partial", ["a"], [["section_id": "a", "draft": ["reason": "partial"], "clips": [], "stopped_early": limit]])
            .merging(["failed": [["section_id": "b", "error": limit]]]) { $1 }
        response["log"] = [first, second, partial]
        model.adoptBroll(try decodeResponse())
        guard let failed = model.brollResult?.results.first(where: { $0.sectionId == "b" }),
              failed.error == limit, failed.clips.count == 1, failed.emphasisWarning == nil, failed.droppedEffects == nil,
              model.brollResult?.results.first(where: { $0.sectionId == "a" })?.error == nil,
              model.brollResult?.results.first(where: { $0.sectionId == "a" })?.stoppedEarly == limit else {
            throw AppError("failed section lost its error or its previous clips, or kept an older run's warnings")
        }
        response["log"] = [first, second, partial, replacement(4, "refill", ["b"], [["section_id": "b", "draft": ["reason": "refill"], "clips": []]])]
        model.adoptBroll(try decodeResponse())
        guard model.brollResult?.results.allSatisfy({ $0.error == nil }) == true else {
            throw AppError("refilled section kept its old failure")
        }
        model.receiveBrollNotification("media.progress", data: try JSONSerialization.data(withJSONObject:
            ["media_id": "media-screen", "readiness": "ready", "progress": 1]))
        model.receiveBrollNotification("broll.progress", data: try JSONSerialization.data(withJSONObject:
            ["section_id": "a", "phase": "validated"]))
        guard model.mediaEntries.first?.readiness == "ready", model.brollProgress["a"]?.phase == "validated" else {
            throw AppError("identity notification adoption failed")
        }
        response["log"] = [first]
        model.adoptBroll(try decodeResponse())
        guard model.brollResult?.runId == "first", model.brollResult?.results.first?.clips.count == 1 else {
            throw AppError("undo left stale result")
        }
        response["log"] = [first, second.merging(["status": "rejected"]) { $1 }]
        model.adoptBroll(try decodeResponse())
        guard model.brollResult?.runId == "first" else { throw AppError("rejected replacement adopted as active run") }
        response["log"] = []
        response["section_script_name"] = NSNull()
        response["media"] = []
        response["sections"] = []
        response["timeline"] = ["timebase": 30, "segments": [segment], "assets": wire["assets"]!, "sequence_format": wire["sequence_format"]!]
        model.adoptBroll(try decodeResponse())
        guard model.brollResult == nil, model.mediaEntries.isEmpty, model.screencastURLs.isEmpty,
              model.brollSections.isEmpty, model.brollSelection.isEmpty, model.brollOverlaySelection.isEmpty,
              model.sectionScriptName == nil else {
            throw AppError("undo/removal retained stale media, results or selection")
        }
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        for clip in timeline.overlays where try decoder.decode(OverlayClip.self, from: encoder.encode(clip)) != clip {
            throw AppError("overlay wire roundtrip changed timing or effects")
        }

        guard abs(timeline.totalSeconds - 3.5) < 0.001 else { throw AppError("V2 tail duration missing: \(timeline.totalSeconds)") }
        timeline.audioPaths = ["main": ["external": main.path]]
        let built = try buildComposition(timeline)
        let generator = AVAssetImageGenerator(asset: built.comp)
        generator.videoComposition = built.video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        let samples: [(Double, [Double], URL?, Double)] = [(0, [1, 0, 0], main, 0), (0.5, [1, 1, 0], screen, 1), (0.75, [1, 1, 0], screen, 1.5), (1.25, [0, 0, 1], screen, 2.5), (1.5, [1, 0, 0], main, 1.5), (2.25, [0, 0, 0], nil, 0), (2.5, [1, 1, 0], screen, 1), (3.25, [0, 0, 1], screen, 2.5)]
        func rgb(_ image: CGImage) throws -> [Double] {
            var pixel = [UInt8](repeating: 0, count: 4)
            guard let context = CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { throw AppError("pixel context failed") }
            context.draw(image, in: CGRect(x: 0, y: 0, width: 1, height: 1))
            return pixel.prefix(3).map { Double($0) / 255 }
        }
        for (time, expected, referenceURL, referenceTime) in samples {
            let image = try generator.copyCGImage(at: CMTime(seconds: time, preferredTimescale: 600), actualTime: nil)
            let actual = try rgb(image)
            guard zip(actual, expected).allSatisfy({ abs($0 - $1) < 0.18 }) else { throw AppError("frame \(time): expected \(expected), got \(actual)") }
            if let referenceURL {
                let referenceGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: referenceURL))
                referenceGenerator.requestedTimeToleranceBefore = .zero
                referenceGenerator.requestedTimeToleranceAfter = .zero
                let reference = try rgb(referenceGenerator.copyCGImage(at: CMTime(seconds: referenceTime, preferredTimescale: 600), actualTime: nil))
                guard zip(actual, reference).allSatisfy({ abs($0 - $1) < 0.06 }) else { throw AppError("frame \(time) differs from decoded source at \(referenceTime): \(actual), \(reference)") }
            }
            print("broll frame \(time)s RGB \(actual)")
        }
        let audio = built.comp.tracks(withMediaType: .audio)
        guard audio.count == 1, audio[0].segments.filter({ !$0.isEmpty }).count == 1,
              abs(audio[0].segments.first!.timeMapping.target.duration.seconds - 2) < 0.001 else { throw AppError("V1 audio was interrupted") }
        let videoTracks = built.comp.tracks(withMediaType: .video)
        guard videoTracks.count == 2 else { throw AppError("V2 video track missing") }
        let placedOverlays = videoTracks[1].segments.filter { !$0.isEmpty }
        guard placedOverlays.count == 2,
              abs(placedOverlays[0].timeMapping.source.start.seconds - 1) < 0.001,
              abs(placedOverlays[0].timeMapping.source.duration.seconds - 2) < 0.001,
              abs(placedOverlays[0].timeMapping.target.start.seconds - 0.5) < 0.001,
              abs(placedOverlays[0].timeMapping.target.duration.seconds - 1) < 0.001,
              abs(placedOverlays[1].timeMapping.target.start.seconds - 2.5) < 0.001,
              abs(built.comp.duration.seconds - 3.5) < 0.001 else { throw AppError("overlay composition ranges changed") }
        try checkPreviewInstructionScale(main: main, screen: screen)
        let portrait = root.appendingPathComponent("portrait.mp4")
        let rotated = root.appendingPathComponent("rotated.mp4")
        try generate(["-f", "lavfi", "-i", "color=blue:s=80x120:r=30:d=1,drawbox=x=0:y=0:w=80:h=60:color=yellow:t=fill", "-c:v", "libx264", "-pix_fmt", "yuv420p", portrait.path])
        try generate(["-display_rotation:v:0", "90", "-i", portrait.path, "-c", "copy", rotated.path])
        wire["assets"] = ["main": info("main", main.path, true), "rotated": info("rotated", rotated.path, false)]
        wire["overlays"] = [["clip_id": "rotated", "asset_id": "rotated", "source_in": rational(0), "source_out": rational(30), "timeline_start": rational(15), "duration": rational(30), "speed": 1, "talking_head": true, "visible": true, "opacity": 1.0]]
        var geometryTimeline = try decode()
        geometryTimeline.audioPaths = ["main": ["external": main.path]]
        let geometry = try buildComposition(geometryTimeline)
        let geometryGenerator = AVAssetImageGenerator(asset: geometry.comp)
        geometryGenerator.videoComposition = geometry.video
        geometryGenerator.requestedTimeToleranceBefore = .zero
        geometryGenerator.requestedTimeToleranceAfter = .zero
        let geometryFrame = try geometryGenerator.copyCGImage(at: CMTime(value: 30, timescale: 30), actualTime: nil)
        func pixel(_ image: CGImage, x: Int, y: Int) throws -> [Double] {
            var bytes = [UInt8](repeating: 0, count: 4)
            guard let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                throw AppError("pixel context failed")
            }
            context.draw(image, in: CGRect(x: -x, y: -y, width: image.width, height: image.height))
            return bytes.prefix(3).map { Double($0) / 255 }
        }
        let leftBar = try pixel(geometryFrame, x: 1, y: 45)
        let rightBar = try pixel(geometryFrame, x: 158, y: 45)
        guard leftBar.allSatisfy({ $0 < 0.06 }), rightBar.allSatisfy({ $0 < 0.06 }) else {
            throw AppError("overlay fit bars expose underlying V1: \(leftBar), \(rightBar)")
        }
        let rotatedGenerator = AVAssetImageGenerator(asset: AVURLAsset(url: rotated))
        rotatedGenerator.appliesPreferredTrackTransform = true
        let rotatedReference = try rotatedGenerator.copyCGImage(at: .zero, actualTime: nil)
        print("geometry frame dimensions \(geometryFrame.width)x\(geometryFrame.height), reference \(rotatedReference.width)x\(rotatedReference.height)")
        for fraction in [0.25, 0.75] {
            let actual = try pixel(geometryFrame, x: Int(12.5 + 135 * fraction), y: 45)
            let reference = try pixel(rotatedReference, x: Int(Double(rotatedReference.width) * fraction), y: rotatedReference.height / 2)
            guard zip(actual, reference).allSatisfy({ abs($0 - $1) < 0.06 }) else {
                throw AppError("overlay rotation mismatch: \(actual), \(reference)")
            }
        }
        print("broll rotated overlay: black fit bars, rotated source colors matched")
        let unlayeredWire = wire
        let graphic = root.appendingPathComponent("graphic.mov")
        try generate(["-f", "lavfi", "-i", "color=c=blue@0.5:s=160x90:r=30:d=1,format=rgba", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", graphic.path])
        wire["assets"] = ["main": info("main", main.path, true), "screen": info("screen", screen.path, false), "graphic": info("graphic", graphic.path, false)]
        let graphicClip: [String: Any] = ["clip_id": "graphic", "asset_id": "graphic", "source_in": rational(0), "source_out": rational(30),
                                         "timeline_start": rational(15), "duration": rational(30), "speed": 1,
                                         "talking_head": false, "visible": true, "opacity": 1, "kind": "motion_graphics"]
        wire["overlays"] = [overlay("screen", 15), graphicClip]
        for withInsets in [false, true] {
            var layered = try decode()
            layered.audioPaths = ["main": ["external": main.path]]
            if withInsets { layered.insets = [InsetAppearance(id: "inset", startFrame: 0, endFrame: 60)] }
            let composed = try buildComposition(layered)
            guard composed.comp.tracks(withMediaType: .video).count == 3 else { throw AppError("graphics and screencasts share a video track") }
            let generator = AVAssetImageGenerator(asset: composed.comp)
            generator.videoComposition = composed.video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            let frame = try generator.copyCGImage(at: CMTime(seconds: 0.75, preferredTimescale: 600), actualTime: nil)
            let actual = try pixel(frame, x: 80, y: 45)
            print("layered graphics (insets \(withInsets)): \(actual)")
            guard actual.allSatisfy({ abs($0 - 0.735) < 0.1 }) else {
                throw AppError("graphics are not blended above screencasts (insets \(withInsets)): \(actual)")
            }
        }
        print("graphics preview: transparent blue blends over yellow screencast with and without insets")
        wire = unlayeredWire
        var lifecycleResult: Result<Void, Error>?
        Task { @MainActor in
            do {
                var staleResponse = response
                staleResponse["timeline"] = wire
                staleResponse["media"] = [["id": "media-screen", "role": "screencast", "asset": metadata,
                                          "readiness": "no_audio", "progress": 1, "available": true, "usage_count": 1]]
                staleResponse["sections"] = [["id": "a", "title": "First", "heading_index": 0, "span_ids": [], "spoken_ranges": [], "slots": []]]
                staleResponse["log"] = [first]
                try await checkInitialPlayhead(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                let setupModel = AppModel()
                setupModel.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("setup inspection sent RPC") }) }
                await setupModel.inspectNewProjectFiles([main, screen], destination: "talkingHead")?.value
                guard setupModel.inputURLs.count == 2, setupModel.newProjectInfo[main]?.channels ?? 0 > 0,
                      setupModel.newProjectInfo[screen]?.channels == 0, !setupModel.inspectingNewProject,
                      setupModel.engine == nil else { throw AppError("setup metadata probing failed or started engine") }
                let renderFolder = root.appendingPathComponent("render-folder")
                try FileManager.default.createDirectory(at: renderFolder, withIntermediateDirectories: true)
                try FileManager.default.copyItem(at: graphic, to: renderFolder.appendingPathComponent("001__Hook__Scene.mov"))
                try "Render notes".write(to: renderFolder.appendingPathComponent("README.md"), atomically: true, encoding: .utf8)
                await setupModel.inspectNewProjectFiles([renderFolder], destination: "motion_graphics")?.value
                guard setupModel.newProjectMedia.motionGraphics.count == 1, setupModel.motionGraphicsURLs.count == 1,
                      setupModel.screencastURLs.isEmpty, setupModel.inputURLs.count == 2, setupModel.scriptURL == nil else {
                    throw AppError("setup folder input did not keep graphics separate from takes and screencasts")
                }
                try checkBrollEditorState(reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkBrollEditorRouting(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkBrollRedo(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkWorkflowHelp()
                try await runBrollLifecycleSelfCheck(root: root, staleReply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkBrollReviewFixes(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkEditsDuringJobs(reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkCoverageSettingsSurvive(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkBrollSourceBadge(reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkOutOfOrderTranscriptReplies(reply: JSONSerialization.data(withJSONObject: staleResponse))
                try await checkScriptFirstPlanning(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse))
                if let output = ProcessInfo.processInfo.environment["GRAYCUT_REDO_SCREENSHOTS"] {
                    try await captureCoverageStates(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse), output: URL(fileURLWithPath: output))
                }
                if let output = ProcessInfo.processInfo.environment["GRAYCUT_EDITOR_SCREENSHOTS"] { try await captureEditorStates(root: root, reply: JSONSerialization.data(withJSONObject: staleResponse), output: URL(fileURLWithPath: output)) }
                lifecycleResult = .success(())
            } catch { lifecycleResult = .failure(error) }
        }
        while lifecycleResult == nil { RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.01)) }
        try lifecycleResult!.get()
        print("broll selfcheck passed: legacy decoding, absolute V2 tail, 2x source offset, boundary/gap frames, continuous V1 audio")
        return true
    } catch {
        print("broll selfcheck failed: \(error)")
        return false
    }
}

@MainActor
private final class BrollStubRPC {
    var reply: Data
    var settingsURL: URL?
    var preparedMedia: [[String: Any]]?
    var insetSource: [String: Any]?
    var analyzeFailures = 0
    var failing: Set<String> = []
    let heldMethod: String
    var requests: [String] = []
    var parameters: [(String, [String: Any])] = []
    var held: CheckedContinuation<Data, Error>?
    var released = false

    init(reply: Data, heldMethod: String) {
        self.reply = reply
        self.heldMethod = heldMethod
    }

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        requests.append(method)
        parameters.append((method, params ?? [:]))
        if method == heldMethod, !released {
            return try await withCheckedThrowingContinuation { held = $0 }
        }
        if failing.contains(method) { throw AppError("fixture \(method) failed") }
        let object: [String: Any]
        switch method {
        case "initialize":
            object = ["engine": ["selected": "local", "available": ["local"], "ready": true,
                                 "missing": [], "message": "", "requires_model": false, "requires_api_key": false],
                      "tools": ["ffmpeg": "ffmpeg", "ffprobe": "ffprobe"]]
        case "project.open": object = ["warnings": [], "source_generation": "fixture"]
        case "align":
            object = ["takes": 1, "sentences": 1, "segments": 1, "spans_covered": 1,
                      "spans_uncovered": 0, "flagged_segments": 0, "seconds": 1]
        case "timeline.get": object = (try JSONSerialization.jsonObject(with: reply) as! [String: Any])["timeline"] as! [String: Any]
        case "inset.sources": object = ["sources": insetSource.map { [$0] } ?? [], "warnings": []]
        case "inset.analyze":
            if analyzeFailures > 0 {
                analyzeFailures -= 1
                throw AppError("fixture inset framing failed")
            }
            guard var source = insetSource else { throw AppError("No inset source in fixture") }
            source["status"] = "no_inset"
            insetSource = source
            object = ["source": source, "warnings": []]
        case "context.list": object = ["files": []]
        case "words.get": object = ["words": []]
        case "transcript.get": object = ["cues": []]
        case "edits.list": object = ["revision": 0, "can_undo": false, "can_redo": false, "log": []]
        case "edits.apply", "edits.undo", "edits.undo_steps", "edits.redo", "transcript.correct", "media.add", "broll.run", "script.replace", "plan.coverage": return reply
        case "media.hide":
            if var entries = preparedMedia {
                entries.removeAll { $0["id"] as? String == params?["media_id"] as? String }
                preparedMedia = entries
                var response = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
                response["media"] = entries
                return try JSONSerialization.data(withJSONObject: response)
            }
            return reply
        case "broll.settings.save":
            object = ["notes": params?["notes"] ?? "", "selected_section_ids": params?["selected_section_ids"] ?? [],
                      "include_talking_head": params?["include_talking_head"] ?? true,
                      "hide_head_on_zooms": params?["hide_head_on_zooms"] ?? false]
            if let settingsURL { try JSONSerialization.data(withJSONObject: object).write(to: settingsURL, options: .atomic) }
        case "broll.settings.get":
            if let settingsURL, FileManager.default.fileExists(atPath: settingsURL.path) { return try Data(contentsOf: settingsURL) }
            object = ["notes": "", "selected_section_ids": []]
        case "cancel": object = [:]
        case "media.prepare":
            if var entries = preparedMedia {
                for index in entries.indices where (params?["media_ids"] as? [String] ?? []).contains(entries[index]["id"] as? String ?? "") {
                    entries[index]["readiness"] = "ready"; entries[index]["progress"] = 1; entries[index]["error"] = NSNull()
                }
                preparedMedia = entries
            }
            object = ["results": []]
        case "media.list", "media.enable": object = ["media": try preparedMedia ?? (JSONSerialization.jsonObject(with: reply) as! [String: Any])["media"] as? [[String: Any]] ?? []]
        case "broll.sections": object = ["sections": (try JSONSerialization.jsonObject(with: reply) as! [String: Any])["sections"] ?? []]
        case "feedback.list": object = ["notes": []]
        case "ai.constraints": object = ["constraints": []]
        case "ai.runs": object = ["runs": []]
        case "script.get": object = ["spans": [], "source": "fixture"]
        case "audio.prepare":
            let response = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
            let timeline = response["timeline"] as! [String: Any]
            let assets = timeline["assets"] as! [String: [String: Any]]
            object = ["paths": ["main": ["external": assets["main"]!["path"]!]]]
        case "review.get": object = ["items": [], "counts": [:]]
        default: throw AppError("Unexpected stub RPC: \(method)")
        }
        return try JSONSerialization.data(withJSONObject: object)
    }

    func release() {
        released = true
        held?.resume(returning: reply)
        held = nil
    }
}

@MainActor
private func checkInitialPlayhead(root: URL, reply: Data) async throws {
    var response = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var timeline = response["timeline"] as! [String: Any]
    var segment = (timeline["segments"] as! [[String: Any]])[0]
    segment["source_in"] = ["num": 15, "den": 30]
    segment["source_out"] = ["num": 45, "den": 30]
    segment["duration"] = ["num": 30, "den": 30]
    timeline["segments"] = [segment]
    timeline["overlays"] = []
    response["timeline"] = timeline
    response["media"] = []
    response["sections"] = []
    let rpc = BrollStubRPC(reply: try JSONSerialization.data(withJSONObject: response), heldMethod: "never")
    let model = AppModel()
    let input = root.appendingPathComponent("main.mp4")
    let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Start.thegraycut"),
                                                scriptSource: nil, inputs: [input])
    model.adopt(bundle, meta)
    model.inputURLs = [input]
    model.engineFactory = { EngineClient(requestHandler: { method, params in try await rpc.call(method, params) }) }
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1120, height: 780),
                          styleMask: .borderless, backing: .buffered, defer: false)
    window.contentView = NSHostingView(rootView: RootView().environmentObject(model))
    window.orderFront(nil)
    defer { window.orderOut(nil); model.teardown() }
    for _ in 0..<2 {
        model.run()
        let deadline = Date().addingTimeInterval(5)
        while model.phase == .running || model.player?.currentItem?.status == .unknown {
            guard Date() < deadline else { throw AppError("initial playhead fixture timed out") }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        try await Task.sleep(nanoseconds: 300_000_000)
        guard model.phase == .review, let player = model.player, player.currentItem?.status == .readyToPlay else {
            throw AppError("initial playhead fixture failed: \(model.errorMessage ?? "no player")")
        }
        guard model.playheadS == 0, player.currentTime() == .zero, player.rate == 0 else {
            throw AppError("new run started at playhead \(model.playheadS), player \(player.currentTime().seconds)")
        }
        model.seek(toSeconds: 0.75)
        let seekDeadline = Date().addingTimeInterval(3)
        while player.currentTime().seconds != 0.75 {
            guard Date() < seekDeadline else { throw AppError("initial seek blocked later scrubbing") }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        guard model.playheadS == 0.75 else { throw AppError("playhead lost the scrub position") }
    }
    print("initial playhead passed: fresh and repeated runs start paused at zero; scrubbing still works")
    try await checkProgressiveBrollPreview(model: model, rpc: rpc, reply: reply)
}

@MainActor
private func runBrollLifecycleSelfCheck(root: URL, staleReply: Data) async throws {
    try await checkSetupReviewIssues(root: root)
    var failures: [String] = []
    func until(_ condition: () -> Bool) async throws {
        let deadline = Date(timeIntervalSinceNow: 3)
        while !condition() {
            guard Date() < deadline else { throw AppError("lifecycle fixture timed out") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    let switchModel = AppModel()
    let originalEngine = EngineClient(requestHandler: { _, _ in throw AppError("project switch started an RPC") })
    let originalBundle = ProjectBundle(dir: root.appendingPathComponent("Original.thegraycut"))
    switchModel.adopt(originalBundle, ProjectMeta(name: "Original", inputs: [], script: nil, lastRun: nil))
    switchModel.engine = originalEngine
    switchModel.brollBusy = true
    switchModel.phase = .review
    let other = root.appendingPathComponent("Other.thegraycut")
    _ = try ProjectBundle.create(at: other, scriptSource: nil, inputs: [root.appendingPathComponent("main.mp4")])
    let defaults = UserDefaults.standard
    let savedRecents = defaults.object(forKey: "recentProjects")
    let savedDates = defaults.object(forKey: "recentProjectDates")
    var asked: [[String]] = []
    switchModel.confirmStopJobs = { jobs, _ in asked.append(jobs); return false }
    switchModel.openProject(at: other)
    if asked != [["Plan Coverage"]] { failures.append("opening a project during a fill asked \(asked)") }
    if switchModel.projectName != "Original" || switchModel.engine !== originalEngine || !switchModel.inputURLs.isEmpty {
        failures.append("project switch adopted new identity during active fill")
    }
    defaults.set(savedRecents, forKey: "recentProjects")
    defaults.set(savedDates, forKey: "recentProjectDates")
    switchModel.brollBusy = false
    switchModel.teardown()

    let cue = TranscriptCue(id: "fixture", segId: "fixture", assetId: "fixture", startMs: 0, endMs: 1000,
                            sourceStart: 0, sourceEnd: 1, text: "Fixture")
    for method in ["edits.apply", "edits.undo", "transcript.correct", "media.add", "media.hide", "script.replace"] {
        let model = AppModel()
        let rpc = BrollStubRPC(reply: staleReply, heldMethod: method)
        let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.engine = engine
        model.phase = .review
        model.canUndo = true
        model.brollPreparationInFlight = true
        var mutation: Task<Void, Never>?
        switch method {
        case "edits.apply": mutation = Task { _ = await model.sendEdit(["kind": "mark", "span_id": 1, "mark": "keep"]) }
        case "transcript.correct": mutation = Task { _ = await model.correctCue(cue, text: "Corrected") }
        case "media.add": model.addProjectMedia([root.appendingPathComponent("screen.mp4")], role: "screencast")
        case "media.hide": model.hideProjectMedia("media-screen")
        case "script.replace": mutation = Task { await model.replaceProjectScript(root.appendingPathComponent("replacement.md")) }
        default: model.undo()
        }
        try await until { model.brollMutationCount == 1 }
        model.aiBusy = true
        var aiReachedEngine = false
        var aiWaitStarted = false
        let ai = Task {
            aiWaitStarted = true
            if await model.waitForBrollPreparation(engine, includingMutations: true) { aiReachedEngine = true }
        }
        try await until { aiWaitStarted }
        model.brollPreparationInFlight = false
        try await until { rpc.held != nil }
        if method == "script.replace", rpc.parameters.first(where: { $0.0 == method })?.1["path"] as? String != root.appendingPathComponent("replacement.md").path {
            failures.append("script replacement sent the wrong source file")
        }
        for _ in 0..<20 { await Task.yield() }
        if aiReachedEngine { failures.append("main AI outran accepted \(method) after preparation") }
        rpc.release()
        if let mutation { await mutation.value }
        try await until { model.brollMutationCount == 0 }
        await ai.value
        guard aiReachedEngine, model.timeline != nil else { throw AppError("AI did not resume after accepted \(method) completed") }
        model.aiBusy = false
        model.teardown()
    }
    let idleModel = AppModel()
    let idleRPC = BrollStubRPC(reply: staleReply, heldMethod: "timeline.get")
    let idleEngine = EngineClient(requestHandler: { method, params in try await idleRPC.call(method, params) })
    idleModel.engine = idleEngine
    let outstanding = Task { try await idleEngine.call("timeline.get") }
    try await until { idleRPC.held != nil }
    var passedBusyEngine = false
    var idleWaitStarted = false
    let idleWait = Task {
        idleWaitStarted = true
        if await idleModel.waitForBrollPreparation(idleEngine, includingMutations: true) { passedBusyEngine = true }
    }
    try await until { idleWaitStarted }
    for _ in 0..<20 { await Task.yield() }
    if passedBusyEngine { failures.append("main AI gate ignored engine request idleness") }
    idleRPC.release()
    _ = try await outstanding.value
    await idleWait.value
    guard passedBusyEngine else { throw AppError("AI gate did not resume when engine became idle") }
    idleModel.teardown()

    for method in ["edits.apply", "edits.undo", "transcript.correct", "script.replace"] {
        let model = AppModel()
        let rpc = BrollStubRPC(reply: staleReply, heldMethod: method)
        let oldEngine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.engine = oldEngine
        model.phase = .review
        model.canUndo = true
        var task: Task<Void, Never>?
        if method == "edits.apply" {
            task = Task { _ = await model.sendEdit(["kind": "mark", "span_id": 1, "mark": "keep"]) }
        } else if method == "transcript.correct" {
            task = Task { _ = await model.correctCue(cue, text: "Corrected") }
        } else if method == "script.replace" {
            task = Task { await model.replaceProjectScript(root.appendingPathComponent("replacement.md")) }
        } else { model.undo() }
        try await until { rpc.held != nil }
        model.resetToSetup()
        let newEngine = EngineClient(requestHandler: { _, _ in throw AppError("stale reply touched the replacement engine") })
        model.engine = newEngine
        model.projectName = "Replacement"
        rpc.release()
        if let task { await task.value }
        else {
            try await until { oldEngine.isIdle }
            for _ in 0..<20 { await Task.yield() }
        }
        if model.timeline != nil || !model.editLog.isEmpty || !model.mediaEntries.isEmpty || !model.brollSections.isEmpty || model.brollResult != nil {
            failures.append("\(method) adopted a reply from a replaced engine")
        }
        model.teardown()
    }
    for exitBeforeGate in [true, false] {
        let model = AppModel()
        let engine = EngineClient(requestHandler: { _, _ in throw AppError("terminated AI gate sent an RPC") })
        model.engine = engine
        model.aiEditMode = true
        model.brollPreparationInFlight = !exitBeforeGate
        if exitBeforeGate { engine.onExit(17) }
        model.runAI()
        try await until { model.aiBusy || model.errorMessage != nil }
        if !exitBeforeGate { engine.onExit(17) }
        try await Task.sleep(nanoseconds: 250_000_000)
        if model.aiBusy || model.errorMessage != "The editing engine stopped: Open the project again to go on." {
            failures.append("engine exit \(exitBeforeGate ? "before" : "during") AI gate left busy state or hid failure")
        }
        if model.brollPreparationInFlight { failures.append("terminated engine retained in-flight preparation") }
        model.engine = nil
        try await until { !model.aiBusy }
        model.teardown()
    }
    let queueModel = AppModel()
    let queueEngine = EngineClient(requestHandler: { _, _ in throw AppError("terminated preparation queue sent an RPC") })
    queueModel.engine = queueEngine
    queueModel.phase = .review
    queueModel.brollBusy = true
    queueModel.pendingBrollRun = PendingBrollRun(sectionIDs: ["a"])
    queueEngine.onExit(19)
    queueModel.scheduleBrollWork()
    try await until { queueModel.brollScheduler == nil }
    if queueModel.brollBusy || queueModel.pendingBrollRun != nil || queueModel.errorMessage == nil {
        failures.append("terminated engine retained queued fill intent")
    }
    queueModel.teardown()

    let mutationModel = AppModel()
    let mutationEngine = EngineClient(requestHandler: { _, _ in throw AppError("terminated preparation waiter sent a mutation") })
    mutationModel.engine = mutationEngine
    mutationModel.brollPreparationInFlight = true
    let mutation = Task { await mutationModel.sendEdit(["kind": "mark", "span_id": 1, "mark": "keep"]) }
    try await until { mutationModel.brollMutationCount == 1 }
    mutationEngine.onExit(23)
    let mutationResult = await mutation.value
    if mutationResult != nil || mutationModel.brollMutationCount != 0 || mutationModel.brollPreparationInFlight || mutationModel.errorMessage == nil {
        failures.append("terminated engine failed to release accepted mutation waiter")
    }
    mutationModel.teardown()

    for (preparationInFlight, screencasts) in [(false, true), (true, true), (false, false)] {
        let model = AppModel()
        let rpc = BrollStubRPC(reply: staleReply, heldMethod: "export")
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let result = try decoder.decode(EditResult.self, from: staleReply)
        rpc.insetSource = ["asset_id": "main", "filename": "main.mp4", "path": result.timeline.assets["main"]!.path,
                           "sha256": String(repeating: "a", count: 64), "duration_s": 2,
                           "display_width": 160, "display_height": 90,
                           "sample_times": [0.2, 0.9, 1.6], "status": "unprepared"]
        model.adopt(originalBundle, ProjectMeta(name: "Original", inputs: [], script: nil, lastRun: nil))
        model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.phase = .review
        model.timeline = result.timeline
        if !screencasts {
            model.timeline?.overlays = []
            rpc.analyzeFailures = 1
        }
        model.insetPreparing = preparationInFlight
        model.exportSelected([.xml])
        for _ in 0..<20 { await Task.yield() }
        if preparationInFlight {
            guard rpc.requests.isEmpty else { throw AppError("XML export raced active inset preparation") }
            model.insetPreparing = false
        }
        try await until { rpc.held != nil }
        if !screencasts {
            guard rpc.requests.contains("inset.analyze"), rpc.insetSource?["status"] as? String == "unprepared" else {
                throw AppError("XML export without screencasts did not try inset framing")
            }
            rpc.release()
            try await until { !model.isExporting }
            rpc.released = false
            rpc.requests.removeAll()
            model.exportSelected([.xml])
            try await until { rpc.held != nil }
        }
        guard let analyze = rpc.requests.firstIndex(of: "inset.analyze"),
              let export = rpc.requests.firstIndex(of: "export"), analyze < export,
              rpc.insetSource?["status"] as? String == "no_inset" else {
            throw AppError("XML export did not persist inset framing before writing the file")
        }
        rpc.release()
        try await until { !model.isExporting }
        model.teardown()
    }

    for outputQA in [false, true] {
        let model = AppModel()
        let engine = EngineClient(requestHandler: { _, _ in throw AppError("terminated export gate sent an RPC") })
        model.adopt(originalBundle, ProjectMeta(name: "Original", inputs: [], script: nil, lastRun: nil,
                                               lastExports: ["mp4": root.appendingPathComponent("main.mp4").path]))
        model.engine = engine
        engine.onExit(29)
        if outputQA { model.runOutputQA() } else { model.exportSelected([.xml]) }
        try await until { !model.isExporting }
        if case .failed(let message) = model.exportResult {
            if message != "The editing engine stopped." { failures.append("export gate hid engine exit reason") }
        } else { failures.append("terminated \(outputQA ? "QA" : "export") gate left modal without a failure result") }
        model.teardown()
    }
    for outputQA in [false, true] {
        for opening in [false, true] {
            let model = AppModel()
            let method = outputQA ? "qa.run" : "export"
            let rpc = BrollStubRPC(reply: staleReply, heldMethod: method)
            let engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
            var replacementStarts = 0
            model.engineFactory = {
                replacementStarts += 1
                return EngineClient(requestHandler: { _, _ in throw AppError("fixture replacement refuses initialization") })
            }
            let mainURL = root.appendingPathComponent("main.mp4")
            model.adopt(originalBundle, ProjectMeta(name: "Original", inputs: [mainURL.path], script: nil, lastRun: nil,
                                                   lastExports: ["mp4": mainURL.path]))
            model.inputURLs = [mainURL]
            model.engine = engine
            model.phase = .review
            model.brollPreparationInFlight = true
            if outputQA { model.runOutputQA() } else { model.exportSelected([.xml]) }
            for _ in 0..<20 { await Task.yield() }
            guard model.isExporting, rpc.requests.isEmpty else { throw AppError("export/QA fixture did not wait behind preparation") }
            asked = []
            model.confirmStopJobs = { jobs, _ in asked.append(jobs); return false }
            if opening { model.openProject(at: other) } else { model.run() }
            try await Task.sleep(nanoseconds: 150_000_000)
            let ownsOriginal = model.projectName == "Original" && model.engine === engine && replacementStarts == 0
                && model.phase == .review && model.brollPreparationInFlight
            if !ownsOriginal {
                failures.append("\(opening ? "open" : "reprocess") replaced project while \(outputQA ? "QA" : "export") waited for preparation")
                if model.isExporting { failures.append("\(outputQA ? "QA" : "export") remained busy after replacement") }
                model.isExporting = false
            } else {
                model.brollPreparationInFlight = false
                try await until { rpc.held != nil }
                rpc.release()
                try await until { !model.isExporting }
                guard rpc.requests.contains(method) else { throw AppError("original export/QA did not resume") }
                if outputQA {
                    guard !model.showExportModal else { throw AppError("QA modal did not complete after preparation") }
                } else if case .finished(let files, let missing) = model.exportResult {
                    guard files.count == 1, missing.isEmpty else { throw AppError("export lost its original destination") }
                } else { throw AppError("export modal did not complete after preparation") }
                if opening { model.openProject(at: other) } else { model.run() }
                try await until { replacementStarts == 1 }
                guard asked == (opening ? [["Export"]] : []) else { throw AppError("project transitions during export/QA asked \(asked)") }
                guard !model.isExporting, model.projectName == (opening ? "Other" : "Original") else {
                    throw AppError("completed export/QA still blocked the project transition")
                }
            }
            defaults.set(savedRecents, forKey: "recentProjects")
            defaults.set(savedDates, forKey: "recentProjectDates")
            model.teardown()
            model.engine = nil
        }
    }
    guard failures.isEmpty else { throw AppError(failures.joined(separator: "; ")) }
    print("broll lifecycle passed: fill blocks project switch, accepted mutation precedes main AI, stale edit/history/cue replies discarded, engine-exit waits released, export/QA transitions blocked")
}

@MainActor
private func checkProgressiveBrollPreview(model: AppModel, rpc: BrollStubRPC, reply: Data) async throws {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let result = try decoder.decode(EditResult.self, from: reply)
    let calls = rpc.requests.count
    var base = model.timeline!
    base.overlays = []
    base.audioPaths = ["main": ["external": base.assets["main"]!.path]]
    model.timeline = base
    model.brollPreviewBase = base
    model.brollBusy = true
    model.brollSections = result.sections
    var preview = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    preview = ["section_id": "a", "phase": "validated", "timeline": preview["timeline"]!]
    model.receiveBrollNotification("broll.progress", data: try JSONSerialization.data(withJSONObject: preview))
    let deadline = Date().addingTimeInterval(5)
    while model.timeline?.overlays.isEmpty == true, Date() < deadline {
        try await Task.sleep(nanoseconds: 20_000_000)
    }
    guard model.timeline?.overlays.count == result.timeline.overlays.count, model.player?.currentItem != nil,
          model.brollBusy, !model.canEditTimeline, rpc.requests.count == calls, model.editRevision == 0 else {
        throw AppError("finished sections are not previewable while Fill is busy")
    }
    model.brollPreviewBase = nil
    await model.applyCachedTimeline(base)
    model.receiveBrollNotification("broll.progress", data: try JSONSerialization.data(withJSONObject: preview))
    try await Task.sleep(nanoseconds: 50_000_000)
    guard model.timeline?.overlays.isEmpty == true else { throw AppError("late preview replaced the restored timeline") }
    model.teardown()
    print("progressive Fill: finished clips play during a locked run, rollback ignores late previews, no RPC or edit written")
}

@MainActor
private func checkNewProjectMedia() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    func file(_ name: String, _ time: Double) throws -> URL {
        let url = root.appendingPathComponent(name)
        try Data().write(to: url)
        try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSince1970: time)], ofItemAtPath: url.path)
        return url
    }
    let one = try file("1.mp4", 30), two = try file("2.mp4", 20), three = try file("3.mp4", 10)
    let take = try file("take.mp4", 5), otherOne = try file("1.mov", 1)
    var media = NewProjectMedia()
    guard media.orderedTalkingHead([three, one, two]) == [one, two, three],
          media.orderedTalkingHead([one, three]) == [three, one],
          media.orderedTalkingHead([one, two, take]) == [take, two, one],
          media.orderedTalkingHead([one, otherOne]) == [otherOne, one] else {
        throw AppError("new project whole-set sorting failed")
    }
    let intro = try file("My INTRO final.mov", 1), overflow = try file("another intro.mp4", 2)
    media.add([intro, overflow], destination: nil)
    guard media.intro == intro, media.screencasts == [overflow] else { throw AppError("intro classification failed") }
    media.add([one], destination: nil)
    media.add([one], destination: nil)
    guard media.talkingHead == [one] else { throw AppError("repeated source added") }
    let dir = root.appendingPathComponent("other")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let duplicate = dir.appendingPathComponent("1.mp4")
    try Data().write(to: duplicate)
    let before = media.allURLs
    media.add([duplicate, two], destination: nil)
    guard media.allURLs == before, media.duplicate != nil else { throw AppError("duplicate drop was not atomic") }
    let script = try file("script.md", 1), second = try file("notes.md", 2)
    media.add([script], destination: nil)
    media.add([second, two], destination: nil)
    guard media.script == script, media.pendingScripts == [second], media.talkingHead == [one, two] else {
        throw AppError("second script lost accepted media")
    }
    media.resolveScript(replace: false)
    guard media.script == script, media.pendingScripts.isEmpty else { throw AppError("Keep current replaced script") }
    media.add([second], destination: nil)
    media.resolveScript(replace: true)
    guard media.script == second, media.pendingScripts.isEmpty else { throw AppError("script replacement failed") }
    media.move([two], to: "intro")
    guard media.intro == intro, media.screencasts.contains(two) else { throw AppError("full intro was replaced") }
    let graphics = root.appendingPathComponent("graphics")
    try FileManager.default.createDirectory(at: graphics, withIntermediateDirectories: true)
    let scene = graphics.appendingPathComponent("001__Hook__Scene.mov")
    try Data().write(to: scene)
    try Data().write(to: graphics.appendingPathComponent("manifest.json"))
    let expanded = try NewProjectMedia.expanded([graphics, intro])
    guard expanded.map({ $0.resolvingSymlinksInPath() }) == [scene, intro].map({ $0.resolvingSymlinksInPath() }) else {
        throw AppError("folder input lost media or included non-media files")
    }
    media.add([scene], destination: "motion_graphics")
    media.move([two], to: "motion_graphics")
    guard media.motionGraphics.contains(two), !media.screencasts.contains(two) else { throw AppError("graphics bin move failed") }
    media.move([two], to: "screencast")
    let model = AppModel()
    model.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("setup must not send RPC") }) }
    model.newProjectMedia = media
    model.synchronizeNewProjectMedia()
    _ = NSApplication.shared
    let delegate = AppDelegate()
    delegate.model = model
    delegate.window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 200), styleMask: .borderless, backing: .buffered, defer: false)
    let item = NSMenuItem(title: "", action: #selector(AppDelegate.openFileCommand), keyEquivalent: "o")
    guard delegate.validateMenuItem(item), item.title == "Add Files…" else { throw AppError("setup Command-O did not route to Add Files") }
    delegate.selectAllCommand()
    guard model.newProjectMedia.selection == Set(media.allURLs) else { throw AppError("menu Select All did not select bins") }
    let editor = NSTextView(frame: NSRect(x: 0, y: 0, width: 400, height: 200))
    editor.string = "Project name"
    delegate.window.contentView = editor
    delegate.window.makeFirstResponder(editor)
    model.newProjectMedia.selection = []
    delegate.selectAllCommand()
    guard editor.selectedRange().length == editor.string.count, model.newProjectMedia.selection.isEmpty else { throw AppError("setup Select All stole focused text selection") }
    model.scriptFreeSetup = true
    guard delegate.validateMenuItem(item), item.title == "Open Project…" else { throw AppError("script-free setup lost Open Project command") }
    model.scriptFreeSetup = false
    let recents = UserDefaults.standard.object(forKey: "recentProjects")
    let recentDates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer { UserDefaults.standard.set(recents, forKey: "recentProjects"); UserDefaults.standard.set(recentDates, forKey: "recentProjectDates") }
    let bundleURL = root.appendingPathComponent("created.thegraycut")
    model.newProject(at: bundleURL)
    let (_, persisted) = try ProjectBundle.open(bundleURL)
    guard persisted.inputs == [one.path], persisted.initialIntroPath == intro.path,
          Set(persisted.initialScreencastPaths ?? []) == Set([overflow.path, two.path]),
          persisted.initialMotionGraphicsPaths == [scene.path],
          persisted.script != nil, model.engine == nil else { throw AppError("creation lost staged media or started engine") }
    if let output = ProcessInfo.processInfo.environment["GRAYCUT_SETUP_SCREENSHOTS"] {
        try captureNewProjectStates(root: root, output: URL(fileURLWithPath: output))
    }
    media.remove([intro, one, scene])
    guard media.intro == nil, media.talkingHead.isEmpty, media.motionGraphics.isEmpty else { throw AppError("bin removal failed") }
}

@MainActor
private func captureNewProjectStates(root: URL, output: URL) throws {
    _ = NSApplication.shared
    try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    let names = (1...9).map { "\($0).mp4" } + ["groma-video-script.md", "Groma Demo.mp4", "Groma Demo 2.mp4", "Setup walkthrough.mov", "intro.mp4"]
    let urls = names.map { root.appendingPathComponent($0) }
    let referenceDates = ["Oct 9, 10:14", "Oct 9, 10:19", "Oct 9, 10:23", "Oct 9, 10:27", "Oct 9, 10:34", "Oct 9, 10:38", "Oct 9, 10:43", "Oct 9, 10:45", "Oct 9, 10:51", "Oct 9, 08:55", "Oct 8, 16:02", "Oct 8, 17:40", "Oct 9, 09:12", "Oct 2, 12:30"]
    let formatter = DateFormatter(); formatter.dateFormat = "MMM d, HH:mm"
    for (index, url) in urls.enumerated() {
        try Data((index == 9 ? Array(repeating: "word", count: 2140).joined(separator: " ") : "Fixture").utf8).write(to: url)
        try FileManager.default.setAttributes([.modificationDate: formatter.date(from: referenceDates[index])!], ofItemAtPath: url.path)
    }
    let durations: [Double] = [102,185,48,136,271,69,178,37,202,0,1458,1862,1307,7]
    for theme in ["dark", "light"] {
        for state in ["empty", "sorted", "drag", "missing", "dupe", "noaudio", "script2", "error"] {
            let model = AppModel()
            model.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("snapshot sent RPC") }) }
            model.projectName = state == "empty" || state == "missing" || state == "dupe" ? "" : "Groma video"
            if state != "empty" { model.newProjectMedia.add(state == "missing" || state == "dupe" ? Array(urls.suffix(4)) : urls, destination: nil) }
            for (index, url) in urls.enumerated() { model.newProjectInfo[url] = TakeInfo(duration: durations[index], width: 160, height: 90, fps: 30, channels: state == "noaudio" && index == 11 ? 0 : 2) }
            if state == "noaudio" { model.newProjectMedia.selection = [urls[11]] }
            if state == "drag" {
                model.newProjectMedia.remove([urls[11], urls[12]])
                model.newProjectMedia.move([urls[7], urls[8]], to: "screencast")
                model.setupDragURLs = [urls[7], urls[8]]
                model.newProjectMedia.selection = model.setupDragURLs
            }
            if state == "script2" {
                let second = root.appendingPathComponent("notes.md"); try Data().write(to: second)
                model.newProjectMedia.add([second], destination: nil)
            }
            if state == "dupe" { model.newProjectMedia.duplicate = .init(filename: "1.mp4", paths: [root.appendingPathComponent("Day 1/1.mp4"), root.appendingPathComponent("Day 2/1.mp4")]) }
            if state == "error" { model.errorMessage = "Could not inspect every file in this drop. Nothing was added." }
            model.synchronizeNewProjectMedia()
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 674), styleMask: .borderless, backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: theme == "dark" ? .darkAqua : .aqua)
            let host = NSHostingView(rootView: NewProjectView(dropTarget: state == "drag" ? "talkingHead" : nil).environmentObject(model)
                .overlay(alignment: .topLeading) {
                    if state == "drag" { SetupDragCard(urls: model.setupDragURLs.sorted { $0.lastPathComponent < $1.lastPathComponent }).offset(x: 380, y: 452) }
                }.environment(\.colorScheme, theme == "dark" ? .dark : .light))
            window.contentView = host
            window.orderFront(nil)
            RunLoop.main.run(until: Date().addingTimeInterval(0.2))
            host.layoutSubtreeIfNeeded()
            guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw AppError("native snapshot bitmap unavailable") }
            host.cacheDisplay(in: host.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("native snapshot PNG unavailable") }
            let referenceBitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 1360, pixelsHigh: 674, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: referenceBitmap)
            NSImage(data: png)?.draw(in: NSRect(x: 0, y: 0, width: 1360, height: 674))
            NSGraphicsContext.restoreGraphicsState()
            try referenceBitmap.representation(using: .png, properties: [:])!.write(to: output.appendingPathComponent("np-\(state)-\(theme).png"))
            window.orderOut(nil)
        }
    }
    print("new project native screenshots: \(output.path)")
}

@MainActor
private func checkSetupReviewIssues(root: URL) async throws {
    var failures: [String] = []
    let source = root.appendingPathComponent("main.mp4")
    let intro = root.appendingPathComponent("intro.mp4")
    try FileManager.default.copyItem(at: source, to: intro)
    var media = NewProjectMedia()
    media.add([intro, source], destination: nil)
    media.move([intro, source], to: "intro")
    if media.intro != intro || !media.screencasts.contains(source) || media.selection != [intro, source] { failures.append("occupied Intro replaced during multi-selection move") }

    let recents = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer { UserDefaults.standard.set(recents, forKey: "recentProjects"); UserDefaults.standard.set(dates, forKey: "recentProjectDates") }
    let emptyURL = root.appendingPathComponent("empty-review.thegraycut")
    _ = try ProjectBundle.create(at: emptyURL, scriptSource: nil, inputs: [])
    let model = AppModel()
    model.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("setup review sent RPC") }) }
    let inspection = model.inspectNewProjectFiles([source], destination: "talkingHead")
    await Task.yield()
    guard model.inspectingNewProject else { throw AppError("metadata inspection did not suspend for transition fixture") }
    let delegate = AppDelegate(); delegate.model = model
    let openItem = NSMenuItem(title: "Open Project…", action: #selector(AppDelegate.openProjectPanel), keyEquivalent: "o")
    if delegate.validateMenuItem(openItem) { failures.append("Open Project enabled during inspection") }
    model.openProject(at: emptyURL)
    await inspection?.value
    if model.hasProject || model.inputURLs != [source] { failures.append("inspection allowed project transition or overwrote adopted sources") }

    let occupied = root.appendingPathComponent("blocked.thegraycut")
    try Data().write(to: occupied)
    model.newProject(at: occupied)
    guard let message = model.errorMessage else { throw AppError("failed creation did not produce an error") }
    NSApp.setActivationPolicy(.regular)
    NSApp.finishLaunching()
    NSApp.activate(ignoringOtherApps: true)
    let host = NSHostingView(rootView: NewProjectView().environmentObject(model))
    let mainWindow = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 674), styleMask: [.titled], backing: .buffered, defer: false)
    mainWindow.contentView = host; delegate.window = mainWindow
    mainWindow.makeKeyAndOrderFront(nil)
    try await Task.sleep(nanoseconds: 100_000_000)
    func shows(_ expected: String...) -> Bool {
        host.layoutSubtreeIfNeeded()
        var queue: [AnyObject] = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var texts: Set<String?> = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            texts.formUnion([element.accessibilityLabel?(), element.accessibilityTitle?(), (element as? NSObject).flatMap { $0.responds(to: NSSelectorFromString("accessibilityValue")) ? $0.value(forKey: "accessibilityValue") as? String : nil }])
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return expected.allSatisfy(texts.contains)
    }
    if !shows(noticeParts(message).title) { failures.append("creation error absent from setup accessibility tree") }

    let fieldWindow = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 400, height: 200), styleMask: [.titled], backing: .buffered, defer: false)
    let editor = NSTextView(frame: fieldWindow.contentView!.bounds); editor.string = "Settings field"
    fieldWindow.contentView = editor; fieldWindow.makeKeyAndOrderFront(nil); fieldWindow.makeFirstResponder(editor)
    try await Task.sleep(nanoseconds: 100_000_000)
    fieldWindow.makeKey()
    if NSApp.keyWindow !== fieldWindow { print("setup fixture keyWindow unavailable; active-window responder tested through injected window") }
    model.newProjectMedia.selection = []
    if NSApp.keyWindow === fieldWindow { delegate.selectAllCommand() } else { delegate.selectAll(in: fieldWindow) }
    if editor.selectedRange().length != editor.string.count || !model.newProjectMedia.selection.isEmpty { failures.append("Command-A ignored key-window text responder") }
    let dropModel = AppModel()
    dropModel.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("provider inspection sent RPC") }) }
    let gate = SetupProviderGate()
    let provider = NSItemProvider()
    provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
        Task { @MainActor in gate.completion = completion }
        return nil
    }
    let first = NSItemProvider(item: source as NSURL, typeIdentifier: UTType.fileURL.identifier)
    let drop = dropModel.inspectNewProjectDrop([first, provider], destination: "talkingHead")
    let deadline = Date().addingTimeInterval(3)
    while gate.completion == nil {
        guard Date() < deadline else { throw AppError("provider fixture timed out") }
        try await Task.sleep(nanoseconds: 1_000_000)
    }
    guard dropModel.inspectingNewProject, dropModel.newProjectMedia.allURLs.isEmpty else { throw AppError("provider batch mutated before all loads completed") }
    dropModel.openProject(at: emptyURL)
    guard !dropModel.hasProject else { throw AppError("provider inspection allowed project transition") }
    gate.completion?(nil, AppError("fixture provider failure"))
    await drop?.value
    guard !dropModel.inspectingNewProject, dropModel.newProjectMedia.allURLs.isEmpty,
          dropModel.errorMessage == "Could not inspect every file in this drop. Nothing was added.", dropModel.engine == nil else { throw AppError("failed provider batch mutated media or hid failure") }
    model.errorMessage = dropModel.errorMessage
    try await Task.sleep(nanoseconds: 100_000_000)
    if !shows("Could not inspect every file in this drop", "Nothing was added.") { failures.append("provider error absent from setup accessibility tree") }
    fieldWindow.orderOut(nil); mainWindow.orderOut(nil)
    if !failures.isEmpty { throw AppError(failures.joined(separator: "; ")) }
    print("setup review checks passed: pending inspection blocks transitions, occupied Intro preserved, creation/provider errors visible, active-window text selected")
}

@MainActor
private final class SetupProviderGate {
    var completion: ((Data?, Error?) -> Void)?
}

@MainActor
private func checkBrollEditorState(reply: Data) throws {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let result = try decoder.decode(EditResult.self, from: reply)
    let model = AppModel()
    model.timeline = result.timeline
    model.adoptBroll(result)
    guard model.mediaEntries[0].statusLabel == "No audio", model.mediaEntries[0].usageCount == 1 else { throw AppError("media status or usage missing") }
    model.mediaEntries[0].readiness = "transcribing"
    model.mediaEntries[0].progress = 0
    guard model.mediaEntries[0].statusLabel == "Transcribing…" else { throw AppError("transcription status missing") }
    guard !model.canRunBroll else { throw AppError("no-range section enabled fill") }
    model.brollSections = []
    guard !model.canRunBroll else { throw AppError("empty checklist enabled fill") }
    let clip = result.timeline.overlays[0]
    model.selectOverlay(clip)
    guard model.selection.isEmpty, model.brollOverlaySelection == [clip.id], model.selectedOverlay == clip else { throw AppError("V2 selection routed to V1") }
    model.selectOnly(result.timeline.segments[0])
    guard model.brollOverlaySelection.isEmpty else { throw AppError("V1 selection left V2 active") }
    let changed = model.overlayPayload(clip, start: 12, frames: 20)
    guard changed["owner_section_id"] as? String == clip.ownerSectionId, changed["run_id"] as? String == clip.runId,
          changed["asset_id"] as? String == clip.assetId else { throw AppError("manual move/speed changed ownership") }
    model.brollBusy = true
    guard !model.canEditTimeline, !model.canRunBroll else { throw AppError("conflicting run controls enabled") }
    print("broll editor state passed: media states/counts, empty ranges/checklist, lane selection, ownership, run locks")
}

@MainActor
private func checkBrollEditorRouting(root: URL, reply: Data) async throws {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let result = try decoder.decode(EditResult.self, from: reply)
    let savedModel = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    func until(_ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            guard Date() < deadline else { throw AppError("editor routing fixture timed out") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    func configure(_ model: AppModel) throws {
        let built = try ProjectBundle.create(at: root.appendingPathComponent("Routing-\(UUID().uuidString).thegraycut"),
                                             scriptSource: nil, inputs: [root.appendingPathComponent("1.mp4")])
        model.adopt(built.0, built.1)
        model.timeline = result.timeline; model.phase = .review
        model.mediaEntries = result.media
        model.mediaEntries[0].readiness = "ready"
        model.brollSections = [ScriptSection(id: "a", title: "First", headingIndex: 0, spanIds: [0], spokenRanges: [SpokenRange(startFrame: 0, endFrame: 60)], slots: [SectionSlot(sectionId: "a", startFrame: 0, endFrame: 60, text: "Fixture")]), ScriptSection(id: "b", title: "Second", headingIndex: 1, spanIds: [1], spokenRanges: [SpokenRange(startFrame: 0, endFrame: 60)], slots: [SectionSlot(sectionId: "b", startFrame: 0, endFrame: 60, text: "Other fixture")])]
        model.brollSelection = ["a", "b"]
    }
    let cancelRPC = BrollStubRPC(reply: reply, heldMethod: "broll.settings.save")
    let cancelled = AppModel(); try configure(cancelled)
    cancelled.engine = EngineClient(requestHandler: { method, params in try await cancelRPC.call(method, params) })
    cancelled.brollNotes = "Latest notes"
    cancelled.runBroll(sectionIDs: ["a"])
    try await until { cancelRPC.held != nil }
    cancelled.cancelBroll()
    cancelRPC.release()
    try await until { !cancelled.brollBusy }
    guard !cancelRPC.requests.contains("broll.run") else { throw AppError("cancellation during settings save launched fill") }
    cancelled.teardown()

    let late = AppModel(); try configure(late)
    var placed = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var tallTimeline = placed["timeline"] as! [String: Any]
    tallTimeline["tall"] = ["stacked": [[0, 60]], "panel_clips": [], "faces": [:], "head_track": "v1"]
    placed["timeline"] = tallTimeline
    placed["sequence"] = late.activeSequenceID
    placed["broll"] = ["run_id": "r1", "revision": 7, "results": [["section_id": "a", "draft": [:], "clips": [[:]]]]]
    let lateRPC = BrollStubRPC(reply: try JSONSerialization.data(withJSONObject: placed), heldMethod: "broll.run")
    late.engine = EngineClient(requestHandler: { method, params in try await lateRPC.call(method, params) })
    late.runBroll(sectionIDs: ["a"])
    try await until { lateRPC.held != nil }
    late.cancelBroll()
    lateRPC.release()
    try await until { !late.brollBusy }
    guard late.timeline?.tall != nil else { throw AppError("late fill fixture did not commit a tall timeline") }
    guard !lateRPC.requests.contains("camera.run") else { throw AppError("cancelled fill whose reply still committed started the camera") }
    late.teardown()

    let rpc = BrollStubRPC(reply: reply, heldMethod: "never")
    let model = AppModel(); try configure(model)
    rpc.insetSource = ["asset_id": "main", "filename": "main.mp4", "path": result.timeline.assets["main"]!.path,
                       "sha256": String(repeating: "a", count: 64), "duration_s": 2,
                       "display_width": 160, "display_height": 90,
                       "sample_times": [0.2, 0.9, 1.6], "status": "unprepared"]
    model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    model.brollPreparationInFlight = true
    model.brollNotes = "Before"
    model.runBroll(sectionIDs: ["a"])
    model.brollNotes = "Exact current snapshot"
    model.brollSelection = ["a"]
    model.saveBrollSettings()
    model.cancelBroll()
    model.brollPreparationInFlight = false
    try await Task.sleep(nanoseconds: 250_000_000)
    guard !rpc.requests.contains("broll.run"), !model.brollBusy else { throw AppError("pending preparation cancellation launched fill") }
    model.runBroll(sectionIDs: ["a"])
    try await until { !model.brollBusy }
    try await until { rpc.requests.contains("inset.analyze") && !model.insetPreparing }
    let samples = rpc.parameters.first { $0.0 == "inset.analyze" }?.1["samples"] as? [[String: Any]]
    guard samples?.count == 3 else { throw AppError("Fill did not automatically sample multiple inset frames") }
    try configure(model)
    model.brollSelection = ["a"]
    model.includeTalkingHead = false
    model.hideHeadOnZooms = true
    model.insetAutoAttempted = []
    rpc.insetSource?["status"] = "unprepared"
    let previousAnalyses = rpc.requests.filter { $0 == "inset.analyze" }.count
    model.runBroll(sectionIDs: ["a"])
    try await until { !model.brollBusy && model.brollScheduler == nil }
    guard rpc.requests.filter({ $0 == "inset.analyze" }).count == previousAnalyses,
          rpc.parameters.last(where: { $0.0 == "broll.settings.save" })?.1["include_talking_head"] as? Bool == false
    else { throw AppError("Unchecked talking head still started analysis or was not saved") }
    guard rpc.parameters.last(where: { $0.0 == "broll.settings.save" })?.1["hide_head_on_zooms"] as? Bool == true
    else { throw AppError("Fill did not save the choice to hide the talking head on zooms") }
    model.includeTalkingHead = true
    model.hideHeadOnZooms = false
    print("inset Fill workflow: automatic local sampling, unchecked option preserved")
    let fill = rpc.parameters.first { $0.0 == "broll.run" }?.1
    let save = rpc.parameters.last { $0.0 == "broll.settings.save" }?.1
    guard fill?["section_ids"] as? [String] == ["a"], save?["notes"] as? String == "Exact current snapshot", save?["selected_section_ids"] as? [String] == ["a"] else { throw AppError("section redo or saved current snapshot changed") }
    try configure(model)
    let owned = OverlayClip(clipId: "early", assetId: "screen", sourceIn: Rational(num: 30, den: 30), sourceOut: Rational(num: 90, den: 30), timelineStart: Rational(num: 15, den: 30), duration: Rational(num: 30, den: 30), speed: 2, ownerSectionId: "a", runId: "fixture-run")
    model.selectOverlay(owned)
    model.setOverlaySpeed(owned, speed: 1.5)
    try await until { rpc.parameters.contains { $0.0 == "edits.apply" } && model.brollMutationCount == 0 }
    let speed = rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    guard speed["kind"] as? String == "overlay_speed", speed["clip_id"] as? String == "early", speed["speed"] as? Double == 1.5, speed["clip"] == nil else { throw AppError("speed routing resent a wire-rounded source range") }
    model.moveOverlay(owned, to: 0.2)
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 2 && model.brollMutationCount == 0 }
    let move = rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    guard move["kind"] as? String == "overlay_move", move["start_frame"] as? Int == 6 else { throw AppError("move routing wrong lane/frame") }
    model.selectOverlay(result.timeline.overlays[0]); model.playheadS = 0.8
    model.splitAtPlayhead()
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 3 && model.brollMutationCount == 0 }
    let split = rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    guard split["kind"] as? String == "overlay_split", split["at_frame"] as? Int == 24 else { throw AppError("split shortcut routed to V1") }
    model.selectOverlay(result.timeline.overlays[0]); model.selectedEdge = "out"
    model.nudgeSelectedEdge(frames: -1)
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 4 && model.brollMutationCount == 0 }
    let trim = rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    guard trim["kind"] as? String == "overlay_trim", (trim["clip"] as? [String: Any])?["duration_frames"] as? Int == 29 else { throw AppError("trim nudge routed to V1 or lost source speed") }
    model.selectOverlay(result.timeline.overlays[0]); model.deleteSelected()
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 5 && model.brollMutationCount == 0 }
    guard (rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as? [String: Any])?["kind"] as? String == "overlay_delete" else { throw AppError("delete shortcut routed to V1") }
    model.placeOverlay(mediaID: result.media[0].id, atSeconds: 0.5)
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 6 && model.brollMutationCount == 0 }
    let placement = rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    let placedClip = placement["clip"] as! [String: Any]
    guard placement["kind"] as? String == "overlay_place", placedClip["start_frame"] as? Int == 15, placedClip["duration_frames"] as? Int == 45 else { throw AppError("drop placement frame/duration mapping wrong") }
    model.brollBusy = true
    model.moveOverlay(owned, to: 0.4); model.setOverlaySpeed(owned, speed: 1); model.selectOverlay(owned); model.deleteSelected()
    try await Task.sleep(nanoseconds: 50_000_000)
    guard rpc.parameters.filter({ $0.0 == "edits.apply" }).count == 6 else { throw AppError("manual controls edited during fill") }
    model.brollBusy = false
    let edge = OverlayClip(clipId: "edge", assetId: "unlisted", sourceIn: Rational(num: 3, den: 30), sourceOut: Rational(num: 63, den: 30), timelineStart: Rational(num: 15, den: 30), duration: Rational(num: 30, den: 30), speed: 2, ownerSectionId: nil, runId: nil)
    model.trimOverlay(edge, edge: "in", deltaSeconds: -2.0 / 30)
    try await until { rpc.parameters.filter { $0.0 == "edits.apply" }.count == 7 && model.brollMutationCount == 0 }
    let clamped = (rpc.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any])["clip"] as! [String: Any]
    guard clamped["duration_frames"] as? Int == 31, clamped["start_frame"] as? Int == 14, abs((clamped["speed"] as? Double ?? 0) - 2) < 1e-9 else { throw AppError("clamped trim changed overlay speed") }
    model.teardown()
    print("broll editor routing passed: exact settings snapshot, one-section redo, preparation/save cancellation, speed/move ownership, split/trim/delete/drop routing, busy lock")
}

@MainActor
private func checkBrollRedo(root: URL, reply: Data) async throws {
    let base = try EngineClient.decoder().decode(EditResult.self, from: reply)
    let section = ScriptSection(id: "a", title: "First", headingIndex: 0, spanIds: [0],
        spokenRanges: [SpokenRange(startFrame: 0, endFrame: 60)],
        slots: [SectionSlot(sectionId: "a", startFrame: 0, endFrame: 60, text: "Fixture narration")])
    let savedModel = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    func until(_ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            guard Date() < deadline else { throw AppError("redo fixture timed out") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    func configure(_ model: AppModel) throws {
        let built = try ProjectBundle.create(at: root.appendingPathComponent("Routing-\(UUID().uuidString).thegraycut"),
                                             scriptSource: nil, inputs: [root.appendingPathComponent("1.mp4")])
        model.adopt(built.0, built.1)
        model.timeline = base.timeline; model.phase = .review
        model.mediaEntries = base.media; model.mediaEntries[0].readiness = "ready"
        model.brollSections = [section]; model.brollSelection = [section.id]
    }
    let text = "  Wrong screen. Use screen.mp4 at 00:20.\nShow the save action instead.  "
    let model = AppModel(); try configure(model)
    let engine = EngineClient()
    let expected = root.appendingPathComponent("redo-expected.json")
    let response = root.appendingPathComponent("redo-reply.json")
    let capture = root.appendingPathComponent("redo-rpc.jsonl")
    var object = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
    object["sections"] = try JSONSerialization.jsonObject(with: encoder.encode([section]))
    try JSONSerialization.data(withJSONObject: object).write(to: response)
    let fixture = URL(fileURLWithPath: EngineClient.defaultCwd()).appendingPathComponent("tests/broll_redo_rpc.py")
    model.engine = engine
    defer { model.teardown() }
    model.openBrollRedo(section)
    model.brollRedoDraft?.feedback = text
    model.brollPreparationInFlight = true
    model.submitBrollRedo(withFeedback: true)
    var params = model.pendingBrollRun!.providerParams
    params["section_ids"] = [section.id]
    params["redo"] = try model.pendingBrollRun!.redo!.parameters()
    params["sequence"] = MainSequence.id
    try JSONSerialization.data(withJSONObject: params).write(to: expected)
    try engine.start(command: ["uv", "run", "python", fixture.path, response.path, capture.path, expected.path])
    AppSettings.shared.aiModel = "changed-after-queue"
    model.brollRedoDraft?.feedback = "Changed after queue"
    model.brollPreparationInFlight = false
    try await until { !model.brollBusy }
    guard model.errorMessage?.contains("Fixture provider failed") == true,
          model.brollRedoDraft?.feedback == "Changed after queue", model.timeline?.overlays == base.timeline.overlays else {
        throw AppError("failed queued redo lost its correction or previous timeline")
    }
    let captured = try String(contentsOf: capture).split(separator: "\n").map {
        try JSONSerialization.jsonObject(with: Data($0.utf8)) as! [String: Any]
    }.first { $0["method"] as? String == "broll.run" }!["params"] as! [String: Any]
    guard try JSONSerialization.data(withJSONObject: captured, options: .sortedKeys)
            == JSONSerialization.data(withJSONObject: params, options: .sortedKeys) else {
        throw AppError("native RPC lost the queued correction, section target, or provider")
    }
    AppSettings.shared.aiModel = "fixture-model"
    model.brollRedoDraft?.feedback = text
    model.submitBrollRedo(withFeedback: true)
    try await until { !model.brollBusy }
    guard model.brollRedoDraft == nil, model.errorMessage == nil else { throw AppError("retry did not complete redo") }

    for mode in ["cancel", "revision", "section", "notes", "switch"] {
        let rpc = BrollStubRPC(reply: reply, heldMethod: "never")
        let value = AppModel(); try configure(value)
        value.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        value.openBrollRedo(section); value.brollRedoDraft?.feedback = text
        value.brollPreparationInFlight = true; value.submitBrollRedo(withFeedback: true)
        switch mode {
        case "cancel": value.cancelBroll()
        case "revision":
            var changed = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
            changed["revision"] = 1
            value.brollSections = [section]
            await value.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: changed)))
        case "section": value.brollSections = []
        case "notes": value.brollNotes = "Changed"
        default:
            value.confirmStopJobs = { _, _ in true }
            value.resetToSetup()
        }
        value.brollPreparationInFlight = false
        try await until { value.brollScheduler == nil }
        guard !rpc.requests.contains("broll.run"), value.timeline?.overlays == (mode == "switch" ? nil : base.timeline.overlays),
              mode == "switch" ? value.brollRedoDraft == nil : value.brollRedoDraft?.feedback == text else {
            throw AppError("queued \(mode) redo changed its timeline or lost ownership")
        }
        value.teardown()
    }
    let rpc = BrollStubRPC(reply: reply, heldMethod: "broll.settings.save")
    let cancelled = AppModel(); try configure(cancelled)
    cancelled.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    cancelled.openBrollRedo(section); cancelled.brollRedoDraft?.feedback = text
    cancelled.submitBrollRedo(withFeedback: false)
    try await until { rpc.held != nil }
    guard cancelled.brollRedoDraft?.feedback == text else { throw AppError("rerun erased entered correction") }
    cancelled.cancelBroll(); rpc.release()
    try await until { !cancelled.brollBusy }
    guard !rpc.requests.contains("broll.run"), cancelled.brollRedoDraft?.feedback == text else {
        throw AppError("cancel during settings save ran redo or lost correction")
    }
    let form = BrollNativeFixture(BrollRedoSheet().environmentObject(cancelled), width: 520, height: 430)
    defer { form.close(); cancelled.teardown() }
    form.window.styleMask = [.titled, .closable]
    form.window.makeKeyAndOrderFront(nil)
    NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    try await Task.sleep(nanoseconds: 150_000_000)
    guard form.texts().contains(where: { $0.contains("Redo First") }) else { throw AppError("native redo form lost section name") }
    var views = [form.host]
    var editor: NSTextView?
    while !views.isEmpty {
        let view = views.removeFirst()
        if let textView = view as? NSTextView { editor = textView; break }
        views += view.subviews
    }
    guard let editor, form.window.makeFirstResponder(editor) else { throw AppError("redo correction cannot receive keyboard focus") }
    editor.selectAll(nil)
    editor.insertText(text, replacementRange: editor.selectedRange())
    editor.insertNewline(nil)
    try await Task.sleep(nanoseconds: 50_000_000)
    guard cancelled.brollRedoDraft?.feedback == text + "\n", !cancelled.brollBusy else {
        throw AppError("Return submitted redo instead of adding a correction line")
    }
    cancelled.brollBusy = true
    _ = form.press("Redo section"); _ = form.press("Rerun without feedback")
    guard cancelled.pendingBrollRun == nil, cancelled.brollRedoDraft?.feedback == text + "\n" else {
        throw AppError("busy redo controls submitted another request")
    }
    cancelled.brollBusy = false; cancelled.brollPreparationInFlight = true
    cancelled.brollRedoDraft?.feedback = ""
    try await Task.sleep(nanoseconds: 50_000_000)
    _ = form.press("Redo section")
    guard cancelled.pendingBrollRun == nil else { throw AppError("empty correction enabled feedback submit") }
    cancelled.brollRedoDraft?.feedback = text
    try await Task.sleep(nanoseconds: 50_000_000)
    let submitKey = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: 0,
        windowNumber: form.window.windowNumber, context: nil, characters: "\r", charactersIgnoringModifiers: "\r",
        isARepeat: false, keyCode: 36)!
    guard form.window.performKeyEquivalent(with: submitKey), cancelled.pendingBrollRun?.redo?.feedback == text else {
        throw AppError("Command-Return did not submit the native correction")
    }
    cancelled.cancelBroll()
    try await Task.sleep(nanoseconds: 50_000_000)
    guard form.press("Rerun without feedback"), cancelled.pendingBrollRun?.redo?.feedback == "",
          cancelled.brollRedoDraft?.feedback == text else { throw AppError("explicit rerun lost text or sent old feedback") }
    cancelled.cancelBroll()
    try await Task.sleep(nanoseconds: 50_000_000)
    let cancelKey = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
        windowNumber: form.window.windowNumber, context: nil, characters: "\u{1b}", charactersIgnoringModifiers: "\u{1b}",
        isARepeat: false, keyCode: 53)!
    form.window.sendEvent(cancelKey)
    try await Task.sleep(nanoseconds: 50_000_000)
    guard cancelled.brollRedoDraft == nil else { throw AppError("Escape did not dismiss the native redo form") }
    form.close()
    if let path = ProcessInfo.processInfo.environment["GRAYCUT_REDO_SCREENSHOTS"] {
        let output = URL(fileURLWithPath: path)
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        for compact in [false, true] {
            for dark in [false, true] {
                cancelled.openBrollRedo(section); cancelled.brollRedoDraft?.feedback = text
                let parent = BrollNativeFixture(CoverageSheet().environmentObject(cancelled)
                    .environment(\.colorScheme, dark ? .dark : .light),
                    width: 560, height: 760)
                parent.window.styleMask = [.titled, .closable]
                parent.window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
                parent.window.makeKeyAndOrderFront(nil)
                try await until { parent.window.attachedSheet != nil }
                for state in ["feedback", "failed"] {
                    cancelled.errorMessage = state == "failed" ? "Provider failed. Your correction is kept for retry." : nil
                    cancelled.brollBusy = state == "running"
                    try await Task.sleep(nanoseconds: 150_000_000)
                    guard let view = parent.window.attachedSheet?.contentView else { throw AppError("redo sheet not presented") }
                    view.layoutSubtreeIfNeeded()
                    guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { throw AppError("redo bitmap unavailable") }
                    view.cacheDisplay(in: view.bounds, to: bitmap)
                    guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("redo PNG unavailable") }
                    let name = "redo-\(state)-\(compact ? "compact" : "normal")-\(dark ? "dark" : "light").png"
                    try png.write(to: output.appendingPathComponent(name))
                }
                cancelled.brollBusy = false; cancelled.errorMessage = nil; cancelled.brollRedoDraft = nil
                parent.close()
                try await Task.sleep(nanoseconds: 100_000_000)
            }
        }
    }
    print("broll redo passed: real queued JSON-RPC snapshot, provider switch, failed retry, cancellation, stale identity/history/settings, project reset, native form")
}

@MainActor
private func checkWorkflowHelp() async throws {
    let model = AppModel()
    let host = BrollNativeFixture(RootView().environmentObject(model), width: 900, height: 600)
    defer { host.close(); model.teardown() }
    host.window.styleMask = [.titled, .closable]
    host.window.makeKeyAndOrderFront(nil)
    func until(_ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(3)
        while !condition() {
            guard Date() < deadline else { throw AppError("help navigation timed out: sheet=\(host.window.attachedSheet != nil), showing=\(model.showHelp), labels=\(elements().compactMap { $0.accessibilityLabel?() })") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    func elements() -> [AnyObject] {
        var queue = host.window.attachedSheet?.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var result: [AnyObject] = []
        while !queue.isEmpty {
            let item = queue.removeFirst(); result.append(item)
            queue += (item.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return result
    }
    func press(_ name: String) -> Bool {
        elements().contains { ($0.accessibilityLabel?() == name || $0.accessibilityTitle?() == name)
            && $0.accessibilityPerformPress?() == true }
    }
    func hasText(_ text: String) -> Bool {
        elements().contains { item in
            [item.accessibilityLabel?(), item.accessibilityTitle?(), (item as? NSObject).flatMap {
                $0.responds(to: NSSelectorFromString("accessibilityValue")) ? $0.value(forKey: "accessibilityValue") as? String : nil
            }].compactMap { $0 }.contains { $0.contains(text) }
        }
    }
    model.openHelp(.screencasts)
    try await until { hasText("Preparation") }
    guard press("Setup & references") else { throw AppError("help topic cannot receive keyboard or click focus") }
    try await until { hasText("Choose the inputs") }
    if let path = ProcessInfo.processInfo.environment["GRAYCUT_REDO_SCREENSHOTS"] {
        for dark in [false, true] {
            host.window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            try await Task.sleep(nanoseconds: 100_000_000)
            guard let view = host.window.attachedSheet?.contentView,
                  let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { throw AppError("help screenshot unavailable") }
            view.cacheDisplay(in: view.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])!.write(to:
                URL(fileURLWithPath: path).appendingPathComponent("help-minimum-\(dark ? "dark" : "light").png"))
        }
    }
    guard press("Done") else { throw AppError("help Done action is unavailable") }
    try await until { !model.showHelp && host.window.attachedSheet == nil }
    model.openHelp(.export)
    try await until { hasText("Rendered MP4") }
    let key = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
        windowNumber: host.window.attachedSheet!.windowNumber, context: nil, characters: "\u{1b}",
        charactersIgnoringModifiers: "\u{1b}", isARepeat: false, keyCode: 53)!
    // A window that is not key drops key events sent with sendEvent.
    host.window.attachedSheet!.firstResponder?.interpretKeyEvents([key])
    try await until { !model.showHelp && host.window.attachedSheet == nil }
    print("workflow help passed: contextual opening, topic navigation, minimum-window sheet, Done and Escape dismissal")
}

@MainActor
private func captureEditorStates(root: URL, reply: Data, output: URL) async throws {
    try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    var response = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var wire = response["timeline"] as! [String: Any]
    var segment = (wire["segments"] as! [[String: Any]])[0]
    var segments: [[String: Any]] = []
    let cuts = [0,53,60,125,196,209,275,337,400,462,515,586,648,710,780,835,888]
    for index in 0..<cuts.count - 1 {
        segment["seg_id"] = "fixture-\(index)"
        segment["kind"] = index == 1 ? "external" : "speech"
        segment["span_id"] = index
        segment["source_in"] = ["num": 0, "den": 30]
        segment["source_out"] = ["num": (cuts[index + 1] - cuts[index]) * 30, "den": 30]
        segment["timeline_start"] = ["num": cuts[index] * 30, "den": 30]
        segment["duration"] = ["num": (cuts[index + 1] - cuts[index]) * 30, "den": 30]
        segments.append(segment)
    }
    wire["segments"] = segments
    let titles = ["Hook", "Setup", "Groma", "Understand Anything", "Comparison", "Verdict", "Outro"]
    let starts = [0,60,178,400,586,746,835,888]
    response["sections"] = titles.enumerated().map { index, title in
        ["id": "section-\(index)", "title": title, "heading_index": index, "span_ids": [index],
         "spoken_ranges": [["start_frame": starts[index] * 30, "end_frame": starts[index + 1] * 30]],
         "slots": [["section_id": "section-\(index)", "start_frame": starts[index] * 30, "end_frame": starts[index + 1] * 30, "text": "Fixture narration for \(title)"]]] as [String: Any]
    }
    var media = (response["media"] as! [[String: Any]])[0]
    let names = ["Groma Demo.mp4", "Groma Demo 2.mp4", "Setup walkthrough.mov", "Understand Anything.mov", "intro.mp4"]
    response["media"] = names.enumerated().map { index, name in
        var item = media
        item["id"] = "media-\(index)"; item["role"] = index == 4 ? "intro" : "screencast"
        item["readiness"] = index == 1 ? "no_audio" : (index == 3 ? "transcribing" : "ready")
        item["progress"] = index == 3 ? 0 : 1
        var asset = item["asset"] as! [String: Any]
        asset["filename"] = name
        asset["duration_s"] = index == 0 ? 900 : 3
        asset["has_audio"] = index != 1 && index != 4
        asset["audio_channels"] = index != 1 && index != 4 ? 2 : 0
        item["asset"] = asset
        item["usage_count"] = index == 2 ? 1 : 0
        return item
    }
    media["readiness"] = "ready"
    let savedModel = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    for theme in ["dark", "light"] {
        for state in ["drag", "fill", "running", "done", "layers", "empty-ranges", "no-match", "retry", "clip", "clip-off", "clip-v1", "clip-empty", "clip-multi", "clip-effects"] {
            var overlays: [[String: Any]] = []
            let overlayRanges = state == "done" || state.hasPrefix("clip") ? [(60,118,1.0),(118,178,2.0),(178,278,1.5),(278,400,2.0),(400,586,1.0),(586,666,1.25),(666,746,1.5)] : [(60,118,1.0)]
            for (index, range) in overlayRanges.enumerated() {
                overlays.append(["clip_id": "overlay-\(index)", "asset_id": "screen", "source_in": ["num": 0, "den": 30],
                                 "source_out": ["num": Int(Double(range.1 - range.0) * range.2 * 30), "den": 30],
                                 "timeline_start": ["num": range.0 * 30, "den": 30], "duration": ["num": (range.1 - range.0) * 30, "den": 30], "speed": range.2, "talking_head": true, "visible": true, "opacity": 1.0])
            }
            if state == "done" || state.hasPrefix("clip") {
                let owners = [1,1,2,2,3,4,4]
                for index in overlays.indices where index != 0 {
                    overlays[index]["owner_section_id"] = "section-\(owners[index])"
                    overlays[index]["run_id"] = "fixture"
                }
            }
            if state.hasPrefix("clip") {
                overlays[3]["talking_head"] = false; overlays[3]["opacity"] = 0.6; overlays[5]["visible"] = false
                if state == "clip-effects" {
                    func effect(_ id: String, _ kind: String, _ inS: Double, _ enabled: Bool) -> [String: Any] {
                        ["id": id, "kind": kind, "in_s": inS, "out_s": inS + 8, "rect": [0.2, 0.2, 0.5, 0.5], "enabled": enabled]
                            .merging(kind == "zoom" ? ["stays_in": false] : [:]) { $1 }
                    }
                    let fit = ["scale": 1, "center_x": 80, "center_y": 45], hold = ["scale": 2, "center_x": 100, "center_y": 55]
                    func zoom(_ id: String, _ status: String, _ start: Double, _ amount: Double) -> [String: Any] {
                        ["effect_id": id, "status": status, "rect": [0.2, 0.2, 0.5, 0.5], "amount": amount, "hold": hold,
                         "start_s": start, "in_end_s": start + 0.5, "out_start_s": start + 3.5, "end_s": start + 4]
                    }
                    func highlight(_ id: String, _ status: String, _ start: Double) -> [String: Any] {
                        ["effect_id": id, "status": status, "start_s": start, "end_s": start + 3, "fade_in_s": 0.2, "fade_out_s": 0.2,
                         "zoom_id": NSNull(), "transform": fit, "frame_rect": [20, 20, 40, 8],
                         "glow": [[start, 0], [start + 0.2, 1], [start + 2.8, 1], [start + 3, 0]]]
                    }
                    overlays[0]["effects"] = [effect("z0", "zoom", 0, true)]
                    overlays[1]["effects"] = [effect("z9", "zoom", 0, true), effect("h9", "highlight", 2, false)]
                    overlays[3]["effects"] = [effect("z1", "zoom", 20, true), effect("z2", "zoom", 24, true), effect("h1", "highlight", 104, true),
                                              effect("h2", "highlight", 164, false), effect("h3", "highlight", 600, true)]
                    overlays[3]["effect_plan"] = ["conform": fit, "zooms": [zoom("z1", "applied", 288, 2), zoom("z2", "skipped", 290, 1.6)],
                                                  "highlights": [highlight("h1", "shown", 330), highlight("h2", "disabled", 360)]]
                }
                var assets = wire["assets"] as! [String: Any]
                assets["screen"] = ["id": "screen", "path": "/Users/me/Movies/Groma/Groma Demo.mp4", "filename": "Groma Demo.mp4", "width": 2560,
                                    "height": 1440, "fps": ["num": 60, "den": 1], "is_vfr": false, "has_audio": true]
                wire["assets"] = assets
            }
            if state == "layers" {
                var graphic = overlays[0]
                graphic["clip_id"] = "graphics-0"; graphic["kind"] = "motion_graphics"; graphic["talking_head"] = false
                graphic["timeline_start"] = ["num": 80 * 30, "den": 30]
                graphic["duration"] = ["num": 25 * 30, "den": 30]
                overlays.append(graphic)
            }
            wire["overlays"] = overlays
            wire["include_talking_head"] = state != "clip-off"
            response["timeline"] = wire
            let fixture = try decoder.decode(EditResult.self, from: JSONSerialization.data(withJSONObject: response))
            let model = AppModel()
            model.engineFactory = { EngineClient(requestHandler: { method, _ in
                if method == "inset.sources" {
                    return try JSONSerialization.data(withJSONObject: ["sources": [], "warnings": []])
                }
                throw AppError("native editor screenshot sent RPC")
            }) }
            model.engine = model.engineFactory()
            model.phase = .review; model.projectName = "Groma video"; model.aiEditMode = true
            model.timeline = fixture.timeline; model.mediaEntries = fixture.media; model.brollSections = fixture.sections
            model.waveforms["main"] = Waveform(rate: 10, peaks: (0..<9000).map { 0.1 + Double(($0 * 37) % 90) / 100 }, regions: [[0,888]])
            model.inputURLs = (1...9).map { root.appendingPathComponent("\($0).mp4") }
            for (index, url) in model.inputURLs.enumerated() { model.newProjectInfo[url] = TakeInfo(duration: Double(102 + index * 9), width: 160, height: 90, fps: 30, channels: 2) }
            model.scriptURL = root.appendingPathComponent("groma-video-script.md")
            model.brollSelection = Set((1...4).map { "section-\($0)" })
            model.brollNotes = "Prefer the graph view demo. Speed up typing and indexing to 1.5–2×. Keep the talking head on screen for the verdict."
            model.sidePanel = state == "drag" ? nil : state.hasPrefix("clip") ? .clip : nil
            if state == "retry" { model.mediaEntries[3].readiness = "failed"; model.mediaEntries[3].error = "Fixture transcription failed" }
            model.playheadS = state == "done" ? 328.6 : 66.9
            model.transport.playheadS = model.playheadS
            model.setClipSelection([["done", "clip", "clip-off", "clip-effects"].contains(state) ? "overlay:overlay-3" : "overlay:overlay-0"])
            if state == "clip-v1" { model.setClipSelection(["segment:fixture-2"]) }
            if state == "clip-empty" { model.clearSelection() }
            if state == "clip-multi" { model.setClipSelection(["overlay:overlay-2", "overlay:overlay-3", "overlay:overlay-4"]) }
            if state == "drag" { model.brollDragMediaID = "media-0"; model.brollPlacementSeconds = 178 }
            if state == "running" {
                model.brollBusy = true; model.brollStartedAt = Date().addingTimeInterval(-48); model.brollRunningSectionIDs = model.brollSelection
                model.brollProgress = ["section-1": BrollProgress(sectionId: "section-1", phase: "validated", text: nil, clipCount: 1), "section-2": BrollProgress(sectionId: "section-2", phase: "matching", text: "Matching sources")]
            }
            if state == "empty-ranges" { model.brollSections = fixture.sections.map { ScriptSection(id: $0.id, title: $0.title, headingIndex: $0.headingIndex, spanIds: [], spokenRanges: [], slots: []) } }
            if state == "done" || state == "no-match" {
                model.brollResult = BrollRunResult(runId: "fixture", revision: 1, results: (1...4).map { index in
                    BrollSectionResult(sectionId: "section-\(index)", draft: .null, clips: Array(repeating: .object([:]), count: state == "no-match" ? 0 : fixture.timeline.overlays.filter { $0.ownerSectionId == "section-\(index)" }.count))
                }, elapsedS: 72)
            }
            if state.hasPrefix("clip") {
                model.brollResult = BrollRunResult(runId: "fixture", revision: 1, results: [BrollSectionResult(sectionId: "section-2", draft: .null,
                    clips: [.object(["clip_id": .string("overlay-3"), "talking_head": .bool(false)])])])
            }
            let transcript = ["Okay, so first we need to install the app, and that’s basically one command.", "It asks you which folder to index, and I’m going to point it at the repo.", "Indexing takes a while on a project this size, so let’s speed this part up.", "And now we have the graph view, which is the reason I wanted to try it.", "You can click any module to see who calls it and what it depends on.", "Compare that with the written tour.", "Both are useful, but they answer different questions."]
            model.transcriptCues = transcript.enumerated().map { TranscriptCue(id: "cue-\($0.offset)", segId: "fixture-2", assetId: "main", startMs: 60400 + $0.offset * 8700, endMs: 60400 + ($0.offset + 1) * 8700, sourceStart: 0, sourceEnd: 1, text: $0.element) }
            model.originalCues = model.transcriptCues
            model.spans = transcript.enumerated().map { ScriptSpan(spanId: $0.offset, sectionIdx: 1, text: $0.element, endPunct: ".", paraEnd: true, isNumeral: false) }
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1700, height: 1114), styleMask: .borderless, backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: theme == "dark" ? .darkAqua : .aqua)
            let host = NSHostingView(rootView: ReviewView().environmentObject(model).environment(\.colorScheme, theme == "dark" ? .dark : .light))
            window.contentView = host; window.orderFront(nil)
            try await Task.sleep(nanoseconds: 300_000_000)
            host.layoutSubtreeIfNeeded()
            guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw AppError("editor snapshot bitmap unavailable") }
            host.cacheDisplay(in: host.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("editor snapshot PNG unavailable") }
            let resized = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 1700, pixelsHigh: 1114, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
            NSGraphicsContext.saveGraphicsState(); NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: resized)
            NSImage(data: png)?.draw(in: NSRect(x: 0, y: 0, width: 1700, height: 1114))
            NSGraphicsContext.restoreGraphicsState()
            try resized.representation(using: .png, properties: [:])!.write(to: output.appendingPathComponent("gv-\(state)-\(theme).png"))
            window.orderOut(nil)
        }
    }
    print("editor native screenshots: \(output.path)")
}

@MainActor
private func checkBrollSourceBadge(reply: Data) async throws {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let result = try decoder.decode(EditResult.self, from: reply)
    let model = AppModel(); model.timeline = result.timeline
    let host = NSHostingView(rootView: BrollPlayerSource(transport: model.transport).environmentObject(model))
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 500, height: 100), styleMask: .borderless, backing: .buffered, defer: false)
    window.contentView = host; window.orderFront(nil)
    defer { window.orderOut(nil) }
    func labels() -> [String] {
        host.layoutSubtreeIfNeeded()
        var queue: [AnyObject] = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var texts: [String] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            texts += [element.accessibilityLabel?(), element.accessibilityTitle?(), (element as? NSObject).flatMap { $0.responds(to: NSSelectorFromString("accessibilityValue")) ? $0.value(forKey: "accessibilityValue") as? String : nil }].compactMap { $0 }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return texts
    }
    model.transport.playheadS = 0.75
    try await Task.sleep(nanoseconds: 100_000_000)
    guard labels().contains(where: { $0.contains("V2 · rotated.mp4") }) else { throw AppError("V2 source badge did not observe a boundary inside V1: \(labels())") }
    model.transport.playheadS = 1.75
    try await Task.sleep(nanoseconds: 100_000_000)
    guard !labels().contains(where: { $0.contains("V2 ·") }) else { throw AppError("V2 source badge stayed visible in a gap") }
    print("broll source badge passed: transport crossing inside V1, gap clears badge")
}

@MainActor
private func checkOutOfOrderTranscriptReplies(reply: Data) async throws {
    func result(revision: Int, text: String?) throws -> EditResult {
        var object = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
        object["revision"] = revision
        object.removeValue(forKey: "words"); object.removeValue(forKey: "cues")
        if let text {
            object["words"] = [["start_ms": 0, "end_ms": 500, "text": text, "span_id": 0, "script_idx": 0,
                                "char_lo": 0, "char_hi": text.count, "seg_id": "main"]]
            object["cues"] = [["id": text, "seg_id": "main", "asset_id": "main", "start_ms": 0, "end_ms": 500,
                               "source_start": 0, "source_end": 0.5, "text": text]]
        }
        return try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: object))
    }
    let model = AppModel()
    await model.applyEditResult(try result(revision: 1, text: "Before"))
    await model.applyEditResult(try result(revision: 3, text: nil))
    await model.applyEditResult(try result(revision: 2, text: "Trimmed"))
    await model.applyEditResult(try result(revision: 1, text: "Before"))
    guard model.editRevision == 3, model.words.map(\.text) == ["Trimmed"], model.transcriptCues.map(\.text) == ["Trimmed"] else {
        throw AppError("a late full reply did not replace the transcript kept by a newer slim reply")
    }
    model.teardown()
    print("out-of-order transcript replies passed: late full reply fills in behind a newer slim reply")
}

@MainActor
private func checkBrollReviewFixes(root: URL, reply: Data) async throws {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let base = try decoder.decode(EditResult.self, from: reply)
    let a = ScriptSection(id: "a", title: "Alpha", headingIndex: 0, spanIds: [0], spokenRanges: [SpokenRange(startFrame: 0, endFrame: 30)], slots: [SectionSlot(sectionId: "a", startFrame: 0, endFrame: 30, text: "Alpha narration")])
    let b = ScriptSection(id: "b", title: "Beta", headingIndex: 1, spanIds: [1], spokenRanges: [SpokenRange(startFrame: 30, endFrame: 60)], slots: [SectionSlot(sectionId: "b", startFrame: 30, endFrame: 60, text: "Beta narration")])
    var failures: [String] = []
    let savedModel = AppSettings.shared.aiModel; AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    var fixtureModels: [(AppModel, BrollStubRPC)] = []
    func until(line: Int = #line, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            guard Date() < deadline else {
                let states = fixtureModels.enumerated().map { index, fixture in
                    "model=\(index) mutations=\(fixture.0.brollMutationCount) busy=\(fixture.0.brollBusy) requests=\(fixture.1.requests) error=\(fixture.0.errorMessage ?? "none")"
                }
                throw AppError("review fixture timed out at line \(line); failures=\(failures); \(states.joined(separator: "; "))")
            }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    func model(_ rpc: BrollStubRPC) throws -> AppModel {
        let value = AppModel()
        let built = try ProjectBundle.create(at: root.appendingPathComponent("Review-\(UUID().uuidString).thegraycut"),
                                             scriptSource: nil, inputs: [root.appendingPathComponent("1.mp4")])
        value.adopt(built.0, built.1)
        value.timeline = base.timeline; value.phase = .review
        value.mediaEntries = base.media; value.mediaEntries[0].readiness = "ready"
        value.brollSections = [a,b]; value.brollSelection = ["a"]
        value.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        fixtureModels.append((value, rpc))
        return value
    }
    let placementRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let placement = try model(placementRPC)
    let proposal = placement.overlayPlacementProposal(mediaID: base.media[0].id, atSeconds: 0.25)
    if proposal?.startFrame != 8 || proposal?.durationFrames != 22 { failures.append("ghost proposal crosses current section") }
    placement.brollDragMediaID = base.media[0].id; placement.brollPlacementSeconds = 0.25
    let ghostHost = BrollNativeFixture(BrollTimelineView(width: 300, xForTime: { $0 * 150 }, timeAtX: { $0 / 150 }).environmentObject(placement), width: 300, height: 60)
    try await Task.sleep(nanoseconds: 100_000_000)
    if !ghostHost.texts().contains(where: { $0.contains("Alpha · fits 0:00.7") }) { failures.append("native ghost omits shared section fit") }
    if ghostHost.texts().contains("Graphics") { failures.append("screencast lane clip shows the Graphics label") }
    placement.timeline?.overlays[0].kind = "motion_graphics"
    if placement.manualOverlayCount(in: a) != 0 { failures.append("Fill counts motion graphics as manual screencasts") }
    try await Task.sleep(nanoseconds: 100_000_000)
    if ghostHost.texts().contains("Graphics") { failures.append("motion graphics still appear in the screencast lane") }
    let graphicsHost = BrollNativeFixture(BrollTimelineView(width: 300, xForTime: { $0 * 150 }, timeAtX: { $0 / 150 }, kind: "motion_graphics").environmentObject(placement), width: 300, height: 60)
    try await Task.sleep(nanoseconds: 100_000_000)
    if !graphicsHost.texts().contains("Graphics") { failures.append("motion-graphics lane clip has no Graphics label") }
    graphicsHost.close()
    placement.timeline = base.timeline
    ghostHost.close()
    let mediaFolder = root.appendingPathComponent("batch-media")
    try FileManager.default.createDirectory(at: mediaFolder, withIntermediateDirectories: true)
    let batch = [mediaFolder.appendingPathComponent("first.mov"), mediaFolder.appendingPathComponent("second.mp4")]
    for url in batch { try Data().write(to: url) }
    try Data().write(to: mediaFolder.appendingPathComponent("manifest.json"))
    let batchRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let batchModel = try model(batchRPC)
    batchModel.addProjectMedia([mediaFolder], role: "motion_graphics")
    try await until { batchRPC.requests.contains("media.add") && batchModel.brollMutationCount == 0 }
    let addition = batchRPC.parameters.first { $0.0 == "media.add" }!.1
    let addedPaths = (addition["paths"] as? [String] ?? []).map { URL(fileURLWithPath: $0).resolvingSymlinksInPath().path }
    guard Set(addedPaths) == Set(batch.map { $0.resolvingSymlinksInPath().path }),
          addition["role"] as? String == "motion_graphics" else {
        throw AppError("media-bin folder input did not add every video as motion graphics: \(addition)")
    }
    batchModel.teardown()
    placement.placeOverlay(mediaID: base.media[0].id, atSeconds: 0.25)
    try await until { placementRPC.requests.contains("edits.apply") && placement.brollMutationCount == 0 }
    let op = placementRPC.parameters.first { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    let clip = op["clip"] as! [String: Any]
    if clip["start_frame"] as? Int != 8 || clip["duration_frames"] as? Int != 22 { failures.append("drop crosses the current section boundary") }
    placement.moveOverlay(base.timeline.overlays[0], to: 0.8)
    try await until { placementRPC.parameters.filter { $0.0 == "edits.apply" }.count == 2 && placement.brollMutationCount == 0 }
    let crossSectionMove = placementRPC.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    if crossSectionMove["kind"] as? String != "overlay_move" || crossSectionMove["start_frame"] as? Int != 24 { failures.append("default section fit restricted a later manual move") }

    placement.brollSections = [ScriptSection(id: "a", title: "Alpha", headingIndex: 0, spanIds: [0],
        spokenRanges: [SpokenRange(startFrame: 0, endFrame: 30), SpokenRange(startFrame: 30, endFrame: 60)], slots: a.slots)]
    let wholeSection = placement.overlayPlacementProposal(mediaID: base.media[0].id, atSeconds: 0.5)
    if wholeSection?.durationFrames != 45 { failures.append("multi-clip section proposal stops at the first retained clip") }
    placement.placeOverlay(mediaID: base.media[0].id, atSeconds: 0.5)
    try await until { placementRPC.parameters.filter { $0.0 == "edits.apply" }.count == 3 && placement.brollMutationCount == 0 }
    let sectionOp = placementRPC.parameters.last { $0.0 == "edits.apply" }!.1["op"] as! [String: Any]
    if (sectionOp["clip"] as? [String: Any])?["duration_frames"] as? Int != 45 { failures.append("actual placement differs from whole-section proposal") }

    placement.teardown()

    let gapRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let gap = try model(gapRPC)
    gap.selectOverlay(base.timeline.overlays[0])
    gap.playheadS = 0.1
    gap.selectClipAtPlayhead()
    if !gap.selection.isEmpty || !gap.brollOverlaySelection.isEmpty { failures.append("D in V2 gap selected a V1 clip") }
    gap.splitAtPlayhead(); gap.nudgeSelectedEdge(frames: 1)
    try await Task.sleep(nanoseconds: 100_000_000)
    if gapRPC.requests.contains("edits.apply") { failures.append("empty V2 gap routes split or arrows to V1") }
    gap.playheadS = base.timeline.overlays[0].timelineStart.seconds
    gap.selectClipAtPlayhead()
    if gap.brollOverlaySelection != [base.timeline.overlays[0].id] { failures.append("D lost V2 lane after gap") }
    gap.teardown()

    let dropRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let dropModel = try model(dropRPC)
    let nextRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let gate = SetupProviderGate()
    let provider = NSItemProvider()
    provider.registerDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier, visibility: .all) { completion in
        Task { @MainActor in gate.completion = completion }
        return nil
    }
    let drop = Task { await dropModel.inspectProjectMediaDrop([provider]) }
    try await until { gate.completion != nil }
    dropModel.engine = EngineClient(requestHandler: { method, params in try await nextRPC.call(method, params) })
    gate.completion?(root.appendingPathComponent("screen.mp4").dataRepresentation, nil)
    await drop.value
    try await Task.sleep(nanoseconds: 100_000_000)
    if nextRPC.requests.contains("media.add") { failures.append("held editor provider imports into replacement project") }
    dropModel.teardown()

    let settingsRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    settingsRPC.settingsURL = root.appendingPathComponent("cancelled-fill-settings.json")
    let settings = try model(settingsRPC)
    settings.brollPreparationInFlight = true
    settings.brollNotes = "Persist after queued cancellation"; settings.brollSelection = ["b"]
    settings.saveBrollSettings(); settings.runBroll(); settings.cancelBroll()
    settings.brollPreparationInFlight = false
    try await Task.sleep(nanoseconds: 550_000_000)
    let reopened = try await settings.engine!.call("broll.settings.get", as: BrollSettings.self)
    if reopened.notes != "Persist after queued cancellation" || reopened.selectedSectionIds != ["b"] { failures.append("queued cancellation loses persisted settings on reopen") }
    if settingsRPC.requests.contains("broll.run") { failures.append("cancelled queued fill ran") }
    settings.teardown()

    let manual = OverlayClip(clipId: "manual", assetId: "rotated", sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 15, den: 30), timelineStart: Rational(num: 0, den: 30), duration: Rational(num: 15, den: 30), speed: 1, ownerSectionId: nil, runId: nil)
    let generated = OverlayClip(clipId: "generated", assetId: "rotated", sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 30, den: 30), timelineStart: Rational(num: 15, den: 30), duration: Rational(num: 15, den: 30), speed: 2, ownerSectionId: "a", runId: "run")
    let panelRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let panel = try model(panelRPC)
    panel.timeline = Timeline(timebase: 30, segments: base.timeline.segments, assets: base.timeline.assets, sequenceFormat: base.timeline.sequenceFormat, overlays: [manual,generated])
    panel.brollResult = BrollRunResult(runId: "run", revision: 1, results: [BrollSectionResult(sectionId: "a", draft: .null, clips: [.object(["speed": .number(2)])], emphasisWarning: "RuntimeError: provider failed", droppedEffects: 1, stoppedEarly: "ProviderError: You've hit your 5-hour limit"),
                                                                            BrollSectionResult(sectionId: "b", draft: .null, clips: [], error: "ProviderError: You've hit your 5-hour limit")])
    let panelHost = BrollNativeFixture(CoverageSheet().environmentObject(panel), width: 560, height: 760)
    try await Task.sleep(nanoseconds: 100_000_000)
    let panelText = panelHost.texts()
    if !panelText.contains(where: { $0.contains("placed by hand") }) { failures.append("fill panel omits current manual clip count") }
    if !panelText.contains(where: { $0.contains("2×") }) { failures.append("fill panel omits result speed summary") }
    if !panelHost.texts(in: "broll-section-a").contains("Effects incomplete") || !panelText.contains("Effects incomplete in 1 section; validated effects are kept.") { failures.append("fill panel omits the emphasis warning") }
    if !panelHost.texts(in: "broll-section-a").contains("1 effect dropped") || !panelText.contains(where: { $0.hasPrefix("1 effect dropped to keep") }) { failures.append("fill panel omits the dropped effect count") }
    if !panelHost.texts(in: "broll-section-b").contains("Failed") || panelHost.texts(in: "broll-section-b").contains("No match") || !panelText.contains("1 section failed.") { failures.append("fill panel hides the failed section") }
    if !panelHost.texts(in: "broll-section-a").contains("Stopped early") || !panelText.contains("1 section stopped early and kept a partial result.") || !panelText.contains("Retry 2 sections") { failures.append("fill panel hides the section that stopped early or the retry") }
    let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase
    var panelResponse = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var panelTimeline = panelResponse["timeline"] as! [String: Any]
    var panelOverlays = try JSONSerialization.jsonObject(with: encoder.encode([manual,generated])) as! [[String: Any]]
    panelOverlays[0]["timeline_start"] = ["num": 38, "den": 30]
    panelTimeline["overlays"] = panelOverlays; panelResponse["timeline"] = panelTimeline
    panelResponse["sections"] = try JSONSerialization.jsonObject(with: encoder.encode([a,b]))
    panelResponse["log"] = [["id": 1, "kind": "broll_replace", "status": "applied", "note": "", "run_id": "run", "section_ids": ["a"], "results": [["section_id": "a", "draft": NSNull(), "clips": [panelOverlays[1]]]]]]
    panelRPC.reply = try JSONSerialization.data(withJSONObject: panelResponse)
    panel.moveOverlay(manual, to: 1.25)
    try await until { panelRPC.requests.contains("edits.apply") && panel.brollMutationCount == 0 }
    try await Task.sleep(nanoseconds: 100_000_000)
    if panelHost.texts(in: "broll-section-a").contains(where: { $0.contains("placed by hand") }) || !panelHost.texts(in: "broll-section-b").contains(where: { $0.contains("1 clip placed by hand") }) { failures.append("manual counts do not follow absolute move across sections") }
    panelOverlays[1]["duration"] = ["num": 20, "den": 30]; panelOverlays[1]["speed"] = 1.5
    panelTimeline["overlays"] = panelOverlays; panelResponse["timeline"] = panelTimeline
    panelRPC.reply = try JSONSerialization.data(withJSONObject: panelResponse)
    panel.setOverlaySpeed(generated, speed: 1.5)
    try await until { panelRPC.parameters.filter { $0.0 == "edits.apply" }.count == 2 && panel.brollMutationCount == 0 }
    try await Task.sleep(nanoseconds: 100_000_000)
    let changedSpeeds = panelHost.texts(in: "broll-section-a")
    if !changedSpeeds.contains(where: { $0.contains("1.5×") }) || changedSpeeds.contains(where: { $0.contains("2×") }) { failures.append("speed summary stays on stale run-result speed") }
    panelHost.close(); panel.teardown()

    let sectionRetryRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let sectionRetry = try model(sectionRetryRPC)
    sectionRetry.brollBusy = true; sectionRetry.brollRunningSectionIDs = ["a", "b"]
    sectionRetry.brollProgress = ["a": BrollProgress(sectionId: "a", phase: "validated", text: nil, clipCount: 1),
                                  "b": BrollProgress(sectionId: "b", phase: "failed", text: "ProviderError: You've hit your 5-hour limit")]
    let sectionRetryHost = BrollNativeFixture(CoverageSheet().environmentObject(sectionRetry), width: 560, height: 760)
    try await Task.sleep(nanoseconds: 100_000_000)
    let runRowHost = BrollNativeFixture(MediaBinView().environmentObject(sectionRetry), width: 320, height: 760)
    if !sectionRetryHost.texts(in: "broll-section-b").contains("Failed")
        || !runRowHost.texts().contains(where: { $0.contains("2 of 2 sections done") }) {
        failures.append("coverage sheet or media row keeps a failed section spinning")
    }
    runRowHost.close()
    sectionRetry.brollBusy = false; sectionRetry.brollProgress = [:]; sectionRetry.brollRunningSectionIDs = []
    sectionRetry.brollResult = BrollRunResult(runId: "run", revision: 1, results: [
        BrollSectionResult(sectionId: "a", draft: .null, clips: [.object([:])], stoppedEarly: "ProviderError: You've hit your 5-hour limit"),
        BrollSectionResult(sectionId: "b", draft: .null, clips: [], error: "ProviderError: You've hit your 5-hour limit")])
    try await Task.sleep(nanoseconds: 100_000_000)
    if !sectionRetryHost.press("Retry 2 sections") { failures.append("fill panel cannot retry the failed sections") }
    try await until { sectionRetryRPC.requests.contains("broll.run") && !sectionRetry.brollBusy }
    if sectionRetryRPC.parameters.first(where: { $0.0 == "broll.run" })?.1["section_ids"] as? [String] != ["a", "b"] || sectionRetry.brollSelection != ["a"] { failures.append("retry does not run exactly the failed and stopped sections") }
    sectionRetryHost.close(); sectionRetry.teardown()

    let clipRPC = BrollStubRPC(reply: reply, heldMethod: "never")
    let clipPanel = try model(clipRPC)
    let fragment = OverlayClip(clipId: "generated~4:left", assetId: "rotated", sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 30, den: 30), timelineStart: Rational(num: 15, den: 30), duration: Rational(num: 15, den: 30), speed: 2, ownerSectionId: "a", runId: "run", talkingHead: false)
    clipPanel.brollResult = BrollRunResult(runId: "run", revision: 1, results: [BrollSectionResult(sectionId: "a", draft: .null, clips: [.object(["clip_id": .string("generated"), "talking_head": .bool(false)])])])
    if !clipPanel.talkingHeadOffByFill(fragment) || clipPanel.talkingHeadOffByFill(manual) { failures.append("clip panel misattributes who turned the talking head off") }
    func clipTimeline() { clipPanel.timeline = Timeline(timebase: 30, segments: base.timeline.segments, assets: base.timeline.assets, sequenceFormat: base.timeline.sequenceFormat, overlays: [manual, generated]) }
    clipTimeline()
    let requestsBefore = clipRPC.requests.count
    clipPanel.openClipPanel(generated)
    let overlayOpened = clipPanel.sidePanel == .clip && clipPanel.brollOverlaySelection == ["generated"]
    let talkingHead = base.timeline.segments[0]
    clipPanel.sidePanel = nil; clipPanel.openClipPanel(talkingHead)
    let segmentOpened = clipPanel.sidePanel == .clip && clipPanel.selection == [talkingHead.segId] && clipPanel.brollOverlaySelection.isEmpty
    try await Task.sleep(nanoseconds: 100_000_000)
    if !overlayOpened || !segmentOpened || clipRPC.requests.count != requestsBefore { failures.append("double-click does not open the Clip panel for exactly that clip, or it edits the timeline") }
    clipPanel.selectOverlay(generated)
    clipPanel.selectAdjacentClip(-1)
    let previous = clipPanel.brollOverlaySelection
    clipPanel.selectAdjacentClip(-1)
    if previous != ["manual"] || clipPanel.brollOverlaySelection != ["manual"] { failures.append("clip panel previous-clip does not walk the lane and stop at its start") }
    clipPanel.clearSelection(); clipPanel.brollOverlayLaneActive = true; clipPanel.playheadS = 0.6
    clipPanel.selectAdjacentClip(1)
    if clipPanel.brollOverlaySelection != ["generated"] { failures.append("clip panel next-clip does nothing with no clip selected") }
    let steps = [AppModel.steppedSpeed(91.0 / 73, sourceFrames: 91, frames: 73, by: 1), AppModel.steppedSpeed(91.0 / 73, sourceFrames: 91, frames: 73, by: -1),
                 AppModel.steppedSpeed(0.25, sourceFrames: 30, frames: 120, by: -1), AppModel.steppedSpeed(2, sourceFrames: 30, frames: 15, by: 1)]
    if steps != [1.5, 1.0, nil, 2.25] { failures.append("clip panel speed steps get stuck or overshoot: \(steps)") }
    let left = OverlayClip(clipId: "left", assetId: "rotated", sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 15, den: 30), timelineStart: Rational(num: 0, den: 30), duration: Rational(num: 15, den: 30), speed: 1, ownerSectionId: nil, runId: nil)
    var right = OverlayClip(clipId: "right", assetId: "rotated", sourceIn: Rational(num: 15, den: 30), sourceOut: Rational(num: 30, den: 30), timelineStart: Rational(num: 15, den: 30), duration: Rational(num: 15, den: 30), speed: 1, ownerSectionId: nil, runId: nil)
    clipPanel.timeline = Timeline(timebase: 30, segments: base.timeline.segments, assets: base.timeline.assets, sequenceFormat: base.timeline.sequenceFormat, overlays: [left, right])
    let mergeable = clipPanel.canMergeOverlay(left)
    right.opacity = 0.5
    clipPanel.timeline = Timeline(timebase: 30, segments: base.timeline.segments, assets: base.timeline.assets, sequenceFormat: base.timeline.sequenceFormat, overlays: [left, right])
    if !mergeable || clipPanel.canMergeOverlay(left) { failures.append("clip panel offers Merge across different clip settings") }
    clipTimeline(); clipPanel.selectOverlay(generated)
    let clipHost = BrollNativeFixture(ClipInspector().environmentObject(clipPanel), width: 380, height: 900)
    try await Task.sleep(nanoseconds: 100_000_000)
    if !clipHost.press("Faster by 0.25×") { failures.append("clip panel speed stepper is not pressable") }
    try await until { clipRPC.parameters.contains { $0.0 == "edits.apply" } && clipPanel.brollMutationCount == 0 }
    clipTimeline(); clipPanel.selectOverlay(generated)
    clipPanel.timeline?.overlays[1].kind = "motion_graphics"
    if clipPanel.editSelectedOverlay(key: "t") { throw AppError("clip panel T shortcut toggled the talking head on a motion-graphics clip") }
    clipTimeline()
    if clipPanel.editSelectedOverlay(key: "v") { failures.append("removed V shortcut still changes clip visibility") }
    if !clipHost.press("Visible") { throw AppError("clip panel Visible switch is not pressable") }
    try await until { clipRPC.parameters.filter { $0.0 == "edits.apply" }.count == 2 && clipPanel.brollMutationCount == 0 }
    let sent = clipRPC.parameters.filter { $0.0 == "edits.apply" }.compactMap { $0.1["op"] as? [String: Any] }
    if sent.first?["kind"] as? String != "overlay_speed" || sent.first?["speed"] as? Double != 2.25 { failures.append("clip panel stepper did not send the next quarter speed: \(sent.first ?? [:])") }
    if sent.last?["kind"] as? String != "overlay_props" || sent.last?["visible"] as? Bool != false || sent.last?["clip_id"] as? String != "generated" { failures.append("clip panel Visible switch did not hide the clip: \(sent.last ?? [:])") }
    clipPanel.editOverlayEffect(generated, effectId: "z1", ["enabled": false])
    try await until { clipRPC.parameters.filter { $0.0 == "edits.apply" }.count == 3 && clipPanel.brollMutationCount == 0 }
    let effectOp = clipRPC.parameters.filter { $0.0 == "edits.apply" }.compactMap { $0.1["op"] as? [String: Any] }.last
    if effectOp?["kind"] as? String != "overlay_effect" || effectOp?["clip_id"] as? String != "generated" || effectOp?["effect_id"] as? String != "z1" || effectOp?["enabled"] as? Bool != false { failures.append("effect toggle did not send overlay_effect: \(effectOp ?? [:])") }
    var zoomed = generated
    let fit = EffectTransform(scale: 1, centerX: 80, centerY: 45), hold = EffectTransform(scale: 2, centerX: 160, centerY: 90)
    zoomed.effects = [OverlayEffect(id: "z1", kind: "zoom", inS: 0.1, outS: 0.6, rect: [0, 0, 0.5, 0.5], enabled: true, staysIn: true),
                      OverlayEffect(id: "z2", kind: "zoom", inS: 0.3, outS: 0.8, rect: [0.5, 0, 0.5, 0.5], enabled: true, staysIn: false),
                      OverlayEffect(id: "h1", kind: "highlight", inS: 0.2, outS: 0.4, rect: [0.1, 0.1, 0.2, 0.1], enabled: true, staysIn: nil),
                      OverlayEffect(id: "h2", kind: "highlight", inS: 5, outS: 6, rect: [0.1, 0.1, 0.2, 0.1], enabled: false, staysIn: nil)]
    zoomed.effectPlan = EffectPlan(conform: fit, zooms: [ZoomPlan(effectId: "z1", status: "applied", rect: [0, 0, 0.5, 0.5], amount: 2, hold: hold, startS: 0.55, inEndS: 0.75, outStartS: 1, endS: 1),
                                                         ZoomPlan(effectId: "z2", status: "skipped", rect: [0.5, 0, 0.5, 0.5], amount: 2, hold: hold, startS: 0.65, inEndS: 0.75, outStartS: 0.85, endS: 0.9)],
                                   highlights: [HighlightPlan(effectId: "h1", status: "shown", startS: 0.6, endS: 0.7, fadeInS: 0.03, fadeOutS: 0.03, zoomId: "z1", transform: hold, frameRect: [16, 9, 32, 9],
                                                              glow: [[0.6, 0], [0.63, 1], [0.67, 1], [0.7, 0]])])
    clipPanel.timeline = Timeline(timebase: 30, segments: base.timeline.segments, assets: base.timeline.assets, sequenceFormat: base.timeline.sequenceFormat, overlays: [manual, zoomed])
    clipPanel.selectOverlay(zoomed)
    try await Task.sleep(nanoseconds: 100_000_000)
    let effectTexts = clipHost.texts()
    if effectTexts.filter({ $0.contains("Hidden by an earlier zoom") }).count != 1 || !effectTexts.contains(where: { $0.contains("Outside the clip") })
        || !effectTexts.contains("Zoom 2×") || !effectTexts.contains(where: { $0.hasPrefix("0:00.6 – 0:00.7") }) { failures.append("clip panel does not list effects with their amount, time, hidden zoom and out-of-clip state: \(effectTexts)") }
    if !clipHost.press("Remove highlight") { failures.append("clip panel effect remove is not pressable") }
    try await until { clipRPC.parameters.filter { $0.0 == "edits.apply" }.count == 4 && clipPanel.brollMutationCount == 0 }
    let removeOp = clipRPC.parameters.filter { $0.0 == "edits.apply" }.compactMap { $0.1["op"] as? [String: Any] }.last
    if removeOp?["kind"] as? String != "overlay_effect" || removeOp?["effect_id"] as? String != "h1" || removeOp?["remove"] as? Bool != true { failures.append("effect remove did not send overlay_effect remove: \(removeOp ?? [:])") }
    clipHost.close(); clipPanel.teardown()

    var object = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    let original = (object["media"] as! [[String: Any]])[0]
    var entries: [[String: Any]] = []
    for index in 0...1 {
        var entry = original; var asset = entry["asset"] as! [String: Any]
        asset["id"] = index == 0 ? "failed-asset" : "cached-asset"; asset["filename"] = index == 0 ? "failed.mp4" : "cached.mp4"
        asset["has_audio"] = true; asset["audio_channels"] = 2
        entry["asset"] = asset; entry["id"] = index == 0 ? "failed" : "cached"
        entry["readiness"] = index == 0 ? "failed" : "ready"; entry["error"] = index == 0 ? "Fixture transcription failure" : NSNull()
        entries.append(entry)
    }
    object["media"] = entries
    let retryRPC = BrollStubRPC(reply: try JSONSerialization.data(withJSONObject: object), heldMethod: "never")
    retryRPC.preparedMedia = entries
    let retry = try model(retryRPC); retry.mediaEntries = try decoder.decode(EditResult.self, from: retryRPC.reply).media
    let cached = retry.mediaEntries[1]
    let retryHost = BrollNativeFixture(MediaBinView().environmentObject(retry), width: 250, height: 900)
    try await Task.sleep(nanoseconds: 100_000_000)
    let binLabels = retryHost.texts()
    if !["Add", "Motion graphics actions", "Set Up Motion Graphics"].allSatisfy(binLabels.contains) { failures.append("media bin lost a button label: \(binLabels)") }
    retry.brollBusy = true
    try await Task.sleep(nanoseconds: 50_000_000)
    if retryHost.press("Retry failed.mp4") { failures.append("Retry active during fill") }
    retry.brollBusy = false
    try await Task.sleep(nanoseconds: 50_000_000)
    if !retryHost.press("Retry failed.mp4") { failures.append("failed source has no explicit Retry action") }
    else {
        try await until { retry.mediaEntries[0].readiness == "ready" && retry.brollScheduler == nil }
        let prepared = retryRPC.parameters.filter { $0.0 == "media.prepare" }
        if prepared.count != 1 || prepared[0].1["media_ids"] as? [String] != ["failed"] || retry.mediaEntries[1] != cached { failures.append("Retry changed successful cache/source state") }
    }
    retry.mediaEntries[0].readiness = "failed"; retry.mediaEntries[0].error = "Fixture repeat failure"
    retry.brollPreparationInFlight = true
    try await Task.sleep(nanoseconds: 100_000_000)
    if !retryHost.press("Retry failed.mp4") { failures.append("failed source cannot queue explicit retry") }
    retry.hideProjectMedia("failed")
    try await until { retry.brollMutationCount > 0 }
    retry.brollPreparationInFlight = false
    try await until { !retry.mediaEntries.contains { $0.id == "failed" } && retry.brollMutationCount == 0 && retry.brollScheduler == nil }
    if retryRPC.parameters.filter({ $0.0 == "media.prepare" }).count != 1 || retry.canRetryProjectMedia("failed") || !retry.brollRetryMediaIDs.isEmpty { failures.append("removed source retains or runs queued Retry") }
    retry.capabilities = ["motion_graphics_brief": "Add a script first"]
    try await Task.sleep(nanoseconds: 50_000_000)
    func graphicsItem(_ title: String) -> GraphicsMenuItem? { retry.graphicsMenuItems.flatMap { $0 }.first { $0.title == title } }
    if graphicsItem("Write brief only")?.blocker == nil || retryRPC.requests.contains("motion_graphics.brief") { failures.append("brief item is open without a script") }
    retry.capabilities = [:]
    try await Task.sleep(nanoseconds: 50_000_000)
    if let item = graphicsItem("Write brief only"), item.blocker == nil {
        item.run()
        try await until { retry.errorMessage?.hasPrefix("Could not write the motion-graphics brief") == true }
        if retryRPC.requests.filter({ $0 == "motion_graphics.brief" }).count != 1 { failures.append("brief item did not send one motion_graphics.brief request") }
    } else {
        failures.append("brief item is blocked with a script")
    }
    retry.capabilities = ["import_motion_graphics": "Add talking-head takes first"]
    try await Task.sleep(nanoseconds: 50_000_000)
    if graphicsItem("Import motion graphics…")?.blocker != "Add talking-head takes first" { failures.append("Import Motion Graphics is enabled without takes or hides the engine's reason") }
    retry.capabilities = [:]
    try await Task.sleep(nanoseconds: 50_000_000)
    if graphicsItem("Import motion graphics…")?.blocker != nil { failures.append("Import Motion Graphics stays disabled once the engine allows it") }
    retry.capabilities = ["import_motion_graphics": "Add talking-head takes first"]
    retry.liveGraphics.adopt(state: try graphicsListState(published: nil, scenes: [], problems: [("brief", "Add a script first")]))
    try await Task.sleep(nanoseconds: 100_000_000)
    let graphicsTexts = retryHost.texts()
    if !graphicsTexts.contains("Add a script first") || graphicsTexts.contains("Add talking-head takes first") {
        failures.append("the graphics list shows two next steps instead of one: \(graphicsTexts.filter { $0.hasPrefix("Add ") })")
    }
    retry.liveGraphics.adopt(state: nil); retry.capabilities = [:]
    retryHost.close(); retry.teardown()

    entries[0]["readiness"] = "pending"; entries[0]["error"] = NSNull(); entries[0]["available"] = false
    let awayRPC = BrollStubRPC(reply: reply, heldMethod: "shorts.create")
    awayRPC.preparedMedia = entries
    let away = try model(awayRPC)
    away.mediaEntries = try decoder.decode(BrollMediaReply.self, from: JSONSerialization.data(withJSONObject: ["media": entries])).media
    let missingLine = "\(away.mediaEntries[0].asset.filename) is missing"
    away.openWarnings = ["Media source is missing: \(away.mediaEntries[0].asset.path)", "Unrelated fixture warning"]
    _ = away.liveGraphics
    let asked = { awayRPC.requests.filter { $0 == "media.list" }.count }
    func comeBack() async throws {
        NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(nanoseconds: 50_000_000)
    }
    if Set(away.playerWarnings) != [missingLine, "Unrelated fixture warning"] || away.playerWarnings.count != 2 { failures.append("a missing file is not listed once: \(away.playerWarnings)") }
    entries[0]["available"] = true; awayRPC.preparedMedia = entries
    away.aiBusy = true
    try await comeBack()
    away.aiBusy = false
    let building = Task { await away.shortsBuilder.run(["fixture"], steps: away) }
    try await until { awayRPC.held != nil }
    try await comeBack()
    awayRPC.release(); await building.value
    if asked() != 0 { failures.append("coming back asked for the media list during a run") }
    try await comeBack()
    try? await until { away.mediaEntries[0].readiness == "ready" && away.brollScheduler == nil }
    if !away.mediaEntries[0].available { failures.append("a returned file still counts as missing") }
    if away.playerWarnings != ["Unrelated fixture warning"] { failures.append("the warning menu is wrong after the file returned: \(away.playerWarnings)") }
    if awayRPC.parameters.filter({ $0.0 == "media.prepare" }).compactMap({ $0.1["media_ids"] as? [String] }) != [["failed"]] { failures.append("a returned screencast was not prepared once") }
    let askedBefore = asked()
    try await comeBack()
    if asked() != askedBefore { failures.append("coming back asked for the media list with nothing missing") }
    entries[0]["available"] = false
    away.mediaEntries = try decoder.decode(BrollMediaReply.self, from: JSONSerialization.data(withJSONObject: ["media": entries])).media
    awayRPC.reply = Data(); awayRPC.preparedMedia = nil
    try await comeBack()
    if asked() != askedBefore + 1 || away.errorMessage != nil { failures.append("a failed recheck was skipped or shown: \(away.errorMessage ?? "no error")") }
    away.teardown()
    guard failures.isEmpty else { throw AppError(failures.joined(separator: "; ")) }

    var warnedReply = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    warnedReply["broll"] = ["emphasis_warning": "fixture zooms failed"]
    let jobRPC = BrollStubRPC(reply: try JSONSerialization.data(withJSONObject: warnedReply), heldMethod: "never")
    let jobs = try model(jobRPC)
    jobs.aiEditMode = true
    func stays(_ job: String, _ text: String) async throws {
        try? await until { jobs.errorMessage?.contains(text) == true && !jobs.brollBusy && !jobs.coveragePlanning && !jobs.aiBusy }
        if jobs.toast?.kind != .error || jobs.toast?.sticky != true || jobs.errorMessage?.contains(text) != true {
            failures.append("the failure of \(job) does not stay: \(jobs.errorMessage ?? "no error"), sticky \(jobs.toast?.sticky ?? false)")
        }
    }
    let edit: [String: Any] = ["kind": "mark", "span_id": 1, "mark": "keep"]
    jobs.runBroll()
    try await stays("zooms after a Fill", "fixture zooms failed")
    jobRPC.failing = ["broll.run", "plan.coverage", "ai.run", "camera.run"]
    jobs.mediaEntries[0].readiness = "ready"; jobs.brollSections = [a, b]; jobs.brollSelection = ["a"]
    jobs.runBroll()
    if jobs.toast != nil { failures.append("a new Fill keeps the old failure") }
    try await stays("a Fill", "fixture broll.run failed")
    jobs.planCoverage()
    if jobs.toast != nil { failures.append("a new plan keeps the old failure") }
    try await stays("Plan Coverage", "fixture plan.coverage failed")
    jobs.runAI()
    try await stays("an AI edit", "fixture ai.run failed")
    _ = await jobs.frameShort(CameraRequest(sequence: MainSequence.id, fillRunID: "fixture", revision: 0), on: jobs.engine!)
    try await stays("the camera", "fixture camera.run failed")
    _ = await jobs.sendEdit(edit)
    try await stays("the camera after a small edit", "fixture camera.run failed")
    jobRPC.failing = ["edits.apply"]
    _ = await jobs.sendEdit(edit)
    if jobs.toast?.kind != .error || jobs.toast?.sticky != false { failures.append("a failed small edit has no toast that closes by itself") }
    jobRPC.failing = []
    _ = await jobs.sendEdit(edit)
    if jobs.toast != nil || jobs.errorMessage != nil { failures.append("a good edit keeps the error of the edit before it") }
    jobRPC.failing = ["camera.run"]
    let closed = jobs.engine!
    jobs.teardown()
    let framed = await jobs.frameShort(CameraRequest(sequence: MainSequence.id, fillRunID: "fixture", revision: 0), on: closed)
    if framed.ok || jobs.errorMessage != nil { failures.append("the camera of a closed project shows its failure: \(jobs.errorMessage ?? "no error")") }

    let dyingRPC = BrollStubRPC(reply: reply, heldMethod: "broll.run")
    let dying = try model(dyingRPC)
    dying.runBroll()
    try await until { dyingRPC.held != nil }
    dying.engine?.onExit(31)
    dyingRPC.held?.resume(throwing: AppError("fixture engine died")); dyingRPC.held = nil
    try await until { !dying.brollBusy && dying.brollScheduler == nil }
    if dying.errorMessage != "The editing engine stopped: Open the project again to go on." || dying.toast?.sticky != true { failures.append("an engine that died during a Fill leaves no lasting message: \(dying.errorMessage ?? "no error")") }
    dying.teardown()
    guard failures.isEmpty else { throw AppError(failures.joined(separator: "; ")) }
    let cueModel = try model(BrollStubRPC(reply: reply, heldMethod: "never"))
    cueModel.transcriptCues = [TranscriptCue(id: "fallback", segId: "main", assetId: "main", startMs: 0, endMs: 1000,
        sourceStart: 0, sourceEnd: 1, text: "Retained cue without detailed words")]
    cueModel.seek(toSeconds: 0.5)
    let cueHost = BrollNativeFixture(TranscriptPanel(original: false).environmentObject(cueModel), width: 800, height: 200)
    try await Task.sleep(nanoseconds: 100_000_000)
    if try !cueHost.rasterTexts().contains(where: { $0.contains("Retained cue without detailed words") }) {
        throw AppError("active cue loses narration when detailed word records are absent")
    }
    cueHost.close(); cueModel.teardown()
    print("broll review fixes passed: section-fit routing, cancelled settings reopen, native counts/speeds and targeted Retry")
}

@MainActor
private func happens(_ condition: @MainActor () -> Bool) async throws -> Bool {
    let deadline = Date().addingTimeInterval(3)
    while !condition(), Date() < deadline { try await Task.sleep(nanoseconds: 5_000_000) }
    return condition()
}

@MainActor
private func checkEditsDuringJobs(reply: Data) async throws {
    var failures: [String] = []
    func pause(_ seconds: Double) async throws { try await Task.sleep(nanoseconds: UInt64(seconds * 1e9)) }
    func expect(_ condition: Bool, _ failure: String) { if !condition { failures.append(failure) } }
    func model(_ rpc: BrollStubRPC, readiness: String) -> AppModel {
        let model = AppModel()
        model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.phase = .review
        model.mediaEntries = [sampleScreencast("media-screen", readiness)]
        return model
    }
    var object = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var row = (object["media"] as! [[String: Any]])[0]
    row["readiness"] = "transcribing"
    object["media"] = [row]
    let midTranscription = try JSONSerialization.data(withJSONObject: object)
    row["readiness"] = "ready"
    let trim: [String: Any] = ["kind": "mark", "span_id": 1, "mark": "keep"]
    let cue = TranscriptCue(id: "fixture", segId: "fixture", assetId: "fixture", startMs: 0, endMs: 1000,
                            sourceStart: 0, sourceEnd: 1, text: "Fixture")

    let preparing = BrollStubRPC(reply: midTranscription, heldMethod: "media.prepare")
    preparing.preparedMedia = [row]
    let editor = model(preparing, readiness: "pending")
    editor.scheduleBrollWork()
    guard try await happens({ preparing.held != nil }) else { throw AppError("the scheduler did not start the transcription") }
    let edits: [(String, () -> Void)] = [
        ("edits.apply", { Task { await editor.sendEdit(trim) } }),
        ("transcript.correct", { Task { _ = await editor.correctCue(cue, text: "Corrected") } }),
        ("edits.undo", { editor.canUndo = true; editor.undo() }),
        ("edits.redo", { editor.canRedo = true; editor.redo() }),
        ("edits.undo_steps", {
            editor.canUndo = true
            editor.undoChatAnswer([ChatEdit(["kind": "timeline", "op_id": 1, "summary": "Fixture",
                                             "revision_after": editor.editRevision])!])
        }),
    ]
    for (method, send) in edits {
        send()
        let sent = try await happens { preparing.requests.contains(method) }
        expect(sent && preparing.held != nil, "\(method) waited for the transcription")
    }
    let settled = try await happens { editor.brollMutationCount == 0 }
    expect(settled, "an edit did not finish during the transcription")
    editor.toast = nil
    editor.setScreencastEnabled("media-screen", false)
    let before = preparing.requests.filter { $0 == "edits.apply" }.count
    let switchedEdit = Task { await editor.sendEdit(trim) }
    let passed = try await happens { preparing.requests.filter { $0 == "edits.apply" }.count == before + 1 }
    expect(passed && !editor.mediaSwitchPending.isEmpty, "an edit waited for a pending media switch during the transcription")
    editor.hideProjectMedia("media-screen")
    try await pause(0.8)
    expect(!preparing.requests.contains("media.enable") && !preparing.requests.contains("media.hide"),
           "a media change did not wait for the transcription")
    expect(editor.toast == nil, "a media change shows the message for waiting edits: \(editor.toast?.title ?? "")")
    preparing.release()
    let changed = try await happens { preparing.requests.contains("media.enable") && preparing.requests.contains("media.hide") }
    expect(changed, "a media change was lost after the transcription")
    _ = await switchedEdit.value
    editor.teardown()

    let finding = BrollStubRPC(reply: reply, heldMethod: "shorts.find")
    let waiting = model(finding, readiness: "ready")
    for (hold, title) in [(0.05, nil), (0.8, "Waiting for Find shorts")] as [(Double, String?)] {
        finding.released = false
        finding.requests = []
        let job = Task { _ = try? await waiting.engine?.call("shorts.find") }
        guard try await happens({ finding.held != nil }) else { throw AppError("Find shorts did not start") }
        let edit = Task { await waiting.sendEdit(trim) }
        try await pause(hold)
        expect(!finding.requests.contains("edits.apply"), "an edit went ahead of Find shorts")
        finding.release()
        await job.value
        let result = await edit.value
        expect(result != nil && finding.requests.contains("edits.apply"), "an edit was lost after Find shorts")
        try await pause(0.5)
        expect(waiting.toast?.title == title && waiting.toast?.detail == title.map { _ in "Your edit goes in when it is done." },
               "after a \(hold) s wait the message is \(waiting.toast?.title ?? "none")")
    }
    waiting.teardown()

    let ending = BrollStubRPC(reply: midTranscription, heldMethod: "never")
    ending.preparedMedia = [row]
    let late = model(ending, readiness: "pending")
    late.scheduleBrollWork()
    guard try await happens({ late.mediaEntries.first?.readiness == "ready" && late.brollScheduler == nil }) else {
        throw AppError("the transcription did not finish")
    }
    let lists = ending.requests.filter { $0 == "media.list" }.count
    await late.sendEdit(trim)
    let healed = try await happens { late.mediaEntries.first?.readiness == "ready" }
    expect(healed, "a late edit reply left the row at \(late.mediaEntries.first?.readiness ?? "none")")
    try await pause(0.3)
    expect(ending.requests.filter { $0 == "media.list" }.count == lists + 1, "a late edit reply did not refresh the bin once")
    late.teardown()

    guard failures.isEmpty else { throw AppError(failures.joined(separator: "; ")) }
    print("edits during jobs passed: owner edits skip the transcription wait, other jobs are named, a late reply heals the row")
}

private final class SettingsRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var notes: [String] = []
    private var cancelled = false
    private let jobRuns: Bool

    init(jobRuns: Bool = false) { self.jobRuns = jobRuns }

    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        lock.lock()
        defer { lock.unlock() }
        if method == "cancel" { cancelled = true; return Data("{}".utf8) }
        guard method == "broll.settings.save" else { throw AppError("fixture engine refuses \(method)") }
        if jobRuns, !cancelled { throw RpcError(code: RpcError.busy, message: "Export is running. Wait for it to finish.") }
        notes.append(params?["notes"] as? String ?? "none")
        return Data("{}".utf8)
    }

    var saved: [String] {
        lock.lock()
        defer { lock.unlock() }
        return notes
    }

    var jobCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }
}

@MainActor
private func checkCoverageSettingsSurvive(root: URL, reply: Data) async throws {
    var failures: [String] = []
    func expect(_ condition: Bool, _ failure: String) { if !condition { failures.append(failure) } }
    let result = try EngineClient.decoder().decode(EditResult.self, from: reply)
    var row = ((try JSONSerialization.jsonObject(with: reply) as! [String: Any])["media"] as! [[String: Any]])[0]
    row["asset"] = (row["asset"] as! [String: Any]).merging(["has_audio": true]) { $1 }
    row["readiness"] = "pending"
    let section = { (id: String) in ScriptSection(id: id, title: id, headingIndex: 0, spanIds: [], spokenRanges: [], slots: []) }
    func transcribing() async throws -> (AppModel, BrollStubRPC) {
        let rpc = BrollStubRPC(reply: reply, heldMethod: "media.prepare")
        rpc.preparedMedia = ["one", "two"].map { row.merging(["id": $0]) { $1 } }
        let model = AppModel()
        model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.phase = .review
        model.timeline = result.timeline
        model.mediaEntries = [sampleScreencast("one", "pending"), sampleScreencast("two", "pending")]
        model.brollSections = [section("a"), section("b")]
        model.brollSelection = ["a", "b"]
        model.scheduleBrollWork()
        guard try await happens({ rpc.held != nil }) else { throw AppError("the scheduler did not start the transcription") }
        return (model, rpc)
    }

    let (sheet, sheetRPC) = try await transcribing()
    sheet.brollNotes = "Typed during a transcription"
    sheet.brollSelection = ["b"]
    sheet.includeTalkingHead = false
    sheet.hideHeadOnZooms = true
    sheet.saveBrollSettings()
    let sent = try await happens { sheetRPC.requests.contains("broll.settings.save") }
    let values = sheetRPC.parameters.first { $0.0 == "broll.settings.save" }?.1
    expect(sent && sheetRPC.held != nil && sheetRPC.requests.filter { $0 == "media.prepare" }.count == 1,
           "the settings waited for the transcription")
    expect(values?["notes"] as? String == "Typed during a transcription" && values?["selected_section_ids"] as? [String] == ["b"]
           && values?["include_talking_head"] as? Bool == false && values?["hide_head_on_zooms"] as? Bool == true,
           "the settings were saved as \(values ?? [:])")
    sheetRPC.release()
    let second = try await happens { sheetRPC.requests.filter { $0 == "media.prepare" }.count == 2 }
    expect(second, "the second screencast was not transcribed after the save")
    sheet.teardown()

    for changed in [true, false] {
        let (model, rpc) = try await transcribing()
        if changed {
            model.brollNotes = "Typed before a switch"
            model.saveBrollSettings()
        }
        await model.switchSequence(to: "other")
        let save = rpc.requests.firstIndex(of: "broll.settings.save")
        guard let open = rpc.requests.firstIndex(of: "sequences.open") else { throw AppError("the switch did not start") }
        if changed {
            expect(save.map { $0 < open } == true, "a sequence switch dropped the settings")
            expect(save.map { rpc.parameters[$0].1["notes"] as? String } == "Typed before a switch", "a sequence switch saved old notes")
        } else {
            expect(save == nil, "a sequence switch saved unchanged settings")
        }
        rpc.release()
        model.teardown()
    }

    let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Settings.thegraycut"),
                                                  scriptSource: nil, inputs: [root.appendingPathComponent("1.mp4")])
    let exits: [(String, (AppModel) -> Void)] = [("a project switch", { $0.resetToSetup() }), ("quitting", { $0.teardown() }),
                                                 ("a rebuild", { $0.run() })]
    for (name, leave) in exits {
        for (changed, jobRuns) in [(true, false), (false, false), (true, true)] {
            let recorder = SettingsRecorder(jobRuns: jobRuns)
            let model = AppModel()
            model.adopt(bundle, meta)
            model.inputURLs = [root.appendingPathComponent("1.mp4")]
            let engine = EngineClient(requestHandler: { method, params in try recorder.call(method, params) })
            model.engine = engine
            model.engineFactory = { EngineClient(requestHandler: { _, _ in throw AppError("fixture replacement refuses initialization") }) }
            model.phase = .review
            if changed {
                model.brollNotes = "Typed before leaving"
                model.saveBrollSettings()
            }
            leave(model)
            let saved = recorder.saved, jobCancelled = recorder.jobCancelled
            expect(model.engine !== engine, "\(name) kept the old engine")
            expect(saved == (changed ? ["Typed before leaving"] : []),
                   "\(name) \(changed ? "after" : "without") a change\(jobRuns ? " during a job" : "") saved \(saved)")
            expect(jobCancelled == jobRuns, "\(name) \(jobRuns ? "did not cancel the job" : "sent a cancel without a job")")
            model.teardown()
        }
    }

    let slow = SettingsRecorder()
    let typing = AppModel()
    typing.engine = EngineClient(requestHandler: { method, params in
        let answer = try slow.call(method, params)
        if slow.saved.count < 3 { try await Task.sleep(nanoseconds: 500_000_000) }
        return answer
    })
    for phase in [AppModel.Phase.setup, .running] {
        typing.phase = phase
        typing.saveBrollSettings()
        expect(!typing.brollSettingsUnsaved && typing.brollSettingsSave == nil, "the settings changed while the project was in \(phase)")
    }
    typing.phase = .review
    typing.brollNotes = "First"
    typing.saveBrollSettings()
    let started = try await happens { slow.saved == ["First"] }
    typing.brollNotes = "Second"
    await typing.brollSettingsSave?.value
    expect(started && typing.brollSettingsUnsaved, "a change made during a save counts as saved")
    typing.saveBrollSettings()
    let resent = try await happens { slow.saved == ["First", "Second"] }
    let quitStart = Date()
    typing.teardown()
    let quitSeconds = Date().timeIntervalSince(quitStart)
    expect(resent && slow.saved == ["First", "Second", "Second"] && quitSeconds < 1,
           "quitting during an unanswered save sent \(slow.saved) in \(quitSeconds) s")

    let (framing, framingRPC) = try await transcribing()
    framingRPC.insetSource = ["asset_id": "main", "filename": "main.mp4", "path": result.timeline.assets["main"]!.path,
                              "sha256": String(repeating: "a", count: 64), "duration_s": 2,
                              "display_width": 160, "display_height": 90,
                              "sample_times": [0.2, 0.9, 1.6], "status": "unprepared"]
    framing.timeline?.includeTalkingHead = false
    framing.saveBrollSettings()
    let waiting = try await happens { framing.insetPreparing }
    framing.brollNotes = "Typed while the framing waits"
    framing.saveBrollSettings()
    let resaved = try await happens { framingRPC.requests.filter { $0 == "broll.settings.save" }.count == 2 }
    framingRPC.release()
    let framed = try await happens { framingRPC.requests.contains("inset.analyze") }
    expect(waiting && resaved, "the talking-head fixture did not save twice during the transcription")
    expect(framed, "a second save dropped the talking-head framing")
    framing.teardown()

    var hidden = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    hidden["timeline"] = (hidden["timeline"] as! [String: Any]).merging(["include_talking_head": false]) { $1 }
    let current = try JSONSerialization.data(withJSONObject: hidden)
    let mark: [String: Any] = ["kind": "mark", "span_id": 1, "mark": "keep"]
    for duringRefresh in [true, false] {
        let overtaking = BrollStubRPC(reply: current, heldMethod: "edits.apply")
        let switched = AppModel()
        switched.engine = EngineClient(requestHandler: { method, params in
            let answer = try await overtaking.call(method, params)
            if duringRefresh, method == "timeline.get" { _ = try await happens { switched.editRevision > 0 } }
            return answer
        })
        switched.phase = .review
        switched.timeline = result.timeline
        let edit = Task { await switched.sendEdit(mark) }
        guard try await happens({ overtaking.held != nil }) else { throw AppError("the edit was not sent") }
        switched.includeTalkingHead = false
        switched.saveBrollSettings()
        if !duringRefresh { await switched.brollSettingsSave?.value }
        guard try await happens({ overtaking.requests.contains("timeline.get") }), switched.timeline?.includeTalkingHead == duringRefresh else {
            throw AppError("the talking-head switch did not refresh the timeline")
        }
        overtaking.reply = reply
        overtaking.release()
        overtaking.reply = current
        _ = await edit.value
        await switched.brollSettingsSave?.value
        let refreshes = { overtaking.requests.filter { $0 == "timeline.get" }.count }
        let settled = refreshes()
        expect(switched.timeline?.includeTalkingHead == switched.includeTalkingHead,
               "an edit reply \(duringRefresh ? "during" : "after") the refresh left the talking head at "
               + "\(switched.timeline.map { "\($0.includeTalkingHead)" } ?? "none") with the switch at \(switched.includeTalkingHead), "
               + "revision \(switched.editRevision), \(settled) refreshes, error \(switched.errorMessage ?? "none")")
        await switched.sendEdit(mark)
        expect(refreshes() == settled, "an ordinary edit refreshed the timeline \(refreshes() - settled) more times")
        switched.teardown()
    }

    guard failures.isEmpty else { throw AppError(failures.joined(separator: "; ")) }
    print("coverage settings passed: saved during a transcription, before a sequence switch, a project switch, quitting and a rebuild, "
          + "a save on its way survives quitting, leaving cancels a job that refuses the save, framing survives a second save, "
          + "an edit reply during or after the refresh keeps the talking-head switch, only an open project saves")
}

@MainActor
private func checkScriptFirstPlanning(root: URL, reply: Data) async throws {
    func until(_ label: String, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            guard Date() < deadline else { throw AppError("script-first planning timed out: \(label)") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    let decoder = EngineClient.decoder()
    var object = try JSONSerialization.jsonObject(with: reply) as! [String: Any]
    var wire = object["timeline"] as! [String: Any]
    wire["segments"] = []
    object["timeline"] = wire
    object.merge(["revision": 3, "can_undo": true, "passages": 4, "verdicts": ["screencast": 3, "motion_graphics": 1],
                  "brief_path": root.appendingPathComponent("motion-graphics-brief.md").path,
                  "path": root.appendingPathComponent("coverage.json").path]) { $1 }
    object["estimated_ranges"] = ["a": [["start_frame": 0, "end_frame": 60]]]
    let planned = try JSONSerialization.data(withJSONObject: object)
    let plannedClips = try decoder.decode(EditResult.self, from: planned).timeline.overlays.map(\.id)
    wire["overlays"] = []
    let empty = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: wire))

    let rpc = BrollStubRPC(reply: planned, heldMethod: "never")
    let plan = AppModel()
    defer { plan.teardown() }
    plan.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    plan.phase = .review
    plan.timeline = empty
    let revision = plan.editRevision
    plan.capabilities = ["fill_screencasts": "Add talking-head takes first"]
    plan.adoptBroll(try decoder.decode(EditResult.self, from: planned))
    plan.mediaEntries[0].readiness = "ready"
    plan.brollSections = [ScriptSection(id: "a", title: "One", headingIndex: 0, spanIds: [0], spokenRanges: [], slots: [])]
    plan.brollSelection = ["a"]
    plan.coverageChoice = .startOver
    plan.startCoverage()
    try await until("plan applied") { !plan.coveragePlanning }
    guard rpc.requests.contains("plan.coverage"), !plannedClips.isEmpty, plan.timeline?.overlays.map(\.id) == plannedClips,
          plan.canUndo, plan.editRevision == 3, revision < 3, plan.brollMutationCount == 0, plan.errorMessage == nil,
          plan.coverageStatus == "Plan saved: 1 graphics, 3 screencast, 0 talking head"
    else {
        throw AppError("Plan Coverage did not apply its clips: overlays \(plan.timeline?.overlays.map(\.id) ?? []), undo \(plan.canUndo), "
            + "revision \(plan.editRevision), status \(plan.coverageStatus ?? "nil"), error \(plan.errorMessage ?? "nil")")
    }

    let warning = "The clips were placed, but coverage.json could not be saved: disk full"
    let unsaved = BrollStubRPC(reply: try JSONSerialization.data(withJSONObject: object.merging(
        ["passages": 0, "verdicts": [String: Int](), "warning": warning]) { $1 }), heldMethod: "never")
    let warned = AppModel()
    defer { warned.teardown() }
    warned.engine = EngineClient(requestHandler: { method, params in try await unsaved.call(method, params) })
    warned.phase = .review
    warned.timeline = empty
    warned.planCoverage()
    try await until("warned plan applied") { !warned.coveragePlanning }
    guard warned.timeline?.overlays.map(\.id) == plannedClips, warned.canUndo, warned.editRevision == 3,
          warned.errorMessage == warning, warned.toast?.sticky == true, warned.coverageStatus == nil
    else {
        throw AppError("Plan Coverage with a warning did not apply its clips: overlays \(warned.timeline?.overlays.map(\.id) ?? []), "
            + "undo \(warned.canUndo), status \(warned.coverageStatus ?? "nil"), error \(warned.errorMessage ?? "nil")")
    }

    let running = BrollStubRPC(reply: planned, heldMethod: "plan.coverage")
    let busy = AppModel()
    defer { busy.teardown() }
    let reprocess = try ProjectBundle.create(at: root.appendingPathComponent("Reprocess.thegraycut"), scriptSource: nil, inputs: [])
    busy.adopt(reprocess.0, reprocess.1)
    busy.inputURLs = [root.appendingPathComponent("1.mp4")]
    busy.engineFactory = { EngineClient(requestHandler: { method, _ in throw AppError("reprocess sent \(method) during Plan Coverage") }) }
    let planning = EngineClient(requestHandler: { method, params in try await running.call(method, params) })
    busy.engine = planning
    busy.phase = .review
    busy.timeline = empty
    busy.planCoverage()
    try await until("plan sent") { running.held != nil }
    let tuning = BrollNativeFixture(ProjectTuningPane(dismiss: {}).environmentObject(busy), width: 640, height: 720)
    defer { tuning.close() }
    try await Task.sleep(nanoseconds: 100_000_000)
    guard tuning.elements().contains(where: {
        ($0.accessibilityLabel?() == "Save & Reprocess" || $0.accessibilityTitle?() == "Save & Reprocess") && $0.isAccessibilityEnabled?() == false
    }) else { throw AppError("Save & Reprocess stayed enabled during Plan Coverage") }
    busy.saveTuning([:], reprocess: true)
    guard busy.engine === planning, busy.phase == .review, busy.coveragePlanning else {
        throw AppError("Save & Reprocess replaced the engine during Plan Coverage")
    }
    busy.cancelCoveragePlan()
    try await until("cancel reached the running plan") { running.requests.contains("cancel") }
    let next = BrollStubRPC(reply: planned, heldMethod: "plan.coverage")
    busy.teardown()
    busy.engine = EngineClient(requestHandler: { method, params in try await next.call(method, params) })
    guard !busy.coveragePlanning, busy.coverageStatus == nil, busy.canEditTimeline else {
        throw AppError("a retired engine left Plan Coverage locking the editor")
    }
    busy.planCoverage()
    try await until("next plan sent") { next.held != nil }
    running.release()
    try await Task.sleep(nanoseconds: 50_000_000)
    guard busy.coveragePlanning, busy.brollMutationCount == 1 else { throw AppError("the retired plan's cleanup ended the newer plan") }
    next.release()
    try await until("next plan applied") { !busy.coveragePlanning }

    let preparing = BrollStubRPC(reply: planned, heldMethod: "media.prepare")
    let queued = AppModel()
    defer { queued.teardown() }
    queued.engine = EngineClient(requestHandler: { method, params in try await preparing.call(method, params) })
    queued.phase = .review
    queued.timeline = empty
    let operation = Task { [engine = queued.engine] in _ = try? await engine?.call("media.prepare") }
    try await until("media preparation held") { preparing.held != nil }
    queued.planCoverage()
    try await until("plan waiting behind media preparation") { queued.brollMutationCount == 1 }
    queued.cancelCoveragePlan()
    preparing.release()
    await operation.value
    try await until("cancelled plan cleared") { !queued.coveragePlanning }
    guard !preparing.requests.contains("plan.coverage"), !preparing.requests.contains("cancel"), queued.coverageStatus == nil,
          queued.brollMutationCount == 0, queued.errorMessage == nil
    else { throw AppError("Cancel while Plan Coverage waited still reached the engine: \(preparing.requests), status \(queued.coverageStatus ?? "nil")") }

    let source = (object["media"] as! [[String: Any]])[0]
    func screencast(_ id: String, _ readiness: String, audio: Bool = true, available: Bool = true) -> [String: Any] {
        var asset = source["asset"] as! [String: Any]
        asset["id"] = id; asset["filename"] = "\(id).mp4"; asset["has_audio"] = audio
        return source.merging(["id": id, "asset": asset, "readiness": readiness, "available": available]) { $1 }
    }
    let media = [screencast("ready", "ready"), screencast("pending", "pending"), screencast("failed", "failed"),
                 screencast("silent", "no_audio", audio: false), screencast("missing", "pending", available: false)]

    let retired = BrollStubRPC(reply: planned, heldMethod: "never")
    let replacement = BrollStubRPC(reply: planned, heldMethod: "never")
    let switched = AppModel()
    defer { switched.teardown() }
    switched.engine = EngineClient(requestHandler: { method, params in try await retired.call(method, params) })
    switched.phase = .review
    switched.timeline = empty
    switched.planCoverage()
    switched.hideProjectMedia("ready")
    switched.teardown()
    switched.engine = EngineClient(requestHandler: { method, params in try await replacement.call(method, params) })
    switched.phase = .review
    switched.timeline = empty
    try await Task.sleep(nanoseconds: 50_000_000)
    guard switched.brollMutationCount == 0 else {
        throw AppError("work queued before a project switch left \(switched.brollMutationCount) mutations on the new project")
    }
    switched.mediaEntries = try decoder.decode([MediaEntry].self, from: JSONSerialization.data(withJSONObject: [screencast("pending", "pending")]))
    switched.scheduleBrollWork()
    try await until("new project prepared its screencast") { replacement.requests.contains("media.prepare") }
    guard ![retired, replacement].contains(where: { $0.requests.contains("plan.coverage") || $0.requests.contains("media.hide") }) else {
        throw AppError("work queued before a project switch reached an engine: retired \(retired.requests), new \(replacement.requests)")
    }

    let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("Planning.thegraycut"), scriptSource: nil, inputs: [])
    let day = AppModel()
    defer { day.teardown() }
    day.adopt(bundle, meta)
    day.phase = .review
    day.timeline = empty
    day.capabilities = ["fill_screencasts": "Add talking-head takes first"]
    day.mediaEntries = try decoder.decode([MediaEntry].self, from: JSONSerialization.data(withJSONObject: media))
    day.preparingBrollMediaID = "pending"
    day.scriptURL = root.appendingPathComponent("script.md")
    let host = BrollNativeFixture(ReviewView().environmentObject(day), width: 1440, height: 900)
    defer { host.close() }
    try await Task.sleep(nanoseconds: 150_000_000)
    let planButton = host.elements().first { $0.accessibilityLabel?() == "Plan Coverage" }
    guard host.texts().contains("Waiting for screencasts: 1 of 2 ready"), planButton?.isAccessibilityEnabled?() == true else {
        throw AppError("toolbar hid the screencast wait or disabled the coverage sheet during preparation: \(host.texts())")
    }
    guard host.texts().contains("Add takes"), !host.texts().contains("Build cut") else {
        throw AppError("a project without takes hid Add takes or offered Build cut")
    }
    day.mediaEntries[1].readiness = "ready"
    day.preparingBrollMediaID = nil
    try await Task.sleep(nanoseconds: 100_000_000)
    guard !host.texts().contains(where: { $0.hasPrefix("Waiting for screencasts") }) else {
        throw AppError("waiting count stayed after every screencast was ready")
    }

    guard host.press("Plan Coverage"), day.showCoverageSheet else { throw AppError("toolbar did not open the coverage sheet") }
    day.showCoverageSheet = false
    day.inputURLs = [root.appendingPathComponent("1.mp4")]
    let build = BrollStubRPC(reply: planned, heldMethod: "initialize")
    day.engineFactory = { EngineClient(requestHandler: { method, params in try await build.call(method, params) }) }
    try await Task.sleep(nanoseconds: 100_000_000)
    guard host.texts().contains("Plan Coverage"), host.press("Build cut") else {
        throw AppError("listed takes did not keep Plan Coverage beside Build cut: \(host.texts())")
    }
    try await until("Build cut started the run") { build.held != nil }
    guard day.phase == .running, build.requests == ["initialize"] else { throw AppError("Build cut did not start the run") }
    let run = day.runTask
    day.resetToSetup()
    build.release()
    await run?.value

    let take = root.appendingPathComponent("1.mp4")
    let built = try ProjectBundle.create(at: root.appendingPathComponent("Built.thegraycut"), scriptSource: nil, inputs: [take])
    day.adopt(built.0, built.1)
    day.phase = .review
    day.timeline = empty
    day.inputURLs = [take]
    try await Task.sleep(nanoseconds: 100_000_000)
    guard host.texts().contains("Plan Coverage"), !host.texts().contains("Build cut"), !host.texts().contains("Add takes") else {
        throw AppError("a built project whose cut is empty still offers Build cut or Add takes")
    }
    print("script-first planning passed: plan clips applied with undo and a new revision, a save warning keeps the clips, work queued before a project switch stays out of the new project, waiting count, Build cut starts the run, takes lock once built even with an empty cut")
}

@MainActor
private final class BrollNativeFixture {
    let host: NSView
    let window: NSWindow
    init<Content: View>(_ content: Content, width: Double, height: Double) {
        host = NSHostingView(rootView: content)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: width, height: height), styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = host; window.orderFront(nil)
    }
    func elements() -> [AnyObject] {
        host.layoutSubtreeIfNeeded()
        var queue = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var result: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst(); result.append(element)
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return result
    }
    func texts(in identifier: String? = nil) -> [String] {
        var selected = elements()
        if let identifier {
            guard let parent = selected.first(where: { $0.accessibilityIdentifier?() == identifier }) else { return [] }
            var queue = [parent]; selected = []
            while !queue.isEmpty {
                let element = queue.removeFirst(); selected.append(element)
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
        }
        return selected.flatMap { element in
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap { accessibilityText(element, $0) }
        }
    }
    func rasterTexts() throws -> [String] {
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw AppError("cue bitmap unavailable") }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let image = bitmap.cgImage else { throw AppError("cue image unavailable") }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        try VNImageRequestHandler(cgImage: image).perform([request])
        return request.results?.compactMap { $0.topCandidates(1).first?.string } ?? []
    }
    func press(_ label: String) -> Bool {
        elements().filter { accessibilityText($0, "accessibilityLabel") == label || accessibilityText($0, "accessibilityTitle") == label }.contains { $0.accessibilityPerformPress?() == true }
    }
    func close() { window.orderOut(nil) }
}

private func accessibilityText(_ element: AnyObject, _ key: String) -> String? {
    let value = (element as? NSObject).flatMap { $0.responds(to: NSSelectorFromString(key)) ? $0.value(forKey: key) : nil }
    return value as? String ?? (value as? NSAttributedString)?.string
}

private func rational(_ n: Int) -> [String: Int] { ["num": n, "den": 30] }

private func info(_ id: String, _ path: String, _ audio: Bool) -> [String: Any] {
    ["id": id, "path": path, "filename": (path as NSString).lastPathComponent,
     "width": 160, "height": 90, "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": audio]
}

private func legacyVideoInstructions(_ pieces: [VideoPiece], end: CMTime) -> [AVMutableVideoCompositionInstruction] {
    let boundaries = ([CMTime.zero, end] + pieces.flatMap { [$0.range.start, $0.range.end] })
        .sorted { $0 < $1 }.reduce(into: [CMTime]()) { result, time in
            if result.last != time { result.append(time) }
        }
    var instructions: [AVMutableVideoCompositionInstruction] = []
    for (start, finish) in zip(boundaries, boundaries.dropFirst()) where finish > start {
        let instruction = AVMutableVideoCompositionInstruction()
        instruction.timeRange = CMTimeRange(start: start, duration: finish - start)
        instruction.backgroundColor = CGColor(gray: 0, alpha: 1)
        let active = pieces.filter { $0.range.start <= start && $0.range.end > start }
            .sorted { $0.overlay && !$1.overlay }
        instruction.layerInstructions = active.prefix((active.first?.opacity ?? 1) < 1 ? 2 : 1).map { piece in
            let layer = AVMutableVideoCompositionLayerInstruction(assetTrack: piece.track)
            layer.setTransform(piece.transform, at: start)
            layer.setOpacity(piece.opacity, at: start)
            return layer
        }
        instructions.append(instruction)
    }
    return instructions
}

private func instructionSignature(_ instructions: [AVMutableVideoCompositionInstruction]) -> [String] {
    instructions.map { instruction in
        let layers = instruction.layerInstructions.map { layer in
            var transform = CGAffineTransform.identity, endTransform = CGAffineTransform.identity
            var opacity: Float = -1, endOpacity: Float = -1
            var range = CMTimeRange.zero
            _ = layer.getTransformRamp(for: instruction.timeRange.start, start: &transform, end: &endTransform, timeRange: &range)
            _ = layer.getOpacityRamp(for: instruction.timeRange.start, startOpacity: &opacity, endOpacity: &endOpacity, timeRange: &range)
            return "\(layer.trackID) \(transform) \(opacity)"
        }
        return "\(instruction.timeRange.start.value)/\(instruction.timeRange.start.timescale)+\(instruction.timeRange.duration.seconds) \(layers)"
    }
}

private func checkPreviewInstructionScale(main: URL, screen: URL) throws {
    let comp = AVMutableComposition()
    guard let v1 = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid),
          let v2 = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid)
    else { throw AppError("synthetic tracks failed") }
    func ms(_ t0: DispatchTime) -> Double { Double(DispatchTime.now().uptimeNanoseconds - t0.uptimeNanoseconds) / 1e6 }
    for count in [100, 500, 2000] {
        var pieces = (0..<count).map { i in
            VideoPiece(range: CMTimeRange(start: CMTime(value: Int64(i * 30), timescale: 30), duration: CMTime(value: 30, timescale: 30)),
                       track: v1, transform: CGAffineTransform(translationX: CGFloat(i), y: 0), overlay: false)
        }
        pieces += stride(from: 0, to: count, by: 7).map { i in
            VideoPiece(range: CMTimeRange(start: CMTime(value: Int64(i * 30 + 10), timescale: 30), duration: CMTime(value: 1, timescale: 3)),
                       track: v2, transform: CGAffineTransform(translationX: 0, y: CGFloat(i)), overlay: true,
                       opacity: i % 2 == 0 ? 0.5 : 1)
        }
        pieces.append(VideoPiece(range: CMTimeRange(start: CMTime(value: 45, timescale: 30), duration: .zero),
                                 track: v2, transform: .identity, overlay: true))
        let end = CMTime(value: Int64(count * 30 + 15), timescale: 30)
        var t0 = DispatchTime.now()
        let legacy = legacyVideoInstructions(pieces, end: end)
        let legacyMs = ms(t0)
        t0 = DispatchTime.now()
        let current = videoInstructions(pieces, end: end)
        let currentMs = ms(t0)
        guard instructionSignature(legacy) == instructionSignature(current) else {
            throw AppError("preview instructions differ from the legacy scan at \(count) segments")
        }
        print("preview instructions \(count) segments: legacy \(String(format: "%.1f", legacyMs)) ms, sweep \(String(format: "%.1f", currentMs)) ms, \(current.count) identical")
    }
    let second = CMTimeRange(start: .zero, duration: CMTime(value: 30, timescale: 30))
    let underGraphics = videoInstructions([VideoPiece(range: second, track: v1, transform: .identity, overlay: false),
                                           VideoPiece(range: second, track: v2, transform: .identity, overlay: true, graphics: true)],
                                          end: second.duration)
    guard underGraphics.first?.layerInstructions.count == 2 else {
        throw AppError("preview drops the talking head under transparent motion graphics")
    }
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    func audioTracks(_ changes: [String: Any]) throws -> [AVMutableCompositionTrack] {
        let segment: [String: Any] = ["seg_id": "main", "kind": "external", "asset_id": "main", "source_in": rational(0),
                                      "source_out": rational(60), "timeline_start": rational(0), "duration": rational(60),
                                      "confidence": 1, "markers": [], "reasons": [], "boundary_source": "fixture", "alternates": []]
        let graphics: [String: Any] = ["clip_id": "g", "asset_id": "main", "source_in": rational(0), "source_out": rational(30),
                                       "timeline_start": rational(15), "duration": rational(30), "speed": 1, "talking_head": true,
                                       "visible": true, "opacity": 1.0, "kind": "motion_graphics"]
        let wire: [String: Any] = ["timebase": 30, "segments": [segment], "overlays": [graphics.merging(changes) { $1 }],
                                   "assets": ["main": info("main", main.path, true), "screen": info("screen", screen.path, false)],
                                   "sequence_format": ["width": 160, "height": 90, "fps": 30]]
        var timeline = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: wire))
        timeline.audioPaths = ["main": ["external": main.path]]
        return try buildComposition(timeline).comp.tracks(withMediaType: .audio)
    }
    let sounding = try audioTracks([:])
    func placed(_ track: AVMutableCompositionTrack) -> [CMTimeRange] { track.segments.filter { !$0.isEmpty }.map(\.timeMapping.target) }
    guard sounding.count == 2,
          placed(sounding[0]) == [CMTimeRange(start: .zero, duration: CMTime(value: 60, timescale: 30))],
          placed(sounding[1]) == [CMTimeRange(start: CMTime(value: 15, timescale: 30), duration: CMTime(value: 30, timescale: 30))]
    else { throw AppError("preview does not play the sound of motion graphics over the talking head") }
    let silent: [([String: Any], String)] = [(["source_out": rational(60), "speed": 2], "retimed"), (["kind": "screencast"], "screencast"),
                                             (["visible": false], "hidden"), (["asset_id": "screen"], "silent")]
    for (changes, label) in silent {
        guard try audioTracks(changes).count == 1 else { throw AppError("preview plays sound from a \(label) clip") }
    }
    for count in [100, 500, 2000] {
        let segments: [[String: Any]] = (0..<count).map { i in
            ["seg_id": "s\(i)", "kind": "external", "asset_id": "main", "source_in": rational(i % 30), "source_out": rational(i % 30 + 15),
             "timeline_start": rational(i * 15), "duration": rational(15), "confidence": 1, "markers": [], "reasons": [],
             "boundary_source": "fixture", "alternates": []]
        }
        let overlays: [[String: Any]] = stride(from: 0, to: count, by: 7).map { i in
            ["clip_id": "o\(i)", "asset_id": "screen", "source_in": rational(0), "source_out": rational(10),
             "timeline_start": rational(i * 15 + 3), "duration": rational(10), "speed": 1, "talking_head": true,
             "visible": true, "opacity": 1.0]
        }
        let wire: [String: Any] = ["timebase": 30, "segments": segments, "overlays": overlays,
                                   "assets": ["main": info("main", main.path, true), "screen": info("screen", screen.path, false)],
                                   "sequence_format": ["width": 160, "height": 90, "fps": 30]]
        var timeline = try decoder.decode(Timeline.self, from: JSONSerialization.data(withJSONObject: wire))
        timeline.audioPaths = ["main": ["external": main.path]]
        let t0 = DispatchTime.now()
        _ = try buildComposition(timeline)
        print("preview buildComposition \(count) segments: \(String(format: "%.1f", ms(t0))) ms")
    }
}

@MainActor
private func captureCoverageStates(root: URL, reply: Data, output: URL) async throws {
    let savedModel = AppSettings.shared.aiModel
    AppSettings.shared.aiModel = "fixture-model"
    defer { AppSettings.shared.aiModel = savedModel }
    try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    let base = try EngineClient.decoder().decode(EditResult.self, from: reply)
    let sections = (0..<3).map { index in
        ScriptSection(id: "section:\(index)", title: ["Why worktrees", "Setting up Orca", "Running three agents"][index],
            headingIndex: index, spanIds: [index], spokenRanges: [SpokenRange(startFrame: index * 90, endFrame: (index + 1) * 90)],
            slots: [SectionSlot(sectionId: "section:\(index)", startFrame: index * 90, endFrame: (index + 1) * 90, text: "Narration")])
    }
    for dark in [false, true] {
        for state in ["before-cut", "stale", "keep-disabled", "running", "result"] {
            let model = AppModel()
            let bundle = try ProjectBundle.create(at: root.appendingPathComponent("Sheet-\(UUID().uuidString).thegraycut"),
                scriptSource: nil, inputs: state == "before-cut" ? [] : [root.appendingPathComponent("1.mp4")])
            model.adopt(bundle.0, bundle.1)
            let rpc = BrollStubRPC(reply: reply, heldMethod: "never")
            model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
            model.phase = .review
            model.timeline = base.timeline
            model.mediaEntries = base.media
            model.mediaEntries[0].readiness = "ready"
            model.brollSections = sections
            model.estimatedSectionRanges = Dictionary(uniqueKeysWithValues: sections.map { ($0.id, $0.spokenRanges) })
            model.brollSelection = Set(sections.map(\.id))
            model.brollNotes = "Prefer the Orca recording for anything about worktrees."
            model.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: model.mediaEntries[0].asset.id,
                filename: model.mediaEntries[0].asset.filename, readiness: "ready")],
                refusal: state == "before-cut" ? "Nothing has been planned yet" : state == "keep-disabled" ? "No new footage since the last run" : nil)
            if state == "stale" {
                model.coverageStale = StaleReply(refusal: nil, snapshot: true, stale: 4, moves: 3,
                    report: MoveReport(left: [LeftClip(clipId: "hand", filename: "manual.mp4", startFrame: 0, reason: "placed_by_hand")]))
                model.coverageChoice = .keep
            }
            if state == "result" {
                model.brollResult = BrollRunResult(runId: "fixture", revision: 1, results: [
                    BrollSectionResult(sectionId: "section:0", draft: .null, clips: [.null]),
                    BrollSectionResult(sectionId: "section:1", draft: .null, clips: []),
                    BrollSectionResult(sectionId: "section:2", draft: .null, clips: [.null], error: "Provider failed")])
            }
            if state == "running" {
                model.brollBusy = true
                model.coverageRunChoice = .keep
                model.brollStartedAt = Date().addingTimeInterval(-72)
                model.brollRunningSectionIDs = model.brollSelection
                model.brollProgress = ["section:0": BrollProgress(sectionId: "section:0", phase: "validated", text: nil, clipCount: 4, totalSections: 2),
                    "section:1": BrollProgress(sectionId: "section:1", phase: "failed", text: "Provider failed", totalSections: 2)]
            }
            let host: BrollNativeFixture
            if state == "running" {
                host = BrollNativeFixture(MediaBinView().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light), width: 320, height: 760)
            } else {
                host = BrollNativeFixture(CoverageSheet().environmentObject(model).environment(\.colorScheme, dark ? .dark : .light), width: 560, height: 760)
            }
            host.window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            try await Task.sleep(nanoseconds: 150_000_000)
            host.host.layoutSubtreeIfNeeded()
            if state == "running", !host.texts().contains(where: { $0.hasPrefix("2 of 2 sections done") }) {
                throw AppError("coverage progress used the checklist instead of the actual run total")
            }
            guard let bitmap = host.host.bitmapImageRepForCachingDisplay(in: host.host.bounds) else { throw AppError("coverage bitmap unavailable") }
            host.host.cacheDisplay(in: host.host.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("coverage PNG unavailable") }
            try png.write(to: output.appendingPathComponent("coverage-\(state)-\(dark ? "dark" : "light").png"))
            host.close()
            model.teardown()
        }
    }
}
