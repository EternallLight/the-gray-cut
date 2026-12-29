import AVFoundation
import AppKit
import SwiftUI
import Foundation

@MainActor
func runBuildCutProgressSelfCheck(showWindow: Bool = false) async -> Bool {
    do {
        let firstPlayer = AVPlayer()
        let nextPlayer = AVPlayer()
        let surface = NSHostingView(rootView: PlayerSurface(player: firstPlayer))
        surface.setFrameSize(NSSize(width: 160, height: 90))
        surface.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 20_000_000)
        surface.rootView = PlayerSurface(player: nextPlayer)
        surface.layoutSubtreeIfNeeded()
        try await Task.sleep(nanoseconds: 20_000_000)
        func playerView(_ view: NSView) -> PlayerNSView? {
            view as? PlayerNSView ?? view.subviews.lazy.compactMap(playerView).first
        }
        guard let view = playerView(surface), (view.layer as? AVPlayerLayer)?.player === nextPlayer else {
            throw AppError("Retained editor surface did not adopt the new cut's player")
        }
        print("PASS Retained editor surface adopts the new player without a window")
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("build-cut-progress-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let take = root.appendingPathComponent("take.mp4")
        try Data().write(to: take)
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("test.thegraycut"), scriptSource: nil, inputs: [take])
        for origin in [AppModel.Phase.setup, .review] {
            let model = AppModel()
            defer { model.teardown() }
            model.adopt(bundle, meta)
            model.inputURLs = [take]
            model.phase = origin
            model.engineFactory = { EngineClient(requestHandler: { _, _ in
                try await Task.sleep(nanoseconds: 30_000_000_000)
                throw AppError("No engine in this check")
            }) }
            let owner = model.engineFactory()
            model.engine = owner
            try await model.buildReview(timeline: Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30)),
                                        spans: [], summary: AlignSummary(takes: 0, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 0), using: owner)
            let player = model.player
            model.run()
            guard model.phase == .running else { throw AppError("Build cut did not start") }
            guard model.showBuildCutProgress == (origin == .review), !model.canEditTimeline else {
                throw AppError("Build cut used the wrong progress surface or allowed edits")
            }
            if origin == .review {
                guard model.player === player, model.timeline != nil else { throw AppError("Build cut removed the editor preview") }
                let host: InspectorHost?
                if showWindow {
                    _ = NSApplication.shared
                    host = InspectorHost(RootView().environmentObject(model), size: NSSize(width: 1200, height: 850))
                    guard host?.has("Cancel") == true else { throw AppError("Progress sheet has no Cancel button") }
                } else { host = nil }
                defer { host?.close() }
                model.dismissBuildCutProgress()
                guard model.showBuildCutProgress else { throw AppError("Active progress was dismissed") }
                model.applyRunFailure(AppError("Test failure"), engine: .local)
                guard model.player === player, model.showBuildCutProgress, model.errorMessage == "Test failure" else {
                    throw AppError("Failed run lost its progress error or editor background")
                }
                host?.settle()
                if let host, !host.has("Back to project setup") { throw AppError("Failed progress has no way back") }
                if let host {
                    model.openSettings(.shorts)
                    for _ in 0..<5 { host.settle() }
                    guard host.has("Changes save automatically") else { throw AppError("Settings stayed behind the failed progress") }
                    model.showTuning = false
                    for _ in 0..<5 { host.settle() }
                }
                model.dismissBuildCutProgress()
                guard !model.showBuildCutProgress, model.phase == .setup, model.timeline == nil else {
                    throw AppError("Closing failed progress did not return to setup")
                }
            } else if model.player != nil { throw AppError("First-screen build kept an old player") }
        }
        print("PASS Build cut preserves the editor preview and starts from setup")
        return true
    } catch {
        print("FAIL Build cut progress: \(error)")
        return false
    }
}
