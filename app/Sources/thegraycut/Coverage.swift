import Foundation

enum CoverageChoice: String, Codable, CaseIterable {
    case startOver, keep, zooms

    var title: String {
        switch self {
        case .startOver: return "Start over"
        case .keep: return "Keep what is placed, add from new footage"
        case .zooms: return "Only add zooms and highlights"
        }
    }

    var buttonTitle: String {
        switch self {
        case .startOver: return "Start over"
        case .keep: return "Keep and add"
        case .zooms: return "Add zooms"
        }
    }

    var runTitle: String {
        switch self {
        case .startOver: return "Plan Coverage: Start over"
        case .keep: return "Keep and add"
        case .zooms: return "Zooms and highlights"
        }
    }
}

struct NewFile: Decodable {
    let assetId: String
    let filename: String
    let readiness: String
    var sectionIds: [String]? = nil
}

struct NewFilesReply: Decodable {
    var files: [NewFile] = []
    var refusal: String? = nil
    var planScriptChanged = false

    enum CodingKeys: String, CodingKey { case files, refusal, planScriptChanged }

    init(files: [NewFile] = [], refusal: String? = nil, planScriptChanged: Bool = false) {
        self.files = files
        self.refusal = refusal
        self.planScriptChanged = planScriptChanged
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        files = try c.decode([NewFile].self, forKey: .files)
        refusal = try c.decodeIfPresent(String.self, forKey: .refusal)
        planScriptChanged = try c.decodeIfPresent(Bool.self, forKey: .planScriptChanged) ?? false
    }

    func forSections(_ ids: [String]) -> NewFilesReply {
        var result = self
        result.files = files.filter { file in
            file.sectionIds.map { !Set($0).isDisjoint(with: ids) } ?? true
        }
        if refusal == nil, !ids.isEmpty, !files.isEmpty, result.files.isEmpty {
            result.refusal = "No new footage since the last run"
        }
        return result
    }
}

struct StaleReply: Decodable {
    var refusal: String?
    var snapshot: Bool
    var stale: Int
    var moves: Int
    var report: MoveReport
    var emphasisTargets: [String: [String]]? = nil
}

struct MoveReport: Codable, Equatable {
    var moved: [String] = []
    var removed: [String] = []
    var outOfFootage: [String] = []
    var left: [LeftClip] = []
}

struct LeftClip: Codable, Equatable {
    let clipId: String
    let filename: String
    let startFrame: Int
    let reason: String
}

struct AddedClip: Decodable {
    let clipId: String
    let trackId: String
    let startFrame: Int
    let durationFrames: Int
    let filename: String
}

struct CoverageReply: Decodable {
    var runId: String? = nil
    var revision: Int? = nil
    var results: [BrollSectionResult]? = nil
    var failed: [BrollSectionFailure]? = nil
    var report: MoveReport? = nil
    var added: [AddedClip]? = nil
    var trimmed: [String]? = nil
    var skipped: [String]? = nil
    var emphasisWarning: String? = nil
    var planFiles: BriefReply? = nil
    var planFilesWarning: String? = nil
}

struct CoverageFacts {
    var cutBuilt: Bool
    var planBlocker: String? = nil
    var fillBlocker: String? = nil
    var newFiles: NewFilesReply? = nil
    var stale: StaleReply? = nil
    var sectionScriptName: String? = nil
    var hasProjectScript = true
    var readyScreencasts: Int
    var hasModel: Bool
    var busy: String? = nil
    var ticked: Int
    var selectedScreencastClips: Int = 0
    var zoomBlocker: String? = nil
    var firstSequenceOnly: String? = nil
    var tall = false
    var noReadyScreencast = "No switched-on screencast is ready yet."
}

