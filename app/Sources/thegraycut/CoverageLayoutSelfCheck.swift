import AppKit
import SwiftUI

@MainActor
func runCoverageLayoutSelfCheck(showWindow: Bool = false) async -> Bool {
    do {
        let suite = "coverage-layout-\(UUID().uuidString)"
        guard let defaults = UserDefaults(suiteName: suite) else { throw AppError("No scratch settings") }
        let settings = AppSettings.shared
        AppSettings.shared = AppSettings(defaults: defaults)
        AppSettings.shared.aiModel = "fake-model"
        defer { AppSettings.shared = settings; defaults.removePersistentDomain(forName: suite) }
        let model = AppModel()
        defer { model.teardown() }
        model.phase = .review
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("coverage-layout-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let (bundle, meta) = try ProjectBundle.create(at: root.appendingPathComponent("test.thegraycut"), scriptSource: nil,
                                                     inputs: [root.appendingPathComponent("take.mp4")])
        model.adopt(bundle, meta)
        let asset = BrollAsset(id: "screen", path: root.appendingPathComponent("screen.mp4").path, filename: "screen.mp4", sha256: "fake", size: 0,
                               mtime: 0, durationS: 2, timebase: 30, width: 160, height: 90, rFrameRate: "30/1", avgFrameRate: "30/1", isVfr: false,
                               hasAudio: false, audioChannels: 0, audioSampleRate: 0, rotation: 0, wavPath: "", isExternal: true)
        model.mediaEntries = [MediaEntry(id: "screen", role: "screencast", asset: asset, readiness: "ready", progress: 1, available: true, usageCount: 0)]
        model.coverageStale = StaleReply(refusal: nil, snapshot: true, stale: 0, moves: 0, report: MoveReport(), emphasisTargets: ["a": ["clip"]])
        model.brollSections = [ScriptSection(id: "a", title: "One", headingIndex: 0, spanIds: [], spokenRanges: [SpokenRange(startFrame: 0, endFrame: 60)], slots: [])]
        model.coverageNewFiles = NewFilesReply(files: [NewFile(assetId: "screen", filename: "screen.mp4", readiness: "ready", sectionIds: ["a"])], planScriptChanged: true)
        model.brollSelection = ["a"]
        let windowHost: InspectorHost?
        if showWindow {
            _ = NSApplication.shared
            windowHost = InspectorHost(CoverageSheet().environmentObject(model), size: NSSize(width: 560, height: 760))
        } else { windowHost = nil }
        defer { windowHost?.close() }
        func size() async throws -> NSSize {
            let host = NSHostingView(rootView: CoverageOptions().environmentObject(model).frame(width: 536).fixedSize(horizontal: false, vertical: true))
            host.setFrameSize(NSSize(width: 536, height: 1500))
            host.layoutSubtreeIfNeeded()
            try await Task.sleep(nanoseconds: 20_000_000)
            host.layoutSubtreeIfNeeded()
            let size = host.fittingSize
            guard host.window == nil, size.height > 100 else { throw AppError("Layout check needs a window or did not lay out") }
            return size
        }
        let baseline = try await size()
        for choice in CoverageChoice.allCases {
            for replan in [false, true] {
                for selected in [false, true] {
                    model.coverageChoice = choice
                    model.replanGraphics = replan
                    model.brollSelection = selected ? ["a"] : []
                    windowHost?.settle()
                    if let windowHost, !windowHost.has("Include One") { throw AppError("Section checkbox disappeared") }
                    let current = try await size()
                    print("LAYOUT \(choice.rawValue) replan=\(replan) selected=\(selected): \(current.width)x\(current.height)")
                    guard abs(current.height-baseline.height) < 0.5 else {
                        throw AppError("Options moved the section boxes: \(baseline.height) -> \(current.height)")
                    }
                }
            }
        }
        print("PASS Coverage options fitting size stays fixed across choice, replan and section ticks without a window")
        return true
    } catch {
        print("FAIL Coverage layout: \(error)")
        return false
    }
}
