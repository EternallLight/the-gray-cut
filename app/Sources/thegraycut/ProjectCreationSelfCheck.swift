import Foundation

@MainActor
func runProjectCreationSelfCheck() -> Bool {
    let fm = FileManager.default
    let recents = UserDefaults.standard.object(forKey: "recentProjects")
    let dates = UserDefaults.standard.object(forKey: "recentProjectDates")
    defer {
        UserDefaults.standard.set(recents, forKey: "recentProjects")
        UserDefaults.standard.set(dates, forKey: "recentProjectDates")
    }
    let root = fm.temporaryDirectory.appendingPathComponent("graycut-creation-\(UUID().uuidString)")
    do {
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }
        let source = root.appendingPathComponent("source.md")
        try "Saved script".write(to: source, atomically: true, encoding: .utf8)
        let take = root.appendingPathComponent("take.mp4")
        let (bundle, meta) = try ProjectBundle.create(
            at: root.appendingPathComponent("Saved.thegraycut"), scriptSource: source, inputs: [take])
        guard meta.script == "script.md", try String(contentsOf: bundle.scriptPath, encoding: .utf8) == "Saved script" else {
            throw AppError("New project did not copy its script")
        }
        let history = bundle.dir.appendingPathComponent("cache/history")
        try fm.createDirectory(at: history, withIntermediateDirectories: true)
        try Data("old edits".utf8).write(to: history.appendingPathComponent("edits.json"))
        try Data("old settings".utf8).write(to: bundle.settingsPath)
        func snapshot() throws -> [String: Data] {
            var files: [String: Data] = [:]
            for path in try fm.subpathsOfDirectory(atPath: bundle.dir.path) {
                let url = bundle.dir.appendingPathComponent(path)
                let isDirectory = try url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true
                files[path] = isDirectory ? Data() : try Data(contentsOf: url)
            }
            return files
        }
        let saved = try snapshot()
        for script in [root.appendingPathComponent("missing.md"), bundle.scriptPath, source, nil] as [URL?] {
            var failure: Error?
            do {
                _ = try ProjectBundle.create(at: bundle.dir, scriptSource: script, inputs: [take])
            } catch { failure = error }
            guard try snapshot() == saved else {
                throw AppError("Creating over an existing project changed its files")
            }
            guard let failure, String(describing: failure).contains("already exists") else {
                throw AppError("Existing project did not report that its destination already exists")
            }
        }
        let (_, scriptFree) = try ProjectBundle.create(
            at: root.appendingPathComponent("new-parent/New.thegraycut"), scriptSource: nil, inputs: [take])
        guard scriptFree.script == nil else { throw AppError("Script-free creation failed") }
        print("PASS  project creation preserves existing scripts, metadata, settings, and history")
        for (ticked, script) in [(true, source), (false, source), (true, nil)] as [(Bool, URL?)] {
            let model = AppModel()
            model.scriptURL = script
            model.inputURLs = [take]
            model.setRetell(ticked)
            let dir = root.appendingPathComponent("Retell-\(ticked)-\(script != nil).thegraycut")
            model.newProject(at: dir)
            func saved() throws -> Bool { try ProjectBundle.open(dir).1.retell ?? false }
            let marked = ticked && script != nil
            guard try saved() == marked, model.retellMode == marked else {
                throw AppError("Retell ticked \(ticked) with script \(script != nil) was saved as \(try saved())")
            }
            model.setRetell(!marked)
            guard try saved() == !marked else { throw AppError("Switching retell on an open project did not save it") }
            model.setRetell(true)
            model.resetToSetup()
            guard !model.retellMode, try saved() else { throw AppError("A new project kept the last project's retell mark") }
        }
        print("PASS  the retell mark is saved with a script, changes on an open project, and resets for a new one")
        return true
    } catch {
        print("FAIL  project creation: \(error)")
        return false
    }
}
