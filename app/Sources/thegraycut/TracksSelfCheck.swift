import AppKit
import AVFoundation
import ImageIO
import SwiftUI

@MainActor
func runTracksSelfCheck(project: String, evidence: String) async -> Bool {
    let output = URL(fileURLWithPath: evidence)
    let model = AppModel()
    let engine = EngineClient()
    var window: NSWindow?
    defer { model.teardown(); window?.orderOut(nil) }
    do {
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        try engine.start()
        let _: Data = try await engine.call("initialize", ["engine": "local"])
        let (bundle, metadata) = try ProjectBundle.open(URL(fileURLWithPath: project))
        model.adopt(bundle, metadata)
        model.inputURLs = metadata.inputs.map { URL(fileURLWithPath: $0) }
        model.engine = engine
        let _: Data = try await engine.call("project.open", ["project": project, "inputs": metadata.inputs, "script": bundle.scriptPath.path])
        let summary = try await engine.call("align", as: AlignSummary.self)
        let baseline = try await engine.call("timeline.get", as: Timeline.self)
        let prepared = try await engine.prepareAudio(baseline)
        let script = try await engine.call("script.get", as: ScriptResult.self)
        try await model.buildReview(timeline: prepared, spans: script.spans, summary: summary, using: engine)
        model.phase = .review
        await model.refreshBroll()
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let host = NSHostingView(rootView: RootView().environmentObject(model))
        let native = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1400, height: 1000), styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        native.title = "Flexible tracks verification"
        native.contentView = host
        native.makeKeyAndOrderFront(nil)
        app.activate(ignoringOtherApps: true)
        window = native
        func elements() -> [AnyObject] {
            host.layoutSubtreeIfNeeded()
            var queue = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            queue += native.attachedSheet?.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            var result: [AnyObject] = []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                result.append(element)
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return result
        }
        func wait(_ predicate: () -> Bool) async throws {
            let deadline = Date().addingTimeInterval(40)
            while !predicate() {
                if let error = model.errorMessage { throw AppError(error) }
                guard Date() < deadline else { throw AppError("Native track verification timed out") }
                try await Task.sleep(nanoseconds: 50_000_000)
            }
        }
        func press(_ title: String) throws {
            guard elements().contains(where: { ($0.accessibilityLabel?() == title || $0.accessibilityTitle?() == title) && $0.accessibilityPerformPress?() == true }) else {
                let labels = elements().compactMap { $0.accessibilityLabel?() ?? $0.accessibilityTitle?() }
                try labels.joined(separator: "\n").write(to: output.appendingPathComponent("accessibility.txt"), atomically: true, encoding: .utf8)
                if let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
                    host.cacheDisplay(in: host.bounds, to: bitmap)
                    try bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent("native-failure.png"))
                }
                throw AppError("Native control is unavailable: \(title)")
            }
        }
        try await Task.sleep(nanoseconds: 200_000_000)
        let initialCount = model.timeline?.trackLayout?.tracks.filter { $0.kind == "video" }.count ?? 3
        if initialCount < 6 {
        for count in (initialCount+1)...6 {
            model.addTrack("video")
            guard model.timeline?.trackLayout?.tracks.filter({ $0.kind == "video" }).count == count else { throw AppError("Adding a track did not show the track at once") }
            try await wait { model.timeline?.trackLayout?.tracks.filter { $0.kind == "video" }.count == count && model.brollMutationCount == 0
                && model.timeline?.trackLayout?.tracks.allSatisfy { !$0.id.hasPrefix("landing:") } == true }
        }
        }
        if (model.timeline?.trackLayout?.tracks.filter { $0.kind == "audio" }.count ?? 0) < 4 { model.addTrack("audio") }
        try await wait { model.timeline?.trackLayout?.tracks.filter { $0.kind == "audio" }.count == 4 && model.brollMutationCount == 0
            && model.timeline?.trackLayout?.tracks.allSatisfy { !$0.id.hasPrefix("landing:") } == true }
        print("Track header menu actions created six video and four audio tracks")
        guard let layout = model.timeline?.trackLayout,
              let top = layout.tracks.last(where: { $0.kind == "video" }),
              let audio = layout.tracks.last(where: { $0.kind == "audio" }) else { throw AppError("Tracks did not load") }
        func edit(_ parameters: [String: Any]) async throws {
            guard await model.sendEdit(parameters.merging(["kind": "timeline_edit"]) { _, new in new }) != nil else { throw AppError(model.errorMessage ?? "Edit failed") }
        }
        try await edit(["action": "move", "clip_id": "overlay:arena-grid", "track_id": top.id, "start_frame": 90])
        print("Physical mouse dragging was not exercised; hosted controls and edit routing are checked separately")
        let original = model.timeline?.trackLayout?.clips.first { $0.id == "overlay:arena-grid" }
        guard original?.startFrame == 90, original?.durationFrames == 240 else { throw AppError("Vertical move changed timing") }
        let probe = AppModel()
        probe.timeline = model.timeline
        probe.playheadS = 4
        guard probe.playingTrackClip?.id == "overlay:arena-grid", let topIndex = probe.timeline?.trackLayout?.tracks.firstIndex(where: { $0.id == top.id }) else { throw AppError("The playhead is not on the moved screencast") }
        probe.timeline?.trackLayout?.tracks[topIndex].visible = false
        guard probe.playingTrackClip?.trackId != top.id else { throw AppError("The clip at the playhead is on a hidden track") }
        let videoTracks = layout.tracks.filter { $0.kind == "video" }
        try await edit(["action": "move", "clip_id": "overlay:mg:1:1", "track_id": videoTracks[4].id])
        for (name, frame) in [("stereo.mov", 0), ("sync.mov", 360)] {
            guard let source = model.mediaEntries.first(where: { $0.asset.filename == name }) else { throw AppError("Prepared source is missing: \(name)") }
            let newlyPlaced = model.timeline?.trackLayout?.clips.contains(where: { $0.kind == "video" && $0.assetId == source.asset.id }) != true
            if newlyPlaced { try await edit(["action": "place", "asset_id": source.asset.id, "track_id": videoTracks[3].id, "start_frame": frame]) }
            guard let sound = model.timeline?.trackLayout?.clips.first(where: { $0.kind == "audio" && $0.assetId == source.asset.id }), !newlyPlaced || sound.suppressed else { throw AppError("Placing screencast video changed its audio policy") }
            try await edit(["action": "audio_enabled", "clip_id": sound.id, "enabled": true])
        }
        let standalone = output.appendingPathComponent("tone-330hz.wav")
        try generate(["-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=8", "-ac", "2", standalone.path], standalone)
        let imported = try await engine.call("media.add", ["paths": [standalone.path], "role": "audio"], as: EditResult.self)
        await model.applyEditResult(imported)
        guard let source = imported.media.first(where: { $0.role == "audio" }) else { throw AppError("Standalone audio did not import") }
        if model.timeline?.trackLayout?.clips.contains(where: { $0.kind == "audio" && $0.assetId == source.asset.id && $0.trackId == audio.id }) != true {
            try await edit(["action": "place", "asset_id": source.asset.id, "track_id": audio.id, "start_frame": 30])
        }
        try await edit(["action": "track_settings", "track_id": "a2", "gain_db": 5.0])
        if model.timeline?.trackLayout?.clips.contains(where: { $0.assetId == source.asset.id && $0.trackId == "a2" }) != true {
            try await edit(["action": "place", "asset_id": source.asset.id, "track_id": "a2", "start_frame": 120])
        }
        try await edit(["action": "track_settings", "track_id": audio.id, "gain_db": -7.0])
        try await edit(["action": "track_settings", "track_id": "a3", "muted": false])
        try await edit(["action": "track_settings", "track_id": "a3", "muted": true])
        let revision = model.editRevision
        let rejected = await model.sendEdit(["kind": "timeline_edit", "action": "move", "clip_id": "overlay:arena-grid", "track_id": "a1", "start_frame": 90])
        guard rejected == nil, model.editRevision == revision else { throw AppError("Invalid drop changed accepted history") }
        model.errorMessage = nil
        model.undo()
        try await wait { model.editRevision > revision && model.brollMutationCount == 0 }
        guard model.timeline?.trackLayout?.tracks.first(where: { $0.id == "a3" })?.muted == false else { throw AppError("Undo did not restore the track mute") }
        let undone = model.editRevision
        model.redo()
        try await wait { model.editRevision > undone && model.brollMutationCount == 0 }
        guard model.timeline?.trackLayout?.tracks.first(where: { $0.id == "a3" })?.muted == true else { throw AppError("Redo did not restore the track mute") }
        guard let standaloneClip = model.timeline?.trackLayout?.clips.first(where: { $0.assetId == source.asset.id && $0.trackId == audio.id }) else { throw AppError("Standalone clip is missing") }
        let videoIDs = Set(model.timeline?.trackLayout?.clips.filter { $0.kind == "video" }.map { $0.id } ?? [])
        model.selectTrackClip(standaloneClip)
        try await Task.sleep(nanoseconds: 100_000_000)
        try press("Delete")
        try await wait { model.timeline?.trackLayout?.clips.contains(where: { $0.id == standaloneClip.id }) == false && model.brollMutationCount == 0 }
        guard Set(model.timeline?.trackLayout?.clips.filter { $0.kind == "video" }.map { $0.id } ?? []) == videoIDs else { throw AppError("Audio deletion changed video material") }
        model.undo()
        try await wait { model.timeline?.trackLayout?.clips.contains(where: { $0.id == standaloneClip.id }) == true && model.brollMutationCount == 0 }
        model.selectTrackClip(standaloneClip)
        model.seek(toSeconds: 3)
        try await Task.sleep(nanoseconds: 100_000_000)
        try press("Split")
        try await wait { model.timeline?.trackLayout?.clips.filter { $0.assetId == source.asset.id && $0.trackId == audio.id }.count == 2 && model.brollMutationCount == 0 }
        model.undo()
        try await wait { model.timeline?.trackLayout?.clips.filter { $0.assetId == source.asset.id && $0.trackId == audio.id }.count == 1 && model.brollMutationCount == 0 }
        guard model.timeline?.trackLayout?.clips.first(where: { $0.id == standaloneClip.id }) == standaloneClip else { throw AppError("Audio split Undo changed the source range") }
        model.clearSelection()
        print("Native audio Delete and Split controls preserved video; Undo restored the sound")
        let beforeRemoval = model.timeline!.trackLayout!
        guard let a3 = beforeRemoval.tracks.first(where: { $0.id == "a3" }), let v1 = beforeRemoval.tracks.first(where: { $0.id == "v1" }) else { throw AppError("Tracks a3 and v1 are missing") }
        let removalRevision = model.editRevision
        model.deleteTrack(v1)
        guard model.editRevision == removalRevision, model.toast?.kind == .error, model.toast?.title == "V1 Talking head can't be deleted" else { throw AppError("Deleting the required talking-head track was not refused") }
        model.deleteTrack(a3)
        try await wait { model.timeline?.trackLayout?.tracks.contains(where: { $0.id == "a3" }) == false && model.brollMutationCount == 0 && model.toast?.offersUndo == true }
        guard Set(model.timeline?.trackLayout?.clips.filter { $0.kind == "video" }.map { $0.id } ?? []) == videoIDs else { throw AppError("Removing an audio track discarded video") }
        model.undo()
        try await wait { model.timeline?.trackLayout?.tracks == beforeRemoval.tracks && model.brollMutationCount == 0 }
        guard model.timeline?.trackLayout?.clips == beforeRemoval.clips else { throw AppError("Track removal Undo changed clip contents") }
        print("Required V1 was refused; populated-track Delete and Undo preserved other tracks")
        guard let lane = model.timeline?.trackLayout?.tracks.first(where: { $0.id == "a2" }), let clips = model.timeline?.trackLayout?.clips else { throw AppError("Track a2 is missing") }
        let frame = (clips.filter { $0.trackId == lane.id }.map { $0.startFrame+$0.durationFrames }.max() ?? 0)+30
        let requests = clips.filter { $0.kind == "audio" }.map { ["id": $0.assetId, "kind": $0.audioPolicy, "gain_db": Double.random(in: 1...11)] as [String: Any] }
        let operation = Task { try await engine.call("audio.prepare", ["assets": requests]) }
        try await wait { engine.runsOperation }
        let placed = model.editRevision
        guard model.placeMedia(source, on: lane, at: frame) else { throw AppError("Placing the tone was refused") }
        guard let landing = model.landingClips.first(where: { $0.assetId == source.asset.id && $0.trackId == lane.id && $0.startFrame == frame }) else { throw AppError("A media drop showed no landing clip") }
        try await Task.sleep(nanoseconds: 150_000_000)
        if let error = model.errorMessage { throw AppError(error) }
        guard elements().contains(where: { $0.accessibilityIdentifier?() == "timeline.clip.\(landing.id)" }) else { throw AppError("The landing clip was not drawn") }
        guard engine.runsOperation, model.editRevision == placed else { throw AppError("The engine answered before the landing clip was checked") }
        _ = try await operation.value
        try await wait { model.landingClips.isEmpty && model.brollMutationCount == 0 }
        guard model.editRevision > placed, model.timeline?.trackLayout?.clips.contains(where: { $0.assetId == source.asset.id && $0.trackId == lane.id && $0.startFrame == frame }) == true else { throw AppError("A drop issued during an engine operation did not apply") }
        print("A media drop drew its landing clip at once, waited for the running engine operation, then applied")
        model.seek(toSeconds: 8)
        try await Task.sleep(nanoseconds: 200_000_000)
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { throw AppError("Cannot capture native editor") }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { throw AppError("Cannot encode native editor capture") }
        try png.write(to: output.appendingPathComponent("native-editor.png"))
        model.trackRevealID = audio.id
        try await Task.sleep(nanoseconds: 200_000_000)
        host.layoutSubtreeIfNeeded()
        if let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent("native-audio-tracks.png"))
        }
        let data: Data = try await engine.call("timeline.get")
        try data.write(to: output.appendingPathComponent("timeline.json"))
        let current = try await engine.prepareAudio(EngineClient.decoder().decode(Timeline.self, from: data))
        var object = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        object["audio_paths"] = current.audioPaths
        try JSONSerialization.data(withJSONObject: object).write(to: output.appendingPathComponent("prepared-timeline.json"))
        try await Task.detached { try checkTrackFrames(current, output: output) }.value
        func layoutClip(_ id: String) -> TrackClip? { model.timeline?.trackLayout?.clips.first { $0.id == id } }
        guard let talking = layoutClip("segment:1"), let grid = layoutClip("overlay:arena-grid") else { throw AppError("Rational fixture clips are missing") }
        model.selectTrackClip(talking)
        model.seek(toSeconds: 3)
        try await Task.sleep(nanoseconds: 100_000_000)
        let unsplit = model.editRevision
        try press("Split")
        try await wait { model.editRevision > unsplit && model.brollMutationCount == 0 }
        let cut = Rational(num: 121, den: 30)
        let pieces = model.timeline?.trackLayout?.clips.filter { $0.kind == "video" && $0.originKind == "segment" } ?? []
        guard pieces.contains(where: { $0.startFrame+$0.durationFrames == 90 && $0.sourceOut == cut }),
              pieces.contains(where: { $0.startFrame == 90 && $0.sourceIn == cut }) else { throw AppError("Talking-head Split missed source \(cut)") }
        let left = pieces.first { $0.startFrame+$0.durationFrames == 90 }!, right = pieces.first { $0.startFrame == 90 }!
        let elsewhere = { model.timeline?.trackLayout?.clips.filter { $0.trackId != "v1" && $0.trackId != "a1" } }
        let untouched = elsewhere(), rippled = model.editRevision
        model.trimTrackClip(left, edge: "out", deltaSeconds: -0.5)
        guard model.landingClips.contains(where: { $0.id == right.id && $0.startFrame == 75 }) else { throw AppError("A talking-head trim did not show its ripple at once") }
        try await wait { model.editRevision > rippled && model.brollMutationCount == 0 }
        guard model.timeline?.trackLayout?.clips.filter({ $0.linkId == right.linkId }).allSatisfy({ $0.startFrame == 75 }) == true,
              elsewhere() == untouched else { throw AppError("A talking-head trim did not ripple only its own track and narration") }
        model.undo()
        try await wait { layoutClip(right.id)?.startFrame == 90 && model.brollMutationCount == 0 }
        print("A talking-head trim landed its ripple at once and moved only the talking-head track and its narration")
        model.undo()
        try await wait { layoutClip("segment:1") == talking && model.brollMutationCount == 0 }
        model.clearSelection()
        try await edit(["action": "speed", "clip_id": grid.id, "speed": 1.5])
        guard let fast = layoutClip(grid.id), fast.durationFrames == 160 else { throw AppError("Speed did not retime the screencast") }
        let retimed = model.editRevision
        model.trimTrackClip(fast, edge: "in", deltaSeconds: 1.0/30)
        try await wait { model.editRevision > retimed && model.brollMutationCount == 0 }
        guard let trimmed = layoutClip(grid.id), trimmed.sourceIn == Rational(num: 1, den: 20), trimmed.sourceOut == fast.sourceOut,
              trimmed.startFrame == fast.startFrame+1, trimmed.durationFrames == 159 else { throw AppError("A retimed trim lost its subframe source edge") }
        let preview = try await engine.prepareAudio(model.timeline!)
        let built = try buildTrackComposition(preview, layout: preview.trackLayout!)
        let window = CMTimeRange(start: CMTime(value: Int64(trimmed.startFrame), timescale: 30), duration: CMTime(value: 159, timescale: 30))
        guard let mapping = built.comp.tracks(withMediaType: .video).flatMap(\.segments).map(\.timeMapping).first(where: { $0.target == window }),
              mapping.source == CMTimeRange(start: trimmed.sourceIn.cm, end: trimmed.sourceOut.cm) else { throw AppError("Preview does not read the retimed source range") }
        model.undo()
        try await wait { layoutClip(grid.id) == fast && model.brollMutationCount == 0 }
        model.redo()
        try await wait { layoutClip(grid.id) == trimmed && model.brollMutationCount == 0 }
        model.undo()
        try await wait { layoutClip(grid.id) == fast && model.brollMutationCount == 0 }
        model.undo()
        try await wait { layoutClip(grid.id) == grid && model.brollMutationCount == 0 }
        let whole = model.editRevision
        model.trimTrackClip(grid, edge: "out", deltaSeconds: -1)
        try await wait { model.editRevision > whole && model.brollMutationCount == 0 }
        guard let short = layoutClip(grid.id), short.durationFrames == 210 else { throw AppError("An out trim did not shorten the screencast") }
        model.trimTrackClip(short, edge: "out", deltaSeconds: 60)
        try await wait { layoutClip(grid.id)?.sourceOut == grid.sourceOut && model.brollMutationCount == 0 }
        guard layoutClip(grid.id)?.durationFrames == 240 else { throw AppError("A trim past the media end was not clamped to the media") }
        model.undo()
        model.undo()
        try await wait { layoutClip(grid.id) == grid && model.brollMutationCount == 0 }
        print("Talking-head Split, retimed subframe trim, preview source range and Undo/Redo kept exact source fractions")
        let exports = bundle.exportsDir
        try FileManager.default.createDirectory(at: exports, withIntermediateDirectories: true)
        func exists(_ url: URL) -> Bool { FileManager.default.fileExists(atPath: url.path) }
        func dialog(_ name: String) async throws -> String {
            try await wait { !model.isExporting && native.attachedSheet != nil }
            try await Task.sleep(nanoseconds: 300_000_000)
            var queue: [AnyObject] = native.attachedSheet.map { [$0 as AnyObject] } ?? []
            var texts: [String] = []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                for selector in ["accessibilityLabel", "accessibilityValue"].map({ Selector(($0)) }) {
                    if let object = element as? NSObject, object.responds(to: selector),
                       let text = object.perform(selector)?.takeUnretainedValue() as? String { texts.append(text) }
                }
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            let text = texts.joined(separator: "\n")
            try "\(String(describing: model.exportResult))\n\(text)\n".write(to: output.appendingPathComponent("export-\(name).txt"), atomically: true, encoding: .utf8)
            if let view = native.attachedSheet?.contentView, let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) {
                view.cacheDisplay(in: view.bounds, to: bitmap)
                try bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent("export-\(name).png"))
            }
            return text
        }
        func closeDialog() async throws {
            model.dismissExportModal()
            try await wait { native.attachedSheet == nil }
            try await Task.sleep(nanoseconds: 300_000_000)
        }
        guard let otioRefusal = model.exportRefusal(.otio), model.exportRefusal(.mp4) == nil else {
            throw AppError("The flexible arrangement must allow native MP4 and refuse OTIO")
        }
        func remembered() throws -> [String: String] { try ProjectBundle.open(URL(fileURLWithPath: project)).1.lastExports ?? [:] }
        let rememberedOTIO = try remembered()["otio"]
        try press("Export")
        try await wait { model.showExportModal }
        try await Task.sleep(nanoseconds: 200_000_000)
        guard try await dialog("selection").contains(otioRefusal) else { throw AppError("The Export window did not explain the OTIO refusal before exporting") }
        _ = elements().first { $0.accessibilityLabel?() == ExportKind.otio.label }?.accessibilityPerformPress?()
        try press("Export selected formats")
        let completeText = try await dialog("xml-only")
        guard case .finished(let files, let skipped) = model.exportResult, files.count == 1, let xml = files.first, skipped.isEmpty,
              completeText.contains("Export complete"), completeText.contains(xml.lastPathComponent) else {
            throw AppError("Native Export modal did not finish successfully: \(String(describing: model.exportResult))")
        }
        let firstXML = try Data(contentsOf: xml)
        try await closeDialog()
        print("Native Export modal allowed MP4, refused OTIO and wrote Premiere XML with its supporting media")
        model.exportSelected([.otio])
        let refusedText = try await dialog("otio-only")
        guard model.exportResult == .finished(written: [], notExported: [.otio: otioRefusal]),
              refusedText.contains("Export failed"), refusedText.contains("\(ExportKind.otio.label) was not exported"), refusedText.contains(otioRefusal) else {
            throw AppError("Refused OTIO did not explain itself: \(String(describing: model.exportResult))")
        }
        try await closeDialog()
        model.exportSelected([.xml, .otio])
        let mixedText = try await dialog("xml-and-otio")
        guard case .finished(let mixed, let mixedSkipped) = model.exportResult, mixed.count == 1, mixed[0] != xml, exists(mixed[0]),
              mixedSkipped == [.otio: otioRefusal], !mixedText.contains("Export failed"), mixedText.contains("Export partly complete"),
              mixedText.contains(mixed[0].lastPathComponent), mixedText.contains(otioRefusal),
              model.exportWarnings.allSatisfy(mixedText.contains),
              try remembered()["xml"] == mixed[0].path, try remembered()["otio"] == rememberedOTIO else {
            throw AppError("XML with refused OTIO did not report the written XML and the refusal: \(String(describing: model.exportResult))")
        }
        try await closeDialog()
        let blocked = output.appendingPathComponent("timeline.json").appendingPathComponent("words.txt")
        model.runExports([(.xml, ExportKind.xml.destination(in: exports, project: model.projectName)), (.wordsTxt, blocked)])
        let failedText = try await dialog("failure-after-success")
        guard case .finished(let kept, let failed) = model.exportResult, kept.count == 1, exists(kept[0]), failed.count == 1,
              let reason = failed[.wordsTxt], !reason.isEmpty, !failedText.contains("Export failed"),
              failedText.contains("Export partly complete"), failedText.contains(kept[0].lastPathComponent), failedText.contains(reason) else {
            throw AppError("A failure after a written XML hid the XML: \(String(describing: model.exportResult))")
        }
        try await closeDialog()
        let (first, second, words) = (exports.appendingPathComponent("cancel-first.xml"), exports.appendingPathComponent("cancel-second.xml"),
                                      exports.appendingPathComponent("cancel-words.txt"))
        model.runExports([(.xml, first), (.xml, second), (.wordsTxt, words)])
        try await wait { exists(first) }
        model.cancelExport()
        let canceledText = try await dialog("cancel-after-output")
        guard case .canceled(let saved) = model.exportResult, saved.first == first, saved.allSatisfy(exists), !exists(words),
              saved.contains(second) == exists(second), canceledText.contains("Export canceled after saving \(saved.count) file"), canceledText.contains(first.lastPathComponent) else {
            throw AppError("Canceling after a written XML hid or removed it: \(String(describing: model.exportResult))")
        }
        try await Task.sleep(nanoseconds: 1_600_000_000)
        guard model.showExportModal, model.exportResult == .canceled(written: saved) else { throw AppError("The canceled export dismissed the files it had written") }
        try await closeDialog()
        let listing = try FileManager.default.contentsOfDirectory(atPath: exports.path)
        guard try Data(contentsOf: xml) == firstXML, !listing.contains(where: { $0.hasPrefix(".") || $0.hasSuffix(".otio") }),
              !listing.contains(where: { $0.contains(" media-") || $0.hasSuffix(".wav") || $0.hasSuffix(".mov") }) else {
            throw AppError("Exports left temporary, orphaned or overwritten files: \(listing.sorted())")
        }
        try JSONSerialization.data(withJSONObject: ["xml": xml.path, "warnings": model.exportWarnings, "exports": listing.sorted()]).write(to: output.appendingPathComponent("export-result.json"))
        model.engine = EngineClient(requestHandler: { _, params in
            guard params?["out_transcript_srt"] != nil else { throw RpcError(code: -32603, message: "OSError: disk full") }
            return try JSONSerialization.data(withJSONObject: ["warnings": ["Subtitle warning from the first format"]])
        })
        let subtitles = exports.appendingPathComponent("warned.srt")
        model.runExports([(.transcriptSrt, subtitles), (.wordsTxt, exports.appendingPathComponent("warned.txt"))])
        let warnedText = try await dialog("warning-then-failure")
        model.engine = engine
        guard model.exportResult == .finished(written: [subtitles], notExported: [.wordsTxt: "disk full"]),
              warnedText.contains("Subtitle warning from the first format"), warnedText.contains("\(ExportKind.wordsTxt.label) was not exported"), warnedText.contains("disk full") else {
            throw AppError("A later failure hid the earlier file's warnings: \(String(describing: model.exportResult))")
        }
        try await closeDialog()
        print("Export outcomes listed written files and warnings beside refused, failed and canceled formats; no temporary media remained")
        let reopened: Data = try await engine.call("project.open", ["project": project, "inputs": metadata.inputs, "script": bundle.scriptPath.path])
        _ = reopened
        let _: Data = try await engine.call("align")
        let restored = try await engine.call("timeline.get", as: Timeline.self)
        guard restored.trackLayout?.tracks == current.trackLayout?.tracks,
              restored.trackLayout?.clips == current.trackLayout?.clips else { throw AppError("Reopening changed the edit") }
        print("Native editor rendered; edits, rejected move, gains, mute, Undo/Redo, save/reopen and XML workflow passed")
        return true
    } catch {
        print("Track selfcheck FAILED: \(error)")
        return false
    }
}