enum Coverage {
    static func blocker(_ choice: CoverageChoice, _ facts: CoverageFacts) -> String? {
        if let only = facts.firstSequenceOnly, choice == .keep || choice == .startOver && !facts.cutBuilt { return only }
        if choice == .zooms, facts.tall { return "Zooms and highlights are not used in tall sequences." }
        if let busy = facts.busy { return busy }
        if !facts.hasModel { return "Choose an AI model in Settings first." }
        if facts.readyScreencasts == 0 { return facts.noReadyScreencast }
        switch choice {
        case .startOver:
            if let reason = facts.cutBuilt ? facts.fillBlocker : facts.planBlocker { return reason }
        case .keep:
            guard let files = facts.newFiles else { return "Checking for new footage…" }
            if let reason = files.refusal { return reason }
        case .zooms:
            if !facts.cutBuilt { return "Needs the talking head." }
            if facts.stale?.refusal == "script_changed", (facts.stale?.stale ?? 0) > 0 {
                return "The script changed after the plan; use Start over."
            }
            if facts.selectedScreencastClips == 0 && facts.ticked == 0 { return "Tick at least one section." }
            if let reason = facts.zoomBlocker { return reason }
            if facts.selectedScreencastClips > 0 { return nil }
        }
        return facts.ticked == 0 ? "Tick at least one section." : nil
    }

    static func replanBlocker(_ facts: CoverageFacts) -> String? {
        facts.firstSequenceOnly ?? facts.sectionScriptName.flatMap {
            facts.hasProjectScript ? "The section script \($0) replaced the original script." : nil
        }
    }

    static func forcesAllSections(choice: CoverageChoice, cutBuilt: Bool, replan: Bool, newFiles: NewFilesReply?) -> Bool {
        newFiles?.planScriptChanged == true && choice == .startOver && (!cutBuilt || replan)
    }

    static func call(choice: CoverageChoice, cutBuilt: Bool, sectionIDs: [String], clipIDs: [String], replan: Bool)
        -> (method: String, params: [String: Any]) {
        switch choice {
        case .startOver:
            return cutBuilt ? ("broll.run", ["section_ids": sectionIDs, "replan_graphics": replan])
                : ("plan.coverage", ["section_ids": sectionIDs])
        case .keep: return ("broll.keep", ["section_ids": sectionIDs])
        case .zooms:
            return ("broll.emphasize", clipIDs.isEmpty ? ["section_ids": sectionIDs] : ["clip_ids": clipIDs])
        }
    }

    static func stateLines(cutBuilt: Bool, stale: StaleReply?) -> [String] {
        var lines = [cutBuilt ? "Cut built" : "No talking head yet: times are estimated"]
        guard cutBuilt, let stale else { return lines }
        if stale.moves > 0 {
            lines.append("\(stale.moves) screencast\(stale.moves == 1 ? " still sits" : "s still sit") at estimated times; any choice moves them first")
        }
        let manual = stale.report.left.filter { $0.reason == "placed_by_hand" }.count
        if manual > 0 { lines.append("\(manual) placed by hand will stay at their estimated times") }
        let other = stale.report.left.count - manual
        if other > 0 { lines.append(other == 1 ? "1 stays where it is" : "\(other) stay where they are") }
        return lines
    }

    static func leftHelp(_ report: MoveReport?, timebase: Int) -> String {
        let reasons = ["other_script": "planned on another script", "script_changed": "planned on another script",
                       "reordered": "its sentences were reordered in the cut", "locked": "on a locked track",
                       "blocked": "its new place is taken", "no_sentences": "none of its sentences were spoken",
                       "section_script": "the section script replaced the script",
                       "linked_audio_edited": "its linked audio timing was edited"]
        return (report?.left ?? []).filter { $0.reason != "placed_by_hand" }.map {
            "\($0.filename) at \(AppModel.clock(Double($0.startFrame) / Double(max(1, timebase)))): \(reasons[$0.reason] ?? $0.reason)"
        }.joined(separator: "\n")
    }

