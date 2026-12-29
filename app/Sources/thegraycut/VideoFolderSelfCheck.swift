import Foundation

@MainActor
func runVideoFolderSelfCheck() -> Bool {
    let fm = FileManager.default
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-video-folder-\(UUID().uuidString)")
    let recents = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer {
        try? fm.removeItem(at: root)
        UserDefaults.standard.set(recents, forKey: "recentProjects")
        UserDefaults.standard.set(dates, forKey: "recentProjectDates")
    }
    do {
        func expect(_ condition: Bool, _ message: String) throws {
            guard condition else { throw AppError(message) }
        }
        func text(_ url: URL) throws -> String { try String(contentsOf: url, encoding: .utf8) }
        let script = "# Demo\n\n### One\n\nFirst sentence.\n"
        let terms = "Ponytail, Caveman, RTK"
        func fixture(_ name: String, script: String?, dictionary: String?) throws -> URL {
            let folder = root.appendingPathComponent("videos/\(name)")
            try fm.createDirectory(at: folder, withIntermediateDirectories: true)
            if let script { try script.write(to: folder.appendingPathComponent("script.md"), atomically: true, encoding: .utf8) }
            if let dictionary {
                try dictionary.write(to: folder.appendingPathComponent("transcription-dictionary.txt"), atomically: true, encoding: .utf8)
            }
            return folder
        }
        func append(_ suffix: String, to url: URL) throws {
            try (text(url) + suffix).write(to: url, atomically: true, encoding: .utf8)
        }

        let old = root.appendingPathComponent("Old.thegraycut")
        try fm.createDirectory(at: old, withIntermediateDirectories: true)
        try Data(#"{"name": "Old", "inputs": [], "script": "script.md"}"#.utf8).write(to: old.appendingPathComponent("project.json"))
        let (oldBundle, oldMeta) = try ProjectBundle.open(old)
        try expect(oldMeta.videoFolder == nil, "an old project decoded a video folder")
        try oldBundle.write(oldMeta)
        try expect(!text(oldBundle.metaPath).contains("videoFolder"), "saving an old project wrote a videoFolder key")

        let demo = try fixture("demo-video", script: script, dictionary: terms)
        let created = AppModel()
        created.linkVideoFolder(demo)
        try expect(created.newProjectMedia.script?.path == demo.appendingPathComponent("script.md").path,
                   "linking a folder did not stage its script.md")
        try expect(created.vocabularyHints == terms, "linking a folder did not load its dictionary")
        try expect(created.projectName == "demo-video", "linking a folder did not name the project after it")
        try expect(created.videoFolderNote == "script.md loaded · 3 dictionary terms added",
                   "unexpected note after linking: \(created.videoFolderNote)")
        let projectA = root.appendingPathComponent("A.thegraycut")
        created.newProject(at: projectA)
        try expect(created.errorMessage == nil, "creating a linked project failed: \(created.errorMessage ?? "")")
        let (bundleA, metaA) = try ProjectBundle.open(projectA)
        try expect(metaA.videoFolder == demo.path, "the project did not store its video folder")
        try expect(metaA.script == "script.md", "the project did not keep the folder's script")
        try expect(text(bundleA.scriptPath) == script, "the project's script differs from the folder's")
        try expect(metaA.vocabulary == terms, "the project did not store the folder's dictionary")

        try append("\n### Two\n\nSecond sentence.\n", to: demo.appendingPathComponent("script.md"))
        try append(", Zebrafish", to: demo.appendingPathComponent("transcription-dictionary.txt"))
        let (reopenedBundle, reopenedMeta) = try ProjectBundle.open(projectA)
        let reopened = AppModel()
        reopened.adopt(reopenedBundle, reopenedMeta)
        try expect(text(reopenedBundle.scriptPath) == script, "reopening read the folder's script again")
        try expect(reopened.vocabularyText == terms, "reopening read the folder's dictionary again")
        try expect(reopened.videoFolder?.path == demo.path, "reopening lost the video folder")

        let handScript = root.appendingPathComponent("hand.md")
        try "Hand script".write(to: handScript, atomically: true, encoding: .utf8)
        let unlinked = AppModel()
        unlinked.newProjectMedia.add([handScript], destination: nil)
        unlinked.synchronizeNewProjectMedia()
        let noLink = root.appendingPathComponent("NoLink.thegraycut")
        unlinked.newProject(at: noLink)
        let (noLinkBundle, noLinkMeta) = try ProjectBundle.open(noLink)
        try expect(noLinkMeta.videoFolder == nil, "a project without a link stored a video folder")
        try expect(!text(noLinkBundle.metaPath).contains("videoFolder"), "a project without a link wrote a videoFolder key")

        let untouched = try fixture("untouched", script: script, dictionary: terms)
        let typed = AppModel()
        typed.vocabularyText = "Hand Term, ponytail"
        typed.linkVideoFolder(untouched)
        try expect(typed.vocabularyHints == "Hand Term, ponytail, Caveman, RTK",
                   "linking lost typed terms or added a duplicate: \(typed.vocabularyHints)")

        let dictionaryOnly = AppModel()
        dictionaryOnly.linkVideoFolder(try fixture("dictionary-only", script: nil, dictionary: terms))
        try expect(dictionaryOnly.newProjectMedia.script == nil, "a folder without script.md staged a script")
        try expect(dictionaryOnly.vocabularyHints == terms, "a folder without script.md did not load its dictionary")
        try expect(dictionaryOnly.videoFolderNote.hasPrefix("No script.md in this folder"),
                   "unexpected note for a folder without script.md: \(dictionaryOnly.videoFolderNote)")
        let scriptOnly = AppModel()
        scriptOnly.vocabularyText = "Kept"
        let scriptOnlyFolder = try fixture("script-only", script: script, dictionary: nil)
        scriptOnly.linkVideoFolder(scriptOnlyFolder)
        try expect(scriptOnly.newProjectMedia.script?.path == scriptOnlyFolder.appendingPathComponent("script.md").path,
                   "a folder without a dictionary did not stage its script")
        try expect(scriptOnly.vocabularyText == "Kept", "a folder without a dictionary changed the terms")
        try expect(scriptOnly.videoFolderNote.hasSuffix("No transcription-dictionary.txt in this folder"),
                   "unexpected note for a folder without a dictionary: \(scriptOnly.videoFolderNote)")
        let blank = AppModel()
        blank.linkVideoFolder(try fixture("blank-script", script: "  \n\n \n", dictionary: terms))
        try expect(blank.newProjectMedia.script == nil, "a blank script.md was staged")
        try expect(blank.videoFolderNote.hasPrefix("No script.md in this folder"), "a blank script.md was not reported as missing")

        let others = ["other.md", "another.md"].map { root.appendingPathComponent($0) }
        for other in others { try "Other script".write(to: other, atomically: true, encoding: .utf8) }
        let replaced = AppModel()
        replaced.newProjectMedia.add(others, destination: nil)
        replaced.synchronizeNewProjectMedia()
        try expect(replaced.newProjectMedia.script != nil && !replaced.newProjectMedia.pendingScripts.isEmpty,
                   "the fixture did not stage two scripts by hand")
        replaced.linkVideoFolder(untouched)
        try expect(replaced.newProjectMedia.script?.path == untouched.appendingPathComponent("script.md").path,
                   "linking did not replace the script staged by hand")
        try expect(replaced.newProjectMedia.pendingScripts.isEmpty, "linking left other scripts pending")
        replaced.newProjectMedia.selection = Set(replaced.newProjectMedia.script.map { [$0] } ?? [])
        replaced.linkVideoFolder(nil)
        try expect(replaced.videoFolder == nil, "removing the link kept the folder")
        try expect(replaced.newProjectMedia.script == nil && replaced.scriptURL == nil && replaced.newProjectMedia.selection.isEmpty,
                   "removing the link kept the folder's script staged or selected")
        try expect(replaced.vocabularyHints == terms, "removing the link removed the folder's terms")

        try expect(!VideoFolder(url: root.appendingPathComponent("videos/nowhere")).exists, "a missing folder exists")
        try expect(!VideoFolder(url: handScript).exists, "a file counts as a folder")
        try expect(VideoFolder(url: demo).exists, "an existing folder does not exist")

        let relinked = AppModel()
        let (relinkBundle, relinkMeta) = try ProjectBundle.open(projectA)
        relinked.adopt(relinkBundle, relinkMeta)
        relinked.linkVideoFolder(untouched)
        let (_, relinkedMeta) = try ProjectBundle.open(projectA)
        try expect(relinkedMeta.videoFolder == untouched.path, "linking an open project did not store the folder")
        try expect(relinkedMeta.script == metaA.script && relinkedMeta.vocabulary == metaA.vocabulary,
                   "linking an open project read the folder's files")
        try expect(text(relinkBundle.scriptPath) == script, "linking an open project changed its script")

        let same = VideoFolderRefresh(folderScript: script, projectScript: script, folderDictionary: terms,
                                      projectTerms: ["Ponytail", "Caveman", "RTK"])
        try expect(same.isEmpty && same.missing.isEmpty, "an unchanged folder reported changes")
        try expect(VideoFolderRefresh(folderScript: script.replacingOccurrences(of: "\n", with: "\r\n"), projectScript: script,
                                      folderDictionary: nil, projectTerms: []).script == nil, "line endings counted as a script change")
        try expect(VideoFolderRefresh(folderScript: "# Changed\n", projectScript: script, folderDictionary: nil,
                                      projectTerms: []).script == "# Changed\n", "a changed script was not offered")
        try expect(VideoFolderRefresh(folderScript: nil, projectScript: nil, folderDictionary: "Ponytail, NewOne, caveman",
                                      projectTerms: ["Ponytail", "Caveman", "Hand Term"]).newTerms == ["NewOne"],
                   "refresh did not offer exactly the new terms")
        try expect(VideoFolderRefresh(folderScript: nil, projectScript: nil, folderDictionary: "Ponytail",
                                      projectTerms: ["Ponytail", "Caveman"]).newTerms.isEmpty, "refresh offered to remove a term")
        let absent = VideoFolderRefresh(folderScript: nil, projectScript: nil, folderDictionary: nil, projectTerms: [])
        try expect(absent.isEmpty && absent.missing == ["script.md", "transcription-dictionary.txt"],
                   "missing files were not reported: \(absent.missing)")

        func adopted(_ dir: URL) throws -> AppModel {
            let (bundle, meta) = try ProjectBundle.open(dir)
            let model = AppModel()
            model.adopt(bundle, meta)
            model.phase = .review
            return model
        }
        func wait(_ message: String, until done: () -> Bool) throws {
            let deadline = Date().addingTimeInterval(3)
            while !done(), Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
            try expect(done(), message)
        }
        try expect(adopted(projectA).videoFolderScriptRoute == .projectScript, "a project with a script and no takes is not routed to its script")
        let empty = root.appendingPathComponent("Empty.thegraycut")
        _ = try ProjectBundle.create(at: empty, scriptSource: nil, inputs: [])
        try expect(adopted(empty).videoFolderScriptRoute == .newProjectScript, "a project without a script is not routed to a new script")
        let take = root.appendingPathComponent("1.mp4")
        let withTake = root.appendingPathComponent("Take.thegraycut")
        _ = try ProjectBundle.create(at: withTake, scriptSource: handScript, inputs: [take])
        let takeModel = try adopted(withTake)
        try expect(takeModel.videoFolderScriptRoute == .sectionMapping, "a project with takes is not routed to a section mapping")

        let folderB = try fixture("screencast-first", script: nil, dictionary: terms)
        let creatorB = AppModel()
        creatorB.linkVideoFolder(folderB)
        creatorB.newProjectMedia.screencasts = [root.appendingPathComponent("screen.mp4")]
        creatorB.synchronizeNewProjectMedia()
        let projectB = root.appendingPathComponent("B.thegraycut")
        creatorB.newProject(at: projectB)
        try expect(creatorB.errorMessage == nil, "creating a screencast-only project failed: \(creatorB.errorMessage ?? "")")
        try script.write(to: folderB.appendingPathComponent("script.md"), atomically: true, encoding: .utf8)
        try append(", Zebrafish", to: folderB.appendingPathComponent("transcription-dictionary.txt"))
        let refreshB = try adopted(projectB)
        let logB = VideoFolderEngineLog()
        refreshB.engineFactory = { EngineClient(requestHandler: { method, params in try await logB.call(method, params) }) }
        let videoB = VideoFolder(url: folderB)
        let planB = VideoFolderRefresh(folderScript: try videoB.script(), projectScript: nil, folderDictionary: try videoB.dictionary(),
                                       projectTerms: AppModel.vocabularyTerms(refreshB.vocabularyText))
        try expect(planB.script == script && planB.newTerms == ["Zebrafish"], "the screencast-only refresh plan is wrong")
        let summaryB = refreshB.videoFolderRefreshSummary(planB)
        try expect(summaryB.contains("script.md is new") && summaryB.contains("1 new dictionary term: Zebrafish"),
                   "unexpected refresh text for a project without a script: \(summaryB)")
        Task { await refreshB.applyVideoFolderRefresh(planB) }
        try wait("refresh did not reload the project") { logB.parameters("project.open") != nil }
        let (bundleB, metaB) = try ProjectBundle.open(projectB)
        try expect(text(bundleB.scriptPath) == script, "refresh did not write the project script")
        try expect(metaB.script == "script.md", "refresh did not make the folder's script the project script")
        try expect(metaB.vocabulary?.hasSuffix("Zebrafish") == true, "refresh did not save the new term")
        try expect(logB.parameters("project.open")?["script"] as? String == bundleB.scriptPath.path, "the reload did not send the new script")
        try expect((logB.parameters("project.open")?["vocabulary"] as? String)?.contains("Zebrafish") == true,
                   "the reload did not send the new term")
        refreshB.teardown()

        let refreshA = try adopted(projectA)
        let logA = VideoFolderEngineLog()
        refreshA.engine = EngineClient(requestHandler: { method, params in try await logA.call(method, params) })
        let vocabularyA = refreshA.vocabularyText
        let planA = VideoFolderRefresh(folderScript: "# Changed\n", projectScript: script, folderDictionary: "Zebrafish",
                                       projectTerms: AppModel.vocabularyTerms(vocabularyA))
        Task {
            await refreshA.applyVideoFolderRefresh(planA)
            logA.finished = true
        }
        try wait("refresh with a failing engine did not finish") { logA.finished }
        try expect((logA.parameters("script.replace")?["path"] as? String).map { URL(fileURLWithPath: $0).lastPathComponent } == "script.md",
                   "refresh did not ask the engine to replace the script with a script.md file")
        try expect(logA.replacedScript == "# Changed\n", "refresh did not hand the engine the confirmed script text")
        try expect(logA.parameters("project.open") == nil, "a failed script replacement still reloaded the project")
        try expect(refreshA.vocabularyText == vocabularyA, "a failed script replacement still added terms")
        try expect(ProjectBundle.open(projectA).1.vocabulary == metaA.vocabulary, "a failed script replacement still saved terms")
        refreshA.teardown()

        let mappingSummary = takeModel.videoFolderRefreshSummary(
            VideoFolderRefresh(folderScript: "# Changed\n", projectScript: "Hand script", folderDictionary: nil, projectTerms: []))
        try expect(mappingSummary.contains("Plan Coverage is switched off"), "the section mapping warning is missing: \(mappingSummary)")
        try expect(mappingSummary.contains("transcription-dictionary.txt is not in the folder"),
                   "the missing dictionary is not reported: \(mappingSummary)")
        takeModel.inputURLs = [take]
        try expect(takeModel.videoFolderRefreshSummary(
            VideoFolderRefresh(folderScript: nil, projectScript: nil, folderDictionary: "Zebrafish", projectTerms: []))
            .contains("hosted transcription may cost money"), "the transcription cost warning is missing")

        print("PASS  video folder: link stored, files read at creation only, refresh asks and only adds")
        return true
    } catch {
        print("FAIL  video folder: \(error)")
        return false
    }
}

@MainActor
private final class VideoFolderEngineLog {
    var calls: [(method: String, params: [String: Any])] = []
    var finished = false
    var replacedScript: String?
    func parameters(_ method: String) -> [String: Any]? { calls.first { $0.method == method }?.params }
    func call(_ method: String, _ params: [String: Any]?) throws -> Data {
        calls.append((method, params ?? [:]))
        if method == "script.replace", let path = params?["path"] as? String {
            replacedScript = try? String(contentsOfFile: path, encoding: .utf8)
        }
        if method == "initialize" {
            return try JSONSerialization.data(withJSONObject: [
                "engine": ["selected": "local", "available": ["local"], "ready": true,
                           "missing": [], "message": "", "requires_model": false, "requires_api_key": false],
                "tools": ["ffmpeg": "fixture", "ffprobe": "fixture"]])
        }
        throw AppError("Video folder engine stub")
    }
}