private func checkTrackFrames(_ timeline: Timeline, output: URL) throws {
    let built = try buildComposition(timeline)
    let generator = AVAssetImageGenerator(asset: built.comp)
    generator.videoComposition = built.video
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    for frame in [149, 150, 156, 240, 264, 269, 270, 419, 420, 421, 149] {
        let image = try generator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
        let file = output.appendingPathComponent("frame-\(frame).png")
        guard let destination = CGImageDestinationCreateWithURL(file as CFURL, "public.png" as CFString, 1, nil) else { throw AppError("Cannot write preview frame") }
        CGImageDestinationAddImage(destination, image, nil)
        guard CGImageDestinationFinalize(destination) else { throw AppError("Cannot finalize preview frame") }
    }
    func sample(_ image: CGImage, x: Int, y: Int) throws -> [UInt8] {
        var bytes = [UInt8](repeating: 0, count: 4)
        guard let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                                      space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { throw AppError("Cannot sample preview") }
        context.draw(image, in: CGRect(x: -x, y: -y, width: image.width, height: image.height))
        return bytes
    }
    func frame(_ value: Timeline, at index: Int = 240) throws -> CGImage {
        let preview = try buildComposition(value)
        let generator = AVAssetImageGenerator(asset: preview.comp)
        generator.videoComposition = preview.video
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        return try generator.copyCGImage(at: CMTime(value: Int64(index), timescale: 30), actualTime: nil)
    }
    let flash = try sample(frame(timeline, at: 420), x: 960, y: 540)
    guard flash.prefix(3).allSatisfy({ $0 > 230 }) else { throw AppError("Sync flash is not at timeline frame 420") }
    for index in [419, 421] {
        guard try sample(frame(timeline, at: index), x: 960, y: 540).prefix(3).contains(where: { $0 < 220 }) else { throw AppError("Sync flash extended to frame \(index)") }
    }
    var clean = timeline
    clean.trackLayout?.clips = timeline.trackLayout!.clips.map { clip in
        var clip = clip
        clip.effectPlan = clip.effectPlan.map { EffectPlan(conform: $0.conform, zooms: $0.zooms, highlights: []) }
        return clip
    }
    let bright = try sample(frame(clean), x: 100, y: 100)
    let dimmed = try sample(frame(timeline), x: 100, y: 100)
    let ratio = Double(dimmed[0])/Double(max(1, bright[0]))
    guard (0.76...0.84).contains(ratio) else { throw AppError("Outside picture contribution is \(ratio), expected approximately 0.8") }
    for boundary in [149, 150, 270, 149] {
        let a = try sample(frame(timeline, at: boundary), x: 100, y: 100)
        let b = try sample(frame(clean, at: boundary), x: 100, y: 100)
        guard a == b else { throw AppError("Highlight left a dark boundary frame at \(boundary)") }
    }
    var duplicate = timeline
    duplicate.trackLayout?.clips = timeline.trackLayout!.clips.map { clip in
        var clip = clip
        clip.effectPlan = clip.effectPlan.map { EffectPlan(conform: $0.conform, zooms: $0.zooms, highlights: $0.highlights+$0.highlights) }
        return clip
    }
    guard try sample(frame(duplicate), x: 100, y: 100) == dimmed else { throw AppError("Multiple highlights compounded dimming") }
    func regions(_ rectangles: [[Double]]) -> Timeline {
        var value = timeline
        value.trackLayout?.clips = timeline.trackLayout!.clips.map { clip in
            var clip = clip
            if let plan = clip.effectPlan, let highlight = plan.highlights.first {
                let marks = rectangles.enumerated().map { index, rect in
                    HighlightPlan(effectId: "region-\(index)", status: highlight.status, startS: highlight.startS,
                        endS: highlight.endS, fadeInS: highlight.fadeInS, fadeOutS: highlight.fadeOutS,
                        zoomId: highlight.zoomId, transform: highlight.transform, frameRect: rect, glow: highlight.glow)
                }
                clip.effectPlan = EffectPlan(conform: plan.conform, zooms: plan.zooms, highlights: marks)
            }
            return clip
        }
        return value
    }
    let rectangles: [[Double]] = [[400, 300, 300, 150], [900, 300, 300, 150]]
    let simultaneous = try frame(regions(rectangles))
    for (rect, x) in zip(rectangles, [500, 1000]) {
        let combined = try sample(simultaneous, x: x, y: 700)
        let single = try sample(frame(regions([rect])), x: x, y: 700)
        guard zip(combined, single).allSatisfy({ abs(Int($0.0)-Int($0.1)) <= 1 }) else {
            throw AppError("A simultaneous highlight lost its readable region at \(x): \(combined) vs \(single)")
        }
    }
    guard let silent = timeline.assets.values.first(where: { $0.filename == "silent.mov" }),
          var foreground = timeline.trackLayout?.clips.first(where: { $0.id == "overlay:arena-grid" }) else { throw AppError("Occlusion fixture is missing") }
    foreground.id = "occlusion"
    foreground.trackId = "occlusion"
    foreground.assetId = silent.id
    foreground.startFrame = 150
    foreground.durationFrames = 180
    foreground.sourceIn = Rational(num: 0, den: 1)
    foreground.sourceOut = Rational(num: 6, den: 1)
    foreground.effectPlan = nil
    var covered = timeline
    covered.trackLayout?.tracks.append(TimelineTrack(id: "occlusion", kind: "video", name: "Occlusion", muted: false, gainDb: 0))
    covered.trackLayout?.clips.append(foreground)
    var coveredClean = clean
    coveredClean.trackLayout?.tracks = covered.trackLayout!.tracks
    coveredClean.trackLayout?.clips.append(foreground)
    let a = try frame(covered), b = try frame(coveredClean)
    for point in [(100,100), (400,400), (960,540), (1500,800)] {
        guard try sample(a, x: point.0, y: point.1) == sample(b, x: point.0, y: point.1) else { throw AppError("Opaque foreground exposed a hidden highlight") }
    }
    print("Native compositor checked 80% picture contribution, boundaries, reverse seek, union dimming and foreground occlusion")
}
