import AVFoundation
import AppKit
import SwiftUI

@MainActor
func runCoverageLiveSelfCheck(evidence: String, showWindow: Bool = false) async -> Bool {
    do {
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        for (name, color) in [("take", "red"), ("screen", "blue")] {
            let file = root.appendingPathComponent("\(name).mp4")
            try generate(["-f", "lavfi", "-i", "color=c=\(color):s=32x32:r=30:d=20", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                          "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", file.path], file)
        }
        let fixture = root.appendingPathComponent("fixture.py")
        try """
        import json, sys
        from pathlib import Path
        sys.path.insert(0, 'tests')
        from test_broll_server import BrollServerTests
        from graycut.broll_timeline import OverlayClip
        case = BrollServerTests()
        case.setUp()
        try:
            case.open()
            case.server._align()
            case.add()
            before, event = case.live_preview(OverlayClip('preview', 'screen', 0, 1, 0, 23, 30/23, 'section:0', 'preview'))
            root = Path(sys.argv[1])
            for timeline in [before, event['timeline']]:
                for identity, asset in timeline['assets'].items():
                    asset['path'] = str(root / ('screen.mp4' if identity == 'screen' else 'take.mp4'))
            (root / 'before.json').write_text(json.dumps(before))
            (root / 'event.json').write_text(json.dumps(event))
        finally:
            case.doCleanups()
        """.write(to: fixture, atomically: true, encoding: .utf8)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = ["uv", "run", "python", fixture.path, root.path]
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.standardError
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw AppError("Live event fixture failed") }
        let decoder = EngineClient.decoder()
        var before = try decoder.decode(Timeline.self, from: Data(contentsOf: root.appendingPathComponent("before.json")))
        before.audioPaths = ["1": ["speech": root.appendingPathComponent("take.mp4").path, "source": root.appendingPathComponent("take.mp4").path]]
        let data = try Data(contentsOf: root.appendingPathComponent("event.json"))
        let model = AppModel()
        defer { model.teardown() }
        let engine = EngineClient(requestHandler: { _, _ in throw AppError("Unexpected RPC during cached preview") })
        model.engine = engine
        model.phase = .review
        try await model.buildReview(timeline: before, spans: [], summary: AlignSummary(takes: 1, sentences: 3, segments: 3, spansCovered: 3, spansUncovered: 0, flaggedSegments: 0, seconds: before.totalSeconds), using: engine)
        model.brollBusy = true
        model.brollPreviewBase = before
        model.brollSections = [ScriptSection(id: "section:0", title: "One", headingIndex: 0, spanIds: [], spokenRanges: [], slots: [])]
        model.seek(toSeconds: 0.3)
        let oldItem = model.player?.currentItem
        model.receiveBrollNotification("broll.progress", data: data)
        for _ in 0..<500 where model.player?.currentItem === oldItem { try await Task.sleep(nanoseconds: 10_000_000) }
        guard let timeline = model.timeline, let item = model.player?.currentItem, item !== oldItem else { throw AppError("Live event did not replace the preview") }
        guard !model.canEditTimeline else { throw AppError("Live preview allowed timeline edits") }
        let generator = AVAssetImageGenerator(asset: item.asset)
        generator.videoComposition = item.videoComposition
        generator.requestedTimeToleranceBefore = .zero
        generator.requestedTimeToleranceAfter = .zero
        let frame = try generator.copyCGImage(at: CMTime(value: 9, timescale: 30), actualTime: nil)
        var pixel = [UInt8](repeating: 0, count: 4)
        guard let context = CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { throw AppError("No frame sampler") }
        context.draw(frame, in: CGRect(x: -16, y: -16, width: 32, height: 32))
        guard pixel[2] > 180, pixel[0] < 50 else { throw AppError("Live screencast is black or shows the wrong source: \(pixel)") }
        print("FRAME live playhead blue: \(pixel)")
        guard let layout = timeline.trackLayout, layout.tracks == before.trackLayout?.tracks else { throw AppError("Live clips removed the normal track headers") }
        let zoom = model.timelineZoom
        zoom.fit(laneWidth: 900, totalSeconds: before.totalSeconds)
        zoom.zoom(by: 0, playheadS: 0.3)
        for width in [900.0, 1200, 600] {
            zoom.fit(laneWidth: width, totalSeconds: timeline.totalSeconds)
            zoom.zoom(by: 0.01, playheadS: 0)
            guard zoom.pointsPerSecond*timeline.totalSeconds >= min(width, timeline.totalSeconds*zoom.range.upperBound)-0.01 else {
                throw AppError("Live timeline zoomed out below fit")
            }
        }
        if showWindow {
            _ = NSApplication.shared
            let host = InspectorHost(ReviewView().environmentObject(model), size: NSSize(width: 1200, height: 850))
            defer { host.close() }
            guard host.has("Hide V2"), host.has("Lock V2") else { throw AppError("Live track controls are missing") }
        }
        await model.applyCachedTimeline(before)
        guard model.timeline?.trackLayout?.tracks == before.trackLayout?.tracks else { throw AppError("Restoring the cached timeline lost the original tracks") }
        print("PASS Live engine event keeps track controls, renders a blue frame at the playhead, clamps zoom to fit and restores the original cached timeline")
        return true
    } catch {
        print("FAIL Live coverage: \(error)")
        return false
    }
}