    static func finishedLine(choice: CoverageChoice, reply: CoverageReply?, sections: Int) -> String {
        var line: String
        switch choice {
        case .startOver:
            let filled = reply?.results?.filter { $0.error == nil && !$0.isNoMatch }.count ?? 0
            line = "\(filled) of \(sections) sections filled"
        case .keep:
            line = "\(reply?.added?.count ?? 0) clips added from new footage"
            if let trimmed = reply?.trimmed?.count, trimmed > 0 { line += " · \(trimmed) weak clips shortened" }
        case .zooms:
            line = "\(reply?.results?.reduce(0, { $0 + ($1.effectCount ?? 0) }) ?? 0) zooms and highlights added"
        }
        if let moved = reply?.report?.moved.count, moved > 0 { line += " · \(moved) moved to the cut" }
        return line
    }
}

extension AppModel {
    func sectionRanges(_ section: ScriptSection) -> [SpokenRange] {
        cutBuilt ? section.spokenRanges : estimatedSectionRanges[section.id] ?? []
    }

    var selectedScreencastClipIDs: [String] {
        if timeline?.trackLayout != nil {
            let assets = Set(mediaEntries.filter { $0.role == "screencast" }.map { $0.asset.id })
            return selectedTrackClips.filter { $0.kind == "video" && assets.contains($0.assetId) }.map(\.id)
        }
        return (timeline?.overlays ?? []).filter { !$0.isGraphics && brollOverlaySelection.contains($0.id) }.map { "overlay:\($0.id)" }
    }

    var forcesAllCoverageSections: Bool {
        Coverage.forcesAllSections(choice: coverageChoice, cutBuilt: cutBuilt, replan: replanGraphics, newFiles: coverageNewFiles)
    }

    var coverageSectionIDs: [String] {
        forcesAllCoverageSections ? brollSections.map(\.id)
            : eligibleBrollSections.filter { brollSelection.contains($0.id) }.map(\.id)
    }

    var coverageFacts: CoverageFacts {
        coverageFacts(sectionIDs: coverageSectionIDs, clipIDs: zoomSelectedClips ? selectedScreencastClipIDs : [])
    }

    func coverageFacts(sectionIDs: [String], clipIDs: [String]) -> CoverageFacts {
        var files = coverageNewFiles?.forSections(sectionIDs)
        if let newFiles = files, newFiles.refusal == nil,
           !readyScreencasts.contains(where: { entry in newFiles.files.contains { $0.assetId == entry.asset.id } }) {
            files?.refusal = "No new screencast is ready. Check its preparation or footage map."
        }
        var zoomBlocker = coverageStaleError ?? (coverageStale == nil ? "Checking clips and estimated times…" : nil)
        if let stale = coverageStale, let targets = stale.emphasisTargets,
           stale.moves == 0, stale.report.removed.isEmpty {
            let hasTargets = clipIDs.isEmpty ? sectionIDs.contains { !(targets[$0] ?? []).isEmpty }
                : targets.values.joined().contains { clipIDs.contains($0) }
            if !hasTargets { zoomBlocker = "No clips in this selection need zooms or highlights." }
        }
        return CoverageFacts(cutBuilt: cutBuilt, planBlocker: capabilities["plan_coverage"],
            fillBlocker: capabilities["fill_screencasts"], newFiles: files, stale: coverageStale,
            sectionScriptName: sectionScriptName, hasProjectScript: scriptURL != nil, readyScreencasts: readyScreencastCount,
            hasModel: !AppSettings.shared.aiModel.isEmpty,
            busy: brollBusy || coveragePlanning ? "A Plan Coverage run is going; see the media panel."
                : !canEditTimeline || aiContextImporting ? "Wait for the current task to finish." : nil,
            ticked: sectionIDs.count,
            selectedScreencastClips: clipIDs.count,
            zoomBlocker: zoomBlocker, firstSequenceOnly: firstSequenceBlocker, tall: timeline?.tall != nil,
            noReadyScreencast: noReadyScreencastText)
    }

