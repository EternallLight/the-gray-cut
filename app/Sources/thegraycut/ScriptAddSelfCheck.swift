import Foundation

@MainActor
func runScriptAddSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-script-add-\(UUID().uuidString)")
    defer { try? fm.removeItem(at: root) }
    func expect(_ condition: Bool, _ message: String) throws {
        guard condition else { throw AppError(message) }
    }
    do {
        try expect(AppModel.scriptActionTitle(hasProjectScript: false, addedScript: nil) == "Add script…", "no script")
        try expect(AppModel.scriptActionTitle(hasProjectScript: false, addedScript: "script.md") == "Replace script…", "added script")
        try expect(AppModel.scriptActionTitle(hasProjectScript: true, addedScript: nil) == "Replace script…", "project script")
        print("PASS script action title")

        let fresh = AppModel.scriptChoiceAlert(hasProjectScript: false, addedScript: nil, route: .newProjectScript)
        try expect(fresh.title == "Add a project script?" && fresh.button == "Add script", "new project script: \(fresh)")
        let add = AppModel.scriptChoiceAlert(hasProjectScript: false, addedScript: nil, route: .sectionMapping)
        try expect(add.title == "Add a script to this project?" && add.button == "Add script"
                   && add.text.contains("stay exactly as they are"), "add to a cut: \(add)")
        let again = AppModel.scriptChoiceAlert(hasProjectScript: false, addedScript: "script.md", route: .sectionMapping)
        try expect(again.title == "Replace the added script?" && again.button == "Replace script", "replace added: \(again)")
        let own = AppModel.scriptChoiceAlert(hasProjectScript: true, addedScript: nil, route: .projectScript)
        try expect(own.title == "Replace the project script?" && own.button == "Replace script", "project script: \(own)")
        let mapped = AppModel.scriptChoiceAlert(hasProjectScript: true, addedScript: nil, route: .sectionMapping)
        try expect(mapped.title == "Replace script section mapping?" && mapped.button == "Replace script", "mapping: \(mapped)")
        print("PASS script choice alert")

        var facts = CoverageFacts(cutBuilt: true, sectionScriptName: "script.md", readyScreencasts: 1, hasModel: true, ticked: 1)
        facts.hasProjectScript = false
        try expect(Coverage.replanBlocker(facts) == nil, "an added script blocks the re-plan")
        facts.hasProjectScript = true
        try expect(Coverage.replanBlocker(facts) == "The section script script.md replaced the original script.", "a replaced script does not block")
        print("PASS re-plan with an added script")

        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        let take = root.appendingPathComponent("1.mp4")
        try Data().write(to: take)
        let dir = root.appendingPathComponent("Cut.thegraycut")
        _ = try ProjectBundle.create(at: dir, scriptSource: nil, inputs: [take])
        let (bundle, meta) = try ProjectBundle.open(dir)
        let model = AppModel()
        model.adopt(bundle, meta)
        model.phase = .review
        let summary = model.videoFolderRefreshSummary(VideoFolderRefresh(folderScript: "# A\nLine.", projectScript: nil,
                                                                          folderDictionary: nil, projectTerms: []))
        try expect(summary.contains("stay exactly as they are") && !summary.contains("switched off"), "refresh text: \(summary)")
        print("PASS refresh text for a project without a script")
    } catch {
        print("FAIL  script add: \(error)")
        return false
    }
    return true
}
