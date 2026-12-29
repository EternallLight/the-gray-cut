import SwiftUI

struct Toast: Identifiable, Equatable {
    enum Kind { case error, success }
    let id = UUID()
    let kind: Kind
    let title: String
    var detail: String?
    var offersUndo = false
    var sticky = false
}

@MainActor
final class TimelineZoom: ObservableObject {
    @Published var pointsPerSecond = 25.0
    @Published private(set) var range = 2.0...140.0
    @Published var laneWidth = 0.0
    private(set) var totalSeconds = 0.0
    weak var anchor: ScrollZoomCatcher.Coordinator?

    func zoom(by factor: Double, playheadS: Double) {
        anchor?.applyWaiting()
        if let anchor { anchor.zoom(by: factor, playheadX: playheadS*pointsPerSecond) }
        else { pointsPerSecond = clamped(pointsPerSecond*factor) }
    }

    func zoom(to level: Double, playheadS: Double) {
        anchor?.applyWaiting()
        zoom(by: level/pointsPerSecond, playheadS: playheadS)
    }

    var sliderRange: ClosedRange<Double> { log(range.lowerBound)...log(range.upperBound) }

    func sliderBinding(_ transport: Transport) -> Binding<Double> {
        Binding { log(self.pointsPerSecond) } set: { value in
            let span = self.sliderRange
            // The ends overshoot because exp(log(x)) can miss the exact limit.
            self.zoom(to: value <= span.lowerBound ? 0 : value >= span.upperBound ? .infinity : exp(value), playheadS: transport.playheadS)
        }
    }

    func stripWidth(totalSeconds: Double, at level: Double) -> Double {
        max(laneWidth, totalSeconds*level + laneWidth*(1 - range.lowerBound/level))
    }

    func clamped(_ level: Double) -> Double { min(max(level, range.lowerBound), range.upperBound) }

    func fit(laneWidth: Double, totalSeconds: Double) {
        anchor?.applyWaiting()
        self.laneWidth = laneWidth
        self.totalSeconds = totalSeconds
        guard laneWidth > 0, totalSeconds > 0 else { return }
        let fit = min(laneWidth/totalSeconds, range.upperBound)
        let atFit = pointsPerSecond <= range.lowerBound
        range = fit...range.upperBound
        pointsPerSecond = atFit ? fit : max(pointsPerSecond, fit)
    }

    func show(startS: Double, endS: Double, totalSeconds: Double) {
        guard laneWidth > 0, endS > startS else { return }
        anchor?.applyWaiting()
        fit(laneWidth: laneWidth, totalSeconds: totalSeconds)
        pointsPerSecond = clamped(laneWidth / (endS - startS))
        anchor?.scroll(toX: (startS + endS) / 2 * pointsPerSecond - laneWidth / 2)
    }
}

struct BriefReply: Decodable, Equatable {
    let path: String
    let plan: String
    let scenes: Int
    var jsonPath: String?
    var timing: String?
    var notFound: [String]?
    var split: [String]?
    var wordsSha256: String?
    var record: PlanRecord?
    var warning: String?
    var refit: [String]?
}

struct BriefInfo: Equatable {
    enum Place { case videoFolder, keptOlder, projectOnly, oldFlow }
    let url: URL
    let sceneCount: Int
    var notFound = 0
    var planned = true
    var recorded = false
    let place: Place
    var warning: String?

    var count: String { "\(sceneCount) scene\(sceneCount == 1 ? "" : "s")" }

    var line: String {
        guard planned else { return recorded ? "No scenes · open Plan Coverage" : "No scenes · plan first" }
        if warning != nil { return "\(count) · over cap" }
        if notFound > 0 { return "\(count) · \(notFound) not found" }
        switch place {
        case .videoFolder: return "\(count) · in folder"
        case .keptOlder: return "\(count) · older kept"
        case .projectOnly: return "\(count) · in project"
        case .oldFlow: return "\(count) · old flow"
        }
    }

    var detail: String {
        guard planned else {
            return "No scenes: the coverage plan is missing or out of date. "
                + (recorded ? "Open Plan Coverage, choose Start over and tick Plan the graphics again too." : "Run Plan Coverage first.")
        }
        let missing = notFound > 0 ? " · \(notFound) planned sentence\(notFound == 1 ? " was" : "s were") not found in the cut" : ""
        let description = (warning.map { "\($0)\n" } ?? "") + count + missing
        switch place {
        case .videoFolder: return "\(description) · brief and scene list in the video folder"
        case .keptOlder: return "\(description) · kept the older brief in the video folder"
        case .projectOnly: return "\(description) · in the project only"
        case .oldFlow: return "\(description) · in the project only: the video folder holds visual-plan.md, so this video stays on the old flow"
        }
    }
}

struct PlanGraphics: Decodable, Equatable {
    let seconds: Double
    let narrationS: Double
    let cap: Double
}

struct PlanRecord: Decodable, Equatable {
    let path: String
    let items: Int
    let seconds: Double
}

struct RecordListInfo: Equatable {
    enum Place { case videoFolder, keptOlder, projectOnly }
    let url: URL
    let items: Int
    let seconds: Double
    let place: Place

    var count: String { "\(items) recording\(items == 1 ? "" : "s")" }

    var line: String {
        guard items > 0 else { return "Nothing to record" }
        switch place {
        case .videoFolder: return "\(items) to record · in folder"
        case .keptOlder: return "\(items) to record · older kept"
        case .projectOnly: return "\(items) to record · in project"
        }
    }

    var detail: String {
        guard items > 0 else { return "Nothing to record" }
        switch place {
        case .videoFolder: return "\(count) · \(FootageText.took(seconds)) of narration · in the video folder"
        case .keptOlder: return "\(count) · kept the older list in the video folder"
        case .projectOnly: return "\(count) · in the project only"
        }
    }
}
