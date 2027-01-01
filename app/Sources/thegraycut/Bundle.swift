// Project bundle (D10): a browsable `<Name>.thegraycut/` directory. The engine
// owns cache/, exports/, diagnostics/ inside it; the app keeps only minimal
// metadata (project.json) — no SQLite, the engine cache is the source of truth
// and the timeline is read over RPC, never by parsing OTIO. Media originals stay
// where they are (read-only); the bundle references them by absolute path.

import Foundation

struct LastRun: Codable {
    var date: String            // ISO8601, stamped app-side
    var segments: Int
    var sentences: Int
    var spansCovered: Int
    var flaggedSegments: Int
    var seconds: Double
}

struct ProjectMeta: Codable {
    var name: String
    var inputs: [String]        // absolute paths to original takes
    var script: String?         // "script.md", relative to the bundle; nil = script-free
    var vocabulary: String? = nil
    var aiEdit: Bool? = nil
    var retell: Bool? = nil
    var initialScreencastPaths: [String]? = nil
    var initialMotionGraphicsPaths: [String]? = nil
    var initialIntroPath: String? = nil
    var videoFolder: String? = nil
    var lastRun: LastRun?
    var lastExports: [String: String]? = nil   // export preset: format key ("xml"/"otio"/"mp4") -> last path
    var lastMP4UsesPreview: Bool? = nil
    var folderExports: [String: String]? = nil
    var greenScreenBackground: String? = nil
    var openSequences: OpenSequences? = nil
}

struct ProjectTemplate: Decodable {
    enum CodingKeys: CodingKey { case name, description, files }
    var name: String?, description: String?
    var files: Set<String> = []
    var url: URL?

    static let folders = [Bundle.main.resourceURL?.appendingPathComponent("templates"), URL(fileURLWithPath: "src/graycut/templates")].compactMap { $0 }

    private var isTutorial: Bool { url?.lastPathComponent == "screencast-tutorial.json" }
    var title: String { name ?? url?.deletingPathExtension().lastPathComponent ?? "" }

    static func read(_ url: URL) -> ProjectTemplate? {
        var template = try? JSONDecoder().decode(ProjectTemplate.self, from: Data(contentsOf: url))
        template?.url = url
        return template
    }

    static func all(in folders: [URL] = folders) -> [ProjectTemplate] {
        let found = folders.lazy.compactMap { try? FileManager.default.contentsOfDirectory(at: $0, includingPropertiesForKeys: nil) }.first ?? []
        let templates = found.filter { $0.pathExtension == "json" }.compactMap(read)
            .sorted { ($0.isTutorial ? 0 : 1, $0.title) < ($1.isTutorial ? 0 : 1, $1.title) }
        return templates.first?.isTutorial == true ? templates : []
    }
}

struct ProjectBundle {
    static let ext = "thegraycut"

    let dir: URL
    var name: String { dir.deletingPathExtension().lastPathComponent }
    var scriptPath: URL { dir.appendingPathComponent("script.md") }
    var retoldScriptPath: URL { dir.appendingPathComponent("script.retold.md") }
    var metaPath: URL { dir.appendingPathComponent("project.json") }
    var settingsPath: URL { dir.appendingPathComponent("settings.json") }   // engine tuning overrides
    var exportsDir: URL { dir.appendingPathComponent("exports") }
    var templatePath: URL { dir.appendingPathComponent("template.json") }
    var template: ProjectTemplate? {
        FileManager.default.fileExists(atPath: templatePath.path) ? ProjectTemplate.read(templatePath) ?? ProjectTemplate() : nil
    }

    static func create(at dir: URL, scriptSource: URL?, inputs: [URL],
                       vocabulary: String = "") throws -> (ProjectBundle, ProjectMeta) {
        var byID: [String: URL] = [:]
        for input in inputs {
            let id = input.deletingPathExtension().lastPathComponent
            if let conflict = byID[id] {
                throw AppError("Recording filenames must have distinct stems: \(conflict.path) and \(input.path) both use the recording ID '\(id)'. Rename one recording.")
            }
            byID[id] = input
        }
        let fm = FileManager.default
        guard !fm.fileExists(atPath: dir.path) else {
            throw AppError("A project or folder already exists at \(dir.path). Choose a different name or location.")
        }
        try fm.createDirectory(at: dir.deletingLastPathComponent(), withIntermediateDirectories: true)
        try fm.createDirectory(at: dir, withIntermediateDirectories: false)
        let b = ProjectBundle(dir: dir)
        try fm.createDirectory(at: b.exportsDir, withIntermediateDirectories: true)
        if let scriptSource { try fm.copyItem(at: scriptSource, to: b.scriptPath) }
        let meta = ProjectMeta(name: b.name, inputs: inputs.map { $0.path },
                               script: scriptSource == nil ? nil : "script.md",
                               vocabulary: vocabulary.isEmpty ? nil : vocabulary, lastRun: nil)
        try b.write(meta)
        return (b, meta)
    }

    static func open(_ dir: URL) throws -> (ProjectBundle, ProjectMeta) {
        let b = ProjectBundle(dir: dir)
        guard FileManager.default.fileExists(atPath: b.metaPath.path) else {
            throw AppError("not a thegraycut project (no project.json): \(dir.path)")
        }
        return (b, try b.read())
    }

    func read() throws -> ProjectMeta {
        try JSONDecoder().decode(ProjectMeta.self, from: Data(contentsOf: metaPath))
    }

    func write(_ meta: ProjectMeta) throws {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        try enc.encode(meta).write(to: metaPath, options: .atomic)
    }
}