    func openCoverageSheet() {
        guard phase == .review, has("talking_head") else { return }
        if !cutBuilt { brollSelection = Set(eligibleBrollSections.map(\.id)) }
        coverageNewFiles = nil
        coverageStale = nil
        coverageStaleError = nil
        showCoverageSheet = true
        guard let engine else { return }
        Task {
            do {
                let files = try await engine.call("broll.new_files", as: NewFilesReply.self)
                guard self.engine === engine else { return }
                coverageNewFiles = files
            } catch {
                guard self.engine === engine else { return }
                coverageNewFiles = NewFilesReply(refusal: "Could not check for new footage: \(error)")
            }
            await loadCoverageStale()
        }
    }

    func loadCoverageStale() async {
        guard cutBuilt, let engine else { return }
        coverageStale = nil
        coverageStaleError = nil
        do {
            let stale = try await engine.call("broll.stale", as: StaleReply.self)
            guard self.engine === engine else { return }
            coverageStale = stale
        } catch {
            if self.engine === engine {
                coverageStaleError = "Could not check clips and estimated times: \(error)"
                errorMessage = coverageStaleError
            }
        }
    }

    func startCoverage() {
        let clips = coverageChoice == .zooms && zoomSelectedClips ? selectedScreencastClipIDs : []
        startCoverage(choice: coverageChoice, sectionIDs: coverageSectionIDs, clipIDs: clips)
    }

    private func coverageSectionIDs(choice: CoverageChoice, requested: [String]) -> [String] {
        let forceAll = Coverage.forcesAllSections(choice: choice, cutBuilt: cutBuilt, replan: replanGraphics, newFiles: coverageNewFiles)
        let ids = Set(requested)
        return forceAll ? brollSections.map(\.id) : eligibleBrollSections.filter { ids.contains($0.id) }.map(\.id)
    }

    @discardableResult
    func startCoverage(choice: CoverageChoice, sectionIDs: [String], clipIDs: [String]) -> String? {
        let sections = coverageSectionIDs(choice: choice, requested: sectionIDs)
        let facts = coverageFacts(sectionIDs: sections, clipIDs: clipIDs)
        guard engine != nil else { return "Wait for the current task to finish." }
        if let blocker = Coverage.blocker(choice, facts) { return blocker }
        let call = Coverage.call(choice: choice, cutBuilt: cutBuilt, sectionIDs: sections,
                                 clipIDs: clipIDs, replan: replanGraphics && Coverage.replanBlocker(facts) == nil)
        showCoverageSheet = false
        coverageRunChoice = choice
        brollStartedAt = Date()
        brollRunningSectionIDs = Set(sections)
        brollProgress = [:]
        brollSettingsSave?.cancel()
        if call.method == "plan.coverage" {
            planCoverage(sectionIDs: sections)
            return nil
        }
        return runBroll(sectionIDs: sections, method: call.method, params: call.params)
    }

    func adoptPlanFiles(_ files: BriefReply?, _ warning: String?) {
        if let files {
            briefInfo = copyBrief(files)
            recordInfo = files.record.map(copyRecordList)
        }
        if let warning { errorMessage = warning }
    }

    func retryCoverage(_ choice: CoverageChoice, sectionIDs: [String]) {
        startCoverage(choice: choice == .startOver ? .startOver : .zooms, sectionIDs: sectionIDs, clipIDs: [])
    }

    func coverageRetryBlocker(_ choice: CoverageChoice, sectionIDs: [String]) -> String? {
        let retryChoice: CoverageChoice = choice == .startOver ? .startOver : .zooms
        let sections = coverageSectionIDs(choice: retryChoice, requested: sectionIDs)
        return Coverage.blocker(retryChoice, coverageFacts(sectionIDs: sections, clipIDs: []))
    }
}
